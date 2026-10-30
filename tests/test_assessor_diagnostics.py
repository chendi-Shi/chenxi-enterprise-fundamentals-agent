"""Offline evidence for public, bounded diagnostics and safe self-correction."""

import json

import httpx
import pytest

from fundamentals.assessor import GatewayAssessor, RuleAssessor, validate_assessment
from fundamentals.model_usage import capture_model_usage, summarize_usage

SECRET = "private-provider-output-not-for-persistence"
QUOTE = "公司披露其业务构成单一报告分部，具体贡献需结合原始资料核对。"
EVIDENCE = [{"chunk_id": "source-A", "quote": QUOTE, "title": "合成资料", "locator": "page 1"}]
OPEN_DRAFT = {
    "sections": [
        {
            "topic": "general",
            "observation_indices": [],
            "cannot_determine": ["open_question"],
            "needed_evidence": ["question_specific_evidence"],
        }
    ]
}


def model_response(observations=None, **changes):
    choice = {
        "finish_reason": "stop",
        "message": {
            "content": json.dumps(
                {"observations": observations or [], "question_answer": OPEN_DRAFT}, ensure_ascii=False
            )
        },
    }
    choice.update(changes)
    return httpx.Response(200, json={"choices": [choice]})


def observation(**changes):
    return {
        "kind": "management_claim",
        "quote": QUOTE,
        "citation_id": "source-A",
        "counter_citation_id": None,
        "explanation": "公司将业务归为单一报告分部。",
        **changes,
    }


def gateway(handler):
    return GatewayAssessor(
        "https://model.internal/v1",
        "synthetic-test-key",
        "model",
        timeout=1,
        transport=httpx.MockTransport(handler),
    )


@pytest.mark.parametrize(
    "factory,code,stage,http_status",
    [
        (lambda: httpx.Response(503, text=SECRET), "provider_http_error", "http", 503),
        (lambda: httpx.Response(401, text=SECRET), "provider_http_error", "http", 401),
        (lambda: httpx.Response(600, text=SECRET), "provider_http_status_invalid", "response", None),
        (lambda: httpx.Response(200, text=SECRET), "provider_response_invalid_json", "response", 200),
        (lambda: httpx.Response(200, text=SECRET * 2000), "provider_response_too_large", "response", 200),
        (
            lambda: httpx.Response(200, json={"choices": []}),
            "provider_response_invalid_envelope",
            "response",
            200,
        ),
        (lambda: model_response(finish_reason="length"), "provider_finish_length", "response", 200),
        (lambda: model_response(finish_reason=SECRET), "provider_finish_unknown", "response", 200),
        (lambda: model_response(finish_reason=[SECRET]), "provider_finish_unknown", "response", 200),
        (
            lambda: model_response(message={"refusal": SECRET, "content": ""}),
            "provider_refusal",
            "response",
            200,
        ),
        (lambda: model_response(finish_reason="content_filter"), "provider_refusal", "response", 200),
        (
            lambda: model_response(message={"content": "{}", "tool_calls": [SECRET]}),
            "provider_tool_calls_forbidden",
            "response",
            200,
        ),
        (lambda: model_response(message={"content": "  "}), "provider_content_empty", "response", 200),
        (
            lambda: model_response(message={"content": {"secret": SECRET}}),
            "provider_response_invalid_message",
            "response",
            200,
        ),
        (
            lambda: model_response(message={"content": json.dumps({"observations": SECRET})}),
            "model_output_schema_invalid",
            "schema",
            200,
        ),
        (
            lambda: model_response(message={"content": '{"observations":[]}'}),
            "question_answer_missing",
            "question_answer",
            200,
        ),
        (
            lambda: model_response(
                message={"content": json.dumps({"observations": [], "question_answer": {"sections": SECRET}})}
            ),
            "QUESTION_ANSWER_SCHEMA_INVALID",
            "question_answer",
            200,
        ),
        (
            lambda: model_response([observation(quote=SECRET)]),
            "quote_must_be_exact_substring_of_supplied_citation",
            "citation",
            200,
        ),
        (
            lambda: model_response([observation(explanation="利润增长20%。")]),
            "explanation_must_be_qualitative_without_numbers_percentages_or_arithmetic",
            "interpretation",
            200,
        ),
        (
            lambda: model_response([observation(kind="hypothesis", explanation="公司未披露应用收入。")]),
            "explanation_missing_disclosure_requires_same_clause_excerpt_scope",
            "interpretation",
            200,
        ),
    ],
)
def test_fixed_response_codes_and_exact_safe_retry(factory, code, stage, http_status):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return factory()

    result = gateway(handler).assess(EVIDENCE, "核对资料边界")
    assert result["status"] == "failed" and result["observations"] == []
    assert len(requests) == 2
    assert result["diagnostics"] == {
        "version": "assessment-attempts/1",
        "attempts": [
            {"attempt": n, "stage": stage, "http_status": http_status, "code": code, "outcome": "rejected"}
            for n in (1, 2)
        ],
    }
    retry = requests[1]["messages"][-1]["content"]
    assert code in retry and SECRET not in retry
    assert SECRET not in json.dumps(result, ensure_ascii=False)
    assert (
        validate_assessment(result, EVIDENCE, question="核对资料边界")["diagnostics"] == result["diagnostics"]
    )


