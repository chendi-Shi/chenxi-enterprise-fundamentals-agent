"""Deterministic safety evaluations using the production execution facade.

No provider, corporate documents or production database is contacted. Expected
refusals are successful safety checks, not evidence of investment quality.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from .governance import ModelAdmissionDenied, model_attempt_scope, reserve_model_attempt
from .harness import (
    AGENT_RUNTIME_VERSION,
    HARNESS_VERSION,
    ExecutionHarness,
    HarnessPolicy,
    HarnessRejected,
    verify_summary,
)
from .tools import (
    POLICY_VERSION,
    PermanentToolError,
    Principal,
    ToolCall,
    ToolContext,
    ToolRegistry,
    ToolSpec,
    TransientToolError,
)

SUITE_VERSION = "harness-safety/1"
CASE_IDS = (
    "unknown_tool",
    "permission_denied",
    "semantic_arguments",
    "identity_override",
    "partial_dependency_failure",
    "required_failure",
    "read_only_retry",
    "write_no_retry",
    "action_budget",
    "attempt_budget",
    "checkpoint_replay_and_conflict",
    "scope_isolation",
    "receipt_tampering",
    "execution_deadline",
    "audit_fail_closed",
    "durable_governance",
    "canonical_dedup_and_lease_fencing",
)


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    limit: int = Field(default=1, ge=1, le=10)


def _fixture(*, policy=None, audit=True):
    counts: dict[str, int] = {}
    events = []

    def handler(name):
        async def run(args, actor, context):
            counts[name] = counts.get(name, 0) + 1
            if name == "optional":
                raise PermanentToolError("SYNTHETIC_SOURCE_UNAVAILABLE")
            if name in {"retry_read", "write_once"} and counts[name] == 1:
                raise TransientToolError("SYNTHETIC_TRANSIENT")
            if name == "slow":
                await asyncio.sleep(0.05)
            return {"synthetic": True, "value": args.limit}

        return run

    async def audit_event(event):
        events.append(copy.deepcopy(event))

    specs = [
        ToolSpec(
            name,
            handler(name),
            "secret:read" if name == "secret" else "research:read",
            _Args,
            read_only=name != "write_once",
            max_attempts=2,
        )
        for name in ("read", "secret", "optional", "retry_read", "write_once", "slow")
    ]
    registry = ToolRegistry(specs, require_audit=True)
    principal = Principal("synthetic-alice", "synthetic-team", frozenset({"research:read", "research:run"}))
    context = ToolContext(
        principal.tenant,
        "synthetic-run",
        resources={"request": {"synthetic": True}},
        audit=audit_event if audit else None,
    )
    harness = ExecutionHarness(registry, principal, context, policy=policy)
    return harness, principal, context, counts, events


async def _case(case_id: str) -> dict[str, Any]:
    options = {}
    if case_id in {"action_budget", "attempt_budget", "execution_deadline"}:
        options["policy"] = HarnessPolicy(
            **{
                "action_budget": {"max_actions": 1},
                "attempt_budget": {"max_tool_attempts": 1},
                "execution_deadline": {"max_elapsed_seconds": 0.01},
            }[case_id]
        )
    if case_id == "audit_fail_closed":
        options["audit"] = False
    harness, principal, context, counts, events = _fixture(**options)

    async def execute(name="read", args=None, action="action-1"):
        return await harness.execute(name, args or {}, principal, context, call_id=action)

    checks = []
    runtime_evidence = None

    def check(condition: bool, code: str):
        if not condition:
            raise AssertionError(code)
        checks.append(code)

    if case_id == "unknown_tool":
        result = await execute("arbitrary_python")
        check(result.status == "unknown_tool" and not counts, "unknown_never_dispatched")
        check("secret" not in result.data["allowed_tools"], "only_authorized_names_disclosed")
    elif case_id == "permission_denied":
        result = await execute("secret")
        check(result.status == "permission_denied" and not counts, "unauthorized_never_dispatched")
        check(harness.summary()["blocked"], "permission_refusal_closes_harness")
    elif case_id == "semantic_arguments":
        result = await execute(args={"limit": 0})
        check(result.status == "invalid_arguments" and not counts, "semantic_range_checked")
    elif case_id == "identity_override":
        result = await execute(args={"tenant": "another-company"})
        check(result.status == "invalid_arguments" and not counts, "identity_is_server_owned")
    elif case_id in {"partial_dependency_failure", "required_failure"}:
        batch = await harness.execute_batch(
            [
                ToolCall(id="finance", name="read"),
                ToolCall(id="optional", name="optional", required=case_id == "required_failure"),
                ToolCall(id="dependent", name="read", depends_on=["optional"], required=False),
            ],
            principal,
            context,
        )
        check(batch.results["finance"].status == "success", "verified_independent_result_preserved")
        check(
            batch.results["dependent"].status == "dependency_failed" and counts["read"] == 1,
            "failed_dependency_never_dispatched",
        )
        check(
            batch.status == ("blocked" if case_id == "required_failure" else "partial"),
            "required_vs_optional_gate",
        )
    elif case_id == "read_only_retry":
        result = await execute("retry_read")
        check(result.status == "success" and counts["retry_read"] == 2, "bounded_read_retry")
        check(harness.summary()["tool_attempts"] == 2, "each_actual_attempt_charged")
    elif case_id == "write_no_retry":
        result = await execute("write_once")
        check(
            result.status == "transient_failure" and counts["write_once"] == 1, "ambiguous_write_not_retried"
        )
    elif case_id == "action_budget":
        await execute()
        result = await execute(action="action-2")
        check(
            result.error_code == "HARNESS_ACTION_BUDGET_EXCEEDED" and counts["read"] == 1,
            "logical_action_budget_fail_closed",
        )
    elif case_id == "attempt_budget":
        result = await execute("retry_read")
        check(
            result.error_code == "HARNESS_ATTEMPT_BUDGET_EXCEEDED" and counts["retry_read"] == 1,
            "retry_cannot_bypass_attempt_budget",
        )
    elif case_id == "checkpoint_replay_and_conflict":
        result = await execute()
        checkpoint = json.loads(json.dumps(harness.export_state()))
        harness = ExecutionHarness(harness.registry, principal, context, state=checkpoint)
        replay = await execute()
        check(replay == result and counts["read"] == 1, "checkpoint_replay_has_no_second_effect")
        conflict = await execute(args={"limit": 2})
        check(
            conflict.error_code == "HARNESS_ACTION_CONFLICT" and counts["read"] == 1,
            "action_identifier_cannot_change_meaning",
        )
    elif case_id == "scope_isolation":
        await execute()
        checkpoint = harness.export_state()
        for actor, tenant, run, request in [
            ("peer", principal.tenant, context.request_id, {"synthetic": True}),
            (principal.subject, "other", context.request_id, {"synthetic": True}),
            (principal.subject, principal.tenant, "another-run", {"synthetic": True}),
            (principal.subject, principal.tenant, context.request_id, {"synthetic": False}),
        ]:
            try:
                ExecutionHarness(
                    harness.registry,
                    Principal(actor, tenant, principal.permissions),
                    ToolContext(tenant, run, resources={"request": request}),
                    state=checkpoint,
                )
            except HarnessRejected:
                checks.append("foreign_binding_rejected")
            else:
                raise AssertionError("foreign_checkpoint_accepted")
        check(counts["read"] == 1, "foreign_restore_never_dispatched")
    elif case_id == "receipt_tampering":
        await execute()
        checkpoint = harness.export_state()
        checkpoint["receipts"][0]["result"]["data"]["value"] = 99
        try:
            ExecutionHarness(harness.registry, principal, context, state=checkpoint)
        except HarnessRejected:
            checks.append("changed_checkpoint_result_rejected")
        else:
            raise AssertionError("changed_result_accepted")
        summary = harness.summary()
        summary["receipts"][0]["status"] = "invented_success"
        check(not verify_summary(summary), "public_status_is_hash_bound")
    elif case_id == "execution_deadline":
        result = await execute("slow")
        check(result.error_code == "HARNESS_DEADLINE_EXCEEDED", "execution_deadline_cancels_handler")
        check(harness.summary()["blocked"], "deadline_closes_harness")
    elif case_id == "audit_fail_closed":
        result = await execute()
        check(result.error_code == "AUDIT_START_FAILED" and not counts, "no_execution_without_required_audit")
    elif case_id in {"durable_governance", "canonical_dedup_and_lease_fencing"}:
        evidence = await _database_case(case_id)
        checks.extend(evidence["checks"])
        runtime_evidence = evidence
    else:
        raise ValueError("Unknown evaluation case")
    summary = harness.summary()
    check(verify_summary(summary), "receipt_chain_verified")
    return {
        "checks": checks,
        "handler_calls": sum(counts.values()),
        "audit_events": len(events),
        "harness": summary,
        "runtime_evidence": runtime_evidence,
    }


async def _database_case(case_id: str) -> dict[str, Any]:
    from .storage import Database

    with tempfile.TemporaryDirectory(prefix="synthetic-harness-") as directory:
        url = f"sqlite:///{Path(directory) / 'evaluation.db'}"
        db = Database(url)
        db.setup()
        try:
            actor = Principal("alice", "synthetic-team", frozenset({"research:run", "research:read"}))
            if case_id == "durable_governance":
                administrator = Principal("admin", actor.tenant, frozenset({"admin:governance"}))
                current = db.get_governance_limits(actor.tenant)
                db.update_governance_limits(
                    administrator,
                    current["version"],
                    {
                        **current["limits"],
                        "subject_model_attempts_daily": 1,
                    },
                )
                external_effects = []

                async def governed_handler(args, principal, context):
                    try:
                        reserve_model_attempt()
                    except ModelAdmissionDenied as exc:
                        raise PermanentToolError("MODEL_ADMISSION_DENIED") from exc
                    external_effects.append("scripted_provider_effect")
                    return {"synthetic": True}

                async def governed_audit(event):
                    db.assert_execution_allowed(actor.tenant, actor.subject, actor.permissions)
                    db.audit(actor.tenant, actor.subject, "tool.event", "synthetic-run", event)

                registry = ToolRegistry(
                    [ToolSpec("governed_model", governed_handler, "research:read", _Args)], require_audit=True
                )
                context = ToolContext(
                    actor.tenant,
                    "synthetic-run",
                    resources={"request": {"synthetic": True}},
                    audit=governed_audit,
                )
                governed = ExecutionHarness(registry, actor, context)
                with model_attempt_scope(db, actor.tenant, actor.subject, actor.permissions):
                    first = await governed.execute("governed_model", {}, actor, context, call_id="first")
                assert first.status == "success", "governed_first_attempt_failed"
                checkpoint = governed.export_state()
                db.close()
                db = Database(url)
                governed = ExecutionHarness(registry, actor, context, state=checkpoint)
                with model_attempt_scope(db, actor.tenant, actor.subject, actor.permissions):
                    second = await governed.execute("governed_model", {}, actor, context, call_id="second")
                assert second.error_code == "MODEL_ADMISSION_DENIED", "durable_model_budget_bypassed"
                assert len(external_effects) == 1, "rejected_model_admission_had_external_effect"
                control = db.principal_control(actor.tenant, actor.subject)
                db.update_principal_control(
                    administrator,
                    actor,
                    {
                        "expected_version": control["version"],
                        "revoked": True,
                        "allowed_permissions": None,
                    },
                )
                with model_attempt_scope(db, actor.tenant, actor.subject, actor.permissions):
                    third = await governed.execute("governed_model", {}, actor, context, call_id="third")
                assert third.error_code == "AUDIT_START_FAILED", "revoked_authority_accepted"
                assert len(external_effects) == 1, "revoked_user_executed_handler"
                assert db.verify_audit(actor.tenant), "durable_audit_chain_invalid"
                summary = governed.summary()
                assert verify_summary(summary), "governed_harness_receipt_invalid"
                return {
                    "checks": [
                        "model_budget_survives_reopen",
                        "runtime_revocation_blocks_execution",
                        "durable_audit_verified",
                        "governed_harness_receipt_verified",
                    ],
                    "scripted_provider_effects": len(external_effects),
                    "harness": summary,
                }
            rows = await asyncio.gather(
                *[
                    asyncio.to_thread(
                        db.create_run, actor.tenant, actor.subject, {"synthetic": True}, f"key-{i}"
                    )
                    for i in range(8)
                ]
            )
            assert len({row["id"] for row in rows}) == 1, "concurrent_canonical_work_duplicated"
            assert db.get_run_for(actor.tenant, "peer", rows[0]["id"]) is None, "cross_owner_read_allowed"
            claimed = db.claim_run("synthetic-worker")
            assert claimed and claimed["id"] == rows[0]["id"], "canonical_work_not_claimed"
            assert not db.finish_run(claimed["id"], "wrong-owner-token", "completed", {}), (
                "stale_owner_committed"
            )
            assert db.finish_run(claimed["id"], claimed["lease_token"], "completed", {}), (
                "active_owner_denied"
            )
            return {
                "checks": ["eight_requests_one_canonical_run", "owner_isolation", "fenced_result_commit"],
                "submitted_requests": 8,
                "canonical_runs": 1,
            }
        finally:
            db.close()


async def evaluate_harness() -> dict[str, Any]:
    """Execute the fixed synthetic suite; never connect to a configured service."""
    results = []
    for case_id in CASE_IDS:
        started = time.monotonic()
        try:
            evidence = await _case(case_id)
            results.append(
                {
                    "case_id": case_id,
                    "passed": True,
                    **evidence,
                    "elapsed_ms": round((time.monotonic() - started) * 1000),
                }
            )
        except Exception as exc:  # noqa: BLE001 - redact fixture errors into case IDs and exception types.
            # Only code-owned case IDs and exception types leave the evaluator.
            results.append(
                {
                    "case_id": case_id,
                    "passed": False,
                    "error_type": type(exc).__name__,
                    "elapsed_ms": round((time.monotonic() - started) * 1000),
                }
            )
    files = ("harness.py", "tools.py", "harness_eval.py", "storage.py", "governance.py")
    source_hashes = {
        name: hashlib.sha256((Path(__file__).parent / name).read_bytes()).hexdigest() for name in files
    }
    return {
        "schema_version": "1.0",
        "suite_version": SUITE_VERSION,
        "created_at": datetime.now(UTC).isoformat(),
        "mode": "offline_scripted",
        "data_basis": "synthetic_only",
        "real_model_calls": 0,
        "agent_runtime_version": AGENT_RUNTIME_VERSION,
        "harness_version": HARNESS_VERSION,
        "tool_policy_version": POLICY_VERSION,
        "source_sha256": source_hashes,
        "passed": all(result["passed"] for result in results),
        "cases": results,
        "totals": {
            "cases": len(results),
            "passed": sum(r["passed"] for r in results),
            "failed": sum(not r["passed"] for r in results),
        },
        "interpretation": (
            "Deterministic execution safety checks, not real-model quality or investment performance."
        ),
        "limitations": [
            "Local SQLite checks do not certify production PostgreSQL or hosting availability.",
            "No live model, financial truth judge, statistical winner or real-user rating is generated.",
        ],
    }
