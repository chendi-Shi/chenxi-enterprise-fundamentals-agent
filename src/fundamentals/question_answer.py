"""Bounded model-selected answer structure over already validated observations.

This module creates no research conclusions. The model selects observation
references and a closed vocabulary of open questions/evidence requests. Code
adds exact financial references separately. Coverage is structural, not proof
of business truth, completeness of filings, or suitability for investment.
"""

from __future__ import annotations

import re
from copy import deepcopy
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError

QUESTION_ANSWER_VERSION = "question-answer/1"
Topic = Literal["margin", "cashflow", "debt", "business", "general"]
Gap = Literal[
    "margin_factors",
    "causal_confirmation",
    "collection_quality",
    "cfo_bridge",
    "post_capex_scope",
    "cash_sustainability",
    "debt_service",
    "liquidity_access",
    "application_contribution",
    "open_question",
]
Need = Literal[
    "price_volume_cost_bridge",
    "independent_demand_data",
    "receivable_aging",
    "subsequent_collections",
    "cfo_reconciliation",
    "cash_capex_definition",
    "recurring_cashflows",
    "debt_maturities",
    "interest_and_covenants",
    "available_credit",
    "restricted_cash",
    "application_revenue",
    "application_profit_cashflow",
    "question_specific_evidence",
]

QUESTION_ANSWER_ERROR_CODES = frozenset(
    {
        "QUESTION_ANSWER_SCHEMA_INVALID",
        "QUESTION_ANSWER_TOPIC_OUT_OF_SCOPE",
        "QUESTION_ANSWER_DUPLICATE_TOPIC",
        "QUESTION_ANSWER_OBSERVATION_REFERENCE_INVALID",
        "QUESTION_ANSWER_OBSERVATION_TOPIC_MISMATCH",
        "QUESTION_ANSWER_EMPTY_SECTION",
        "QUESTION_ANSWER_GAP_TOPIC_MISMATCH",
        "QUESTION_ANSWER_EVIDENCE_NEED_MISMATCH",
        "QUESTION_ANSWER_FACET_MISSING",
        "QUESTION_ANSWER_TOPIC_MISSING",
    }
)


class AnswerSectionDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    topic: Topic
    observation_indices: list[StrictInt] = Field(max_length=2)
    cannot_determine: list[Gap] = Field(max_length=4)
    needed_evidence: list[Need] = Field(max_length=4)


class QuestionAnswerDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    sections: list[AnswerSectionDraft] = Field(max_length=3)


