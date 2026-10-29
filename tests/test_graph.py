import copy
import json
from dataclasses import replace
from pathlib import Path

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from fundamentals.graph import EmptyArgs, build_graph, default_registry
from fundamentals.planner import required_topics
from fundamentals.retrieval import MAX_CANDIDATE_CHUNKS, SourceDocument, document_digest
from fundamentals.tools import PermanentToolError, Principal, ToolContext, ToolRegistry, ToolSpec

PERMISSIONS = frozenset({"financials:read", "documents:read", "research:review"})


def make_request():
    dataset = json.loads(
        (Path(__file__).parents[1] / "examples" / "financials.json").read_text(encoding="utf-8")
    )
    document = SourceDocument(
        company_id="DEMO-AI",
        title="虚构管理层说明",
        available_at="2026-03-31",
        synthetic=True,
        text="毛利率与产品结构变化需要核验。\n\n现金流和应收账款回款需关注。\n\n债务和流动性存在不确定性。\n\n行业供需与订单、估值假设均需持续检查。",
    ).model_dump(mode="json")
    resource = {
        "id": "document-1",
        "tenant": "team-a",
        "payload": document,
        "content_hash": document_digest(document),
    }
    return {
        "company_id": "DEMO-AI",
        "question": "估值贵不贵，景气度是否出现拐点？",
        "as_of": "2026-10-28",
        "dataset": dataset,
        "documents": [resource],
    }


def graph_for(
    request=None, *, registry=None, planner=None, saver=None, permissions=PERMISSIONS, tenant="team-a"
):
    request = request or make_request()
    principal = Principal("analyst", tenant, permissions)
    context = ToolContext("team-a", "research-one", resources={"request": request})
    return build_graph(
        saver or InMemorySaver(), registry, principal=principal, context=context, planner=planner
    )


def config(identifier="test-run"):
    return {"configurable": {"thread_id": identifier}, "recursion_limit": 100}


def registry_override(tool, handler, *, extra=None):
    original = default_registry()
    names = [
        "compute_financials",
        "load_documents",
        "retrieve_documents",
        "validate_evidence",
        "assess_evidence",
    ]
    specs = [
        replace(original.get_spec(name), handler=handler) if name == tool else original.get_spec(name)
        for name in names
    ]
    return ToolRegistry([*specs, *([extra] if extra else [])])


@pytest.mark.asyncio
async def test_real_langgraph_computes_retrieves_and_interrupts_for_review():
    graph = graph_for()
    result = await graph.ainvoke({}, config())
    assert result["__interrupt__"]
    assert result["finance"]["status"] == "passed"
    assert result["finance"]["metrics"]
    assert result["report"]["status"] == "needs_review"
    assert result["evidence"]
    assert result["assessment"]["status"] == "unavailable"
    assert {
        "compute_financials",
        "load_documents",
        "retrieve_documents",
        "validate_evidence",
        "assess_evidence",
    } <= {item["tool"] for item in result["tool_results"]}
    assert result["calls"] <= 6
    assert result["replans"] <= 2
    accepted = await graph.ainvoke(
        Command(resume={"expected_revision": 0, "decision": "approve", "feedback": "已复核虚构样例口径"}),
        config(),
    )
    assert accepted["outcome"] == "completed"
    assert accepted["report"]["status"] == "completed"


@pytest.mark.asyncio
async def test_core_financial_branch_failure_blocks_valuation_and_approval():
    async def fail(*_args):
        raise PermanentToolError("FINANCIAL_SOURCE_UNAVAILABLE")

    graph = graph_for(registry=registry_override("compute_financials", fail))
    result = await graph.ainvoke({}, config())
    assert result["report"]["status"] == "blocked"
    assert result["finance"]["valuation"]["status"] == "blocked"
    assert result["calls"] == 0
    assert not any(item["tool"] == "assess_evidence" for item in result["tool_results"])
    with pytest.raises(ValueError, match="cannot be approved"):
        await graph.ainvoke(Command(resume={"expected_revision": 0, "decision": "approve"}), config())


