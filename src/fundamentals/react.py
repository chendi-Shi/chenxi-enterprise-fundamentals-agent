"""Observable action policy, not model chain-of-thought or financial reasoning.

Only code-owned outcomes and quote-verified citation identifiers return to the
planner. The action catalogue changes a query, never authorization or arithmetic.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

REACT_VERSION = "react-v1"
ResearchTopic = Literal["business", "margin", "cashflow", "debt", "industry", "valuation"]
QueryProfile = Literal["base", "followup"]
ReasonCode = Literal[
    "REQUIRED_TOPIC",
    "EMPTY_RESULT_FOLLOWUP",
    "TRANSIENT_FAILURE_FOLLOWUP",
    "COVERAGE_ATTEMPTED",
    "BUDGET_EXHAUSTED",
    "NO_ALLOWED_ACTION",
    "PERMISSION_DENIED",
    "HARD_GATE_BLOCKED",
    "PLANNER_LIMIT",
    "NO_DOCUMENTS",
    "PLAN_REJECTED",
]
ObservationStatus = Literal[
    "success",
    "empty",
    "transient_failure",
    "permanent_failure",
    "permission_denied",
    "invalid_evidence",
    "invalid_plan",
]

# Narrow, deterministic alternative vocabulary. A follow-up is permitted only
# after an empty/transient observation and never repeats the base query.
FOLLOWUP_QUERIES = {
    "business": "经营 分部 服务 渠道 交付 bookings backlog segment service channel shipment",
    "margin": "售价 单价 组合 良率 折旧 utilization yield depreciation pricing profitability",
    "cashflow": "收现 付款 账期 周转 现金转换 working capital payment terms cash conversion collections",
    "debt": "借款 到期 利息 现金储备 refinancing borrowings interest coverage cash reserves",
    "industry": "景气 周期 替代 技术迭代 资本投入 market cycle substitution technology investment",
    "valuation": "市值 企业价值 净负债 终值 earnings yield enterprise value terminal value net debt",
}
SAFE_ERROR_CODES = frozenset(
    {
        "UNKNOWN_TOOL",
        "PERMISSION_DENIED",
        "DOCUMENT_ACCESS_DENIED",
        "TENANT_CONTEXT_MISMATCH",
        "INVALID_TOOL_ARGUMENTS",
        "TOOL_TIMEOUT",
        "TOOL_EXECUTION_FAILED",
        "INVALID_TOOL_OUTPUT",
        "TOOL_OUTPUT_LIMIT_EXCEEDED",
        "AUDIT_START_FAILED",
        "AUDIT_FINALIZE_FAILED",
        "AUDIT_RETRY_FAILED",
        "RETRIEVAL_CHUNK_LIMIT_EXCEEDED",
        "CITATION_REJECTED",
        "PLAN_REJECTED",
        "HARNESS_ACTION_BUDGET_EXCEEDED",
        "HARNESS_ATTEMPT_BUDGET_EXCEEDED",
        "HARNESS_DEADLINE_EXCEEDED",
    }
)


class ReactAction(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    id: str = Field(pattern=r"^r[0-2]-(research|plan|stop)-[0-9]+$")
    kind: Literal["retrieve", "replan", "stop"]
    topic: ResearchTopic | None = None
    query_profile: QueryProfile | None = None
    reason_code: ReasonCode


class ReactObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    action_id: str = Field(pattern=r"^r[0-2]-(research|plan|stop)-[0-9]+$")
    topic: ResearchTopic | None = None
    query_profile: QueryProfile | None = None
    status: ObservationStatus
    error_code: str | None = Field(default=None, max_length=80)
    result_count: int = Field(default=0, ge=0, le=5)
    evidence_ids: list[str] = Field(default_factory=list, max_length=5)
    attempts: int = Field(default=0, ge=0, le=3)


def observations_for_revision(raw: list[dict[str, Any]], revision: int) -> list[dict[str, Any]]:
    if not isinstance(raw, list) or len(raw) > 27:
        raise ValueError("ReAct observations exceed the revision bound")
    observations = [ReactObservation.model_validate(item) for item in raw]
    selected = [item for item in observations if item.action_id.startswith(f"r{revision}-")]
    if len(selected) > 9:
        raise ValueError("ReAct observation count exceeds the execution bound")
    for item in selected:
        if item.error_code is not None and item.error_code not in SAFE_ERROR_CODES:
            raise ValueError("Observation contains an unsupported error code")
        if any(
            len(identifier) != 64 or any(c not in "0123456789abcdef" for c in identifier)
            for identifier in item.evidence_ids
        ):
            raise ValueError("Observations require verified citation identifiers")
        if item.status != "success" and (item.evidence_ids or item.result_count):
            raise ValueError("Unverified observations cannot claim evidence")
        if item.status == "success" and item.result_count != len(item.evidence_ids):
            raise ValueError("Observation evidence count does not match its identifiers")
    return [item.model_dump(mode="json") for item in selected]


def planner_context(
    required: list[str],
    observations: list[dict[str, Any]],
    remaining: int,
    revision: int,
    *,
    priority_topics: list[str] | None = None,
) -> dict[str, Any]:
    if not required or len(required) > 6 or not set(required) <= set(FOLLOWUP_QUERIES):
        raise ValueError("Invalid code-owned required topics")
    if type(remaining) is not int or not 0 <= remaining <= 6:
        raise ValueError("Invalid research budget")
    if type(revision) is not int or not 0 <= revision <= 2:
        raise ValueError("Invalid revision")
    if priority_topics is not None and (
        not isinstance(priority_topics, list) or not set(priority_topics) <= set(required)
    ):
        raise ValueError("Invalid topic priority")
    observed = observations_for_revision(observations, revision)
    attempted = {item["topic"] for item in observed if item["topic"] is not None}
    missing = [topic for topic in required if topic not in attempted]
    hard_stop = next(
        (item for item in observed if item["status"] in {"permission_denied", "invalid_evidence"}), None
    )
    allowed: list[dict[str, str]] = []
    if remaining and hard_stop is None:
        for topic in missing:
            if priority_topics is None or topic in priority_topics:
                allowed.append({"topic": topic, "query_profile": "base", "reason_code": "REQUIRED_TOPIC"})
        # Reserve one call for EVERY still-unattempted required topic, including
        # ones which the evidence-first arm has not prioritized yet.
        if remaining > len(missing):
            for topic in required:
                history = [item for item in observed if item["topic"] == topic]
                if len(history) == 1 and history[0]["query_profile"] == "base":
                    status = history[0]["status"]
                    if status in {"empty", "transient_failure"}:
                        allowed.insert(
                            0,
                            {
                                "topic": topic,
                                "query_profile": "followup",
                                "reason_code": "EMPTY_RESULT_FOLLOWUP"
                                if status == "empty"
                                else "TRANSIENT_FAILURE_FOLLOWUP",
                            },
                        )
    stop = (
        "PERMISSION_DENIED"
        if hard_stop and hard_stop["status"] == "permission_denied"
        else "HARD_GATE_BLOCKED"
        if hard_stop
        else "BUDGET_EXHAUSTED"
        if not remaining
        else "COVERAGE_ATTEMPTED"
        if not allowed and not missing
        else "NO_ALLOWED_ACTION"
        if not allowed
        else None
    )
    return {
        "version": REACT_VERSION,
        "revision": revision,
        "priority_topics": priority_topics,
        "required_topics": required,
        "remaining_research_calls": remaining,
        "observations": observed,
        "allowed_actions": allowed,
        "stop_reason": stop,
        "observation_meaning": "Code-owned tool outcomes; exact citations do not establish factual truth.",
    }


def validate_context(raw: dict[str, Any]) -> dict[str, Any]:
    """Reject arbitrary tool text/keys before constructing a provider prompt."""
    if not isinstance(raw, dict):
        raise ValueError("ReAct planner context must be code-owned JSON")  # noqa: TRY004 - protocol rejection.
    expected = planner_context(
        raw["required_topics"],
        raw["observations"],
        raw["remaining_research_calls"],
        raw["revision"],
        priority_topics=raw["priority_topics"],
    )
    if raw != expected:
        raise ValueError("ReAct context differs from its code-owned protocol")
    return expected


def validate_choice(context: dict[str, Any], topic: str, profile: str, reason: str | None) -> str:
    if topic == "STOP":
        expected = context["stop_reason"]
        if not expected or reason not in {None, expected}:
            raise ValueError("Premature or contradictory ReAct stop")
        return expected
    matches = [
        item
        for item in context["allowed_actions"]
        if item["topic"] == topic and item["query_profile"] == profile
    ]
    if not matches or reason not in {None, matches[0]["reason_code"]}:
        raise ValueError("Action does not follow the verified observation policy")
    return matches[0]["reason_code"]


def make_observation(action: dict, result: dict, verified: list[dict], gate_passed: bool) -> dict:
    action = ReactAction.model_validate(action)
    status = result.get("status")
    error = result.get("error_code")
    error = error if error in SAFE_ERROR_CODES else "TOOL_EXECUTION_FAILED" if error else None
    ids: list[str] = []
    if status == "permission_denied":
        outcome = "permission_denied"
    elif not gate_passed:
        outcome, error = "invalid_evidence", "CITATION_REJECTED"
    elif status == "success":
        ids = list(dict.fromkeys(item["chunk_id"] for item in verified))
        outcome = "success" if ids else "empty"
    elif status in {"timeout", "transient_failure"} and result.get("retryable"):
        outcome = "transient_failure"
    else:
        outcome = "permanent_failure"
    return ReactObservation(
        action_id=action.id,
        topic=action.topic,
        query_profile=action.query_profile,
        status=outcome,
        error_code=error,
        result_count=len(ids),
        evidence_ids=ids,
        attempts=result.get("attempts", 0),
    ).model_dump(mode="json")


def report_summary(state: dict, required: list[str]) -> dict:
    observations = observations_for_revision(state.get("react_observations", []), state["revision"])
    observed = {item["action_id"]: item for item in observations}
    actions = [
        ReactAction.model_validate(item).model_dump(mode="json")
        for item in state.get("react_actions", [])
        if item["id"].startswith(f"r{state['revision']}-")
    ]
    attempted = {item["topic"] for item in observations if item["topic"] is not None}
    supported = {item["topic"] for item in observations if item["status"] == "success"}
    return {
        "version": REACT_VERSION,
        "stop_reason": state.get("react_stop_reason"),
        "steps": [{"action": action, "observation": observed.get(action["id"])} for action in actions],
        "coverage": {
            "required_topics": required,
            "attempted_topics": [topic for topic in required if topic in attempted],
            "evidence_topics": [topic for topic in required if topic in supported],
            "unresolved_topics": [topic for topic in required if topic not in supported],
        },
        "limits": {"research_calls": 6, "replans": 2, "followups_per_topic": 1},
    }