_LABELS = {
    "margin": "毛利及经营驱动",
    "cashflow": "现金流与回款质量",
    "debt": "偿债与资金可用性",
    "business": "分部与应用贡献",
    "general": "开放研究问题",
}
_PATTERNS = {
    "margin": re.compile(
        r"毛利|利润率|经营驱动|营收.*(?:驱动|归因)|gross.?margin|margin|revenue drivers", re.I
    ),
    "cashflow": re.compile(
        r"现金流|回款|现金创造|现金购建|cash.?flow|collection quality|cash generation", re.I
    ),
    "debt": re.compile(r"偿债|债务|流动性|资金可用|debt|liquidity|solvency", re.I),
    "business": re.compile(r"分部|应用|业务结构|产品贡献|segment|application|product contribution", re.I),
}
_OBSERVATION_PATTERNS = {
    **_PATTERNS,
    "margin": re.compile(r"毛利|利润|营收|售价|出货|供需|利用率|margin|profit|revenue|price|shipment", re.I),
    "cashflow": re.compile(r"现金|回款|应收|资本开支|cash|receivable|capex|collection", re.I),
    "debt": re.compile(r"偿债|债务|现金|融资|资金|授信|流动性|debt|cash|financ|credit|liquidity", re.I),
}
_GAP_LABELS = {
    "margin_factors": "尚不能量化各因素对毛利变化的贡献",
    "causal_confirmation": "尚不能把管理层归因视为独立验证的因果",
    "collection_quality": "尚不能据现有回答判断回款质量",
    "cfo_bridge": "利润至经营现金流的完整调整仍待核验",
    "post_capex_scope": "资本开支后现金代理的口径和用途仍待核验",
    "cash_sustainability": "未来现金创造的持续性仍待核验",
    "debt_service": "短期偿债覆盖与压力仍待核验",
    "liquidity_access": "现金及融资的实际可用性仍待核验",
    "application_contribution": "当前回答尚不能量化各应用的收入、盈利或现金贡献",
    "open_question": "本题超出当前细分问题目录，具体判断仍开放待核验",
}
_NEED_LABELS = {
    "price_volume_cost_bridge": "售价、出货、产品组合与成本的可核对分解",
    "independent_demand_data": "独立需求、量价或经营驱动交叉证据",
    "receivable_aging": "应收账龄、周转及坏账口径",
    "subsequent_collections": "期后收款及客户付款情况",
    "cfo_reconciliation": "税前或净利润至经营现金流的对应调整表",
    "cash_capex_definition": "现金购建支出的定义、非现金项目及用途约束",
    "recurring_cashflows": "经常性现金流与后续资金需求证据",
    "debt_maturities": "债务到期结构与需偿付金额",
    "interest_and_covenants": "利息支出、融资契约及限制条件",
    "available_credit": "实际可提用授信与融资承诺条件",
    "restricted_cash": "受限现金及资金可用范围",
    "application_revenue": "应用收入披露及对应期间、分类口径",
    "application_profit_cashflow": "应用盈利、成本或现金流贡献及分配口径",
    "question_specific_evidence": "与本题具体判断相匹配的可核对选段、事实及口径",
}
_TOPIC_GAPS = {
    "margin": {"margin_factors", "causal_confirmation"},
    "cashflow": {"collection_quality", "cfo_bridge", "post_capex_scope", "cash_sustainability"},
    "debt": {"debt_service", "liquidity_access"},
    "business": {"application_contribution"},
    "general": {"open_question"},
}
_GAP_NEEDS = {
    "margin_factors": {"price_volume_cost_bridge"},
    "causal_confirmation": {"independent_demand_data", "price_volume_cost_bridge"},
    "collection_quality": {"receivable_aging", "subsequent_collections"},
    "cfo_bridge": {"cfo_reconciliation"},
    "post_capex_scope": {"cash_capex_definition"},
    "cash_sustainability": {"recurring_cashflows"},
    "debt_service": {"debt_maturities", "interest_and_covenants"},
    "liquidity_access": {"available_credit", "restricted_cash"},
    "application_contribution": {"application_revenue", "application_profit_cashflow"},
    "open_question": {"question_specific_evidence"},
}
_TOPIC_METRICS = {
    "margin": {"gross_margin", "net_margin", "revenue_growth_yoy"},
    "cashflow": {"fcf_proxy"},
    "debt": {"liabilities_to_assets"},
    "business": set(),
    "general": set(),
}

# Facets are required only when the question asks about them. They are not a
# synthetic claim that a full filing lacks disclosure. Deliberately conservative
# lexical coverage supplements, but cannot prove, model interpretation quality.
_FACET_QUESTIONS = {
    "margin_factors": re.compile(
        r"毛利.*(?:驱动|因素|贡献|归因)|(?:驱动|因素|贡献|归因).*毛利|margin.*(?:driver|factor|contribution)",
        re.I,
    ),
    "causal_confirmation": re.compile(r"因果|独立.*(?:验证|核实)|causal|independent.*verif", re.I),
    "collection_quality": re.compile(
        r"回款(?:质量|能力)|收款质量|collection quality|quality of collections", re.I
    ),
    "cfo_bridge": re.compile(r"(?:利润.*现金流|现金流.*利润)|profit.*cash.?flow|cash.?flow.*profit", re.I),
    "post_capex_scope": re.compile(
        r"(?:资本开支|购建支出)后|现金(?:流)?代理|FCF|FCFF|post.?capex|after.*capex", re.I
    ),
    "cash_sustainability": re.compile(
        r"(?:现金|回款).*(?:持续|未来)|(?:持续|未来).*(?:现金|回款)|sustainab.*cash|cash.*sustainab", re.I
    ),
    "debt_service": re.compile(r"偿债|债务到期|debt service|debt maturit|solvency", re.I),
    "liquidity_access": re.compile(
        r"资金可用|现金可用|融资可用|授信|流动性|liquidity|available (?:cash|credit)", re.I
    ),
    "application_contribution": re.compile(r"应用|application|产品贡献|product contribution", re.I),
}
_FACET_OBSERVATIONS = {
    **_FACET_QUESTIONS,
    "margin_factors": re.compile(
        r"毛利.*(?:因素|贡献|分解)|(?:因素|贡献|分解).*毛利|margin.*(?:factor|contribution|bridge)", re.I
    ),
    "collection_quality": re.compile(
        r"回款质量|收款质量|应收账龄|期后收款|collection quality|receivable aging|subsequent collections",
        re.I,
    ),
    "cfo_bridge": re.compile(
        r"利润.*(?:经营现金流|CFO)|(?:经营现金流|CFO).*利润|profit.*cash.?flow|cash.?flow.*profit", re.I
    ),
    "post_capex_scope": re.compile(r"现金(?:流)?代理|FCF|FCFF|(?:资本开支|购建支出)后|post.?capex", re.I),
    "application_contribution": re.compile(
        r"应用.*(?:收入|盈利|利润|现金)|(?:收入|盈利|利润|现金).*应用|application.*(?:revenue|profit|cash)",
        re.I,
    ),
}


