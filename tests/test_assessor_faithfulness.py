"""Synthetic source-faithfulness regressions, not a financial-truth benchmark."""

import json

import pytest
from test_assessor import evidence, gateway, observation, response

from fundamentals.assessor import ASSESSMENT_POLICY_VERSION, validate_assessment
from fundamentals.context import build_context

SEGMENT = "该公司只列示集团层面的报告分部，未列各产品经营结果。"
CASH = "管理层说明，销售回款增加抵消了存货增加对现金的占用。"
FUNDING = "公司通常以经营所得现金承担设备投入，必要时考虑外部融资。"


def candidate(quote, explanation, **kwargs):
    return observation(quote=quote, explanation=explanation, **kwargs)


def public_result(item):
    return {"status": "available", "observations": [item], "limitations": []}


@pytest.mark.parametrize(
    ("quote", "explanation", "error"),
    [
        (SEGMENT, "报告分部披露限制按产品拆分盈利与现金回收的分析粒度。", "analyst_analysis_limit"),
        (SEGMENT, "现有披露无法按产品比较盈利能力。", "analyst_analysis_limit"),
        (CASH, "这体现现金流质量的正面表现，仍需进一步核查。", "cash_quality_judgment"),
        (CASH, "销售收现说明回款质量改善。", "cash_quality_judgment"),
        (CASH, "现金流的质量较高，但尚待独立核验。", "cash_quality_judgment"),
        (FUNDING, "资本支出主要依赖经营现金流并辅以债券融资。", "funding_hierarchy"),
        (FUNDING, "经营现金流为主要资金来源，债券融资为辅。", "funding_hierarchy"),
        (FUNDING, "资本支出以经营现金流为主，仍需核实。", "funding_hierarchy"),
    ],
)
def test_known_unsupported_patterns_are_refused_by_independent_boundary(quote, explanation, error):
    with pytest.raises(ValueError, match=error):
        validate_assessment(public_result(candidate(quote, explanation)), [evidence(quote=quote)])


def test_analysis_inference_requires_hypothesis_when_disclosure_does_not_state_it():
    item = candidate(
        SEGMENT,
        "本次提供选段限制按产品拆分盈利与现金回收的分析粒度。",
        kind="hypothesis",
    )
    result = validate_assessment(public_result(item), [evidence(quote=SEGMENT)])
    assert result["status"] == "available"
    assert result["observations"][0]["kind"] == "hypothesis"
    assert result["observations"][0]["explanation"].endswith(item["explanation"])


@pytest.mark.parametrize(
    ("quote", "explanation"),
    [
        ("管理层明确表示，当前披露限制按产品拆分分析。", "管理层说明披露限制按产品拆分分析。"),
        ("公司称本期现金流质量良好，该评价尚待独立核查。", "片段将现金流质量表述为良好，属于来源主张。"),
        ("公司称资本支出主要由经营现金流支持。", "公司披露资本支出主要由经营现金流支持。"),
        (FUNDING, "片段描述通常使用经营所得现金并按需要融资，属于资金安排原则。"),
    ],
)
def test_explicitly_quoted_claims_and_narrow_policy_description_remain_available(quote, explanation):
    result = validate_assessment(public_result(candidate(quote, explanation)), [evidence(quote=quote)])
    assert result["status"] == "available"
    assert "尚未证实" in result["limitations"][0]


@pytest.mark.parametrize(
    "explanation",
    [
        "经营现金流增加不代表现金流质量良好，还需回款证据。",
        "现有选段不足以证明回款质量改善。",
        "若资本开支主要依靠经营现金流，融资收紧可能影响投资安排。",
        "仍需核实是否资本开支主要来自现金流。",
    ],
)
def test_explicit_uncertainty_or_condition_does_not_assert_a_positive_judgment(explanation):
    quote = CASH + FUNDING
    result = validate_assessment(
        public_result(candidate(quote, explanation, kind="hypothesis")), [evidence(quote=quote)]
    )
    assert result["status"] == "available"


@pytest.mark.parametrize(
    ("quote", "explanation", "error"),
    [
        ("公司称现金流质量并非良好，仍面临回款不确定性。", "现金流质量良好。", "cash_quality_judgment"),
        ("公司称资本开支并非主要依靠经营现金流。", "资本开支主要依靠经营现金流。", "funding_hierarchy"),
    ],
)
def test_negative_source_statement_cannot_authorize_its_affirmative_opposite(quote, explanation, error):
    with pytest.raises(ValueError, match=error):
        validate_assessment(public_result(candidate(quote, explanation)), [evidence(quote=quote)])