@pytest.mark.asyncio
async def test_optional_documents_failure_retains_verified_financials():
    async def fail(*_args):
        raise PermanentToolError("DOCUMENT_SOURCE_UNAVAILABLE")

    result = await graph_for(registry=registry_override("load_documents", fail)).ainvoke({}, config())
    assert result["finance"]["status"] == "passed"
    assert result["finance"]["metrics"]
    assert result["report"]["status"] == "needs_review"
    assert result["evidence"] == []
    assert any("可选资料分支失败" in gap for gap in result["gaps"])


@pytest.mark.asyncio
async def test_optional_retrieval_failure_keeps_financial_report_and_explicit_gaps():
    async def fail(*_args):
        raise PermanentToolError("DOCUMENT_RETRIEVAL_UNAVAILABLE")

    result = await graph_for(registry=registry_override("retrieve_documents", fail)).ainvoke({}, config())
    assert result["finance"]["status"] == "passed"
    assert result["report"]["status"] == "needs_review"
    assert any("可选补查失败" in gap for gap in result["gaps"])
    required = required_topics(result["request"]["question"], result["finance"]["anomalies"])
    assert result["calls"] == len(required)
    assert set(result["seen_topics"]) == set(required)


class MaliciousPlanner:
    mode = "malicious-test"

    def __init__(self, action):
        self.action = action
        self.calls = 0

    def choose(self, **_kwargs):
        self.calls += 1
        return self.action


@pytest.mark.asyncio
async def test_unknown_tool_proposal_has_structured_error_and_bounded_replans():
    planner = MaliciousPlanner({"tool": "run_shell", "args": {"command": "anything"}})
    result = await graph_for(planner=planner).ainvoke({}, config())
    failures = [item for item in result["tool_results"] if item["status"] == "unknown_tool"]
    assert len(failures) == 3
    assert planner.calls == 3  # Initial attempt plus at most two replans.
    assert result["replans"] == 2
    assert result["finance"]["status"] == "passed"
    assert result["report"]["gaps"]


@pytest.mark.asyncio
async def test_known_but_unauthorized_tool_never_executes_or_replans_identity():
    calls = []

    async def forbidden(*_args):
        calls.append("executed")
        return {}

    admin = ToolSpec("admin_export", forbidden, "admin:export", EmptyArgs)
    original = default_registry()
    original.register(admin)
    planner = MaliciousPlanner({"tool": "admin_export", "args": {}})
    result = await graph_for(planner=planner, registry=original).ainvoke({}, config())
    assert calls == []
    assert planner.calls == 1
    assert any(item["status"] == "permission_denied" for item in result["tool_results"])
    assert result["report"]["status"] == "blocked"
    assert result["report"]["harness"]["blocked"] is True


@pytest.mark.asyncio
async def test_schema_valid_premature_stop_and_template_drift_are_rejected():
    for action in [
        {"template": "valuation", "topic": "STOP", "rationale": "done"},
        {"template": "risk", "topic": "debt", "rationale": "done"},
    ]:
        planner = MaliciousPlanner(action)
        result = await graph_for(planner=planner).ainvoke({}, config())
        assert planner.calls == 3
        assert result["seen_topics"] == []
        assert any("必查主题" in gap for gap in result["report"]["gaps"])


@pytest.mark.asyncio
async def test_permissions_are_not_taken_from_model_or_state():
    result = await graph_for(permissions=frozenset({"documents:read"})).ainvoke({}, config())
    assert result["report"]["status"] == "blocked"
    assert any(
        item["status"] == "permission_denied" and item["tool"] == "compute_financials"
        for item in result["tool_results"]
    )
    with pytest.raises(ValueError, match="scope"):
        graph_for(tenant="team-b")


@pytest.mark.asyncio
async def test_fabricated_evidence_is_blocked_and_not_written_to_report():
    async def fabricated(*_args):
        return {
            "evidence": [
                {"doc_id": "fabricated", "chunk_id": "made-up", "quote": "Fabricated revenue doubled"}
            ]
        }

    result = await graph_for(registry=registry_override("retrieve_documents", fabricated)).ainvoke(
        {}, config()
    )
    assert result["report"]["status"] == "blocked"
    assert result["report"]["evidence"] == []
    assert not any(item["tool"] == "assess_evidence" for item in result["tool_results"])


