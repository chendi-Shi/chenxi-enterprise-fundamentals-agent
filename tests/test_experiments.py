import copy
import csv
import json
from datetime import date
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from pydantic import ValidationError

from fundamentals.experiments import (
    EvaluationError,
    PublicApiEvaluation,
    aggregate,
    load_fixtures,
    local_snapshot,
    prepare_case,
    run_offline,
    score_human_reviews,
    write_results,
)
from fundamentals.graph import ResearchRequest, build_graph
from fundamentals.planner import GatewayPlanner, PlannerError, RulePlanner
from fundamentals.retrieval import retrieve, validate_evidence
from fundamentals.storage import Database, canonical_work_key
from fundamentals.strategies import STRATEGIES, STRATEGY_VERSION
from fundamentals.tools import Principal, ToolContext

ROOT = Path(__file__).parents[1]


def inputs():
    return load_fixtures(ROOT / "fixtures" / "ab_cases.json"), json.loads(
        (ROOT / "examples" / "financials.json").read_text(encoding="utf-8")
    )


@pytest.mark.asyncio
async def test_pairs_preserve_financials_and_all_safety_gates_while_diversifying_evidence():
    cases, dataset = inputs()
    records = await run_offline(cases, dataset, repeats=2)
    assert len(records) == 16
    assert all(all(record["scores"]["automatic_checks"].values()) for record in records)
    summary = aggregate(records)
    assert all(pair["finance_identical"] for pair in summary["pairs"])
    for strategy in STRATEGIES:
        assert summary["strategies"][strategy]["blocked_rate"] == 0.5
        assert summary["strategies"][strategy]["human_correctness"] == "unavailable"
        assert summary["strategies"][strategy]["model_usage"] == "unavailable"
    diverse = [row for row in records if row["case_id"] == "diverse_explanations"]
    assert all(
        row["scores"]["expected_quote_coverage"] == (1 if row["strategy"] == "evidence_first" else 0.5)
        for row in diverse
    )
    assert all(row["report"]["assessment"]["status"] == "unavailable" for row in records)


def test_strategy_is_a_closed_policy_selector_not_user_tools_or_model_parameters():
    cases, dataset = inputs()
    snapshot, _ = local_snapshot(cases[0], dataset, "contract")
    assert ResearchRequest.model_validate(snapshot).strategy == "baseline"
    for payload in (
        {"strategy": "admin"},
        {"strategy": "evidence_first", "model": "other"},
        {"strategy": "evidence_first", "permissions": ["admin:export"]},
    ):
        with pytest.raises(ValidationError):
            ResearchRequest.model_validate({**snapshot, **payload})


@pytest.mark.parametrize("diversify", [False, True])
def test_both_retrieval_policies_exclude_future_versions_and_preserve_exact_quotes(diversify):
    cases, dataset = inputs()
    snapshot, ids = local_snapshot(cases[1], dataset, "pit")
    evidence = retrieve(
        snapshot["documents"],
        snapshot["company_id"],
        date.fromisoformat(snapshot["as_of"]),
        "毛利率 行业 订单 风险",
        3,
        diversify_sources=diversify,
    )
    assert evidence and ids["future"] not in {item["doc_id"] for item in evidence}
    assert (
        validate_evidence(
            evidence, snapshot["documents"], snapshot["company_id"], date.fromisoformat(snapshot["as_of"])
        )
        == []
    )
    evidence[0]["quote"] = "模型捏造的证据"
    assert validate_evidence(
        evidence, snapshot["documents"], snapshot["company_id"], date.fromisoformat(snapshot["as_of"])
    )


def test_rule_planner_prioritizes_missing_lexical_support_but_never_skips_supported_topics():
    planner = RulePlanner()
    support = {"business": True, "industry": False}
    assert planner.choose("业务分析", "DEMO-AI", [], [], lexical_support=support).topic == "industry"
    assert (
        planner.choose("业务分析", "DEMO-AI", [], ["industry"], lexical_support=support).topic == "business"
    )
    assert (
        planner.choose("业务分析", "DEMO-AI", [], ["industry", "business"], lexical_support=support).topic
        == "STOP"
    )
    with pytest.raises(PlannerError):
        planner.choose("业务分析", "DEMO-AI", [], [], lexical_support={"business": "tenant-secret"})


