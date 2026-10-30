"""Code-owned tool dispatch boundary; model text never selects executable code.

Retries are confined to explicitly transient, read-only operations. Timeouts are
cooperative: registered async handlers must not block the event loop. A timed-out
write is never retried because its external effect may already have happened.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import math
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, create_model

POLICY_VERSION = "fundamentals-tools/1"
log = logging.getLogger("fundamentals.tools")
_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_.:-]{0,79}$")
_CODE = re.compile(r"^[A-Z][A-Z0-9_]{0,79}$")
_RESERVED = frozenset(
    {
        "tenant",
        "tenant_id",
        "tenantid",
        "user_id",
        "userid",
        "subject",
        "principal",
        "role",
        "roles",
        "permission",
        "permissions",
        "context",
        "request_id",
        "audit",
        "dependencies",
        "call_id",
    }
)
ToolStatus = Literal[
    "success",
    "unknown_tool",
    "permission_denied",
    "invalid_arguments",
    "transient_failure",
    "permanent_failure",
    "timeout",
    "dependency_failed",
]


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _hash(value: Any) -> str | None:
    try:
        return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()
    except (TypeError, ValueError, RecursionError):
        return None


def _identity(value: str) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 200 and not any(ord(c) < 32 for c in value)


@dataclass(frozen=True)
class Principal:
    """Constructed from authenticated server identity, never from model arguments."""

    subject: str
    tenant: str
    permissions: frozenset[str]

    def __post_init__(self) -> None:
        if not _identity(self.subject) or not _identity(self.tenant):
            raise ValueError("Invalid authenticated principal")
        if isinstance(self.permissions, str):
            raise ValueError("Invalid permissions")
        permissions = frozenset(self.permissions)
        if not all(_identity(p) for p in permissions):
            raise ValueError("Invalid permissions")
        object.__setattr__(self, "permissions", permissions)


class ToolResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    status: ToolStatus
    data: Any = None
    error_code: str | None = None
    retryable: bool = False
    attempts: int = Field(default=0, ge=0, le=3)
    tool: str
    call_id: str | None = None


class ToolCall(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_.:-]+$")
    name: str = Field(min_length=1, max_length=80)
    args: dict[str, Any] = Field(default_factory=dict)
    depends_on: list[str] = Field(default_factory=list, max_length=64)
    required: bool = True


class BatchResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    results: dict[str, ToolResult]
    status: Literal["success", "partial", "blocked"]
    core_blocked: bool


AuditCallback = Callable[[dict[str, Any]], Awaitable[None] | None]
AttemptCallback = Callable[[str, str | None, int], Awaitable[None] | None]


@dataclass(frozen=True)
class ToolContext:
    """Resources and tenant come from the server's scoped snapshot loader.

    For independently loaded resource envelopes, use ``get_resource`` so a
    handler cannot accidentally return another tenant's data. A trusted request
    snapshot may instead be supplied under ``resources['request']`` after the
    API has enforced ownership. Handlers must not mutate shared resource data.
    """

    tenant: str
    request_id: str
    resources: Mapping[str, Any] = field(default_factory=dict)
    audit: AuditCallback | None = None
    dependencies: Mapping[str, ToolResult] = field(default_factory=dict)
    before_attempt: AttemptCallback | None = None

    def __post_init__(self) -> None:
        if not _identity(self.tenant) or not _identity(self.request_id):
            raise ValueError("Invalid trusted tool context")
        object.__setattr__(self, "resources", MappingProxyType(dict(self.resources)))
        object.__setattr__(self, "dependencies", MappingProxyType(dict(self.dependencies)))

    def get_resource(self, resource_id: str) -> Any:
        envelope = self.resources.get(resource_id)
        if not isinstance(envelope, Mapping) or envelope.get("tenant") != self.tenant:
            raise ToolPermissionError("RESOURCE_ACCESS_DENIED")
        if "payload" not in envelope:
            raise PermanentToolError("RESOURCE_PAYLOAD_MISSING")
        return json.loads(_canonical(envelope["payload"]))


Handler = Callable[[BaseModel, Principal, ToolContext], Awaitable[Any]]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    handler: Handler
    permission: str
    params_schema: type[BaseModel]
    read_only: bool = True
    timeout_seconds: float = 10
    max_attempts: int = 2
    critical: bool = False
    failure_output_schema: type[BaseModel] | None = None
    failure_output_codes: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _NAME.fullmatch(self.name):
            raise ValueError("Invalid registered tool name")
        if not _identity(self.permission):
            raise ValueError("A tool must declare its required permission")
        if not isinstance(self.params_schema, type) or not issubclass(self.params_schema, BaseModel):
            raise TypeError("Tool parameters require a Pydantic model")
        if not inspect.iscoroutinefunction(self.handler):
            raise TypeError("Tool handlers must be async and nonblocking")
        if self.failure_output_schema is not None and (
            not isinstance(self.failure_output_schema, type)
            or not issubclass(self.failure_output_schema, BaseModel)
        ):
            raise TypeError("Failure output requires a registered Pydantic schema")
        if not isinstance(self.failure_output_codes, frozenset) or any(
            not isinstance(code, str) or not _CODE.fullmatch(code) for code in self.failure_output_codes
        ):
            raise ValueError("Failure output requires fixed safe codes")
        if bool(self.failure_output_codes) != (self.failure_output_schema is not None):
            raise ValueError("Failure schema and allowed codes must be registered together")
        if type(self.read_only) is not bool or type(self.critical) is not bool:
            raise ValueError("Tool policy flags must be booleans")
        if type(self.max_attempts) is not int or not 1 <= self.max_attempts <= 3:
            raise ValueError("Tool attempts must be between one and three")
        if not math.isfinite(self.timeout_seconds) or not 0 < self.timeout_seconds <= 120:
            raise ValueError("Tool timeout must lie in (0, 120] seconds")


class _ToolError(Exception):
    def __init__(self, code: str = "TOOL_EXECUTION_FAILED") -> None:
        self.code = code if isinstance(code, str) and _CODE.fullmatch(code) else "TOOL_EXECUTION_FAILED"
        super().__init__(self.code)


class TransientToolError(_ToolError):
    """An explicitly transient failure, eligible for read-only retry."""


class PermanentToolError(_ToolError):
    def __init__(self, code: str = "TOOL_EXECUTION_FAILED", *, data: Any = None) -> None:
        super().__init__(code)
        self.data = data


class ToolPermissionError(_ToolError):
    pass


class BatchValidationError(ValueError):
    error_code = "INVALID_DEPENDENCY_GRAPH"


class ToolRegistry:
    def __init__(
        self,
        specs: Iterable[ToolSpec] = (),
        *,
        max_concurrency: int = 4,
        require_audit: bool = False,
        max_argument_bytes: int = 16_384,
        max_result_bytes: int = 1_000_000,
        audit_timeout_seconds: float = 5,
    ) -> None:
        if not isinstance(max_concurrency, int) or not 1 <= max_concurrency <= 32:
            raise ValueError("Tool concurrency must be between one and thirty-two")
        if not 256 <= max_argument_bytes <= 100_000 or not 256 <= max_result_bytes <= 5_000_000:
            raise ValueError("Invalid tool payload bounds")
        if not math.isfinite(audit_timeout_seconds) or not 0 < audit_timeout_seconds <= 30:
            raise ValueError("Invalid audit timeout")
        self._specs: dict[str, ToolSpec] = {}
        self._schemas: dict[str, type[BaseModel]] = {}
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self.require_audit = require_audit
        self.max_argument_bytes = max_argument_bytes
        self.max_result_bytes = max_result_bytes
        self.audit_timeout_seconds = audit_timeout_seconds
        for spec in specs:
            self.register(spec)

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._specs:
            raise ValueError("Duplicate tool registration")
        self._specs[spec.name] = spec
        # Even a permissive handler schema cannot silently drop model-supplied
        # top-level keys. Nested identity override keys are rejected separately.
        self._schemas[spec.name] = create_model(
            f"Bound_{spec.params_schema.__name__}",
            __base__=spec.params_schema,
            __config__=ConfigDict(extra="forbid", strict=True),
        )

    def get_spec(self, name: str) -> ToolSpec | None:
        return self._specs.get(name)

    def available_tools(self, principal: Principal) -> list[str]:
        return sorted(name for name, spec in self._specs.items() if spec.permission in principal.permissions)

    def _validate_args(self, name: str, raw: Any) -> BaseModel:
        if not isinstance(raw, dict):
            raise ValueError("Arguments must be an object")
        visited = 0

        def walk(value: Any, depth: int = 0) -> None:
            nonlocal visited
            visited += 1
            if depth > 8 or visited > 2048:
                raise ValueError("Argument structure exceeds limits")
            if isinstance(value, dict):
                for key, item in value.items():
                    if not isinstance(key, str) or key.casefold().replace("-", "_") in _RESERVED:
                        raise ValueError("Identity and context fields are server-owned")
                    walk(item, depth + 1)
            elif isinstance(value, list):
                if len(value) > 256:
                    raise ValueError("Argument array exceeds limits")
                for item in value:
                    walk(item, depth + 1)

        walk(raw)
        if len(_canonical(raw).encode("utf-8")) > self.max_argument_bytes:
            raise ValueError("Argument bytes exceed limits")
        return self._schemas[name].model_validate(raw, strict=True)

    async def _emit(self, context: ToolContext, event: dict[str, Any]) -> bool:
        if context.audit is None:
            return not self.require_audit
        started = time.monotonic()
        # Only code-shaped correlation labels, never arguments or raw errors.
        phase = event.get("event", "")
        phase = phase if isinstance(phase, str) and _NAME.fullmatch(phase) else "invalid"
        call = event.get("call_id", "")
        call = call if isinstance(call, str) and _NAME.fullmatch(call) else "invalid"
        try:
            response = context.audit(event)
            if inspect.isawaitable(response):
                await asyncio.wait_for(response, timeout=self.audit_timeout_seconds)
            elapsed = round((time.monotonic() - started) * 1000)
            if elapsed >= 5000:
                log.warning("tool_audit_slow phase=%s call=%s elapsed_ms=%d", phase, call, elapsed)
            return True
        except TimeoutError:
            # Cancelling to_thread does not undo a DB transaction. A late audit
            # row is possible; never infer execution success from that row alone.
            log.warning(
                "tool_audit_failed code=AUDIT_WAIT_TIMEOUT phase=%s call=%s elapsed_ms=%d",
                phase,
                call,
                round((time.monotonic() - started) * 1000),
            )
            return False
        except Exception:
            # Callback diagnostics may contain private SQL/provider material.
            log.warning(
                "tool_audit_failed code=AUDIT_CALLBACK_FAILED phase=%s call=%s elapsed_ms=%d",
                phase,
                call,
                round((time.monotonic() - started) * 1000),
            )
            return False

    def _event(
        self,
        phase: str,
        result: ToolResult,
        args_hash: str | None,
        principal: Principal,
        context: ToolContext,
    ) -> dict[str, Any]:
        return {
            "event": f"tool.{phase}",
            "policy_version": POLICY_VERSION,
            "subject": principal.subject,
            "tenant": principal.tenant,
            "request_id": context.request_id,
            "call_id": result.call_id,
            "tool": result.tool,
            "status": "running" if phase == "started" else result.status,
            "error_code": result.error_code,
            "attempts": result.attempts,
            "args_hash": args_hash,
            "result_hash": _hash(result.data),
        }

    async def _finish(
        self,
        result: ToolResult,
        args_hash: str | None,
        principal: Principal,
        context: ToolContext,
    ) -> ToolResult:
        if principal.tenant != context.tenant:
            return ToolResult(
                status="permission_denied",
                error_code="TENANT_CONTEXT_MISMATCH",
                tool=result.tool,
                call_id=result.call_id,
            )
        phase = "finished" if result.attempts else "rejected"
        if await self._emit(context, self._event(phase, result, args_hash, principal, context)):
            return result
        return ToolResult(
            status="permanent_failure",
            error_code="AUDIT_FINALIZE_FAILED",
            attempts=result.attempts,
            tool=result.tool,
            call_id=result.call_id,
        )

    async def execute(
        self,
        name: str,
        raw_args: Any,
        principal: Principal,
        context: ToolContext,
        *,
        call_id: str | None = None,
    ) -> ToolResult:
        display_name = name if isinstance(name, str) and _NAME.fullmatch(name) else "invalid_tool_name"
        base = {"tool": display_name, "call_id": call_id}
        if principal.tenant != context.tenant:
            # Do not invoke a sink associated with a different tenant either.
            return ToolResult(status="permission_denied", error_code="TENANT_CONTEXT_MISMATCH", **base)
        args_hash = _hash(raw_args)
        spec = self.get_spec(name) if isinstance(name, str) else None
        if spec is None:
            return await self._finish(
                ToolResult(
                    status="unknown_tool",
                    data={"allowed_tools": self.available_tools(principal)},
                    error_code="UNKNOWN_TOOL",
                    **base,
                ),
                args_hash,
                principal,
                context,
            )
        if spec.permission not in principal.permissions:
            return await self._finish(
                ToolResult(
                    status="permission_denied",
                    error_code="PERMISSION_DENIED",
                    **base,
                ),
                args_hash,
                principal,
                context,
            )
        try:
            args = self._validate_args(name, raw_args)
        except (ValidationError, ValueError, TypeError, RecursionError):
            return await self._finish(
                ToolResult(
                    status="invalid_arguments",
                    error_code="INVALID_TOOL_ARGUMENTS",
                    **base,
                ),
                args_hash,
                principal,
                context,
            )

        async with self._semaphore:
            start = ToolResult(status="success", **base)
            if not await self._emit(context, self._event("started", start, args_hash, principal, context)):
                return ToolResult(status="permanent_failure", error_code="AUDIT_START_FAILED", **base)
            limit = spec.max_attempts if spec.read_only else 1
            for attempt in range(1, limit + 1):
                try:
                    if context.before_attempt is not None:
                        admission = context.before_attempt(name, call_id, attempt)
                        if inspect.isawaitable(admission):
                            await admission
                    data = await asyncio.wait_for(
                        spec.handler(args, principal, context), timeout=spec.timeout_seconds
                    )
                    if isinstance(data, BaseModel):
                        data = data.model_dump(mode="json")
                    try:
                        encoded = _canonical(data).encode("utf-8")
                    except (TypeError, ValueError, RecursionError) as exc:
                        raise PermanentToolError("INVALID_TOOL_OUTPUT") from exc
                    if len(encoded) > self.max_result_bytes:
                        raise PermanentToolError("TOOL_OUTPUT_LIMIT_EXCEEDED")
                    result = ToolResult(status="success", data=json.loads(encoded), attempts=attempt, **base)
                except ToolPermissionError as exc:
                    result = ToolResult(
                        status="permission_denied", error_code=exc.code, attempts=attempt, **base
                    )
                except TransientToolError as exc:
                    result = ToolResult(
                        status="transient_failure",
                        error_code=exc.code,
                        retryable=spec.read_only,
                        attempts=attempt,
                        **base,
                    )
                except PermanentToolError as exc:
                    failure_data = None
                    if spec.failure_output_schema is not None and exc.code in spec.failure_output_codes:
                        try:
                            # Failure payloads are opt-in, schema checked and bounded just
                            # like successful output. Never publish raw exception text.
                            encoded = _canonical(exc.data).encode("utf-8")
                            if len(encoded) <= self.max_result_bytes:
                                validated = spec.failure_output_schema.model_validate_json(encoded)
                                encoded = _canonical(validated.model_dump(mode="json")).encode("utf-8")
                                if len(encoded) <= self.max_result_bytes:
                                    failure_data = json.loads(encoded)
                        except (TypeError, ValueError, RecursionError):
                            pass
                    result = ToolResult(
                        status="permanent_failure",
                        error_code=exc.code,
                        data=failure_data,
                        attempts=attempt,
                        **base,
                    )
                except TimeoutError:
                    result = ToolResult(
                        status="timeout",
                        error_code="TOOL_TIMEOUT",
                        retryable=spec.read_only,
                        attempts=attempt,
                        **base,
                    )
                except Exception:
                    # Exception messages can contain URLs, keys or source text.
                    result = ToolResult(
                        status="permanent_failure",
                        error_code="TOOL_EXECUTION_FAILED",
                        attempts=attempt,
                        **base,
                    )
                if result.retryable and attempt < limit:
                    if not await self._emit(
                        context, self._event("retry", result, args_hash, principal, context)
                    ):
                        return ToolResult(
                            status="permanent_failure",
                            error_code="AUDIT_RETRY_FAILED",
                            attempts=attempt,
                            **base,
                        )
                    await asyncio.sleep(min(0.01 * (2 ** (attempt - 1)), 0.1))
                    continue
                return await self._finish(result, args_hash, principal, context)
        raise RuntimeError("Unreachable tool execution state")

    async def execute_batch(
        self,
        calls: Sequence[ToolCall],
        principal: Principal,
        context: ToolContext,
        *,
        dispatcher: Callable[..., Awaitable[ToolResult]] | None = None,
    ) -> BatchResult:
        if len(calls) > 64:
            raise BatchValidationError("Batch exceeds 64 tool calls")
        try:
            parsed = [call if isinstance(call, ToolCall) else ToolCall.model_validate(call) for call in calls]
        except ValidationError as exc:
            raise BatchValidationError("Invalid tool call envelope") from exc
        by_id = {call.id: call for call in parsed}
        if len(by_id) != len(parsed):
            raise BatchValidationError("Duplicate call identifiers")
        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(call_id: str) -> None:
            if call_id in visiting:
                raise BatchValidationError("Cyclic tool dependencies")
            if call_id in visited:
                return
            visiting.add(call_id)
            for dependency in by_id[call_id].depends_on:
                if dependency not in by_id:
                    raise BatchValidationError("Unknown tool dependency")
                visit(dependency)
            visiting.remove(call_id)
            visited.add(call_id)

        for call in parsed:
            visit(call.id)
        tasks: dict[str, asyncio.Task[ToolResult]] = {}
        ready = asyncio.Event()

        async def evaluate(call: ToolCall) -> ToolResult:
            await ready.wait()
            predecessor_results = await asyncio.gather(*(tasks[dependency] for dependency in call.depends_on))
            if any(result.status != "success" for result in predecessor_results):
                return await self._finish(
                    ToolResult(
                        status="dependency_failed",
                        error_code="DEPENDENCY_FAILED",
                        tool=call.name,
                        call_id=call.id,
                        data={
                            "failed_dependencies": [
                                dependency
                                for dependency, result in zip(call.depends_on, predecessor_results)
                                if result.status != "success"
                            ]
                        },
                    ),
                    _hash(call.args),
                    principal,
                    context,
                )
            child_context = replace(
                context,
                dependencies={
                    dependency: result.model_copy(deep=True)
                    for dependency, result in zip(call.depends_on, predecessor_results)
                },
            )
            execute = dispatcher or self.execute
            return await execute(call.name, call.args, principal, child_context, call_id=call.id)

        for call in parsed:
            tasks[call.id] = asyncio.create_task(evaluate(call))
        ready.set()
        try:
            values = await asyncio.gather(*(tasks[call.id] for call in parsed))
        except BaseException:
            for task in tasks.values():
                task.cancel()
            await asyncio.gather(*tasks.values(), return_exceptions=True)
            raise
        results = dict(zip((call.id for call in parsed), values))
        blocked = any(
            result.status != "success"
            and (call.required or bool(self.get_spec(call.name) and self.get_spec(call.name).critical))
            for call, result in zip(parsed, values)
        )
        status = (
            "blocked"
            if blocked
            else "partial"
            if any(result.status != "success" for result in values)
            else "success"
        )
        return BatchResult(results=results, status=status, core_blocked=blocked)
