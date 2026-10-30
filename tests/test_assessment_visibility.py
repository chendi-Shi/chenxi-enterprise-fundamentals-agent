import copy
from typing import Literal

import httpx
import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from pydantic import BaseModel, ConfigDict
from test_experiment_service import OWNER, PEER, snapshot
from test_experiment_service import env as env
from test_graph import PERMISSIONS, config, make_request

from fundamentals.assessment_state import report_assessment_summary
from fundamentals.assessor import GatewayAssessor
from fundamentals.experiment_service import CreateExperiment
from fundamentals.graph import EmptyArgs, build_graph
from fundamentals.question_answer import question_answer_example
from fundamentals.tools import PermanentToolError, Principal, ToolContext, ToolRegistry, ToolSpec


class SafeFailure(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    reason: Literal["provider_failed"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("registered", "code", "data", "authorized", "expected"),
    [
        (True, "ASSESSED_FAILURE", {"reason": "provider_failed"}, True, {"reason": "provider_failed"}),
        (False, "ASSESSED_FAILURE", {"reason": "provider_failed"}, True, None),
        (True, "UNREGISTERED_CODE", {"reason": "provider_failed"}, True, None),
        (True, "ASSESSED_FAILURE", {"reason": "secret-provider-body"}, True, None),
        (True, "ASSESSED_FAILURE", {"reason": "provider_failed", "extra": "untrusted"}, True, None),
        (True, "ASSESSED_FAILURE", {"reason": "x" * 1024}, True, None),
        (True, "ASSESSED_FAILURE", {"reason": "provider_failed"}, False, None),
    ],
)
async def test_failure_data_is_opt_in_validated_bounded_and_never_retried(
    registered, code, data, authorized, expected
):
    calls = 0

    async def handler(*_args):
        nonlocal calls
        calls += 1
        raise PermanentToolError(code, data=data)

    tool = ToolSpec(
        "assess",
        handler,
        "documents:read",
        EmptyArgs,
        max_attempts=3,
        failure_output_schema=SafeFailure if registered else None,
        failure_output_codes=frozenset({"ASSESSED_FAILURE"}) if registered else frozenset(),
    )
    registry = ToolRegistry([tool], max_result_bytes=256)
    result = await registry.execute(
        "assess",
        {},
        Principal("owner", "team", frozenset({"documents:read"}) if authorized else frozenset()),
        ToolContext("team", "failure-data"),
    )
    assert result.status == ("permanent_failure" if authorized else "permission_denied")
    assert result.data == expected and result.retryable is False
    assert calls == (1 if authorized else 0)


@pytest.mark.asyncio
async def test_failed_assessment_is_visible_and_retains_diagnostics_usage_without_resume_calls():
    requests, audit = [], []

    def handler(request):
        requests.append(request)
        return httpx.Response(
            429,
            json={
                "error": "PRIVATE_PROVIDER_DETAIL_NOT_FOR_REPORT",
                "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
            },
        )

    assessor = GatewayAssessor(
        "https://model.example.test",
        "synthetic-key",
        "synthetic-model",
        transport=httpx.MockTransport(handler),
    )
    graph = build_graph(
        InMemorySaver(),
        principal=Principal("analyst", "team-a", PERMISSIONS),
        context=ToolContext(
            "team-a", "assessment-failure", resources={"request": make_request()}, audit=audit.append
        ),
        assessor=assessor,
    )
    state = await graph.ainvoke({}, config("assessment-failure"))
    report = state["report"]
    assert state["__interrupt__"] and report["status"] == "needs_review"
    assert report["finance"]["status"] == "passed"
    assert report["question_answer"]["status"] == "unavailable"
    assert report["question_answer"]["sections"] == []
    assert report["assessment_summary"] == {
        "status": "failed",
        "observation_count": 0,
        "content_available": False,
    }
    assert len(requests) == 2
    assert [item["code"] for item in report["assessment"]["diagnostics"]["attempts"]] == [
        "provider_http_error"
    ] * 2
    result = next(item for item in report["tool_results"] if item["tool"] == "assess_evidence")
    assert result["status"] == "permanent_failure" and result["error_code"] == "ASSESSMENT_FAILED"
    assert result["attempts"] == 1 and result["retryable"] is False
    finished = [
        item for item in audit if item["event"] == "tool.finished" and item["tool"] == "assess_evidence"
    ]
    assert len(finished) == 1 and finished[0]["status"] == "permanent_failure"
    assert report["model_usage"]["attempt_count"] == 2
    assert report["model_usage"]["totals"]["total_tokens"] == 24
    assert "PRIVATE_PROVIDER_DETAIL" not in str(report)
    resumed = await graph.ainvoke(
        Command(resume={"expected_revision": 0, "decision": "reject", "feedback": "Synthetic review only"}),
        config("assessment-failure"),
    )
    assert resumed["outcome"] == "rejected" and len(requests) == 2
    assert resumed["report"]["assessment"] == report["assessment"]
    assert resumed["report"]["model_usage"] == report["model_usage"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "question,mapped,status,coverage",
    [
        ("毛利率变化与经营驱动", True, "evidence_limited", "full"),
        ("毛利率变化与经营驱动", False, "partial", "partial"),
        ("未知研究主题", True, "open", "open"),
    ],
)
async def test_graph_answer_mapping_is_separate_from_empty_observation_content(
    question, mapped, status, coverage
):
    class SyntheticAssessor:
        def assess(self, _evidence, _question, context_packet=None):
            result = {"status": "available", "observations": [], "limitations": []}
            if mapped:
                result["question_answer"] = question_answer_example(question)
            return result

    request = make_request()
    request["question"] = question
    graph = build_graph(
        InMemorySaver(),
        principal=Principal("analyst", "team-a", PERMISSIONS),
        context=ToolContext("team-a", "question-answer", resources={"request": request}),
        assessor=SyntheticAssessor(),
    )
    result = await graph.ainvoke({}, config("answer-mapping"))
    report = result["report"]
    assert report["assessment_summary"]["status"] == "available"
    assert report["assessment_summary"]["content_available"] is False
    assert report["question_answer"]["status"] == status
    assert report["question_answer"]["structure_coverage"] == coverage
    assert bool(report["question_answer"]["sections"]) is mapped
    assert report["status"] == "needs_review"


@pytest.mark.parametrize(
    "assessment,expected",
    [
        (None, {"status": "unknown", "observation_count": 0, "content_available": False}),
        (
            {"status": "available", "observations": []},
            {"status": "available", "observation_count": 0, "content_available": False},
        ),
        (
            {"status": "available", "observations": [{}]},
            {"status": "available", "observation_count": 1, "content_available": True},
        ),
        (
            {"status": "failed", "observations": [{}]},
            {"status": "failed", "observation_count": 1, "content_available": False},
        ),
        (
            {"status": "unavailable", "observations": []},
            {"status": "unavailable", "observation_count": 0, "content_available": False},
        ),
    ],
)
def test_legacy_and_empty_reports_are_not_assumed_usable(assessment, expected):
    report = {"assessment": assessment} if assessment is not None else {"legacy": True}
    original = copy.deepcopy(report)
    assert report_assessment_summary(report) == expected
    assert report == original


def test_statistics_keep_flow_state_separate_from_failed_empty_missing_and_content(env):
    settings, db, service = env
    study = service.create(OWNER, CreateExperiment(name="Synthetic assessment visibility"))
    variants = [
        ("failed", []),
        ("unavailable", []),
        ("available", []),
        ("available", [{"explanation": "Synthetic explanation"}]),
        (None, None),
    ]
    expected = {
        "assessment_available": 2,
        "assessment_failed": 1,
        "assessment_unavailable": 1,
        "assessment_unknown": 1,
        "assessment_empty": 1,
        "assessment_with_content": 1,
    }
    originals = {}
    for index, (status, observations) in enumerate(variants):
        submitted = service.submit(
            OWNER, study["id"], snapshot(settings, db, question=f"Synthetic question {index}")
        )
        for _ in submitted["runs"]:
            claimed = db.claim_run("visibility-worker")
            report = {"status": "needs_review", "revision": 0, "finance": {"status": "passed"}}
            if status is not None:
                report["assessment"] = {"status": status, "observations": observations, "limitations": []}
            assert db.finish_run(claimed["id"], claimed["lease_token"], "waiting_review", {"report": report})
            originals[claimed["id"]] = copy.deepcopy(report)
    detail = service.detail(OWNER, study["id"])
    for metrics in detail["stats"]["groups"].values():
        assert metrics["samples"] == metrics["waiting_review"] == 5
        assert metrics["completed"] == metrics["approved"] == metrics["rated"] == 0
        assert all(metrics[key] == value for key, value in expected.items())
    assert "不表示模型解读成功或业务可用" in detail["stats"]["note"]
    for sample in detail["samples"]:
        stored = db.get_run_for("team", "owner", sample["run_id"])["result"]["report"]
        assert stored == originals[sample["run_id"]]
        assert sample["assessment_summary"] == report_assessment_summary(stored)
    assert db.experiment_sample_rows("team", PEER.subject, study["id"]) == []
    projection = db.experiment_sample_rows("team", OWNER.subject, study["id"])
    assert all("report" not in row and "observations" not in row for row in projection)