def test_gateway_uses_only_boolean_hints_and_rejects_topic_outside_evidence_priority():
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        # Schema-valid catalogue topic is nevertheless outside this step's priority.
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"content": json.dumps({"template": "business", "topic": "business"})},
                        "finish_reason": "stop",
                    }
                ]
            },
        )

    planner = GatewayPlanner(
        "https://model.test/v1",
        "test-only-secret",
        "configured-model",
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(PlannerError, match="two attempts"):
        planner.choose("业务分析", "DEMO-AI", [], [], lexical_support={"business": True, "industry": False})
    assert len(requests) == 2
    payload = json.loads(requests[0]["messages"][1]["content"])
    assert payload["lexical_support"] == {"business": True, "industry": False}
    assert payload["allowed_topics"] == ["industry", "STOP"]
    assert "Not factual verification" in payload["support_meaning"]


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", STRATEGIES)
async def test_core_blockers_cannot_be_approved_under_either_strategy(strategy):
    cases, dataset = inputs()
    for case in cases[2:]:
        snapshot, _ = local_snapshot(case, dataset, "blocked")
        graph = build_graph(
            InMemorySaver(),
            principal=Principal(
                "reviewer", "team", frozenset({"financials:read", "documents:read", "research:review"})
            ),
            context=ToolContext("team", case["id"], {"request": {**snapshot, "strategy": strategy}}),
        )
        config = {"configurable": {"thread_id": case["id"]}, "recursion_limit": 100}
        result = await graph.ainvoke({}, config)
        assert result["report"]["status"] == "blocked"
        with pytest.raises(ValueError, match="cannot be approved"):
            await graph.ainvoke(Command(resume={"expected_revision": 0, "decision": "approve"}), config)


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", STRATEGIES)
async def test_tool_denials_are_identical_and_never_become_evidence(strategy):
    cases, dataset = inputs()
    snapshot, _ = local_snapshot(cases[0], dataset, "denied")
    graph = build_graph(
        InMemorySaver(),
        principal=Principal("analyst", "team", frozenset({"financials:read"})),
        context=ToolContext("team", "denied", {"request": {**snapshot, "strategy": strategy}}),
    )
    result = await graph.ainvoke({}, {"configurable": {"thread_id": "denied"}, "recursion_limit": 100})
    assert result["report"]["finance"]["status"] == "passed"
    assert result["report"]["evidence"] == []
    assert any(
        item["tool"] == "load_documents" and item["status"] == "permission_denied"
        for item in result["tool_results"]
    )
    assert not any(item["tool"] == "retrieve_documents" for item in result["tool_results"])


@pytest.mark.asyncio
async def test_checkpoint_strategy_cannot_be_changed_when_resuming():
    cases, dataset = inputs()
    snapshot, _ = local_snapshot(cases[0], dataset, "immutable")
    saver = InMemorySaver()
    principal = Principal(
        "reviewer", "team", frozenset({"financials:read", "documents:read", "research:review"})
    )
    config = {"configurable": {"thread_id": "immutable"}, "recursion_limit": 100}
    first = build_graph(
        saver,
        principal=principal,
        context=ToolContext("team", "immutable", {"request": {**snapshot, "strategy": "baseline"}}),
    )
    await first.ainvoke({}, config)
    second = build_graph(
        saver,
        principal=principal,
        context=ToolContext("team", "immutable", {"request": {**snapshot, "strategy": "evidence_first"}}),
    )
    with pytest.raises(ValueError, match="snapshot"):
        await second.ainvoke(Command(resume={"expected_revision": 0, "decision": "approve"}), config)


@pytest.mark.asyncio
async def test_human_scores_start_unavailable_and_bind_to_immutable_blind_reports(tmp_path):
    cases, dataset = inputs()
    rows = await run_offline(cases[:1], dataset, repeats=1)
    write_results(rows[:1], tmp_path)
    write_results(rows, tmp_path)
    scores = score_human_reviews(tmp_path)
    assert all(item["status"] == "unavailable" for item in scores.values())
    path = tmp_path / "human-review.csv"
    with path.open(encoding="utf-8-sig", newline="") as stream:
        review = list(csv.DictReader(stream))
    assert len(review) == 2 and all(not row["faithfulness"] for row in review)
    review[0].update(
        faithfulness="1",
        causal_restraint="1",
        completeness="0",
        reviewer="test-reviewer",
        reviewed_at="2026-10-28",
    )
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=review[0].keys())
        writer.writeheader()
        writer.writerows(review)
    assert sum(item["reviewed_reports"] for item in score_human_reviews(tmp_path).values()) == 1
    reports_path = tmp_path / "blind-reports.json"
    reports = json.loads(reports_path.read_text(encoding="utf-8"))
    assert all("strategy" not in row["report"] for row in reports)
    reports[0]["report"]["conclusion"] = "changed after review"
    reports_path.write_text(json.dumps(reports), encoding="utf-8")
    with pytest.raises(EvaluationError, match="report_changed"):
        score_human_reviews(tmp_path)


