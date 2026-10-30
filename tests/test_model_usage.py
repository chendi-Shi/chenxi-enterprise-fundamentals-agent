import asyncio
import json
import threading

import httpx
import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from test_graph import PERMISSIONS, config, make_request

from fundamentals.assessor import GatewayAssessor
from fundamentals.graph import build_graph
from fundamentals.model_usage import (
    ModelAttempt,
    capture_model_usage,
    merge_usage_events,
    summarize_usage,
    track_node_usage,
    validated_usage,
)
from fundamentals.planner import GatewayPlanner, PlannerError
from fundamentals.tools import Principal, ToolContext


def envelope(content, usage=None):
    return {
        "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(content)}}],
        "usage": usage,
    }


COUNTERS = {"prompt_tokens": 100, "completion_tokens": 25, "total_tokens": 125}


@pytest.mark.parametrize(
    "usage",
    [
        None,
        {},
        True,
        {**COUNTERS, "prompt_tokens": True},
        {**COUNTERS, "completion_tokens": -1},
        {**COUNTERS, "total_tokens": 124},
        {**COUNTERS, "prompt_tokens": "100"},
        {**COUNTERS, "total_tokens": 100_000_001},
    ],
)
def test_invalid_or_missing_usage_never_becomes_an_estimate(usage):
    tokens, status = validated_usage({"usage": usage})
    assert tokens is None
    assert status in {"missing", "invalid"}


def test_valid_usage_accepts_only_fixed_counters_without_provider_text():
    tokens, status = validated_usage({"usage": {**COUNTERS, "secret": "must not persist"}})
    assert status == "reported" and tokens == COUNTERS
    assert "secret" not in tokens


def test_rejected_model_answer_counts_both_billed_attempts_and_dedup_is_idempotent():
    responses = [
        envelope({"template": "risk", "topic": "STOP"}, COUNTERS),
        envelope({"template": "risk", "topic": "debt"}, COUNTERS),
    ]
    planner = GatewayPlanner(
        "https://api.deepseek.com",
        "fake-key",
        "deepseek-flash",
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=responses.pop(0))),
    )
    with capture_model_usage(2) as collector:
        assert planner.choose("债务风险", "DEMO-AI", [], []).topic == "debt"
    events = collector.seal()
    assert [event["outcome"] for event in events] == ["failed", "accepted"]
    summary = summarize_usage(merge_usage_events(events, events))
    assert summary["status"] == "available"
    assert summary["totals"] == {"prompt_tokens": 200, "completion_tokens": 50, "total_tokens": 250}
    assert summary["attempt_count"] == 2
    assert summary["by_revision"][0]["revision"] == 2
    assert summary["cost"]["status"] == "unavailable"
    assert "fake-key" not in json.dumps(events)


def test_known_usage_plus_network_failure_is_partial_not_zero_cost():
    attempts = 0

    def handler(request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(200, json=envelope({"template": "risk", "topic": "STOP"}, COUNTERS))
        raise httpx.ReadTimeout("synthetic private diagnostic", request=request)

    with capture_model_usage() as collector, pytest.raises(PlannerError):
        GatewayPlanner(
            "https://api.deepseek.com",
            "fake-key",
            "deepseek-flash",
            transport=httpx.MockTransport(handler),
        ).choose("债务风险", "DEMO-AI", [], [])
    summary = summarize_usage(collector.seal())
    assert summary["status"] == "partial"
    assert summary["totals"] == COUNTERS
    assert summary["missing_usage_attempt_count"] == 1
    assert "private diagnostic" not in json.dumps(summary)


def test_bad_usage_never_blocks_valid_assessment():
    model = GatewayAssessor(
        "https://api.deepseek.com",
        "fake-key",
        "deepseek-flash",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200, json=envelope({"observations": [], "question_answer": {"sections": [
                    {"topic": "general", "observation_indices": [], "cannot_determine": ["open_question"],
                     "needed_evidence": ["question_specific_evidence"]}
                ]}}, {**COUNTERS, "total_tokens": False})
            )
        ),
    )
    with capture_model_usage() as collector:
        result = model.assess([{"chunk_id": "doc1", "quote": "管理层表示产品结构变化仍需核验。"}], "经营风险")
    assert result["status"] == "available"
    summary = summarize_usage(collector.seal())
    assert summary["status"] == "unavailable"
    assert summary["totals"] is None
    assert summary["missing_usage_attempt_count"] == 1


def test_failed_response_envelopes_with_usage_still_count_actual_attempts():
    model = GatewayAssessor(
        "https://api.deepseek.com",
        "fake-key",
        "deepseek-flash",
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"usage": COUNTERS, "choices": []})),
    )
    with capture_model_usage() as collector:
        result = model.assess([{"chunk_id": "doc1", "quote": "管理层表示产品结构变化仍需核验。"}], "经营风险")
    assert result["status"] == "failed"
    summary = summarize_usage(collector.seal())
    assert summary["status"] == "available"
    assert summary["attempt_count"] == 2
    assert summary["totals"]["total_tokens"] == 250
    assert all(event["outcome"] == "failed" for event in collector.seal())


