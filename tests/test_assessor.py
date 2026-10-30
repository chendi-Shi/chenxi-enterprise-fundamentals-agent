import json

import httpx
import pytest

from fundamentals.assessor import GatewayAssessor, RuleAssessor, validate_assessment
from fundamentals.question_answer import question_answer_example


def evidence(chunk_id="chunk-A", quote="管理层表示产品结构改善可能支持毛利率，但尚未量化各项贡献。"):
    return {"chunk_id": chunk_id, "quote": quote, "title": "虚构纪要", "locator": "page 1, paragraph 2"}


def observation(**changes):
    return {
        "kind": "management_claim",
        "quote": "管理层表示产品结构改善可能支持毛利率",
        "citation_id": "chunk-A",
        "counter_citation_id": None,
        "explanation": "管理层将改善与产品结构相关联，贡献仍需人工核查。",
        **changes,
    }


def response(observations, finish_reason="stop", refusal=None):
    return httpx.Response(
        200,
        json={
            "choices": [
                {
                    "finish_reason": finish_reason,
                    "message": {
                        "content": json.dumps({"observations": observations}, ensure_ascii=False),
                        "refusal": refusal,
                    },
                }
            ]
        },
    )


def gateway(handler):
    def current_contract_fixture(request):
        reply = handler(request)
        # These tests isolate existing quotation/boundary behavior. Model mocks
        # supply a conservative, explicit gap mapping for the new generation
        # contract; no production response is ever filled or repaired this way.
        if reply.status_code == 200:
            try:
                envelope = reply.json()
                message = envelope["choices"][0]["message"]
                answer = json.loads(message["content"])
                if isinstance(answer, dict) and "observations" in answer and "question_answer" not in answer:
                    context = json.loads(json.loads(request.content)["messages"][1]["content"])
                    question = context.get("pinned", context)["question"]
                    answer["question_answer"] = question_answer_example(question)
                    message["content"] = json.dumps(answer, ensure_ascii=False)
                    return httpx.Response(200, json=envelope)
            except (ValueError, KeyError, IndexError, TypeError):
                pass
        return reply

    return GatewayAssessor(
        "https://model.internal/v1",
        "test-secret-not-in-body",
        "configured-model",
        timeout=1,
        transport=httpx.MockTransport(current_contract_fixture),
    )


def test_grounded_observation_preserves_quote_and_has_code_owned_provisional_label():
    payloads = []

    def handler(request):
        payloads.append(json.loads(request.content))
        return response([observation()])

    result = gateway(handler).assess([evidence()], "毛利率为何改善？")
    assert result["status"] == "available"
    assert result["observations"][0]["quote"] == observation()["quote"]
    assert result["observations"][0]["explanation"].startswith("模型暂定解读（未证实）：")
    assert payloads[0]["reasoning_effort"] == "none"
    assert payloads[0]["max_completion_tokens"] == 1500
    assert "test-secret-not-in-body" not in json.dumps(payloads)


def test_rule_mode_and_missing_evidence_never_generate_model_judgments():
    model = gateway(lambda _: pytest.fail("Unexpected model call"))
    assert model.assess([], "研究问题")["status"] == "unavailable"
    preview = RuleAssessor().assess([evidence()], "研究问题")
    assert preview["status"] == "unavailable"
    assert preview["observations"] == []


def test_retry_feedback_never_repeats_model_hallucination_or_transport_secret():
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return response([observation(quote="伪造的秘密内容不得进入重试提示词")])
        return response([observation()])

    result = gateway(handler).assess([evidence()], "毛利率分析")
    assert result["status"] == "available"
    assert len(requests) == 2
    retry = json.dumps(requests[1], ensure_ascii=False)
    assert "quote_must_be_exact_substring" in retry
    assert "伪造的秘密内容" not in retry


@pytest.mark.parametrize(
    "changes",
    [
        {"citation_id": "invented"},
        {"explanation": "毛利率提升5个百分点。"},
        {"explanation": "毛利率增长百分之十。"},
        {"explanation": "收益等于成本+利润。"},
        {"explanation": "审" * 300},
        {"explanation": "   "},
    ],
)
def test_unverified_citations_numbers_and_overlong_explanations_fail_closed(changes):
    calls = []

    def handler(request):
        calls.append(request)
        return response([observation(**changes)])

    result = gateway(handler).assess([evidence()], "研究问题")
    assert len(calls) == 2
    assert result["status"] == "failed"
    assert result["observations"] == []


@pytest.mark.parametrize("counter", [None, "chunk-A", "invented"])
def test_potential_conflicts_require_distinct_scoped_counter_reference(counter):
    corpus = [
        evidence(),
        evidence("chunk-B", "补充资料认为原材料价格变化也可能带来影响，但没有否定产品结构变化。"),
    ]
    result = gateway(
        lambda _: response([observation(kind="potential_conflict", counter_citation_id=counter)])
    ).assess(corpus, "检查分歧")
    assert result["status"] == "failed"
    accepted = gateway(
        lambda _: response(
            [
                observation(
                    kind="potential_conflict",
                    counter_citation_id="chunk-B",
                    explanation="两份资料归因侧重不同，是否构成矛盾尚待核查。",
                )
            ]
        )
    ).assess(corpus, "检查分歧")
    assert accepted["status"] == "available"
    assert accepted["observations"][0]["counter_citation_id"] == "chunk-B"


def test_oversized_quotations_are_excluded_whole_without_arbitrary_tail_cut():
    corpus = [evidence(f"chunk-{index}", "甲" * 1000 + "这里是模型没有收到的尾部证据") for index in range(10)]
    model = gateway(lambda _: pytest.fail("Oversized quotations must not be sent"))
    assert model.assess(corpus, "研究问题")["status"] == "unavailable"