def test_support_in_uncited_text_cannot_authorize_an_added_judgment():
    full = CASH + "另一条来源评价称现金流质量良好。"
    with pytest.raises(ValueError, match="cash_quality_judgment"):
        validate_assessment(
            public_result(candidate(CASH, "管理层称现金流质量良好。")), [evidence(quote=full)]
        )


def test_paraphrase_marker_survives_model_short_quote_and_independent_validation():
    quote = "【编制者概述，非逐字译文】公司披露设备订单呈现季节性波动。"
    item = candidate(
        "公司披露设备订单呈现季节性波动",
        "本次提供选段未量化季节性波动的经营影响。",
        kind="hypothesis",
    )
    result = gateway(lambda _: response([item])).assess([evidence(quote=quote)], "核对来源含义")
    assert result["status"] == "available"
    assert any("编制者概述" in value and "公司原话" in value for value in result["limitations"])
    independent = validate_assessment(result, [evidence(quote=quote)], question="核对来源含义")
    assert any("编制者概述" in value for value in independent["limitations"])
    assert not any("已检索原文" in value for value in independent["limitations"])
    assert ASSESSMENT_POLICY_VERSION == "source-faithfulness/4"


def test_retry_feedback_uses_only_fixed_policy_code_and_accepts_narrowed_claim():
    requests = []
    unsupported = "资本支出主要依赖经营现金流并辅以债券融资。"

    def handler(request):
        requests.append(json.loads(request.content))
        explanation = unsupported if len(requests) == 1 else "片段描述按需要融资的安排，属于资金安排原则。"
        return response([candidate(FUNDING, explanation)])

    result = gateway(handler).assess([evidence(quote=FUNDING)], "解释资金安排")
    assert result["status"] == "available"
    assert len(requests) == 2
    retry = requests[1]["messages"][-1]["content"]
    assert "explanation_funding_hierarchy_requires_explicit_quoted_support" in retry
    assert unsupported not in requests[1]["messages"][-1]["content"]
    assert "compiler paraphrases" in requests[0]["messages"][0]["content"]


def test_repeated_semantic_refusal_stops_without_silently_rewriting_observation():
    requests = []

    def handler(request):
        requests.append(request)
        return response([candidate(CASH, "这体现现金流质量的正面表现，仍需进一步核查。")])

    result = gateway(handler).assess([evidence(quote=CASH)], "研究现金流")
    assert len(requests) == 2
    assert result["status"] == "failed"
    assert result["observations"] == []
    assert any("解释边界" in value for value in result["limitations"])


def test_packet_path_enforces_same_policy_without_changing_pinned_context_or_quotes():
    quote = "【编制者概述，非逐字译文】" + FUNDING
    item = {
        **evidence(quote=quote),
        "company_id": "DEMO-AI",
        "available_at": "2026-03-31",
        "doc_id": "document-A",
        "version": 2,
        "content_hash": "a" * 64,
    }
    packet = build_context(
        question="研究资本支出安排",
        company_id="DEMO-AI",
        as_of="2026-10-28",
        scope="consolidated",
        basis="annual",
        assumptions={"discount_rate": "0.100000000001"},
        feedback="区分转述与原始来源。",
        evidence=[item],
    )
    original_packet = packet.model_dump_json()
    unsupported = candidate(FUNDING, "资本开支主要依赖现金流并辅以借款。")
    with pytest.raises(ValueError, match="funding_hierarchy"):
        validate_assessment(public_result(unsupported), [item], packet)
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return response([unsupported])

    result = gateway(handler).assess([item], "研究资本支出安排", context_packet=packet)
    assert result["status"] == "failed" and result["observations"] == []
    assert len(requests) == 2
    assert json.loads(requests[0]["messages"][1]["content"]) == packet.payload
    assert packet.model_dump_json() == original_packet
    assert any("编制者概述" in value for value in result["limitations"])


SINGLE = "该公司披露其业务构成单一报告分部。"


