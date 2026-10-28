import json

import httpx
import pytest

from fundamentals.planner import QUERY_CATALOG, GatewayPlanner, PlannerError, RulePlanner, required_topics


def response(choice, *, refusal=None, finish_reason="stop"):
    return httpx.Response(
        200,
        json={
            "choices": [
                {
                    "message": {"content": json.dumps(choice), "refusal": refusal},
                    "finish_reason": finish_reason,
                }
            ]
        },
    )


def gateway(handler):
    return GatewayPlanner(
        "https://models.internal/v1",
        "test-secret",
        "configured-model",
        transport=httpx.MockTransport(handler),
    )


def test_rule_policy_covers_compound_question_and_anomalies():
    planner = RulePlanner()
    decision = planner.choose(
        "估值贵不贵，景气度是否存在拐点？", "ACME", [{"metric": "gross_margin", "value": "23.1"}], []
    )
    assert decision.template == "valuation"
    assert decision.topic == "margin"
    next_decision = planner.choose("估值贵不贵，景气度是否存在拐点？", "ACME", [], ["margin"])
    assert next_decision.topic == "industry"
    assert planner.mode == "rules"


def test_budget_and_seen_topics_stop_without_network():
    planner = gateway(lambda request: pytest.fail("no request expected"))
    assert planner.choose("估值", "ACME", [], [], max_calls_remaining=0).topic == "STOP"
    assert planner.choose("估值", "ACME", [], list(QUERY_CATALOG)).topic == "STOP"


def test_gateway_only_selects_catalogue_action_and_code_owned_rationale():
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return response({"template": "risk", "topic": "cashflow"})

    decision = gateway(handler).choose(
        "现金流风险", "ACME", [{"metric": "cfo", "value": "123456789"}], ["debt"]
    )
    assert decision.topic == "cashflow"
    assert decision.rationale == "核对现金回收、营运资金及资本开支相关的原文。"
    assert "123456789" not in json.dumps(requests)
    schema = requests[0]["response_format"]["json_schema"]
    assert schema["strict"] is True
    assert schema["schema"]["additionalProperties"] is False
    assert "debt" not in schema["schema"]["properties"]["topic"]["enum"]


@pytest.mark.parametrize(
    "invalid",
    [
        {"template": "risk", "topic": "shell"},
        {"template": "risk", "topic": "debt"},
        {"template": "risk", "topic": "cashflow", "claim": "Revenue doubled"},
        {"template": "risk", "topic": "cashflow", "rationale": "23.1%"},
    ],
)
def test_disallowed_and_extra_fields_fail_after_two_attempts(invalid):
    attempts = []

    def handler(request):
        attempts.append(request)
        return response(invalid)

    with pytest.raises(PlannerError, match="two attempts"):
        gateway(handler).choose("risk", "ACME", [], ["debt"])
    assert len(attempts) == 2


def test_auth_failure_does_not_retry_or_disclose_body():
    attempts = []

    def handler(request):
        attempts.append(request)
        return httpx.Response(401, text="test-secret sensitive vendor diagnostics")

    with pytest.raises(PlannerError) as caught:
        gateway(handler).choose("risk", "ACME", [], [])
    assert "test-secret" not in str(caught.value)
    assert len(attempts) == 1


def test_refusal_and_truncation_fail_closed():
    with pytest.raises(PlannerError, match="declined"):
        gateway(lambda _: response({}, refusal="not possible")).choose("risk", "ACME", [], [])
    with pytest.raises(PlannerError, match="two attempts"):
        gateway(lambda _: response({"template": "risk", "topic": "debt"}, finish_reason="length")).choose(
            "risk", "ACME", [], []
        )


def test_network_error_retries_boundedly_and_hides_raw_exception():
    def handler(request):
        raise httpx.ConnectError("test-secret", request=request)

    with pytest.raises(PlannerError, match="network request failed") as caught:
        gateway(handler).choose("risk", "ACME", [], [])
    assert "test-secret" not in str(caught.value)


@pytest.mark.parametrize(
    "url",
    [
        "file:///secret",
        "https://user:password@gateway/v1",
        "https://gateway/v1?key=secret",
        "https://gateway/v1#fragment",
    ],
)
def test_unusable_gateway_urls_rejected(url):
    with pytest.raises(ValueError):
        GatewayPlanner(url, "secret", "model")


@pytest.mark.parametrize(
    "invalid",
    [
        {"template": "risk", "topic": "industry"},
        {"template": "risk", "topic": "STOP"},
        {"template": "business", "topic": "debt"},
    ],
)
def test_business_invalid_schema_valid_action_gets_sanitized_retry(invalid):
    requests = []

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        return response(invalid if len(requests) == 1 else {"template": "risk", "topic": "debt"})

    decision = gateway(handler).choose("偿债风险", "ACME", [], [])
    assert decision.topic == "debt"
    assert len(requests) == 2
    assert "previous_output_rejected" in json.loads(requests[1]["messages"][1]["content"])
    assert requests[0]["response_format"]["json_schema"]["schema"]["properties"]["template"]["enum"] == [
        "risk"
    ]
    assert (
        "industry"
        not in requests[0]["response_format"]["json_schema"]["schema"]["properties"]["topic"]["enum"]
    )


def test_full_question_and_feedback_are_preserved_and_overflow_never_silently_truncates():
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return response({"template": "risk", "topic": "debt"})

    question = "偿债风险" + "甲" * 1900 + "末尾限定条件"
    feedback = "乙" * 1500 + "必须核对末尾反馈"
    gateway(handler).choose(question, "ACME", [], [], feedback)
    context = json.loads(requests[0]["messages"][1]["content"])
    assert context["question"] == question
    assert context["reviewer_feedback"] == feedback
    for planner in (gateway(lambda _: pytest.fail("overflow must fail before network")), RulePlanner()):
        with pytest.raises(PlannerError, match="no question or feedback was truncated"):
            planner.choose("甲" * 4001, "ACME", [], [])


def test_rule_planner_stops_after_required_coverage_and_does_not_explore_unrelated_topics():
    planner = RulePlanner()
    required = required_topics("偿债风险", [])
    assert set(required) == {"debt", "cashflow"}
    assert planner.choose("偿债风险", "ACME", [], required).topic == "STOP"
    assert (
        required_topics("企业业务情况", [{"metric": "safe"}] * 21 + [{"metric": "gross_margin"}])[-1]
        == "margin"
    )