@pytest.mark.asyncio
async def test_public_runner_pairs_same_resources_alternates_order_and_does_not_review(monkeypatch):
    cases, dataset = inputs()
    case = cases[-1]
    template = (await run_offline([case], dataset, repeats=1))[0]["report"]
    calls, uploads, submitted, reports = [], [], [], {}

    def handler(request):
        calls.append((request.method, request.url.path))
        assert request.headers["Authorization"] == "Bearer test-client-token"
        if request.url.path == "/api/status":
            return httpx.Response(200, json={"model_mode": "gateway", "allow_real_data": False})
        if request.url.path == "/api/datasets":
            uploads.append(json.loads(request.content))
            return httpx.Response(201, json={"id": str(uuid4())})
        if request.method == "POST" and request.url.path == "/api/runs":
            body = json.loads(request.content)
            submitted.append(body)
            identifier = str(uuid4())
            reports[identifier] = {
                **copy.deepcopy(template),
                "strategy": body["strategy"],
                "strategy_version": STRATEGY_VERSION,
            }
            return httpx.Response(202, json={"id": identifier, "status": "queued"})
        identifier = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(
            200,
            json={"id": identifier, "status": "waiting_review", "result": {"report": reports[identifier]}},
        )

    monkeypatch.setattr("fundamentals.experiments.time.sleep", lambda _seconds: None)
    with httpx.Client(
        base_url="https://app.test",
        headers={"Authorization": "Bearer test-client-token"},
        transport=httpx.MockTransport(handler),
    ) as client:
        records = PublicApiEvaluation(client).run([case], dataset, repeats=2)
    assert len(records) == 4
    assert [item["strategy"] for item in submitted] == [
        "baseline",
        "evidence_first",
        "evidence_first",
        "baseline",
    ]
    assert submitted[0]["dataset_id"] == submitted[1]["dataset_id"]
    assert submitted[2]["dataset_id"] == submitted[3]["dataset_id"]
    assert submitted[0]["dataset_id"] != submitted[2]["dataset_id"]
    assert [r["value"] for r in uploads[0]["records"]] == [r["value"] for r in uploads[1]["records"]]
    assert uploads[0]["records"][0]["source_id"] != uploads[1]["records"][0]["source_id"]
    assert all(
        set(item) == {"dataset_id", "document_ids", "question", "as_of", "strategy"} for item in submitted
    )
    assert not any("review" in path or "internal" in path for _, path in calls)
    assert "test-client-token" not in json.dumps(records)


def test_live_runner_refuses_rules_preview_or_real_data_policy():
    for status in (
        {"model_mode": "rules_preview", "allow_real_data": False},
        {"model_mode": "gateway", "allow_real_data": True},
    ):
        with httpx.Client(
            base_url="https://app.test",
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=status)),
        ) as client:
            with pytest.raises(EvaluationError, match="requires_real_model"):
                PublicApiEvaluation(client).run([], {})


