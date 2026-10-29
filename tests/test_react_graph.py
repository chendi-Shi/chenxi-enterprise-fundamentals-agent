"""Actual LangGraph loop tests with synthetic data and zero provider calls."""

import copy

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from test_graph import config, graph_for, make_request, registry_override

from fundamentals.graph import default_registry
from fundamentals.planner import PlannerDecision, RulePlanner
from fundamentals.retrieval import document_digest
from fundamentals.tools import TransientToolError


class RecordingPlanner(RulePlanner):
    def __init__(self, *, business_first=False):
        self.inputs = []
        self.business_first = business_first

    def choose(self, **kwargs):
        self.inputs.append(copy.deepcopy(kwargs))
        if self.business_first:
            for item in kwargs["react_context"]["allowed_actions"]:
                if item["topic"] == "business":
                    return PlannerDecision(template="business", rationale="固定测试策略", **item)
        return super().choose(**kwargs)


def business_request():
    request = make_request()
    request["question"] = "主营业务与行业研究"
    resource = request["documents"][0]
    resource["payload"]["text"] = "Bookings backlog segment channel shipment."
    resource["content_hash"] = document_digest(resource["payload"])
    return request


@pytest.mark.asyncio
async def test_empty_observation_causes_real_alternative_query_and_verified_source():
    planner = RecordingPlanner(business_first=True)
    graph = graph_for(business_request(), planner=planner)
    result = await graph.ainvoke({}, config())
    steps = result["report"]["react"]["steps"]
    business = [step for step in steps if step["action"]["topic"] == "business"]
    assert [(step["action"]["query_profile"], step["observation"]["status"]) for step in business] == [
        ("base", "empty"),
        ("followup", "success"),
    ]
    followup = business[1]
    assert followup["action"]["reason_code"] == "EMPTY_RESULT_FOLLOWUP"
    assert followup["observation"]["evidence_ids"]
    assert result["evidence"][0]["quote"] == "Bookings backlog segment channel shipment."
    assert any(
        item["react_context"]["observations"]
        and item["react_context"]["observations"][-1]["status"] == "empty"
        for item in planner.inputs
    )
    assert all("Bookings" not in str(item) for item in planner.inputs)
    assert result["calls"] <= 6
    assert "business" in result["report"]["react"]["coverage"]["evidence_topics"]
    assert result["report"]["harness"]["verified"] is True
    assert result["report"]["harness"]["actions"] == len(result["tool_results"])
    assert result["report"]["model_usage"]["status"] == "unavailable"


@pytest.mark.asyncio
async def test_transient_tool_retries_are_observed_and_bounded_before_next_action():
    original = default_registry()
    search = original.get_spec("retrieve_documents").handler
    attempted = []

    async def transient(args, principal, context):
        attempted.append((args.topic, args.query_profile))
        if args.topic == "business" and args.query_profile == "base":
            raise TransientToolError("TEMPORARY_TEST_SOURCE_FAILURE")
        return await search(args, principal, context)

    planner = RecordingPlanner(business_first=True)
    result = await graph_for(
        business_request(), planner=planner, registry=registry_override("retrieve_documents", transient)
    ).ainvoke({}, config())
    business = [step for step in result["report"]["react"]["steps"] if step["action"]["topic"] == "business"]
    assert attempted.count(("business", "base")) == 2  # Registry's existing finite retry.
    assert attempted.count(("business", "followup")) == 1
    assert business[0]["observation"]["status"] == "transient_failure"
    assert business[0]["observation"]["attempts"] == 2
    assert business[0]["observation"]["error_code"] == "TOOL_EXECUTION_FAILED"
    assert business[1]["action"]["reason_code"] == "TRANSIENT_FAILURE_FOLLOWUP"
    assert result["report"]["harness"]["tool_attempts"] == sum(
        item["attempts"] for item in result["tool_results"]
    )
    assert result["report"]["harness"]["blocked"] is False


@pytest.mark.asyncio
async def test_quote_gate_failure_records_observation_then_blocks_without_more_planning():
    original = default_registry()
    search = original.get_spec("retrieve_documents").handler

    async def forged(args, principal, context):
        output = await search(args, principal, context)
        if output["evidence"]:
            output["evidence"][0]["quote"] = "invented statement"
        return output

    planner = RecordingPlanner()
    graph = graph_for(planner=planner, registry=registry_override("retrieve_documents", forged))
    result = await graph.ainvoke({}, config())
    assert result["report"]["status"] == "blocked"
    assert len(planner.inputs) == 1
    assert result["report"]["react"]["stop_reason"] == "HARD_GATE_BLOCKED"
    observed = [step["observation"] for step in result["report"]["react"]["steps"] if step["observation"]]
    assert observed[-1]["status"] == "invalid_evidence"
    assert observed[-1]["evidence_ids"] == []
    assert result["finance"]["metrics"]
    with pytest.raises(ValueError, match="cannot be approved"):
        await graph.ainvoke(Command(resume={"expected_revision": 0, "decision": "approve"}), config())


@pytest.mark.asyncio
async def test_revision_accumulates_harness_receipts_with_new_action_ids():
    saver = InMemorySaver()
    graph = graph_for(saver=saver)
    first = await graph.ainvoke({}, config())
    original_receipts = first["harness"]["receipts"]
    result = await graph_for(saver=saver).ainvoke(
        Command(resume={"expected_revision": 0, "decision": "revise", "feedback": "进一步核对现金流"}),
        config(),
    )
    assert result["revision"] == 1
    assert result["harness"]["receipts"][: len(original_receipts)] == original_receipts
    assert result["report"]["harness"]["verified"] is True
    assert result["report"]["harness"]["actions"] > first["report"]["harness"]["actions"]
    assert all(step["action"]["id"].startswith("r1-") for step in result["report"]["react"]["steps"])


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [None, [], "missing"])
async def test_missing_or_invalid_new_journal_cannot_reset_budget_on_resume(invalid):
    saver = InMemorySaver()
    graph = graph_for(saver=saver)
    await graph.ainvoke({}, config())
    await graph.aupdate_state(config(), {"harness": invalid})
    with pytest.raises(ValueError, match="execution journal"):
        await graph_for(saver=saver).ainvoke(
            Command(resume={"expected_revision": 0, "decision": "approve"}), config()
        )


@pytest.mark.asyncio
async def test_required_audit_failure_blocks_new_runtime_even_if_documents_optional():
    async def audit(event):
        if event["tool"] == "load_documents":
            raise RuntimeError("private callback detail")

    # Use the real registry requirement with a synthetic auditing failure.
    from test_graph import PERMISSIONS

    from fundamentals.graph import build_graph
    from fundamentals.tools import Principal, ToolContext

    graph = build_graph(
        InMemorySaver(),
        default_registry(require_audit=True),
        principal=Principal("analyst", "team-a", PERMISSIONS),
        context=ToolContext("team-a", "research-one", resources={"request": make_request()}, audit=audit),
    )
    result = await graph.ainvoke({}, config())
    assert result["report"]["status"] == "blocked"
    assert result["report"]["harness"]["blocked"] is True
    assert result["report"]["react"]["stop_reason"] == "HARD_GATE_BLOCKED"
    assert "private callback detail" not in str(result["report"])