def question_facets(question: str) -> list[str]:
    topics = question_topics(question)
    if topics == ["general"]:
        return ["open_question"]
    allowed = set().union(*(_TOPIC_GAPS[t] for t in topics))
    return [g for g, pattern in _FACET_QUESTIONS.items() if g in allowed and pattern.search(question)]


def _covered_facets(sections: list[dict], observations: list[dict]) -> set[str]:
    covered = set()
    for section in sections:
        covered.update(section["cannot_determine"])
        for index in section["observation_indices"]:
            item = observations[index - 1]
            for facet in _TOPIC_GAPS[section["topic"]]:
                pattern = _FACET_OBSERVATIONS.get(facet)
                # Merely mentioning a generic CFO/profit quote is insufficient
                # for a distinct collection-quality or cash-proxy question.
                if pattern and pattern.search(item["quote"]) and pattern.search(item["explanation"]):
                    covered.add(facet)
    return covered


def question_topics(question: str) -> list[str]:
    """An explicit small catalog, not general natural-language understanding."""
    if not isinstance(question, str) or not question.strip() or len(question) > 4_000:
        return ["general"]
    return [topic for topic, pattern in _PATTERNS.items() if pattern.search(question)] or ["general"]


def question_answer_instructions(question: str) -> dict[str, Any]:
    """Bounded prompt data. Does not copy question text or source materials."""
    topics = question_topics(question)
    gaps = set().union(*(_TOPIC_GAPS[t] for t in topics)) if topics else set()
    needs = set().union(*(_GAP_NEEDS[g] for g in gaps)) if gaps else set()
    return {
        "version": QUESTION_ANSWER_VERSION,
        "requested_topics": topics,
        "required_facets": question_facets(question),
        "facet_topics": {g: t for t in topics for g in _TOPIC_GAPS[t]},
        "max_sections": 3,
        "max_observation_indices_per_section": 2,
        "topic_labels": {t: _LABELS[t] for t in topics},
        "gap_codes": {g: _GAP_LABELS[g] for g in sorted(gaps)},
        "evidence_need_codes": {n: _NEED_LABELS[n] for n in sorted(needs)},
        "gap_to_evidence_need": {g: sorted(_GAP_NEEDS[g]) for g in sorted(gaps)},
        "instructions": (
            "Return question_answer.sections for up to three requested topics. Use one-based "
            "indices into your own observations, at most two per section. Reuse concise supported "
            "observations; do not add free text or financial numbers here. Select cannot_determine codes for "
            "unresolved judgments and matching needed_evidence codes. A gap is a question still "
            "open in this answer, NOT a claim that the company or full filing lacks disclosure. "
            "When evidence is insufficient, a section may have no observation indices and explicit "
            "gaps with evidence requests. Never pretend it is a supported conclusion. Do not fill "
            "unrelated topics. Each required facet must be addressed by a selected observation "
            "whose quote AND explanation specifically discuss that facet, or by the matching "
            "cannot_determine code plus needed_evidence. Generic profit/CFO discussion does not "
            "answer collection quality or the use of a post-capex proxy. For general questions, "
            "return one general section with no observations, open_question and "
            "question_specific_evidence. This remains open, never complete. Coverage is not "
            "verification of business truth."
        ),
    }