@pytest.mark.parametrize(
    "exception,code", [(httpx.ReadTimeout, "transport_timeout"), (httpx.ConnectError, "transport_error")]
)
def test_transport_failure_has_no_invented_http_status(exception, code):
    calls = []

    def handler(request):
        calls.append(request)
        raise exception(SECRET, request=request)

    result = gateway(handler).assess(EVIDENCE, "问题")
    assert len(calls) == 2
    assert all(
        row["http_status"] is None and row["code"] == code for row in result["diagnostics"]["attempts"]
    )
    assert SECRET not in json.dumps(result)


@pytest.mark.parametrize("empty", [False, True])
def test_corrected_response_preserves_rejection_and_distinguishes_valid_empty(empty):
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        return (
            model_response([observation(quote=SECRET)])
            if len(calls) == 1
            else model_response([] if empty else [observation()])
        )

    result = gateway(handler).assess(EVIDENCE, "问题")
    assert result["status"] == "available"
    assert len(result["observations"]) == (0 if empty else 1)
    assert [row["outcome"] for row in result["diagnostics"]["attempts"]] == [
        "rejected",
        "accepted_empty" if empty else "accepted",
    ]
    assert validate_assessment(result, EVIDENCE, question="问题")["diagnostics"] == result["diagnostics"]


def test_http_failure_with_valid_usage_cannot_be_mistaken_for_accepted_output():
    def handler(_request):
        return httpx.Response(
            503,
            json={
                "error": SECRET,
                "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
            },
        )

    with capture_model_usage() as collector:
        result = gateway(handler).assess(EVIDENCE, "问题")
    usage = summarize_usage(collector.seal())
    assert usage["status"] == "available" and usage["reported_attempt_count"] == 2
    assert result["status"] == "failed"
    assert all(item["code"] == "provider_http_error" for item in result["diagnostics"]["attempts"])


def valid_empty_diagnostics():
    return {
        "version": "assessment-attempts/1",
        "attempts": [
            {
                "attempt": 1,
                "stage": "complete",
                "http_status": 200,
                "code": "accepted_empty",
                "outcome": "accepted_empty",
            }
        ],
    }


@pytest.mark.parametrize(
    "change",
    [
        {"http_status": True},
        {"http_status": 99},
        {"http_status": 600},
        {"http_status": "200"},
        {"code": "explanation_missing_disclosure_requires_same_clause_excerpt_scope:" + SECRET},
        {"stage": "transport"},
        {"outcome": "rejected"},
        {"attempt": 2},
        {"raw_response": SECRET},
    ],
)
def test_independent_boundary_rejects_unsafe_or_inconsistent_diagnostics(change):
    diagnostics = valid_empty_diagnostics()
    diagnostics["attempts"][0].update(change)
    with pytest.raises(ValueError):
        validate_assessment(
            {"status": "available", "observations": [], "limitations": [], "diagnostics": diagnostics},
            EVIDENCE,
        )


@pytest.mark.parametrize("status", ["failed", "unavailable"])
def test_status_cannot_claim_failure_with_success_diagnostic(status):
    with pytest.raises(ValueError, match="ASSESSMENT_DIAGNOSTIC_STATUS_MISMATCH"):
        validate_assessment(
            {
                "status": status,
                "observations": [],
                "limitations": [],
                "diagnostics": valid_empty_diagnostics(),
            },
            EVIDENCE,
        )


def test_exception_prefix_cannot_leak_arbitrary_suffix(monkeypatch):
    requests = []

    def injected(*_args):
        raise ValueError("quote_must_be_exact_substring_of_supplied_citation:" + SECRET)

    def handler(request):
        requests.append(json.loads(request.content))
        return model_response([])

    monkeypatch.setattr("fundamentals.assessor._validate_answer", injected)
    result = gateway(handler).assess(EVIDENCE, "问题")
    assert all(item["code"] == "output_validation_failed" for item in result["diagnostics"]["attempts"])
    assert SECRET not in json.dumps(result)
    assert SECRET not in json.dumps(requests[1])


def test_legacy_results_and_no_call_paths_do_not_invent_attempt_history():
    old = {"status": "failed", "observations": [], "limitations": []}
    assert "diagnostics" not in validate_assessment(old, EVIDENCE)
    assert "diagnostics" not in old
    assert "diagnostics" not in RuleAssessor().assess(EVIDENCE, "问题")
    assert "diagnostics" not in gateway(lambda _: pytest.fail("No model calls allowed")).assess([], "问题")