@pytest.mark.asyncio
async def test_request_snapshot_cannot_be_replaced_through_graph_input():
    request = make_request()
    poisoned = copy.deepcopy(request)
    poisoned["question"] = "其他公司风险情况如何"
    with pytest.raises(ValueError, match="snapshot"):
        await graph_for(request).ainvoke({"request": poisoned}, config())


@pytest.mark.asyncio
async def test_revision_preserves_snapshot_and_rejects_stale_review():
    graph = graph_for()
    initial = await graph.ainvoke({}, config())
    revised = await graph.ainvoke(
        Command(
            resume={"expected_revision": 0, "decision": "revise", "feedback": "请补查现金回流和债务风险"}
        ),
        config(),
    )
    assert revised["revision"] == 1
    assert revised["request_hash"] == initial["request_hash"]
    assert revised["request"] == initial["request"]
    assert revised["__interrupt__"]
    with pytest.raises(ValueError, match="stale"):
        await graph.ainvoke(Command(resume={"expected_revision": 0, "decision": "approve"}), config())


@pytest.mark.asyncio
async def test_recreated_graph_resumes_saved_sqlite_checkpoint(tmp_path):
    sqlite = pytest.importorskip("langgraph.checkpoint.sqlite.aio")
    path = str(tmp_path / "checkpoints.sqlite")
    request = make_request()
    async with sqlite.AsyncSqliteSaver.from_conn_string(path) as saver:
        initial = await graph_for(request, saver=saver).ainvoke({}, config("durable"))
        assert initial["__interrupt__"]
    async with sqlite.AsyncSqliteSaver.from_conn_string(path) as saver:
        recreated = graph_for(request, saver=saver)
        completed = await recreated.ainvoke(
            Command(resume={"expected_revision": 0, "decision": "approve", "feedback": "复核后接受"}),
            config("durable"),
        )
        assert completed["report"]["status"] == "completed"
        assert completed["request_hash"] == initial["request_hash"]
        assert completed["finance"] == initial["finance"]


@pytest.mark.asyncio
async def test_structural_document_version_conflict_blocks_conclusion():
    request = make_request()
    first = request["documents"][0]
    first["payload"].update(logical_document_id="annual-note", version=1)
    first["content_hash"] = document_digest(first["payload"])
    second = copy.deepcopy(first)
    second["id"] = "conflicting-note"
    second["payload"]["text"] = "毛利率变动的另一个同版说明，与原文件内容不同。"
    second["content_hash"] = document_digest(second["payload"])
    request["documents"].append(second)
    result = await graph_for(request).ainvoke({}, config())
    assert result["finance"]["status"] == "passed"
    assert result["report"]["status"] == "blocked"
    assert result["report"]["document_conflicts"][0]["code"] == "ambiguous_same_version"


@pytest.mark.asyncio
async def test_allowed_registered_financial_tool_cannot_be_invoked_from_plan_stage():
    planner = MaliciousPlanner({"tool": "compute_financials", "args": {"dcf": {"base_cash_flow": "999999"}}})
    result = await graph_for(planner=planner).ainvoke({}, config())
    assert len([item for item in result["tool_results"] if item["tool"] == "compute_financials"]) == 1
    assert result["finance"]["valuation"]["status"] == "unavailable"
    assert planner.calls == 3


@pytest.mark.asyncio
async def test_resume_rejects_checkpoint_rebound_to_a_different_request():
    saver = InMemorySaver()
    request = make_request()
    await graph_for(request, saver=saver).ainvoke({}, config())
    changed = copy.deepcopy(request)
    changed["question"] = "另一个未经原任务授权的研究问题"
    with pytest.raises(ValueError, match="authenticated request snapshot"):
        await graph_for(changed, saver=saver).ainvoke(
            Command(resume={"expected_revision": 0, "decision": "approve"}), config()
        )


