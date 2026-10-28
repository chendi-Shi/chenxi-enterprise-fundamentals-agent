import asyncio
import json

import pytest
from pydantic import BaseModel, Field

from fundamentals.tools import (
    POLICY_VERSION,
    BatchValidationError,
    PermanentToolError,
    Principal,
    ToolCall,
    ToolContext,
    ToolRegistry,
    ToolSpec,
    TransientToolError,
)


class Query(BaseModel):
    query: str = Field(min_length=1, max_length=200)


class Empty(BaseModel):
    pass


class Nested(BaseModel):
    payload: dict


@pytest.mark.asyncio
async def test_production_registry_accepts_confirmed_audit_beyond_old_five_second_window(principal):
    from fundamentals.graph import default_registry

    executed = []

    async def handler(args, actor, context):
        executed.append(True)
        return {"verified": True}

    async def audit(event):
        if event["event"] == "tool.finished":
            await asyncio.sleep(5.1)

    registry = default_registry(require_audit=True)
    registry.register(spec("audit_latency_probe", handler))
    result = await registry.execute(
        "audit_latency_probe", {}, principal, ToolContext("research", "slow-audit", audit=audit)
    )
    assert result.status == "success" and result.data == {"verified": True}
    assert executed == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure,code", [("timeout", "AUDIT_WAIT_TIMEOUT"), ("exception", "AUDIT_CALLBACK_FAILED")]
)
async def test_audit_failure_diagnostics_are_safe_and_still_block_execution(principal, caplog, failure, code):
    executed = []

    async def handler(args, actor, context):
        executed.append(True)
        return {"unexpected": True}

    async def audit(event):
        if failure == "timeout":
            await asyncio.sleep(1)
        raise RuntimeError("PRIVATE_SECRET_DATABASE_DIAGNOSTICS")

    registry = ToolRegistry(
        [spec("audit_failure_probe", handler)], require_audit=True, audit_timeout_seconds=0.01
    )
    result = await registry.execute(
        "audit_failure_probe", {}, principal, ToolContext("research", "unavailable-audit", audit=audit)
    )
    assert result.status == "permanent_failure" and not executed
    assert code in caplog.text and "PRIVATE_SECRET" not in caplog.text
    assert "elapsed_ms=" in caplog.text


@pytest.fixture
def principal():
    return Principal("alice", "research", frozenset({"research:read"}))


@pytest.fixture
def context():
    return ToolContext("research", "request-123")


def spec(name, handler, schema=Empty, **options):
    return ToolSpec(name, handler, "research:read", schema, **options)


@pytest.mark.asyncio
async def test_unknown_tool_is_structured_and_only_offers_authorized_registry_names(principal, context):
    calls = []

    async def handler(args, actor, ctx):
        calls.append(args)
        return {"ok": True}

    registry = ToolRegistry(
        [spec("search_documents", handler), ToolSpec("export_private", handler, "admin:export", Empty)]
    )
    result = await registry.execute("run_arbitrary_python", {"query": "ignored"}, principal, context)
    assert result.status == "unknown_tool"
    assert result.data == {"allowed_tools": ["search_documents"]}
    assert result.attempts == 0 and not result.retryable
    assert calls == []


@pytest.mark.asyncio
async def test_permission_denied_before_handler_and_never_retried(principal):
    calls, events = [], []

    async def handler(args, actor, ctx):
        calls.append(True)
        return {"private": "do-not-disclose"}

    registry = ToolRegistry([ToolSpec("restricted", handler, "admin:read", Query, max_attempts=3)])
    context = ToolContext("research", "permission-test", audit=events.append)
    result = await registry.execute("restricted", {"query": "secret-argument"}, principal, context)
    assert result.status == "permission_denied" and result.data is None
    assert result.attempts == 0 and not result.retryable and calls == []
    assert events[0]["policy_version"] == POLICY_VERSION
    assert len(events[0]["args_hash"]) == 64
    assert "secret-argument" not in json.dumps(events)