def question_answer_example(question: str) -> dict[str, Any]:
    """Wire-format example only; never fill a missing real model response.

    The example chooses open questions to avoid inventing research conclusions.
    It is not an assessment of the supplied company or evidence. Production
    callers must require an explicit, validated model response independently.
    """
    instructions = question_answer_instructions(question)
    sections = []
    for topic in instructions["requested_topics"][:3]:
        gaps = [g for g in instructions["required_facets"] if instructions["facet_topics"][g] == topic]
        if not gaps:
            gaps = [sorted(_TOPIC_GAPS[topic])[0]]
        needs = list(dict.fromkeys(sorted(_GAP_NEEDS[g])[0] for g in gaps))
        sections.append(
            {"topic": topic, "observation_indices": [], "cannot_determine": gaps, "needed_evidence": needs}
        )
    return {"sections": sections}


def validate_question_answer_draft(
    draft: Any, question: str, observations: list[dict[str, Any]], *, require_complete: bool = False
) -> dict[str, Any] | None:
    """Validate a model mapping, after the existing observation/quotation gates."""
    if draft is None:
        return None
    try:
        value = QuestionAnswerDraft.model_validate(draft)
    except (ValidationError, TypeError):
        raise ValueError("QUESTION_ANSWER_SCHEMA_INVALID") from None
    topics = set(question_topics(question))
    seen = set()
    for section in value.sections:
        if section.topic not in topics:
            raise ValueError("QUESTION_ANSWER_TOPIC_OUT_OF_SCOPE")
        if section.topic in seen:
            raise ValueError("QUESTION_ANSWER_DUPLICATE_TOPIC")
        seen.add(section.topic)
        indices = section.observation_indices
        if len(set(indices)) != len(indices):
            raise ValueError("QUESTION_ANSWER_OBSERVATION_REFERENCE_INVALID")
        for index in indices:
            if not 1 <= index <= min(5, len(observations)):
                raise ValueError("QUESTION_ANSWER_OBSERVATION_REFERENCE_INVALID")
            item = observations[index - 1]
            if not isinstance(item, dict) or not all(
                isinstance(item.get(k), str) for k in ("quote", "explanation", "citation_id")
            ):
                raise ValueError("QUESTION_ANSWER_OBSERVATION_REFERENCE_INVALID")
            if section.topic == "general" or not _OBSERVATION_PATTERNS[section.topic].search(
                item["quote"] + item["explanation"]
            ):
                raise ValueError("QUESTION_ANSWER_OBSERVATION_TOPIC_MISMATCH")
        gaps, needs = set(section.cannot_determine), set(section.needed_evidence)
        if len(gaps) != len(section.cannot_determine) or not gaps <= _TOPIC_GAPS[section.topic]:
            raise ValueError("QUESTION_ANSWER_GAP_TOPIC_MISMATCH")
        if not indices and not gaps:
            raise ValueError("QUESTION_ANSWER_EMPTY_SECTION")
        allowed = set().union(*(_GAP_NEEDS[g] for g in gaps)) if gaps else set()
        if (
            len(needs) != len(section.needed_evidence)
            or not needs <= allowed
            or any(not needs.intersection(_GAP_NEEDS[g]) for g in gaps)
        ):
            raise ValueError("QUESTION_ANSWER_EVIDENCE_NEED_MISMATCH")
    result = value.model_dump(mode="json")
    if require_complete:
        if topics == {"general"} and seen != topics:
            raise ValueError("QUESTION_ANSWER_TOPIC_MISSING")
        # A question exceeding the deliberately bounded three-section envelope
        # remains partial; never make its contract impossible to satisfy.
        if len(topics) <= 3:
            if seen != topics:
                raise ValueError("QUESTION_ANSWER_TOPIC_MISSING")
            if set(question_facets(question)) - _covered_facets(result["sections"], observations):
                raise ValueError("QUESTION_ANSWER_FACET_MISSING")
    return result