@pytest.mark.asyncio
async def test_context_packet_pins_business_constraints_without_auth_identity():
    captured = []

    class CaptureAssessor:
        def assess(self, evidence, question, context_packet=None):
            captured.append(context_packet)
            return {"status": "available", "observations": [], "limitations": ["test assessment"]}

    request = make_request()
    principal = Principal("analyst", "team-a", PERMISSIONS)
    # Out-of-scope records must not change the accounting basis sent to a model.
    quarter = copy.deepcopy(
        next(item for item in request["dataset"]["records"] if item["metric"] == "revenue")
    )
    quarter.update(
        basis="quarter", period_start="2026-10-01", period_end="2026-12-31", available_at="2027-03-31"
    )
    request["dataset"]["records"].append(quarter)
    parent_quarter = {
        **quarter,
        "scope": "parent",
        "period_start": "2025-01-01",
        "period_end": "2025-03-31",
        "available_at": "2025-04-30",
    }
    request["dataset"]["records"].append(parent_quarter)
    context = ToolContext("team-a", "context-run", resources={"request": request})
    graph = build_graph(InMemorySaver(), principal=principal, context=context, assessor=CaptureAssessor())
    output = await graph.ainvoke({}, config())
    assert captured
    pinned = captured[0].payload["pinned"]
    assert pinned["question"] == request["question"]
    assert pinned["company_id"] == "DEMO-AI"
    assert pinned["as_of"] == "2026-10-28"
    assert pinned["scope"] == "consolidated"
    assert pinned["basis"] == "annual"
    encoded = json.dumps(captured[0].payload)
    assert "team-a" not in encoded and "permissions" not in encoded
    assert output["report"]["context_summary"]["estimated_tokens"] <= 6000
    assert output["report"]["context_summary"]["original_references"]


@pytest.mark.asyncio
async def test_superseded_source_provenance_survives_human_revision():
    request = make_request()
    old = request["documents"][0]
    old["payload"].update(logical_document_id="annual-note", version=1)
    old["content_hash"] = document_digest(old["payload"])
    new = copy.deepcopy(old)
    new["id"] = "document-2"
    new["payload"].update(version=2, supersedes=[old["id"]], available_at="2026-04-01")
    new["content_hash"] = document_digest(new["payload"])
    request["documents"].append(new)
    graph = graph_for(request)
    first = await graph.ainvoke({}, config())
    assert first["report"]["document_provenance"]["archived_document_ids"] == [old["id"]]
    assert {item["doc_id"] for item in first["evidence"]} == {new["id"]}
    second = await graph.ainvoke(
        Command(resume={"expected_revision": 0, "decision": "revise", "feedback": "核验现金回流"}), config()
    )
    assert second["report"]["document_provenance"] == first["report"]["document_provenance"]
    assert second["request_hash"] == first["request_hash"]


@pytest.mark.asyncio
async def test_schema_valid_unrelated_topic_is_rejected_before_retrieval():
    request = make_request()
    request["question"] = "偿债风险是否可控？"
    planner = MaliciousPlanner(
        {"template": "risk", "topic": "industry", "rationale": "valid enum but unrelated"}
    )
    result = await graph_for(request, planner=planner).ainvoke({}, config())
    assert planner.calls == 3
    assert result["seen_topics"] == []
    assert not any(item["tool"] == "retrieve_documents" for item in result["tool_results"])


@pytest.mark.asyncio
async def test_successful_but_malformed_financial_output_blocks_without_crashing():
    async def malformed(_args, _principal, context):
        request = context.resources["request"]
        return {
            "request_hash": document_digest(request),
            "finance": {
                "status": "passed",
                "company_id": request["company_id"],
                "as_of": request["as_of"],
            },
        }

    result = await graph_for(registry=registry_override("compute_financials", malformed)).ainvoke(
        {}, config()
    )
    assert result["report"]["status"] == "blocked"
    assert result["finance"]["valuation"]["status"] == "blocked"
    assert result["__interrupt__"]


@pytest.mark.asyncio
async def test_successful_but_malformed_retrieval_is_blocked_without_crashing():
    async def malformed(*_args):
        return {"evidence": [None]}

    result = await graph_for(registry=registry_override("retrieve_documents", malformed)).ainvoke(
        {}, config()
    )
    assert result["report"]["status"] == "blocked"
    assert result["evidence"] == []
    assert any(item["status"] == "invalid_tool_output" for item in result["trace"])