@pytest.mark.parametrize("status, count", [(302, 1), (401, 1), (429, 2), (500, 2)])
def test_http_failure_counts_valid_provider_usage_without_leaking_error_details(status, count):
    planner = GatewayPlanner(
        "https://api.deepseek.com",
        "fake-key",
        "deepseek-flash",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                status, json={"usage": COUNTERS, "error": "private provider diagnostics"}
            )
        ),
    )
    with capture_model_usage() as collector, pytest.raises(PlannerError):
        planner.choose("债务风险", "DEMO-AI", [], [])
    summary = summarize_usage(collector.seal())
    assert summary["attempt_count"] == count
    assert summary["totals"]["total_tokens"] == 125 * count
    assert "private provider" not in json.dumps(collector.seal())


@pytest.mark.asyncio
async def test_timed_out_thread_cannot_mutate_checkpointed_usage_or_another_request():
    started, release, done = threading.Event(), threading.Event(), threading.Event()

    def call():
        attempt = ModelAttempt("assessor", "https://api.deepseek.com", "slow")
        started.set()
        release.wait(timeout=3)
        attempt.observe({"usage": COUNTERS})
        attempt.close()
        done.set()

    async def node(_state):
        task = asyncio.create_task(asyncio.to_thread(call))
        assert await asyncio.to_thread(started.wait, 1)
        try:
            await asyncio.wait_for(task, 0.01)
        except TimeoutError:
            return {"assessment": {"status": "failed"}}
        pytest.fail("Expected simulated timeout")

    try:
        result = await track_node_usage(node)({"revision": 1})
        persisted = json.dumps(result, sort_keys=True)
        assert summarize_usage(result["model_usage_events"])["totals"] is None
        with capture_model_usage() as other:
            release.set()
            assert await asyncio.to_thread(done.wait, 1)
        assert other.seal() == []
        assert json.dumps(result, sort_keys=True) == persisted
    finally:
        release.set()


@pytest.mark.asyncio
async def test_concurrent_private_contexts_do_not_mix_and_late_thread_response_is_ignored():
    async def node(state):
        def call():
            attempt = ModelAttempt("planner", "https://api.deepseek.com", state["model"])
            attempt.observe({"usage": COUNTERS})
            attempt.accepted = True
            attempt.close()

        await asyncio.to_thread(call)
        return {}

    first, second = await asyncio.gather(
        track_node_usage(node)({"model": "user-a"}), track_node_usage(node)({"model": "user-b"})
    )
    assert {event["model"] for event in first["model_usage_events"]} == {"user-a"}
    assert {event["model"] for event in second["model_usage_events"]} == {"user-b"}
    with capture_model_usage() as collector:
        late = ModelAttempt("assessor", "https://api.deepseek.com", "late")
    late.observe({"usage": COUNTERS})
    late.close()
    assert summarize_usage(collector.seal())["totals"] is None


@pytest.mark.asyncio
async def test_checkpoint_resume_and_revision_preserve_usage_without_recounting():
    def handler(request):
        payload = json.loads(request.content)
        if "research_choice" not in json.dumps(payload):
            return httpx.Response(200, json=envelope({"observations": [], "question_answer": {"sections": [
                {"topic": "general", "observation_indices": [], "cannot_determine": ["open_question"],
                 "needed_evidence": ["question_specific_evidence"]}
            ]}}, COUNTERS))
        data = json.loads(payload["messages"][1]["content"])
        topic = next(topic for topic in data["allowed_topics"] if topic != "STOP")
        return httpx.Response(
            200, json=envelope({"template": data["locked_template"], "topic": topic}, COUNTERS)
        )

    # Internal strict-schema endpoint keeps the schema name available to the mock.
    transport = httpx.MockTransport(handler)
    planner = GatewayPlanner("https://model.example/v1", "fake-key", "model", transport=transport)
    assessor = GatewayAssessor("https://model.example/v1", "fake-key", "model", transport=transport)
    saver = InMemorySaver()
    context = ToolContext("team-a", "usage-run", resources={"request": make_request()})

    def compile_graph():
        return build_graph(
            saver,
            principal=Principal("analyst", "team-a", PERMISSIONS),
            context=context,
            planner=planner,
            assessor=assessor,
        )

    result = await compile_graph().ainvoke({}, config("usage-run"))
    first = result["report"]["model_usage"]
    assert first["status"] == "available"
    assert first["attempt_count"] >= 2
    revised = await compile_graph().ainvoke(
        Command(resume={"expected_revision": 0, "decision": "revise", "feedback": "复核债务风险"}),
        config("usage-run"),
    )
    second = revised["report"]["model_usage"]
    assert second["attempt_count"] > first["attempt_count"]
    assert {item["revision"] for item in second["by_revision"]} == {0, 1}
    assert second["by_revision"][0]["attempt_count"] == first["attempt_count"]
    accepted = await compile_graph().ainvoke(
        Command(resume={"expected_revision": 1, "decision": "approve", "feedback": "已复核"}),
        config("usage-run"),
    )
    assert accepted["report"]["model_usage"] == second