def _financial_support(finance: dict[str, Any], topic: str) -> tuple[list[dict], int]:
    if finance.get("status") != "passed":
        return [], 0
    candidates = [
        m
        for m in finance.get("metrics", [])
        if isinstance(m, dict) and m.get("metric") in _TOPIC_METRICS[topic] and m.get("status") == "available"
    ]
    candidates.sort(key=lambda m: (str(m.get("period_end", "")), str(m.get("metric", ""))), reverse=True)
    fields = (
        "metric",
        "label",
        "status",
        "period_start",
        "period_end",
        "basis",
        "formula",
        "value",
        "unit",
        "currency",
        "input_refs",
    )
    # This is a recent-period reference view; finance retains the full table.
    return [{k: deepcopy(m.get(k)) for k in fields} for m in candidates[:6]], len(candidates)


def build_question_answer(
    *, question: str, finance: dict[str, Any], evidence: list[dict[str, Any]], assessment: dict[str, Any]
) -> dict[str, Any]:
    """Build a new report section only. Never updates saved/legacy reports.

    The caller must first apply validate_assessment and the existing company,
    date, permission and quotation gates. This function checks the reference
    snapshot again but does not replace those stronger business boundaries.
    """
    topics = question_topics(question)
    result: dict[str, Any] = {
        "version": QUESTION_ANSWER_VERSION,
        "origin": "model_selected_reference_mapping",
        "status": "unavailable",
        "structure_coverage": "unavailable",
        "requested_topics": topics,
        "mapped_topics": [],
        "unmapped_topics": topics,
        "requested_facets": question_facets(question),
        "covered_facets": [],
        "unmapped_facets": question_facets(question),
        "sections": [],
        "system_checks": {
            "assessment_status": assessment.get("status", "unknown"),
            "finance_status": finance.get("status", "unknown"),
            "draft_present": assessment.get("question_answer") is not None,
        },
        "limitations": [
            "覆盖状态只说明本题目录项已关联观察或明确待补，不证明语义真实、证据充分或业务验收完成。",
            "支持文字来自已通过既有门禁的模型观察；财务引用由代码从完整财务表取出，不由模型编造。",
            "待核验代码由模型选择；标签是系统说明，不是新的公司原话，也不表示完整年报缺少披露。",
            "当前目录仅识别毛利、现金流、偿债、分部问题；未知问题保持开放，不强行套用。",
        ],
    }
    if assessment.get("status") != "available":
        return result
    observations = assessment.get("observations", [])
    draft = validate_question_answer_draft(assessment.get("question_answer"), question, observations)
    if draft is None:
        result.update(status="partial", structure_coverage="partial")
        result["system_checks"]["reason"] = "MODEL_ANSWER_MAPPING_MISSING"
        return result
    by_id = {x.get("chunk_id"): x for x in evidence if isinstance(x, dict)}
    for entry in draft["sections"]:
        supported = []
        for index in entry["observation_indices"]:
            item = observations[index - 1]
            source = by_id.get(item["citation_id"])
            if not source or not item["quote"] or item["quote"] not in source.get("quote", ""):
                raise ValueError("QUESTION_ANSWER_OBSERVATION_REFERENCE_INVALID")
            supported.append(
                {
                    "observation_index": index,
                    **{k: item[k] for k in ("kind", "explanation", "citation_id", "quote")},
                }
            )
        support, count = _financial_support(finance, entry["topic"])
        result["sections"].append(
            {
                "topic": entry["topic"],
                "label": _LABELS[entry["topic"]],
                "supported_conclusions": supported,
                "cannot_determine": [{"code": g, "label": _GAP_LABELS[g]} for g in entry["cannot_determine"]],
                "needed_evidence": [{"code": n, "label": _NEED_LABELS[n]} for n in entry["needed_evidence"]],
                "financial_support": support,
                "financial_support_total": count,
                "financial_support_view": "latest_periods_max_six_full_table_in_finance",
            }
        )
    mapped = [s["topic"] for s in result["sections"]]
    missing = [t for t in topics if t not in mapped]
    limited = any(s["cannot_determine"] for s in result["sections"])
    covered = _covered_facets(draft["sections"], observations)
    missing_facets = [f for f in result["requested_facets"] if f not in covered]
    partial = bool(missing or missing_facets)
    result.update(
        mapped_topics=mapped,
        unmapped_topics=missing,
        covered_facets=[f for f in result["requested_facets"] if f in covered],
        unmapped_facets=missing_facets,
        status="partial" if partial else "evidence_limited" if limited else "available",
        structure_coverage="partial" if partial else "full",
    )
    if topics == ["general"]:
        result.update(status="open", structure_coverage="open")
    return result