def test_real_canonical_queue_preserves_independent_repeats_and_deduplicates_replays(tmp_path):
    cases, dataset = inputs()
    database = Database(f"sqlite:///{tmp_path / 'paired-canonical.db'}")
    database.setup()
    run_ids, work_keys = set(), set()
    try:
        for index, case in enumerate(cases):
            pair_inputs = []
            for repeat in range(2):
                namespace = f"canonical-batch-{index}-{repeat}"
                data, sources = prepare_case(case, dataset, namespace)
                resource = database.save_resource("team", "financials", data, actor="analyst")
                identifiers, documents = {}, []
                for key, payload in sources:
                    payload["supersedes"] = [identifiers[old] for old in payload["supersedes"]]
                    document = database.save_resource("team", "document", payload, actor="analyst")
                    identifiers[key] = document["id"]
                    documents.append(document)
                snapshot = {
                    "company_id": data["company_id"],
                    "question": case["question"],
                    "as_of": case["as_of"],
                    "dataset": resource["payload"],
                    "documents": documents,
                }
                pair_inputs.append(snapshot)
                pair_requests = []
                for strategy in STRATEGIES:
                    request = {"research": {**snapshot, "strategy": strategy}}
                    key = canonical_work_key("team", "analyst", request)
                    assert key not in work_keys
                    work_keys.add(key)
                    row = database.create_run("team", "analyst", request, f"{namespace}-{strategy}")
                    assert row["id"] not in run_ids
                    run_ids.add(row["id"])
                    assert row["status"] == "queued"
                    # Independent client keys must still deduplicate identical
                    # authorized work; the trial does not bypass this policy.
                    assert (
                        database.create_run("team", "analyst", request, f"replay-{namespace}-{strategy}")[
                            "id"
                        ]
                        == row["id"]
                    )
                    pair_requests.append(row["request"]["research"])
                assert {k: v for k, v in pair_requests[0].items() if k != "strategy"} == {
                    k: v for k, v in pair_requests[1].items() if k != "strategy"
                }
            assert pair_inputs[0]["question"] == pair_inputs[1]["question"] == case["question"]
            assert [row["value"] for row in pair_inputs[0]["dataset"]["records"]] == [
                row["value"] for row in pair_inputs[1]["dataset"]["records"]
            ]
            assert (
                pair_inputs[0]["dataset"]["records"][0]["source_id"]
                != pair_inputs[1]["dataset"]["records"][0]["source_id"]
            )
        claimed = set()
        while row := database.claim_run("paired-test-worker"):
            assert row["id"] not in claimed
            claimed.add(row["id"])
            assert database.finish_run(
                row["id"], row["lease_token"], "waiting_review", {"test": "queue-claim-only"}
            )
        assert claimed == run_ids and len(claimed) == len(cases) * 2 * 2 == 16
    finally:
        database.close()


@pytest.mark.parametrize("existing_status", ["running", "waiting_review", "blocked"])
def test_live_runner_rejects_cached_old_run_before_counting_it(existing_status):
    cases, dataset = inputs()
    identifier = str(uuid4())

    def handler(request):
        if request.url.path == "/api/status":
            return httpx.Response(200, json={"model_mode": "gateway", "allow_real_data": False})
        if request.url.path == "/api/datasets":
            return httpx.Response(201, json={"id": identifier})
        return httpx.Response(202, json={"id": identifier, "status": existing_status})

    recorded = []
    with httpx.Client(base_url="https://app.test", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(EvaluationError, match="existing_run_cannot_count_as_new_trial"):
            PublicApiEvaluation(client).run(cases[-1:], dataset, repeats=1, on_record=recorded.append)
    assert recorded == []


def test_direct_live_runner_calls_generate_fresh_batches(monkeypatch):
    cases, dataset = inputs()
    uploaded, submitted, results = {}, [], {}
    monkeypatch.setattr("fundamentals.experiments.time.sleep", lambda _seconds: None)

    def handler(request):
        if request.url.path == "/api/status":
            return httpx.Response(200, json={"model_mode": "gateway", "allow_real_data": False})
        if request.url.path == "/api/datasets":
            identifier = str(uuid4())
            uploaded[identifier] = json.loads(request.content)
            return httpx.Response(201, json={"id": identifier})
        if request.method == "POST":
            payload = json.loads(request.content)
            submitted.append(payload)
            identifier = str(uuid4())
            results[identifier] = {
                "status": "blocked",
                "company_id": "DEMO-AI",
                "strategy": payload["strategy"],
                "strategy_version": STRATEGY_VERSION,
            }
            return httpx.Response(202, json={"id": identifier, "status": "queued"})
        identifier = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(
            200, json={"id": identifier, "status": "blocked", "result": {"report": results[identifier]}}
        )

    with httpx.Client(base_url="https://app.test", transport=httpx.MockTransport(handler)) as client:
        evaluator = PublicApiEvaluation(client)
        first = evaluator.run(cases[-1:], dataset, repeats=1)
        second = evaluator.run(cases[-1:], dataset, repeats=1)
    assert first[0]["pair_id"] != second[0]["pair_id"]
    assert submitted[0]["dataset_id"] == submitted[1]["dataset_id"]
    assert submitted[2]["dataset_id"] == submitted[3]["dataset_id"]
    source_a = uploaded[submitted[0]["dataset_id"]]["records"][0]["source_id"]
    source_b = uploaded[submitted[2]["dataset_id"]]["records"][0]["source_id"]
    assert source_a != source_b
    assert len({row["question"] for row in submitted}) == 1