def test_eight_whole_quotations_are_maximum_and_budget_is_respected():
    corpus = [evidence(f"chunk-{index}", "管理层说明产品结构变化，但贡献尚未量化。") for index in range(10)]
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return response([])

    result = gateway(handler).assess(corpus, "研究问题")
    snippets = json.loads(requests[0]["messages"][1]["content"])["snippets"]
    assert len(snippets) == 8
    assert all(item["quote"] == corpus[0]["quote"] for item in snippets)
    assert result["status"] == "available"


@pytest.mark.parametrize(
    "factory",
    [
        lambda: response([observation()], finish_reason="length"),
        lambda: response([], refusal="provider-secret-detail"),
        lambda: httpx.Response(200, text="provider-secret-detail" * 3000),
        lambda: response([observation()] * 6),
        lambda: httpx.Response(401, text="provider-secret-detail"),
        lambda: httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": None}]}),
    ],
)
def test_bad_provider_responses_never_leak_or_produce_model_findings(factory):
    result = gateway(lambda _: factory()).assess([evidence()], "研究问题")
    assert result["status"] == "failed"
    assert result["observations"] == []
    assert "provider-secret-detail" not in json.dumps(result)


def test_network_error_is_bounded_and_does_not_return_secret():
    calls = []

    def handler(request):
        calls.append(request)
        raise httpx.ConnectError("provider-secret-detail", request=request)

    result = gateway(handler).assess([evidence()], "研究问题")
    assert len(calls) == 2
    assert result["status"] == "failed"
    assert "provider-secret-detail" not in json.dumps(result)


def test_assessor_uses_pinned_packet_and_binds_quotes_to_same_snapshot():
    from fundamentals.context import ContextBudgetError, build_context

    item = {
        **evidence(),
        "company_id": "DEMO-AI",
        "available_at": "2026-03-31",
        "doc_id": "document-A",
        "version": 2,
        "content_hash": "a" * 64,
    }
    packet = build_context(
        question="毛利率为何改善？",
        company_id="DEMO-AI",
        as_of="2026-10-28",
        scope="consolidated",
        basis="annual",
        assumptions={"discount_rate": "0.100000000001"},
        feedback="只保留有原文支持的解释。",
        evidence=[item],
    )
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return response([observation()])

    result = gateway(handler).assess([item], "毛利率为何改善？", context_packet=packet)
    assert result["status"] == "available"
    assert json.loads(requests[0]["messages"][1]["content"]) == packet.payload
    assert (
        json.loads(requests[0]["messages"][1]["content"])["pinned"]["assumptions"]["discount_rate"]
        == "0.100000000001"
    )
    with pytest.raises(ContextBudgetError, match="this verified snapshot"):
        gateway(handler).assess(
            [{**item, "quote": "此记录已被替换，不能沿用旧上下文引用。"}], "问题", context_packet=packet
        )


def test_independent_gate_adds_provisional_label_and_replaces_untrusted_limitations():
    result = validate_assessment(
        {
            "status": "available",
            "observations": [observation()],
            "limitations": ["未经校验的预测收益为999%，含provider-secret。"],
        },
        [evidence()],
    )
    assert result["observations"][0]["explanation"].startswith("模型暂定解读（未证实）：")
    assert "999" not in json.dumps(result) and "provider-secret" not in json.dumps(result)
    # The graph revalidates an already-normalized result without doubling its label.
    assert validate_assessment(result, [evidence()]) == result


@pytest.mark.parametrize(
    "change",
    [
        {"quote": "不在任何原文中的伪造引用与结论。"},
        {"citation_id": "invented"},
        {"explanation": "预计投资收益率为12%。"},
        {"kind": "potential_conflict", "counter_citation_id": "chunk-A"},
        {"kind": "potential_conflict", "counter_citation_id": None},
    ],
)
def test_independent_gate_rejects_custom_assessor_fabrication(change):
    with pytest.raises(ValueError):
        validate_assessment(
            {"status": "available", "observations": [observation(**change)], "limitations": []}, [evidence()]
        )


@pytest.mark.parametrize("status", ["unavailable", "failed", "invented"])
def test_independent_gate_rejects_observations_on_failed_or_invalid_status(status):
    with pytest.raises(ValueError, match="ASSESSMENT_"):
        validate_assessment(
            {"status": status, "observations": [observation()], "limitations": []}, [evidence()]
        )


def test_independent_gate_cannot_cite_evidence_dropped_from_model_packet():
    from fundamentals.context import ContextBudget, build_context

    corpus = [
        {**evidence(), "company_id": "DEMO-AI", "available_at": "2026-03-31"},
        {**evidence("chunk-B"), "company_id": "DEMO-AI", "available_at": "2026-03-31"},
    ]
    packet = build_context(
        question="毛利率为何改善？",
        company_id="DEMO-AI",
        as_of="2026-10-28",
        scope="consolidated",
        basis="annual",
        assumptions={},
        feedback="",
        evidence=corpus,
        budget=ContextBudget(max_evidence=1),
    )
    included_id = packet.payload["evidence"][0]["citation_id"]
    excluded_id = next(item["chunk_id"] for item in corpus if item["chunk_id"] != included_id)
    with pytest.raises(ValueError, match="quote_must_be_exact"):
        validate_assessment(
            {
                "status": "available",
                "observations": [observation(citation_id=excluded_id)],
                "limitations": [],
            },
            corpus,
            packet,
        )
    changed = [{**item, "quote": "替换之后的原文不能继续沿用旧的引文。"} for item in corpus]
    with pytest.raises(ValueError, match="SNAPSHOT_MISMATCH"):
        validate_assessment({"status": "available", "observations": [], "limitations": []}, changed, packet)
