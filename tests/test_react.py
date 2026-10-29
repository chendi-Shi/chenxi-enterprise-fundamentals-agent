"""ReAct policy tests use observable outcomes, never model hidden reasoning."""

import copy
import json

import httpx
import pytest

from fundamentals.planner import GatewayPlanner, PlannerError, RulePlanner, required_topics
from fundamentals.react import (
    ReactObservation,
    planner_context,
    validate_choice,
    validate_context,
)


def observation(topic="business", *, status="empty", profile="base", identifier=0, revision=0):
    return ReactObservation(
        action_id=f"r{revision}-research-{identifier}",
        topic=topic,
        query_profile=profile,
        status=status,
        result_count=1 if status == "success" else 0,
        evidence_ids=["a" * 64] if status == "success" else [],
        attempts=1,
    ).model_dump(mode="json")


def test_empty_result_changes_available_action_but_reserves_required_coverage():
    observed = [observation()]
    policy = planner_context(["business", "industry"], observed, 5, 0)
    assert policy["allowed_actions"][0] == {
        "topic": "business",
        "query_profile": "followup",
        "reason_code": "EMPTY_RESULT_FOLLOWUP",
    }
    with pytest.raises(ValueError):
        validate_choice(policy, "business", "base", "REQUIRED_TOPIC")
    with pytest.raises(ValueError):
        validate_choice(policy, "business", "followup", "TRANSIENT_FAILURE_FOLLOWUP")
    assert validate_choice(policy, "business", "followup", "EMPTY_RESULT_FOLLOWUP") == "EMPTY_RESULT_FOLLOWUP"
    policy = planner_context(["business", "industry"], observed, 1, 0)
    assert policy["allowed_actions"] == [
        {"topic": "industry", "query_profile": "base", "reason_code": "REQUIRED_TOPIC"}
    ]


def test_followup_is_once_per_topic_and_permanent_failure_never_retried():
    observed = [observation(), observation(profile="followup", identifier=1)]
    policy = planner_context(["business"], observed, 4, 0)
    assert policy["allowed_actions"] == []
    assert policy["stop_reason"] == "COVERAGE_ATTEMPTED"
    for status in ("permanent_failure", "success"):
        assert planner_context(["business"], [observation(status=status)], 5, 0)["allowed_actions"] == []
    policy = planner_context(["business"], [observation(status="transient_failure")], 5, 0)
    assert policy["allowed_actions"][0]["reason_code"] == "TRANSIENT_FAILURE_FOLLOWUP"


@pytest.mark.parametrize(
    "status,reason",
    [
        ("permission_denied", "PERMISSION_DENIED"),
        ("invalid_evidence", "HARD_GATE_BLOCKED"),
    ],
)
def test_hard_failures_stop_without_alternative_tool_or_identity(status, reason):
    policy = planner_context(["business", "industry"], [observation(status=status)], 5, 0)
    assert policy["stop_reason"] == reason
    assert policy["allowed_actions"] == []
    with pytest.raises(ValueError):
        validate_choice(policy, "industry", "base", "REQUIRED_TOPIC")


def test_context_rejects_raw_tool_text_forged_count_and_arbitrary_actions():
    policy = planner_context(["business"], [observation()], 5, 0)
    for mutate in (
        lambda value: value.update(raw_tool_text="untrusted source"),
        lambda value: value["observations"][0].update(result_count=1),
        lambda value: value["allowed_actions"][0].update(topic="debt"),
        lambda value: value["observations"][0].update(error_code="secret-error-text"),
    ):
        invalid = copy.deepcopy(policy)
        mutate(invalid)
        with pytest.raises(ValueError):
            validate_context(invalid)
    with pytest.raises(ValueError):
        planner_context(["business"], [observation()] * 28, 5, 0)


def test_previous_revision_observations_do_not_skip_current_coverage():
    policy = planner_context(["business"], [observation(status="success")], 6, 1)
    assert policy["observations"] == []
    assert policy["allowed_actions"][0]["query_profile"] == "base"


def test_rule_planner_observes_empty_result_and_selects_different_query_profile():
    question = "主营业务研究"
    required = required_topics(question, [])
    policy = planner_context(required, [observation()], 5, 0)
    decision = RulePlanner().choose(
        question, "DEMO", [], ["business"], max_calls_remaining=5, react_context=policy
    )
    assert (decision.topic, decision.query_profile, decision.reason_code) == (
        "business",
        "followup",
        "EMPTY_RESULT_FOLLOWUP",
    )


def test_gateway_receives_only_protocol_observations_and_retries_contradictory_action():
    question = "主营业务研究"
    policy = planner_context(required_topics(question, []), [observation()], 5, 0)
    requests = []

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        choice = {
            "template": "business",
            "topic": "business",
            "query_profile": "followup",
            "reason_code": "REQUIRED_TOPIC" if len(requests) == 1 else "EMPTY_RESULT_FOLLOWUP",
        }
        return httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(choice)}}]}
        )

    planner = GatewayPlanner(
        "https://model.invalid/v1", "test-only", "deepseek-chat", transport=httpx.MockTransport(respond)
    )
    decision = planner.choose(question, "DEMO", [], ["business"], max_calls_remaining=5, react_context=policy)
    assert decision.reason_code == "EMPTY_RESULT_FOLLOWUP"
    assert len(requests) == 2
    context = json.loads(requests[0]["messages"][1]["content"])
    assert context["react"] == policy
    assert "previous_output_rejected" in json.loads(requests[1]["messages"][1]["content"])
    assert "test-only" not in json.dumps(requests)
    assert "raw_tool_text" not in json.dumps(requests)


def test_gateway_rejects_model_private_reasoning_and_early_stop_twice():
    calls = []
    policy = planner_context(["business", "industry"], [], 6, 0)

    def respond(request):
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(
                                {
                                    "template": "business",
                                    "topic": "STOP",
                                    "query_profile": "base",
                                    "reason_code": "COVERAGE_ATTEMPTED",
                                    "thought": "forbidden",
                                }
                            )
                        },
                    }
                ]
            },
        )

    planner = GatewayPlanner(
        "https://model.invalid/v1", "test-only", "deepseek-chat", transport=httpx.MockTransport(respond)
    )
    with pytest.raises(PlannerError):
        planner.choose("主营业务研究", "DEMO", [], [], react_context=policy)
    assert len(calls) == 2