@pytest.mark.parametrize(
    "explanation",
    [
        "公司只有单一报告分部，因此无法按应用分析收入。",
        "单一分部导致无法按产品核验盈利和现金流。",
        "Single segment disclosure means application revenue cannot be analysed.",
        "A single segment means we cannot verify product cash flow.",
        "本次提供选段仅供参考。无法按应用核验收入。",
        "本次提供选段仅供参考，无法按产品分析利润。",
        "Based on the supplied excerpt, we cannot analyse application revenue.",
        "Based on provided excerpts, the company cannot disaggregate product revenue.",
    ],
)
def test_single_segment_does_not_authorize_unscoped_analysis_inference(explanation):
    with pytest.raises(ValueError, match="excerpt_scope"):
        validate_assessment(
            public_result(candidate(SINGLE, explanation, kind="hypothesis")), [evidence(quote=SINGLE)]
        )


@pytest.mark.parametrize(
    "explanation",
    [
        "未披露应用收入。",
        "未量化各项贡献。",
        "尚未拆分产品的贡献。",
        "未提供按产品的现金流数据。",
        "The contribution is not quantified.",
        "There is no breakdown of product revenue.",
        "本次提供选段限定分析范围；未拆分各因素贡献。",
        "缺口只针对本次提供选段。未披露产品收入。",
        "未披露产品收入；以上仅针对本次提供选段。",
        "If the company has not disclosed application revenue, analysis may be limited.",
        "若公司未披露应用收入，分析可能受限。",
        "并非仅限本次提供选段未披露应用收入。",
    ],
)
def test_missing_claim_requires_scope_in_its_own_clause_even_for_hypothesis(explanation):
    with pytest.raises(ValueError, match="excerpt_scope"):
        validate_assessment(
            public_result(candidate(SINGLE, explanation, kind="hypothesis")), [evidence(quote=SINGLE)]
        )


@pytest.mark.parametrize(
    "explanation",
    [
        "本次提供选段表明完整年报未披露应用收入。",
        "本次提供选段表明公司未披露产品收入。",
        "本次选段证明公司无法按应用分析收入。",
        "The supplied excerpt shows the full annual report has not disclosed product revenue.",
        "已通读完整年报后确认应用收入未披露。",
    ],
)
def test_excerpt_scope_cannot_masquerade_as_full_report_review(explanation):
    with pytest.raises(ValueError, match="complete_source"):
        validate_assessment(
            public_result(candidate(SINGLE, explanation, kind="hypothesis")), [evidence(quote=SINGLE)]
        )


@pytest.mark.parametrize(
    "explanation",
    [
        "本次提供选段未披露产品收入。",
        "本次提供选段未拆分各因素贡献。",
    ],
)
def test_management_claim_cannot_add_compiler_limit_even_with_valid_scope(explanation):
    with pytest.raises(ValueError, match="analyst_disclosure_limit"):
        validate_assessment(public_result(candidate(SINGLE, explanation)), [evidence(quote=SINGLE)])


@pytest.mark.parametrize(
    ("explanation", "kind"),
    [
        ("公司披露其业务构成单一报告分部。", "management_claim"),
        ("The company states it has a single reportable segment.", "management_claim"),
        ("本次提供选段无法按应用核验收入。", "hypothesis"),
        ("仅凭本次选段无法判断应用收入。", "hypothesis"),
        ("本次提供选段未拆分产品盈利与现金流。", "hypothesis"),
        ("The supplied excerpt does not provide a breakdown of application revenue.", "hypothesis"),
        ("不能据此断定完整年报未披露应用收入。", "hypothesis"),
        ("单一报告分部不代表无法按应用分析收入。", "hypothesis"),
        ("This does not imply that the full report has not disclosed application revenue.", "hypothesis"),
        ("若本次提供选段未量化各因素贡献，本次提供选段就无法支持贡献归因。", "hypothesis"),
    ],
)
def test_plain_segment_facts_scoped_limits_and_denial_of_overreach_are_allowed(explanation, kind):
    result = validate_assessment(
        public_result(candidate(SINGLE, explanation, kind=kind)), [evidence(quote=SINGLE)]
    )
    assert result["observations"][0]["explanation"].endswith(explanation)


