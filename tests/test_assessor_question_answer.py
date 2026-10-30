"""Actual Gateway contract checks with synthetic responses and zero network."""

import json

import httpx
import pytest

from fundamentals.assessor import GatewayAssessor, validate_assessment
from fundamentals.context import build_context
from fundamentals.question_answer import question_answer_example

QUESTION = "毛利率变化的各项贡献能否量化？"
QUOTE = "管理层表示产品结构变化可能支持毛利率。"
EVIDENCE = [
    {
        "chunk_id": "quote-A",
        "quote": QUOTE,
        "title": "合成摘录",
        "locator": "page 1",
        "company_id": "SYNTHETIC",
        "available_at": "2026-10-29",
        "doc_id": "document-A",
        "content_hash": "a" * 64,
        "version": 1,
    }
]
OBSERVATION = {
    "kind": "management_claim",
    "quote": QUOTE,
    "citation_id": "quote-A",
    "counter_citation_id": None,
    "explanation": "管理层将产品结构变化与毛利率相关联，因果仍待核验。",
}


def envelope(body):
    return httpx.Response(
        200,
        json={
            "choices": [
                {"finish_reason": "stop", "message": {"content": json.dumps(body, ensure_ascii=False)}}
            ]
        },
    )


def assess_responses(responses, question=QUESTION, packet=None):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return envelope(responses[min(len(requests) - 1, len(responses) - 1)])

    assessor = GatewayAssessor(
        "https://synthetic.invalid/v1", "not-a-real-key", "model", transport=httpx.MockTransport(handler)
    )
    return assessor.assess(EVIDENCE, question, context_packet=packet), requests


def valid_answer(question=QUESTION):
    return {"observations": [OBSERVATION], "question_answer": question_answer_example(question)}


def test_missing_model_mapping_requires_actual_second_response_not_code_autofill():
    first = {"observations": [OBSERVATION]}
    result, requests = assess_responses([first, valid_answer()])
    assert len(requests) == 2 and result["status"] == "available"
    assert result["diagnostics"]["attempts"][0]["code"] == "question_answer_missing"
    assert "question_answer_missing" in requests[1]["messages"][-1]["content"]
    assert result["question_answer"] == valid_answer()["question_answer"]
    assert "question_answer" not in first
    assert (
        validate_assessment(result, EVIDENCE, question=QUESTION)["question_answer"]
        == result["question_answer"]
    )


def test_repeated_missing_mapping_is_not_published_as_partial_success():
    result, requests = assess_responses([{"observations": [OBSERVATION]}])
    assert len(requests) == 2 and result["status"] == "failed"
    assert result["observations"] == [] and "question_answer" not in result
    assert all(row["code"] == "question_answer_missing" for row in result["diagnostics"]["attempts"])


def test_missing_topic_mapping_gets_specific_correction_and_remains_bounded():
    incomplete = {"observations": [OBSERVATION], "question_answer": {"sections": []}}
    result, requests = assess_responses([incomplete, valid_answer()])
    assert result["status"] == "available" and len(requests) == 2
    assert result["diagnostics"]["attempts"][0]["code"] == "QUESTION_ANSWER_TOPIC_MISSING"
    assert "QUESTION_ANSWER_TOPIC_MISSING" in requests[1]["messages"][-1]["content"]


def test_general_topic_requires_explicit_open_gap_not_a_synthetic_conclusion():
    question = "请研究此资料"
    expected = question_answer_example(question)
    result, requests = assess_responses([{"observations": [], "question_answer": expected}], question)
    assert len(requests) == 1 and result["status"] == "available"
    assert result["diagnostics"]["attempts"][0]["outcome"] == "accepted_empty"
    assert result["question_answer"]["sections"][0] == {
        "topic": "general",
        "observation_indices": [],
        "cannot_determine": ["open_question"],
        "needed_evidence": ["question_specific_evidence"],
    }


def test_answer_mapping_cannot_bypass_existing_source_scope_gate():
    bad_observation = dict(OBSERVATION, kind="hypothesis", explanation="公司未披露应用收入。")
    result, requests = assess_responses(
        [{"observations": [bad_observation], "question_answer": question_answer_example(QUESTION)}]
    )
    assert len(requests) == 2 and result["status"] == "failed"
    assert all(row["stage"] == "interpretation" for row in result["diagnostics"]["attempts"])
    assert result["observations"] == [] and "question_answer" not in result


def test_mapping_is_revalidated_against_original_question_at_independent_boundary():
    result, _ = assess_responses([valid_answer()])
    with pytest.raises(ValueError, match="QUESTION_ANSWER_CONTEXT_REQUIRED"):
        validate_assessment(result, EVIDENCE)
    with pytest.raises(ValueError, match="QUESTION_ANSWER_TOPIC_OUT_OF_SCOPE"):
        validate_assessment(result, EVIDENCE, question="研究偿债能力")


def test_pinned_question_not_alternate_call_argument_owns_mapping_scope():
    packet = build_context(
        question=QUESTION,
        company_id="SYNTHETIC",
        as_of="2026-10-30",
        scope="consolidated",
        basis="annual",
        assumptions={},
        feedback="",
        evidence=EVIDENCE,
    )
    result, requests = assess_responses([valid_answer()], "研究偿债能力", packet)
    assert result["status"] == "available"
    assert (
        validate_assessment(result, EVIDENCE, packet, question="研究偿债能力")["question_answer"]
        == result["question_answer"]
    )
    wire = requests[0]["response_format"]["json_schema"]["schema"]
    assert set(wire["required"]) == {"observations", "question_answer"}
    assert wire["$defs"]["QuestionAnswerDraft"]["required"] == ["sections"]