@pytest.mark.asyncio
async def test_tenant_context_mismatch_cannot_invoke_handler_or_foreign_audit(principal):
    events = []

    async def handler(args, actor, ctx):
        pytest.fail("Mismatched tenant reached handler")

    registry = ToolRegistry([spec("read", handler)])
    wrong = ToolContext("another-team", "cross-team", audit=events.append)
    result = await registry.execute("read", {}, principal, wrong)
    batch = await registry.execute_batch(
        [ToolCall(id="a", name="read"), ToolCall(id="b", name="read", depends_on=["a"])], principal, wrong
    )
    assert result.error_code == "TENANT_CONTEXT_MISMATCH"
    assert batch.core_blocked and all(r.status == "permission_denied" for r in batch.results.values())
    assert events == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "args",
    [
        {"query": "x", "tenant": "foreign"},
        {"query": "x", "user_id": "admin"},
        {"query": "x", "role": "admin"},
        {"query": "x", "extra": "unexpected"},
        {"query": 123},
    ],
)
async def test_model_cannot_override_identity_or_pass_unvalidated_arguments(args, principal, context):
    async def handler(args, actor, ctx):
        pytest.fail("Invalid input reached handler")

    registry = ToolRegistry([spec("query", handler, Query, max_attempts=3)])
    result = await registry.execute("query", args, principal, context)
    assert result.status == "invalid_arguments" and result.attempts == 0


@pytest.mark.asyncio
async def test_nested_identity_override_is_rejected(principal, context):
    async def handler(args, actor, ctx):
        pytest.fail("Nested override reached handler")

    registry = ToolRegistry([spec("query", handler, Nested)])
    result = await registry.execute("query", {"payload": {"tenantId": "other"}}, principal, context)
    assert result.status == "invalid_arguments"


@pytest.mark.asyncio
async def test_read_only_transient_failure_has_bounded_retry_and_hash_only_audit(principal):
    count, events = 0, []

    async def handler(args, actor, ctx):
        nonlocal count
        count += 1
        if count < 3:
            raise TransientToolError("UPSTREAM_UNAVAILABLE")
        return {"raw_source": "private-result-content"}

    registry = ToolRegistry([spec("lookup", handler, Query, max_attempts=3)], require_audit=True)
    result = await registry.execute(
        "lookup", {"query": "private-query"}, principal, ToolContext("research", "retry", audit=events.append)
    )
    assert result.status == "success" and result.attempts == 3 and count == 3
    assert [event["event"] for event in events] == [
        "tool.started",
        "tool.retry",
        "tool.retry",
        "tool.finished",
    ]
    assert events[0]["status"] == "running"
    assert "private-query" not in json.dumps(events) and "private-result-content" not in json.dumps(events)
    assert len(events[-1]["result_hash"]) == 64


@pytest.mark.asyncio
async def test_unexpected_exception_is_permanent_and_message_is_not_leaked(principal, context):
    count = 0

    async def handler(args, actor, ctx):
        nonlocal count
        count += 1
        raise ValueError("API secret = sensitive-value")

    result = await ToolRegistry([spec("broken", handler, max_attempts=3)]).execute(
        "broken", {}, principal, context
    )
    assert result.status == "permanent_failure" and count == 1 and not result.retryable
    assert "sensitive-value" not in result.model_dump_json()


@pytest.mark.asyncio
async def test_mutating_transient_failure_is_not_retried(principal, context):
    count = 0

    async def handler(args, actor, ctx):
        nonlocal count
        count += 1
        raise TransientToolError("UNCERTAIN_WRITE_RESPONSE")

    result = await ToolRegistry([spec("write", handler, read_only=False, max_attempts=3)]).execute(
        "write", {}, principal, context
    )
    assert result.status == "transient_failure" and result.attempts == 1
    assert count == 1 and not result.retryable


