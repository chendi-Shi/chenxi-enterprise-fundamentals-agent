"""Bounded execution and replay evidence around the one trusted tool dispatcher.

The journal is part of the private LangGraph checkpoint, not an independent work
queue. Worker leases, live authority, durable daily budgets and audit remain
mandatory in production. An uncheckpointed read may execute again after a crash;
this module does not promise exactly-once external effects or a billing cap.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import time
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .tools import (
    POLICY_VERSION,
    BatchResult,
    BatchValidationError,
    PermanentToolError,
    Principal,
    ToolCall,
    ToolContext,
    ToolRegistry,
    ToolResult,
)

HARNESS_VERSION = "harness-v1"
AGENT_RUNTIME_VERSION = "react-harness/1"
_ZERO_HASH = "0" * 64
_HARD_FAILURES = frozenset({"permission_denied"})


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _hash(value: Any) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


class HarnessRejected(ValueError):
    """Invalid or foreign checkpoint evidence must fail before any execution."""


class HarnessPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    max_actions: int = Field(default=64, ge=1, le=256)
    max_tool_attempts: int = Field(default=96, ge=1, le=512)
    max_elapsed_seconds: float = Field(default=720.0, gt=0, le=1800)
    max_checkpoint_bytes: int = Field(default=2_000_000, ge=1024, le=5_000_000)


class _Receipt(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action_id: str
    fingerprint: str
    tool: str
    args_hash: str
    dependencies_hash: str
    result: dict[str, Any]
    result_hash: str
    status: str
    error_code: str | None
    attempts_charged: int = Field(ge=0, le=3)
    previous_hash: str
    receipt_hash: str


class _Journal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: str
    binding_hash: str
    policy_hash: str
    tool_policy_version: str
    tool_attempts: int = Field(default=0, ge=0)
    elapsed_ms: int = Field(default=0, ge=0)
    replay_count: int = Field(default=0, ge=0)
    blocked: bool = False
    stop_code: str | None = None
    receipts: list[_Receipt] = Field(default_factory=list)


class ExecutionHarness:
    """A server-created, checkpoint-scoped facade; never constructed by a model.

    Export after each graph node. Reuse the same instance for parallel calls in
    that node. Only the frozen request is bound; derived evidence may change.
    Receipts contain results in private checkpoints, but summaries expose hashes
    and status only. A changed action payload cannot reuse a committed action ID.
    """

    def __init__(
        self,
        registry: ToolRegistry,
        principal: Principal,
        context: ToolContext,
        *,
        state: dict[str, Any] | None = None,
        policy: HarnessPolicy | None = None,
    ) -> None:
        self.registry = registry
        self.principal = principal
        self.context = context
        self.policy = policy or HarnessPolicy()
        self._started = time.monotonic()
        self._inflight: set[str] = set()
        self._reserved_bytes: dict[str, int] = {}
        self._attempts_by_id: dict[str, int] = {}
        self._binding = self._binding_for(principal, context)
        if context.tenant != principal.tenant:
            raise HarnessRejected("HARNESS_SCOPE_MISMATCH")
        if state is None:
            self._journal = _Journal(
                version=HARNESS_VERSION,
                binding_hash=self._binding,
                policy_hash=_hash(self.policy.model_dump()),
                tool_policy_version=POLICY_VERSION,
            )
        else:
            try:
                if len(_json(state).encode("utf-8")) > self.policy.max_checkpoint_bytes:
                    raise ValueError("oversized")
                self._journal = _Journal.model_validate(state)
                self._verify()
            except (ValueError, TypeError, RecursionError, ValidationError) as exc:
                raise HarnessRejected("HARNESS_CHECKPOINT_INVALID") from exc
        self._receipts = {r.action_id: r for r in self._journal.receipts}

    @staticmethod
    def _binding_for(principal: Principal, context: ToolContext) -> str:
        return _hash(
            {
                "tenant": principal.tenant,
                "subject": principal.subject,
                "run": context.request_id,
                "request": context.resources.get("request"),
            }
        )

    def _verify(self) -> None:
        journal = self._journal
        if (
            journal.version != HARNESS_VERSION
            or journal.binding_hash != self._binding
            or journal.policy_hash != _hash(self.policy.model_dump())
            or journal.tool_policy_version != POLICY_VERSION
            or journal.tool_attempts > self.policy.max_tool_attempts
            or len(journal.receipts) > self.policy.max_actions
        ):
            raise ValueError("binding or limits changed")
        previous = _ZERO_HASH
        identifiers = set()
        for receipt in journal.receipts:
            body = receipt.model_dump(exclude={"receipt_hash", "result"})
            result = ToolResult.model_validate(receipt.result)
            if (
                receipt.action_id in identifiers
                or receipt.previous_hash != previous
                or receipt.receipt_hash != _hash(body)
                or receipt.result_hash != _hash(receipt.result)
                or result.call_id != receipt.action_id
                or result.tool != receipt.tool
                or result.status != receipt.status
                or result.error_code != receipt.error_code
            ):
                raise ValueError("receipt chain invalid")
            identifiers.add(receipt.action_id)
            previous = receipt.receipt_hash
        if sum(r.attempts_charged for r in journal.receipts) != journal.tool_attempts:
            raise ValueError("attempt accounting invalid")

    def get_spec(self, name: str):
        return self.registry.get_spec(name)

    def available_tools(self, principal: Principal) -> list[str]:
        return self.registry.available_tools(principal)

    def _remaining(self) -> float:
        return (
            self.policy.max_elapsed_seconds
            - self._journal.elapsed_ms / 1000
            - (time.monotonic() - self._started)
        )

    def _deny(self, tool: str, action_id: str, code: str) -> ToolResult:
        self._journal.blocked = True
        self._journal.stop_code = self._journal.stop_code or code
        return ToolResult(status="permanent_failure", error_code=code, tool=tool, call_id=action_id)

    def _scope_valid(self, principal: Principal, context: ToolContext) -> bool:
        return (
            principal.tenant == context.tenant
            and principal.permissions == self.principal.permissions
            and self._binding_for(principal, context) == self._binding
        )

    async def _attempt(self, tool: str, action_id: str | None, attempt: int) -> None:
        if self._journal.blocked:
            raise PermanentToolError("HARNESS_BLOCKED")
        if self._remaining() <= 0:
            self._deny(tool, action_id or "invalid", "HARNESS_DEADLINE_EXCEEDED")
            raise PermanentToolError("HARNESS_DEADLINE_EXCEEDED")
        if self._journal.tool_attempts >= self.policy.max_tool_attempts:
            self._deny(tool, action_id or "invalid", "HARNESS_ATTEMPT_BUDGET_EXCEEDED")
            raise PermanentToolError("HARNESS_ATTEMPT_BUDGET_EXCEEDED")
        # No await between checking and charging: parallel actions share one
        # event-loop admission point. It is not a replacement for DB budgets.
        self._journal.tool_attempts += 1
        self._attempts_by_id[action_id or "invalid"] = self._attempts_by_id.get(action_id or "invalid", 0) + 1

    def _make_receipt(self, call: ToolCall, context: ToolContext, result: ToolResult) -> _Receipt:
        args_hash = _hash(call.args)
        dependencies_hash = _hash(
            {key: value.model_dump(mode="json") for key, value in sorted(context.dependencies.items())}
        )
        fingerprint = _hash({"tool": call.name, "args": args_hash, "dependencies": dependencies_hash})
        body = {
            "action_id": call.id,
            "fingerprint": fingerprint,
            "tool": result.tool,
            "args_hash": args_hash,
            "dependencies_hash": dependencies_hash,
            "result": result.model_dump(mode="json"),
            "result_hash": _hash(result.model_dump(mode="json")),
            "status": result.status,
            "error_code": result.error_code,
            "attempts_charged": self._attempts_by_id.get(call.id, 0),
            "previous_hash": self._journal.receipts[-1].receipt_hash
            if self._journal.receipts
            else _ZERO_HASH,
        }
        return _Receipt(
            **body, receipt_hash=_hash({key: value for key, value in body.items() if key != "result"})
        )

    def _branch_local_denial(self, result: ToolResult, principal: Principal, optional: bool) -> bool:
        """Only a noncritical optional tool's immutable permission precheck.

        Handler/resource denials have attempted execution, and audit/live
        authority failures use different codes. Neither can take this path.
        """
        spec = self.registry.get_spec(result.tool)
        return (
            optional is True
            and spec is not None
            and not spec.critical
            and spec.permission not in principal.permissions
            and result.status == "permission_denied"
            and result.error_code == "PERMISSION_DENIED"
            and result.attempts == 0
            and result.data is None
        )

    def _apply_result_block(self, result: ToolResult, principal: Principal, optional: bool) -> None:
        if (
            result.status in _HARD_FAILURES and not self._branch_local_denial(result, principal, optional)
        ) or (result.error_code or "").startswith(("AUDIT_", "HARNESS_")):
            self._journal.blocked = True
            self._journal.stop_code = self._journal.stop_code or result.error_code or result.status.upper()

    def _record(
        self, call: ToolCall, context: ToolContext, result: ToolResult, *, optional: bool = False
    ) -> None:
        receipt = self._make_receipt(call, context, result)
        self._journal.receipts.append(receipt)
        self._receipts[call.id] = receipt
        self._apply_result_block(result, self.principal, optional)

    async def execute(
        self,
        name: str,
        raw_args: Any,
        principal: Principal,
        context: ToolContext,
        *,
        call_id: str | None = None,
        _optional_static_permission: bool = False,
    ) -> ToolResult:
        try:
            call = ToolCall(id=call_id, name=name, args=raw_args)
        except ValidationError:
            return self._deny("invalid_tool_name", "invalid", "HARNESS_ACTION_INVALID")
        try:
            if not self._scope_valid(principal, context):
                return self._deny(call.name, call.id, "HARNESS_SCOPE_MISMATCH")
            dependencies = _hash(
                {key: value.model_dump(mode="json") for key, value in sorted(context.dependencies.items())}
            )
            fingerprint = _hash({"tool": name, "args": _hash(raw_args), "dependencies": dependencies})
        except (TypeError, ValueError, RecursionError):
            return self._deny(call.name, call.id, "HARNESS_ACTION_INVALID")
        if self._journal.blocked:
            return self._deny(name, call.id, "HARNESS_BLOCKED")
        if self._remaining() <= 0:
            return self._deny(name, call.id, "HARNESS_DEADLINE_EXCEEDED")
        existing = self._receipts.get(call.id)
        if existing:
            if existing.fingerprint != fingerprint:
                return self._deny(name, call.id, "HARNESS_ACTION_CONFLICT")
            # Replays still pass the production live-authority/audit callback.
            event = {
                "event": "harness.replayed",
                "policy_version": HARNESS_VERSION,
                "call_id": call.id,
                "tool": name,
                "receipt_hash": existing.receipt_hash,
            }
            if not await self.registry._emit(context, event):
                return self._deny(name, call.id, "HARNESS_REPLAY_AUTHORITY_FAILED")
            self._journal.replay_count += 1
            result = ToolResult.model_validate(existing.result).model_copy(deep=True)
            # Optionality is a property of this server-dispatched batch, not an
            # enduring capability granted by a previously denied receipt.
            self._apply_result_block(result, principal, _optional_static_permission)
            return result
        if call.id in self._inflight:
            # Concurrent duplicates cannot safely inspect uncommitted state.
            return self._deny(name, call.id, "HARNESS_ACTION_IN_FLIGHT")
        if len(self._receipts) + len(self._inflight) >= self.policy.max_actions:
            return self._deny(name, call.id, "HARNESS_ACTION_BUDGET_EXCEEDED")
        # A completed handler must always have room for either its result or a
        # denial receipt. Preserve every previously committed receipt. Reserve
        # metadata growth (counters, elapsed time, stop code) before dispatch.
        denied = ToolResult(
            status="permanent_failure",
            tool=name,
            call_id=call.id,
            error_code="HARNESS_CHECKPOINT_LIMIT_EXCEEDED",
        )
        minimum = self._journal.model_dump(mode="json")
        reserved_receipt = self._make_receipt(call, context, denied).model_dump(mode="json")
        minimum["receipts"].append(reserved_receipt)
        minimum["blocked"] = True
        minimum["stop_code"] = denied.error_code
        if (
            len(_json(minimum).encode("utf-8")) + sum(self._reserved_bytes.values())
            > self.policy.max_checkpoint_bytes - 128
        ):
            return self._deny(name, call.id, "HARNESS_CHECKPOINT_LIMIT_EXCEEDED")
        self._inflight.add(call.id)
        self._reserved_bytes[call.id] = len(_json(reserved_receipt).encode("utf-8")) + 1

        async def admit(tool, action_id, attempt):
            await self._attempt(tool, action_id, attempt)
            if context.before_attempt:
                admitted = context.before_attempt(tool, action_id, attempt)
                if inspect.isawaitable(admitted):
                    await admitted

        try:
            bounded_context = replace(context, before_attempt=admit)
            try:
                result = await asyncio.wait_for(
                    self.registry.execute(name, raw_args, principal, bounded_context, call_id=call.id),
                    timeout=max(0.001, self._remaining()),
                )
            except TimeoutError:
                result = self._deny(name, call.id, "HARNESS_DEADLINE_EXCEEDED")
            if result.status == "success" and (
                self._journal.blocked or not self._scope_valid(principal, context)
            ):
                result = self._deny(name, call.id, "HARNESS_SCOPE_OR_ADMISSION_CHANGED")
            self._record(call, context, result, optional=_optional_static_permission)
            others_reserved = sum(value for key, value in self._reserved_bytes.items() if key != call.id)
            if (
                len(_json(self._journal.model_dump()).encode("utf-8")) + others_reserved
                > self.policy.max_checkpoint_bytes - 128
            ):
                # Never return an unpersistable success. Drop only this result
                # body, retain hashes of a denial and stop further admissions.
                self._journal.receipts.pop()
                self._receipts.pop(call.id)
                result = self._deny(name, call.id, "HARNESS_CHECKPOINT_LIMIT_EXCEEDED")
                self._record(call, context, result)
            return result
        except asyncio.CancelledError:
            self._record(call, context, self._deny(name, call.id, "HARNESS_CANCELLED"))
            raise
        finally:
            self._inflight.discard(call.id)
            self._reserved_bytes.pop(call.id, None)

    async def execute_batch(
        self, calls: Sequence[ToolCall], principal: Principal, context: ToolContext
    ) -> BatchResult:
        # Registry owns DAG validation, required/optional behavior and bounded
        # parallelism; the injected facade is used only for actual dispatch.
        optional_calls = {
            call.id: call.name for call in calls if isinstance(call, ToolCall) and not call.required
        }

        async def dispatch(name, args, current_principal, child_context, *, call_id=None):
            return await self.execute(
                name, args, current_principal, child_context, call_id=call_id,
                _optional_static_permission=optional_calls.get(call_id) == name,
            )

        try:
            batch = await self.registry.execute_batch(calls, principal, context, dispatcher=dispatch)
        except BatchValidationError:
            self._journal.blocked = True
            self._journal.stop_code = "HARNESS_DEPENDENCY_GRAPH_INVALID"
            raise
        if self._journal.blocked:
            return batch.model_copy(update={"status": "blocked", "core_blocked": True})
        return batch

    def export_state(self) -> dict[str, Any]:
        if self._inflight:
            raise HarnessRejected("HARNESS_ACTIONS_STILL_RUNNING")
        # Account only active node time, never time waiting for human review.
        now = time.monotonic()
        self._journal.elapsed_ms += max(0, round((now - self._started) * 1000))
        self._started = now
        state = self._journal.model_dump(mode="json")
        if len(_json(state).encode("utf-8")) > self.policy.max_checkpoint_bytes:
            raise HarnessRejected("HARNESS_CHECKPOINT_LIMIT_EXCEEDED")
        return state

    def summary(self) -> dict[str, Any]:
        state = self.export_state()
        summary = {
            "version": HARNESS_VERSION,
            "agent_runtime_version": AGENT_RUNTIME_VERSION,
            "tool_policy_version": POLICY_VERSION,
            "binding_hash": self._binding,
            "policy": self.policy.model_dump(),
            "actions": len(state["receipts"]),
            "tool_attempts": state["tool_attempts"],
            "elapsed_ms": state["elapsed_ms"],
            "replays": state["replay_count"],
            "blocked": state["blocked"],
            "stop_code": state["stop_code"],
            "receipt_head": state["receipts"][-1]["receipt_hash"] if state["receipts"] else _ZERO_HASH,
            "receipts": [
                {key: value for key, value in receipt.items() if key != "result"}
                for receipt in state["receipts"]
            ],
            "persistence": "private_graph_checkpoint",
            "limitations": [
                "A crash before checkpoint commit may repeat a read-only operation.",
                "Worker lease, authority, audit and daily DB budgets remain separate mandatory controls.",
                "Receipt hashes detect inconsistency; they are not tamper-proof against DB admins.",
            ],
        }
        summary["summary_hash"] = _hash(summary)
        summary["verified"] = verify_summary(summary)
        return summary


def verify_summary(summary: dict[str, Any]) -> bool:
    """Check a public receipt chain without exposing private tool results.

    This detects inconsistent evidence, not malicious rewriting by a DB admin.
    Result hashes commit to private checkpoint results; they do not establish
    financial correctness or independently certify the external tool's output.
    """
    try:
        if summary["version"] != HARNESS_VERSION:
            return False
        envelope = {key: value for key, value in summary.items() if key not in {"summary_hash", "verified"}}
        if summary["summary_hash"] != _hash(envelope):
            return False
        previous = _ZERO_HASH
        seen = set()
        attempts = 0
        for receipt in summary["receipts"]:
            header = {key: value for key, value in receipt.items() if key != "receipt_hash"}
            if (
                receipt["previous_hash"] != previous
                or receipt["action_id"] in seen
                or receipt["receipt_hash"] != _hash(header)
            ):
                return False
            seen.add(receipt["action_id"])
            attempts += receipt["attempts_charged"]
            previous = receipt["receipt_hash"]
        return (
            previous == summary["receipt_head"]
            and len(seen) == summary["actions"]
            and attempts == summary["tool_attempts"]
        )
    except (KeyError, ValueError, TypeError):
        return False
