"""Independent optional permission denial must not race authorized work."""

import asyncio
from dataclasses import replace

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from test_experiments import inputs

from fundamentals.experiments import local_snapshot
from fundamentals.graph import EmptyArgs, build_graph, default_registry
from fundamentals.harness import ExecutionHarness, HarnessPolicy, HarnessRejected, verify_summary
from fundamentals.tools import Principal, ToolCall, ToolContext, ToolPermissionError, ToolRegistry, ToolSpec


@pytest.mark.parametrize("strategy", ["baseline", "evidence_first"])
async def test_delayed_authorized_finance_survives_optional_document_precheck(strategy):
    cases, dataset = inputs()
    snapshot, _ = local_snapshot(cases[0], dataset, "denied-race")
    registry = default_registry()
    original = registry.get_spec("compute_financials")

    async def delayed(args, principal, context):
        await asyncio.sleep(0.05)
        return await original.handler(args, principal, context)

    specs = [
        replace(spec, handler=delayed) if spec.name == original.name else spec
        for spec in registry._specs.values()
    ]
    graph = build_graph(
        InMemorySaver(),
        registry=ToolRegistry(specs, max_concurrency=2),
        principal=Principal("analyst", "team", frozenset({"financials:read"})),
        context=ToolContext("team", "denied-race", {"request": {**snapshot, "strategy": strategy}}),
    )
    state = await graph.ainvoke({}, {"configurable": {"thread_id": "denied-race"}, "recursion_limit": 100})
    report = state["report"]
    results = {item["tool"]: item for item in report["tool_results"]}
    assert report["finance"]["status"] == "passed", results
    assert results["compute_financials"]["status"] == "success"
    assert results["load_documents"]["status"] == "permission_denied"
    assert results["load_documents"]["attempts"] == 0
    assert report["evidence"] == [] and not any(
        row["tool"] == "retrieve_documents" for row in results.values()
    )


def fixture(*, resource_denial=False, critical=False, audit=None):
    counts = {"finance": 0, "documents": 0}

    async def finance(*_args):
        counts["finance"] += 1
        await asyncio.sleep(0.03)
        return {"verified": True}

    async def documents(*_args):
        counts["documents"] += 1
        if resource_denial:
            raise ToolPermissionError("RESOURCE_ACCESS_DENIED")
        return {"documents": []}

    permissions = {"financials:read"} | ({"documents:read"} if resource_denial else set())
    principal = Principal("analyst", "team", frozenset(permissions))
    context = ToolContext("team", "permission-race", {"request": {"synthetic": True}}, audit=audit)
    registry = ToolRegistry(
        [
            ToolSpec("finance", finance, "financials:read", EmptyArgs, critical=True),
            ToolSpec("documents", documents, "documents:read", EmptyArgs, critical=critical),
        ],
        require_audit=audit is not None,
        max_concurrency=2,
    )
    return ExecutionHarness(registry, principal, context), principal, context, counts


def calls(*, required=False):
    return [
        ToolCall(id="finance-1", name="finance"),
        ToolCall(id="documents-1", name="documents", required=required),
    ]


async def test_optional_precheck_is_recorded_without_execution_and_survives_checkpoint():
    harness, principal, context, counts = fixture()
    batch = await harness.execute_batch(calls(), principal, context)
    assert batch.status == "partial" and not batch.core_blocked
    assert batch.results["finance-1"].status == "success"
    assert batch.results["documents-1"].status == "permission_denied"
    assert batch.results["documents-1"].data is None
    assert counts == {"finance": 1, "documents": 0}
    summary = harness.summary()
    assert not summary["blocked"] and summary["tool_attempts"] == 1 and verify_summary(summary)
    resumed = ExecutionHarness(harness.registry, principal, context, state=harness.export_state())
    replay = await resumed.execute_batch(calls(), principal, context)
    assert replay.status == "partial" and counts == {"finance": 1, "documents": 0}
    assert not resumed.summary()["blocked"]
    # Reusing the denied action as a required/direct action must not inherit
    # the earlier batch's optional scope.
    denied = await resumed.execute("documents", {}, principal, context, call_id="documents-1")
    assert denied.status == "permission_denied" and denied.data is None
    assert resumed.summary()["blocked"]


@pytest.mark.parametrize("kind", ["required", "critical", "resource"])
async def test_nonoptional_and_resource_authority_denials_remain_global(kind):
    harness, principal, context, counts = fixture(
        resource_denial=kind == "resource", critical=kind == "critical"
    )
    batch = await harness.execute_batch(calls(required=kind == "required"), principal, context)
    assert batch.core_blocked and harness.summary()["blocked"]
    assert batch.results["documents-1"].status == "permission_denied"
    assert batch.results["documents-1"].data is None
    assert batch.results["finance-1"].status != "success"
    assert counts["documents"] == (1 if kind == "resource" else 0)


async def test_live_audit_revocation_still_discards_inflight_authorized_output():
    async def audit(event):
        if event["event"] == "tool.finished" and event["tool"] == "finance":
            raise PermissionError("synthetic live authority revoked")

    harness, principal, context, _ = fixture(audit=audit)
    batch = await harness.execute_batch(calls(), principal, context)
    assert batch.core_blocked and harness.summary()["blocked"]
    assert batch.results["finance-1"].error_code == "AUDIT_FINALIZE_FAILED"
    assert batch.results["finance-1"].data is None


async def test_identity_changes_and_existing_blocked_journals_are_not_unblocked():
    harness, principal, context, counts = fixture()
    denied = await harness.execute("documents", {}, principal, context, call_id="required-document")
    assert denied.status == "permission_denied"
    resumed = ExecutionHarness(harness.registry, principal, context, state=harness.export_state())
    result = await resumed.execute("finance", {}, principal, context, call_id="finance-after-denial")
    assert result.error_code == "HARNESS_BLOCKED" and counts["finance"] == 0
    with pytest.raises(HarnessRejected):
        ExecutionHarness(harness.registry, principal, replace(context, tenant="another-team"))
    fresh, original, fresh_context, _ = fixture()
    revoked = replace(original, permissions=frozenset())
    result = await fresh.execute("finance", {}, revoked, fresh_context, call_id="scope-change")
    assert result.error_code == "HARNESS_SCOPE_MISMATCH" and fresh.summary()["blocked"]


async def test_optional_denial_does_not_reset_global_attempt_budget():
    original, principal, context, counts = fixture()
    harness = ExecutionHarness(
        original.registry, principal, context, policy=HarnessPolicy(max_tool_attempts=1)
    )
    first = await harness.execute_batch(calls(), principal, context)
    assert first.results["finance-1"].status == "success"
    exhausted = await harness.execute("finance", {}, principal, context, call_id="finance-2")
    assert exhausted.error_code == "HARNESS_ATTEMPT_BUDGET_EXCEEDED"
    assert counts["finance"] == 1 and harness.summary()["blocked"]