@pytest.mark.asyncio
@pytest.mark.parametrize("read_only,expected", [(True, 2), (False, 1)])
async def test_timeout_retries_only_read_only_tools(read_only, expected, principal, context):
    started, cancelled = 0, 0

    async def handler(args, actor, ctx):
        nonlocal started, cancelled
        started += 1
        try:
            await asyncio.sleep(1)
        finally:
            cancelled += 1

    result = await ToolRegistry(
        [spec("slow", handler, read_only=read_only, timeout_seconds=0.005, max_attempts=2)]
    ).execute("slow", {}, principal, context)
    assert result.status == "timeout" and result.attempts == expected
    assert started == cancelled == expected and result.retryable is read_only


@pytest.mark.asyncio
async def test_resource_ownership_is_checked_inside_authorized_handler(principal):
    class ResourceArgs(BaseModel):
        resource_id: str

    async def handler(args, actor, ctx):
        return ctx.get_resource(args.resource_id)

    context = ToolContext(
        "research",
        "ownership",
        resources={
            "ours": {"tenant": "research", "payload": {"value": "12"}},
            "theirs": {"tenant": "another-team", "payload": {"private": "classified"}},
        },
    )
    registry = ToolRegistry([spec("read", handler, ResourceArgs)])
    allowed = await registry.execute("read", {"resource_id": "ours"}, principal, context)
    denied = await registry.execute("read", {"resource_id": "theirs"}, principal, context)
    assert allowed.status == "success" and allowed.data == {"value": "12"}
    assert denied.status == "permission_denied" and denied.data is None and denied.attempts == 1
    assert "classified" not in denied.model_dump_json()


@pytest.mark.asyncio
async def test_partial_batch_preserves_success_and_skips_failed_dependencies(principal, context):
    calls = []

    async def ok(args, actor, ctx):
        calls.append("ok")
        return {"value": "100"}

    async def bad(args, actor, ctx):
        calls.append("bad")
        raise PermanentToolError("SOURCE_UNAVAILABLE")

    async def downstream(args, actor, ctx):
        pytest.fail("Dependency-failed tool should be skipped")

    async def derived(args, actor, ctx):
        return {"verified_input": ctx.dependencies["financials"].data}

    registry = ToolRegistry(
        [spec("ok", ok), spec("bad", bad), spec("downstream", downstream), spec("derived", derived)]
    )
    result = await registry.execute_batch(
        [
            ToolCall(id="financials", name="ok"),
            ToolCall(id="documents", name="bad", required=False),
            ToolCall(id="notes", name="downstream", depends_on=["documents"], required=False),
            ToolCall(id="ratio", name="derived", depends_on=["financials"]),
        ],
        principal,
        context,
    )
    assert result.status == "partial" and not result.core_blocked
    assert result.results["financials"].data == {"value": "100"}
    assert result.results["notes"].status == "dependency_failed" and result.results["notes"].attempts == 0
    assert result.results["ratio"].data == {"verified_input": {"value": "100"}}
    assert sorted(calls) == ["bad", "ok"]


@pytest.mark.asyncio
async def test_critical_failure_blocks_core_even_if_model_marks_call_optional(principal, context):
    async def bad(args, actor, ctx):
        raise PermanentToolError("FINANCIAL_GATE_FAILED")

    async def ok(args, actor, ctx):
        return {"evidence": "retained"}

    registry = ToolRegistry([spec("financial_gate", bad, critical=True), spec("notes", ok)])
    result = await registry.execute_batch(
        [
            ToolCall(id="gate", name="financial_gate", required=False),
            ToolCall(id="notes", name="notes", required=False),
        ],
        principal,
        context,
    )
    assert result.status == "blocked" and result.core_blocked
    assert result.results["notes"].status == "success"