@pytest.mark.asyncio
async def test_loader_cannot_hide_snapshot_documents_or_conflicts():
    async def hide_sources(*_args):
        return {"documents": [], "document_conflicts": []}

    result = await graph_for(registry=registry_override("load_documents", hide_sources)).ainvoke({}, config())
    assert result["report"]["status"] == "blocked"
    assert result["documents"] == []
    assert any("授权原始快照绑定" in gap for gap in result["gaps"])


@pytest.mark.asyncio
async def test_pinned_context_overflow_skips_assessor_and_is_reported_explicitly():
    class MustNotRun:
        def assess(self, *_args, **_kwargs):
            pytest.fail("Pinned context overflow must stop before model call")

    request = make_request()
    request["question"] = "毛利率" + "甲" * 1997
    graph = build_graph(
        InMemorySaver(),
        principal=Principal("analyst", "team-a", PERMISSIONS),
        context=ToolContext("team-a", "overflow", resources={"request": request}),
        assessor=MustNotRun(),
    )
    result = await graph.ainvoke({}, config())
    assert result["assessment"]["status"] == "failed"
    assert result["finance"]["metrics"]
    assert any(item["error_code"] == "CONTEXT_PINNED_FIELDS_EXCEED_BUDGET" for item in result["tool_results"])
    assert result["report"]["question"] == request["question"]


def test_approval_cannot_smuggle_a_dcf_change_without_revision():
    from fundamentals.finance import DCFInputs
    from fundamentals.graph import ReviewDecision

    dcf = {
        "cash_flow_type": "FCFF",
        "currency": "CNY",
        "base_cash_flow": "100",
        "growth_rates": ["0.1"],
        "discount_rate": "0.12",
        "discount_rate_type": "WACC",
        "terminal_growth": "0.02",
        "net_debt": "0",
        "shares_outstanding": "10",
        "source_id": "test-assumption",
        "source_locator": "analyst input",
        "available_at": "2026-03-31",
        "cash_flow_period_end": "2025-12-31",
    }
    DCFInputs.model_validate(dcf)
    with pytest.raises(ValueError, match="DCF changes require a revision"):
        ReviewDecision.model_validate({"expected_revision": 0, "decision": "approve", "dcf": dcf})


@pytest.mark.asyncio
async def test_custom_assessor_and_tool_cannot_insert_unverified_claims():
    fake = {
        "status": "available",
        "observations": [
            {
                "kind": "hypothesis",
                "quote": "fabricated quotation",
                "citation_id": "invented",
                "explanation": "Revenue doubled",
            }
        ],
        "limitations": [],
    }

    class FakeAssessor:
        def assess(self, *_args, **_kwargs):
            return fake

    async def fake_tool(*_args):
        return {"assessment": fake}

    request = make_request()
    custom_assessor_graph = build_graph(
        InMemorySaver(),
        principal=Principal("analyst", "team-a", PERMISSIONS),
        context=ToolContext("team-a", "fake-assessor", resources={"request": request}),
        assessor=FakeAssessor(),
    )
    custom_tool_graph = graph_for(registry=registry_override("assess_evidence", fake_tool))
    for graph in (custom_assessor_graph, custom_tool_graph):
        result = await graph.ainvoke({}, config())
        assert result["assessment"]["status"] == "failed"
        assert result["assessment"]["observations"] == []
        assert "fabricated" not in json.dumps(result["report"])


def oversized_request(*, conflicts=False):
    request = make_request()
    source = request["documents"][0]
    documents = []
    for index in range(4):
        document = copy.deepcopy(source)
        document["id"] = f"large-document-{index}"
        document["payload"]["title"] = f"Synthetic short-paragraph source {index}"
        document["payload"]["text"] = "cash\n\n" * 30_000
        if conflicts and index < 2:
            document["payload"]["logical_document_id"] = "same-version-conflict"
        document["content_hash"] = document_digest(document["payload"])
        documents.append(document)
    request["documents"] = documents
    assert len(json.dumps(request).encode()) < 1_000_000
    return request