def test_explicit_quoted_limit_can_remain_attributed_without_broadening():
    quote = "管理层称本次提供的选段未量化产品贡献。"
    scoped = candidate(quote, "本次提供选段引述管理层称本次提供选段未量化产品贡献。")
    assert validate_assessment(public_result(scoped), [evidence(quote=quote)])["status"] == "available"
    expanded = candidate(quote, "本次提供选段引述管理层称完整年报未量化产品贡献。")
    with pytest.raises(ValueError, match="complete_source"):
        validate_assessment(public_result(expanded), [evidence(quote=quote)])


@pytest.mark.parametrize(
    "quote",
    [
        "公司并非未披露产品收入，其他资料有具体说明。",
        "如果公司未披露产品收入，则需要另行询问。",
        "The company has not quantified cash flow contributions.",
    ],
)
def test_negative_conditional_or_different_topic_quote_cannot_support_added_missing_claim(quote):
    item = candidate(quote, "本次提供选段引述公司称未披露产品收入。")
    with pytest.raises(ValueError, match="analyst_disclosure_limit"):
        validate_assessment(public_result(item), [evidence(quote=quote)])


def test_missing_scope_retries_with_only_fixed_code_and_preserves_corrected_hypothesis():
    requests = []
    first = candidate(SINGLE, "无法按应用核验收入。", kind="hypothesis")
    corrected = candidate(SINGLE, "本次提供选段无法按应用核验收入。", kind="hypothesis")

    def handler(request):
        requests.append(json.loads(request.content))
        return response([first if len(requests) == 1 else corrected])

    result = gateway(handler).assess([evidence(quote=SINGLE)], "核对应用收入证据范围")
    assert len(requests) == 2 and result["status"] == "available"
    retry = requests[1]["messages"][-1]["content"]
    assert "explanation_analysis_limit_requires_same_clause_excerpt_scope" in retry
    assert first["explanation"] not in retry
    assert "SAME CLAUSE" in requests[0]["messages"][0]["content"]
    assert result["observations"][0]["explanation"].endswith(corrected["explanation"])


def test_packet_path_scope_refusal_is_bounded_and_does_not_rewrite_source_or_pins():
    item = {
        **evidence(quote=SINGLE),
        "company_id": "DEMO-AI",
        "doc_id": "synthetic-scope",
        "available_at": "2026-03-31",
        "version": 1,
        "content_hash": "b" * 64,
    }
    packet = build_context(
        question="核对产品收入证据范围",
        company_id="DEMO-AI",
        as_of="2026-10-28",
        scope="consolidated",
        basis="annual",
        assumptions={},
        feedback="保持限定范围",
        evidence=[item],
    )
    original = packet.model_dump_json()
    unsupported = candidate(SINGLE, "未披露产品收入。", kind="hypothesis")
    with pytest.raises(ValueError, match="same_clause_excerpt_scope"):
        validate_assessment(public_result(unsupported), [item], packet)
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return response([unsupported])

    result = gateway(handler).assess([item], "核对产品收入证据范围", context_packet=packet)
    assert len(requests) == 2 and result["status"] == "failed" and result["observations"] == []
    assert json.loads(requests[0]["messages"][1]["content"]) == packet.payload
    assert packet.model_dump_json() == original


def test_quoted_topic_and_companywide_scope_cannot_be_spliced_from_different_clauses():
    quote = "本次选段未拆分毛利率。公司报告未披露收入。"
    item = candidate(quote, "本次选段转述公司报告未披露毛利率。")
    with pytest.raises(ValueError, match="complete_source"):
        validate_assessment(public_result(item), [evidence(quote=quote)])


def test_unpunctuated_contrast_does_not_extend_negation_to_another_claim():
    item = candidate(SINGLE, "不能证明利润改善但公司未披露应用收入。", kind="hypothesis")
    with pytest.raises(ValueError, match="excerpt_scope"):
        validate_assessment(public_result(item), [evidence(quote=SINGLE)])


@pytest.mark.parametrize(
    "explanation",
    [
        "管理层称产品结构改善。本次提供选段未量化贡献。",
        "管理层称产品结构改善；本次提供选段未量化贡献。",
    ],
)
def test_management_attribution_cannot_be_borrowed_from_another_explanation_clause(explanation):
    quote = "管理层称本次提供选段未量化贡献。"
    with pytest.raises(ValueError, match="analyst_disclosure_limit"):
        validate_assessment(public_result(candidate(quote, explanation)), [evidence(quote=quote)])