@pytest.mark.asyncio
async def test_independent_calls_run_concurrently_with_a_hard_semaphore_limit(principal, context):
    active, peak, started = 0, 0, 0
    two_started, release = asyncio.Event(), asyncio.Event()

    async def handler(args, actor, ctx):
        nonlocal active, peak, started
        active += 1
        started += 1
        peak = max(peak, active)
        if started == 2:
            two_started.set()
        try:
            await release.wait()
            return {"done": True}
        finally:
            active -= 1

    registry = ToolRegistry([spec("parallel", handler)], max_concurrency=2)
    batch = asyncio.create_task(
        registry.execute_batch(
            [ToolCall(id=f"call-{i}", name="parallel") for i in range(4)], principal, context
        )
    )
    await asyncio.wait_for(two_started.wait(), timeout=1)
    assert started == 2 and active == 2
    release.set()
    result = await batch
    assert result.status == "success" and peak == 2 and started == 4


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "calls",
    [
        [ToolCall(id="a", name="ok"), ToolCall(id="a", name="ok")],
        [ToolCall(id="a", name="ok", depends_on=["missing"])],
        [ToolCall(id="a", name="ok", depends_on=["b"]), ToolCall(id="b", name="ok", depends_on=["a"])],
    ],
)
async def test_invalid_dependency_graph_is_rejected_before_any_tool(calls, principal, context):
    async def handler(args, actor, ctx):
        pytest.fail("Invalid DAG ran a handler")

    with pytest.raises(BatchValidationError):
        await ToolRegistry([spec("ok", handler)]).execute_batch(calls, principal, context)


@pytest.mark.asyncio
async def test_audit_failure_is_fail_closed_before_and_after_execution(principal):
    executions = 0

    async def handler(args, actor, ctx):
        nonlocal executions
        executions += 1
        return {"sensitive": "result"}

    def bad_audit(event):
        raise OSError("Audit server unavailable")

    registry = ToolRegistry([spec("read", handler)], require_audit=True)
    missing = await registry.execute("read", {}, principal, ToolContext("research", "no-audit"))
    failed = await registry.execute(
        "read", {}, principal, ToolContext("research", "bad-audit", audit=bad_audit)
    )
    assert missing.error_code == failed.error_code == "AUDIT_START_FAILED" and executions == 0

    def fail_at_finish(event):
        if event["event"] == "tool.finished":
            raise OSError("Audit unavailable")

    finished = await registry.execute(
        "read", {}, principal, ToolContext("research", "finish-failure", audit=fail_at_finish)
    )
    assert finished.error_code == "AUDIT_FINALIZE_FAILED" and finished.data is None and executions == 1


@pytest.mark.asyncio
async def test_invalid_handler_output_cannot_cross_boundary(principal, context):
    async def handler(args, actor, ctx):
        return {"value": float("nan")}

    result = await ToolRegistry([spec("bad_output", handler)]).execute("bad_output", {}, principal, context)
    assert result.status == "permanent_failure" and result.error_code == "INVALID_TOOL_OUTPUT"
    assert result.data is None and result.attempts == 1


@pytest.mark.asyncio
async def test_argument_size_and_structure_are_bounded(principal, context):
    async def handler(args, actor, ctx):
        pytest.fail("Oversized payload reached handler")

    registry = ToolRegistry([spec("bounded", handler, Nested)], max_argument_bytes=256)
    too_large = await registry.execute("bounded", {"payload": {"text": "中" * 100}}, principal, context)
    nested = {"value": "x"}
    for _ in range(9):
        nested = {"nested": nested}
    too_deep = await registry.execute("bounded", {"payload": nested}, principal, context)
    assert too_large.status == too_deep.status == "invalid_arguments"


def test_registered_tools_require_async_handlers_and_bounded_attempts():
    with pytest.raises(TypeError):
        ToolSpec("sync", lambda *args: {}, "research:read", Empty)

    async def handler(args, actor, ctx):
        return {}

    with pytest.raises(ValueError):
        spec("unbounded", handler, max_attempts=4)