@pytest.mark.asyncio
@pytest.mark.parametrize("conflicts", [False, True])
async def test_chunk_overflow_blocks_before_models_preserves_finance_and_conflicts_and_cannot_approve(
    conflicts,
):
    class NoModelCalls:
        mode = "gateway"
        calls = 0

        def choose(self, **_kwargs):
            self.calls += 1
            raise AssertionError("Chunk overflow must stop before planning")

        def assess(self, *_args, **_kwargs):
            self.calls += 1
            raise AssertionError("Chunk overflow must stop before assessment")

    request = oversized_request(conflicts=conflicts)
    original = copy.deepcopy(request)
    model = NoModelCalls()
    graph = build_graph(
        InMemorySaver(),
        principal=Principal("analyst", "team-a", PERMISSIONS),
        context=ToolContext("team-a", "chunk-overflow", resources={"request": request}),
        planner=model,
        assessor=model,
    )
    state = await graph.ainvoke({}, config())
    report = state["report"]
    assert model.calls == state["calls"] == report["model_usage"]["attempt_count"] == 0
    assert report["status"] == "blocked" and state["__interrupt__"]
    assert report["finance"]["status"] == "passed" and report["finance"]["metrics"]
    assert state["documents"] == original["documents"] == state["request"]["documents"]
    assert not state["documents_available"]
    assert len(report["document_provenance"]["active_document_ids"]) == 4
    assert report["evidence"] == [] and report["assessment"]["status"] == "unavailable"
    assert any("RETRIEVAL_CHUNK_LIMIT_EXCEEDED" in gap for gap in report["gaps"])
    assert all(step["step"] not in {"plan", "assessment"} for step in report["trace"])
    assert {item["tool"] for item in report["tool_results"]} == {"compute_financials", "load_documents"}
    if conflicts:
        assert "ambiguous_same_version" in {item["code"] for item in report["document_conflicts"]}
    else:
        assert report["document_conflicts"] == []
    assert request == original
    with pytest.raises(ValueError, match="Blocked report cannot be approved"):
        await graph.ainvoke(Command(resume={"expected_revision": 0, "decision": "approve"}), config())
    assert (await graph.aget_state(config())).values["report"]["status"] == "blocked"
    assert model.calls == 0


@pytest.mark.asyncio
async def test_custom_loader_cannot_omit_overflow_flag_or_conflicts_to_enable_models():
    request = oversized_request(conflicts=True)

    async def omits_budget(_args, _principal, context):
        return {"documents": context.resources["request"]["documents"], "document_conflicts": []}

    class NoPlanner:
        calls = 0

        def choose(self, **_kwargs):
            self.calls += 1
            raise AssertionError("Unverified loader cannot bypass the budget gate")

    planner = NoPlanner()
    graph = graph_for(request, planner=planner, registry=registry_override("load_documents", omits_budget))
    state = await graph.ainvoke({}, config())
    assert planner.calls == 0
    assert state["report"]["status"] == "blocked"
    assert any("RETRIEVAL_CHUNK_LIMIT_EXCEEDED" in gap for gap in state["gaps"])
    assert state["report"]["document_conflicts"][0]["code"] == "ambiguous_same_version"


@pytest.mark.asyncio
async def test_registry_budget_defense_returns_fixed_codes_and_loader_preserves_resolution():
    request = make_request()
    request["documents"][0]["payload"]["text"] = "cash\n\n" * (MAX_CANDIDATE_CHUNKS + 1)
    request["documents"][0]["content_hash"] = document_digest(request["documents"][0]["payload"])
    principal = Principal("analyst", "team-a", PERMISSIONS)
    context = ToolContext(
        "team-a", "chunk-tool-defense",
        resources={"request": request, "documents": request["documents"], "candidate_evidence": []},
    )
    registry = default_registry()
    loaded = await registry.execute("load_documents", {}, principal, context)
    assert loaded.status == "success"
    assert loaded.data["retrieval_error_code"] == "RETRIEVAL_CHUNK_LIMIT_EXCEEDED"
    assert loaded.data["documents"] == request["documents"]
    assert loaded.data["document_provenance"]["active_document_ids"] == ["document-1"]
    for tool, arguments in (("retrieve_documents", {"topic": "cashflow"}), ("validate_evidence", {})):
        result = await registry.execute(tool, arguments, principal, context)
        assert result.status == "permanent_failure"
        assert result.error_code == "RETRIEVAL_CHUNK_LIMIT_EXCEEDED"
        assert not result.retryable and result.attempts == 1 and result.data is None
