"""Python LangGraph orchestration over an identity-bound, typed tool registry.

The graph stores snapshots and gate outcomes, not model-generated arithmetic.
The caller supplies a durable checkpointer and authenticated Principal. A model
cannot alter identity, company, analysis date, source snapshots or tool policy.
"""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import replace
from datetime import date
from typing import Any, Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .assessment_state import report_assessment_summary
from .assessor import ASSESSMENT_POLICY_VERSION, RuleAssessor, _PublicAssessment, validate_assessment
from .context import ContextBudgetError, ContextPrivacyError, build_context
from .finance import DCFInputs, FinancialDataset, analyze_financials
from .harness import ExecutionHarness
from .model_usage import summarize_usage, track_node_usage
from .planner import (
    QUERY_CATALOG,
    PlannerDecision,
    RulePlanner,
    _template,
    planning_candidates,
    required_topics,
)
from .question_answer import build_question_answer
from .react import (
    FOLLOWUP_QUERIES,
    REACT_VERSION,
    ReactAction,
    ReactObservation,
    make_observation,
    planner_context,
    report_summary,
    validate_choice,
)
from .retrieval import (
    MAX_CANDIDATE_CHUNKS,
    DocumentError,
    RetrievalLimitError,
    SourceDocument,
    document_digest,
    lexical_topic_support,
    resolve_document_versions,
    retrieve,
    validate_evidence,
    validate_retrieval_budget,
)
from .storage import checkpoint_scope
from .strategies import STRATEGY_VERSION, Strategy
from .tools import (
    PermanentToolError,
    Principal,
    ToolCall,
    ToolContext,
    ToolPermissionError,
    ToolRegistry,
    ToolSpec,
)

MAX_RESEARCH_CALLS = 6
MAX_REPLANS = 2
MAX_REVISIONS = 2
MODEL_TIMEOUT_SECONDS = 70


class _AssessmentFailurePayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    assessment: _PublicAssessment

    @model_validator(mode="after")
    def failed_only(self):
        if self.assessment.status != "failed" or self.assessment.observations:
            raise ValueError("Only a failed assessment without observations may accompany this error")
        return self


class ResearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    company_id: str = Field(min_length=1, max_length=80)
    question: str = Field(min_length=4, max_length=2_000)
    as_of: date
    dataset: FinancialDataset
    documents: list[dict[str, Any]] = Field(default_factory=list, max_length=20)
    dcf: DCFInputs | None = None
    strategy: Strategy = "baseline"


class ReviewDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=0, le=MAX_REVISIONS, strict=True)
    decision: Literal["approve", "revise", "reject"]
    feedback: str = Field(default="", max_length=2_000)
    dcf: DCFInputs | None = None

    @model_validator(mode="after")
    def dcf_only_on_revision(self):
        if self.dcf is not None and self.decision != "revise":
            raise ValueError("DCF changes require a revision before approval")
        return self


class FinancialOutput(BaseModel):
    """Execution boundary contract; values still originate in the math engine."""

    model_config = ConfigDict(extra="forbid")
    status: Literal["passed", "blocked"]
    company_id: str
    company_name: str
    as_of: str
    synthetic: bool
    reporting_currency: str
    metrics: list[dict[str, Any]]
    warnings: list[str]
    conflicts: list[dict[str, Any]]
    anomalies: list[dict[str, Any]]
    valuation: dict[str, Any]
    sources: list[dict[str, Any]]
    coverage: dict[str, int]


class EmptyArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FinanceArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # This is the human-reviewed override. Model plans never pass finance args.
    dcf: dict[str, Any] | None = None


class RetrievalArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    topic: Literal["business", "margin", "cashflow", "debt", "industry", "valuation"]
    limit: int = Field(default=3, ge=1, le=5, strict=True)
    query_profile: Literal["base", "followup"] = "base"
    document_types: (
        list[Literal["annual_report", "quarter_report", "transcript", "research_note", "other"]] | None
    ) = Field(default=None, min_length=1, max_length=5)


class ResearchState(TypedDict, total=False):
    react_version: str
    react_actions: list[dict[str, Any]]
    react_observations: list[dict[str, Any]]
    react_pending_result: dict[str, Any]
    react_pending_action: dict[str, Any]
    react_stop_reason: str | None
    harness: dict[str, Any]
    model_usage_events: list[dict[str, Any]]
    strategy_version: str
    request: dict[str, Any]
    request_hash: str
    scope_hash: str
    finance: dict[str, Any]
    documents: list[dict[str, Any]]
    evidence: list[dict[str, Any]]
    pending_evidence: list[dict[str, Any]]
    assessment: dict[str, Any]
    gaps: list[str]
    trace: list[dict[str, Any]]
    tool_results: list[dict[str, Any]]
    seen_topics: list[str]
    decision: dict[str, Any]
    calls: int
    replans: int
    revision: int
    feedback: str
    dcf_override: dict[str, Any] | None
    blocked: bool
    stop: bool
    documents_available: bool
    document_conflicts: list[dict[str, Any]]
    document_provenance: dict[str, Any]
    context_summary: dict[str, Any]
    planning_feedback: str
    report: dict[str, Any]
    review_action: str
    outcome: str


def _request(context: ToolContext) -> ResearchRequest:
    return ResearchRequest.model_validate(context.resources["request"])


def _assessment_packet(request: ResearchRequest, context: ToolContext):
    bases = {
        record.basis
        for record in request.dataset.records
        if record.basis != "instant"
        and record.scope == "consolidated"
        and record.available_at <= request.as_of
        and record.period_end <= request.as_of
    }
    basis = next(iter(bases)) if len(bases) == 1 else "mixed" if bases else "instant"
    assumptions = context.resources.get("dcf_override") or (
        request.dcf.model_dump(mode="json") if request.dcf else None
    )
    return build_context(
        question=request.question,
        company_id=request.company_id,
        as_of=request.as_of,
        scope="consolidated",
        basis=basis,
        assumptions=assumptions,
        feedback=str(context.resources.get("feedback", "")),
        evidence=context.resources.get("evidence", []),
        history=context.resources.get("history", []),
        unresolved_conflicts=context.resources.get("document_conflicts", []),
    )


def _context_summary(packet):
    return {
        "estimated_tokens": packet.estimated_tokens,
        "dropped_evidence_ids": packet.dropped_evidence_ids,
        "original_references": packet.original_references,
        "summary": packet.summary,
        "requires_more_evidence": packet.requires_more_evidence,
    }


def default_registry(*, assessor: Any | None = None, require_audit: bool = False) -> ToolRegistry:
    """Register the only execution capabilities used by this research graph."""
    assessor = assessor or RuleAssessor()

    async def compute(args: FinanceArgs, _principal: Principal, context: ToolContext):
        request = _request(context)
        if request.company_id != request.dataset.company_id:
            raise PermanentToolError("COMPANY_DATASET_MISMATCH")
        dcf = DCFInputs.model_validate(args.dcf) if args.dcf is not None else request.dcf
        result = await asyncio.to_thread(analyze_financials, request.dataset, request.as_of, dcf)
        return {"finance": result, "request_hash": document_digest(context.resources["request"])}

    async def load(_args: EmptyArgs, principal: Principal, context: ToolContext):
        request = _request(context)
        documents, excluded = [], 0
        total_chars = 0
        for resource in request.documents:
            if resource.get("tenant", principal.tenant) != principal.tenant:
                raise ToolPermissionError("DOCUMENT_ACCESS_DENIED")
            if not isinstance(resource.get("id"), str) or not isinstance(resource.get("payload"), dict):
                raise PermanentToolError("DOCUMENT_RESOURCE_INVALID")
            payload = resource["payload"]
            if document_digest(payload) != resource.get("content_hash"):
                raise PermanentToolError("DOCUMENT_HASH_MISMATCH")
            document = SourceDocument.model_validate(payload)
            if document.company_id != request.company_id:
                raise PermanentToolError("DOCUMENT_COMPANY_MISMATCH")
            if document.available_at > request.as_of:
                excluded += 1
                continue
            total_chars += len(document.text)
            if total_chars > 5_000_000:
                raise PermanentToolError("CORPUS_SIZE_LIMIT")
            documents.append(resource)
        resolution = resolve_document_versions(request.documents, request.company_id, request.as_of)
        retrieval_error_code = None
        try:
            await asyncio.to_thread(
                validate_retrieval_budget, request.documents, request.company_id, request.as_of
            )
        except RetrievalLimitError as exc:
            # Preserve the complete version/conflict result. A resource limit
            # is a core research blocker, not an optional-document failure.
            retrieval_error_code = exc.error_code
        return {
            "documents": documents,
            "excluded_future_documents": excluded,
            "document_conflicts": resolution["conflicts"],
            "retrieval_error_code": retrieval_error_code,
            "document_provenance": {
                "active_document_ids": [r["id"] for r in resolution["active_documents"]],
                "archived_document_ids": [r["id"] for r in resolution["archived_documents"]],
                "excluded_future_ids": resolution["excluded_future_ids"],
            },
        }

    async def search(args: RetrievalArgs, _principal: Principal, context: ToolContext):
        request = _request(context)
        try:
            hits = await asyncio.to_thread(
                retrieve,
                context.resources.get("documents", []),
                request.company_id,
                request.as_of,
                (FOLLOWUP_QUERIES if args.query_profile == "followup" else QUERY_CATALOG)[args.topic],
                args.limit,
                document_types=args.document_types,
                diversify_sources=request.strategy == "evidence_first",
            )
        except RetrievalLimitError as exc:
            raise PermanentToolError(exc.error_code) from exc
        return {"evidence": hits}

    async def gate(_args: EmptyArgs, _principal: Principal, context: ToolContext):
        request = _request(context)
        try:
            errors = await asyncio.to_thread(
                validate_evidence,
                context.resources.get("candidate_evidence", []),
                context.resources.get("documents", []),
                request.company_id,
                request.as_of,
            )
        except RetrievalLimitError as exc:
            raise PermanentToolError(exc.error_code) from exc
        return {"passed": not errors, "errors": errors}

    async def assess(_args: EmptyArgs, _principal: Principal, context: ToolContext):
        request = _request(context)
        feedback = str(context.resources.get("feedback", ""))
        question = request.question + "\n研究员反馈：" + feedback
        try:
            packet = _assessment_packet(request, context)
        except ContextBudgetError as exc:
            raise PermanentToolError("CONTEXT_PINNED_FIELDS_EXCEED_BUDGET") from exc
        except ContextPrivacyError as exc:
            raise PermanentToolError("CONTEXT_PRIVATE_FIELDS_REJECTED") from exc
        assessment = await asyncio.to_thread(
            assessor.assess, context.resources.get("evidence", []), question, context_packet=packet
        )
        try:
            assessment = validate_assessment(
                assessment, context.resources.get("evidence", []), packet, question=request.question
            )
        except ValueError as exc:
            raise PermanentToolError("ASSESSMENT_OUTPUT_INVALID") from exc
        if assessment["status"] == "failed":
            raise PermanentToolError("ASSESSMENT_FAILED", data={"assessment": assessment})
        return {"assessment": assessment, "context_summary": _context_summary(packet)}

    return ToolRegistry(
        [
            ToolSpec(
                name="compute_financials",
                handler=compute,
                permission="financials:read",
                params_schema=FinanceArgs,
                critical=True,
            ),
            ToolSpec(
                name="load_documents", handler=load, permission="documents:read", params_schema=EmptyArgs
            ),
            ToolSpec(
                name="retrieve_documents",
                handler=search,
                permission="documents:read",
                params_schema=RetrievalArgs,
            ),
            ToolSpec(
                name="validate_evidence",
                handler=gate,
                permission="documents:read",
                params_schema=EmptyArgs,
                critical=True,
            ),
            ToolSpec(
                name="assess_evidence",
                handler=assess,
                permission="documents:read",
                params_schema=EmptyArgs,
                timeout_seconds=70,
                max_attempts=1,
                failure_output_schema=_AssessmentFailurePayload,
                failure_output_codes=frozenset({"ASSESSMENT_FAILED"}),
            ),
        ],
        max_concurrency=2,
        require_audit=require_audit,
        # Shared CPU can delay the transaction acknowledgement after a tool
        # finishes. Keep the audit mandatory, with a bounded response window.
        audit_timeout_seconds=30,
    )


def _summary(result: Any) -> dict[str, Any]:
    value = result.model_dump(mode="json")
    # Exact tool data is stored in its owning state field/checkpoint. Trace never
    # duplicates provider responses, uploaded documents or secret parameters.
    return {
        key: value[key]
        for key in ("tool", "call_id", "status", "error_code", "retryable", "attempts")
        if key in value
    }


def _empty_finance(request: dict[str, Any]) -> dict[str, Any]:
    dataset = request["dataset"]
    return {
        "status": "blocked",
        "company_id": request["company_id"],
        "company_name": dataset["company_name"],
        "as_of": request["as_of"],
        "synthetic": dataset.get("synthetic", False),
        "reporting_currency": dataset["reporting_currency"],
        "metrics": [],
        "warnings": [],
        "conflicts": [],
        "anomalies": [],
        "sources": [],
        "valuation": {
            "status": "blocked",
            "reason": "Required financial tool failed; valuation was not performed.",
        },
        "coverage": {
            "eligible_records": 0,
            "excluded_future_records": 0,
            "available_metrics": 0,
            "total_metrics": 0,
        },
    }


def build_graph(
    checkpointer: Any,
    registry: ToolRegistry | None = None,
    *,
    principal: Principal,
    context: ToolContext,
    planner: Any | None = None,
    assessor: Any | None = None,
):
    """Compile an async graph; use a stable, authorization-checked thread_id.

    ``context.resources['request']`` is the trusted server-side snapshot. Start
    with ``ainvoke({})``. Resume with Command(resume=ReviewDecision JSON). The
    principal is supplied by the gateway, never by state or model arguments.
    """
    planner = planner or RulePlanner()
    registry = registry or default_registry(assessor=assessor)
    snapshot = ResearchRequest.model_validate(context.resources["request"]).model_dump(mode="json")
    snapshot_hash = document_digest(snapshot)
    scope_hash = checkpoint_scope(principal.tenant, principal.subject, context.request_id)
    if principal.tenant != context.tenant:
        raise ValueError("Graph identity and context scope do not match")

    def assert_binding(state: ResearchState) -> None:
        if state.get("react_version") not in {None, REACT_VERSION}:
            raise ValueError("Checkpoint agent runtime version is unsupported")
        if state.get("strategy_version") != STRATEGY_VERSION:
            raise ValueError("Checkpoint snapshot strategy policy version does not match this deployment")
        if state.get("request_hash") != snapshot_hash or state.get("scope_hash") != scope_hash:
            raise ValueError("Checkpoint does not match the authenticated request snapshot")
        if state.get("react_version") == REACT_VERSION and not isinstance(state.get("harness"), dict):
            raise ValueError("ReAct checkpoint is missing its execution journal")
        if state.get("react_version") is None and state.get("harness") is not None:
            raise ValueError("Legacy checkpoint contains an unbound execution journal")

    def tool_context(state: ResearchState, **extra: Any) -> ToolContext:
        return replace(
            context,
            resources={
                **context.resources,
                "request": snapshot,
                "documents": state.get("documents", []),
                "evidence": state.get("evidence", []),
                "feedback": state.get("feedback", ""),
                "history": state.get("trace", []),
                "document_conflicts": state.get("document_conflicts", []),
                "dcf_override": state.get("dcf_override"),
                **extra,
            },
        )

    def execution(state: ResearchState, *, initial: bool = False):
        if state.get("react_version") == REACT_VERSION or initial:
            if not initial and not isinstance(state.get("harness"), dict):
                raise ValueError("ReAct checkpoint is missing its execution journal")
            return ExecutionHarness(registry, principal, tool_context(state), state=state.get("harness"))
        if state.get("harness") is not None:
            raise ValueError("Legacy checkpoint contains an unbound execution journal")
        return registry

    def executed(executor, update: dict[str, Any]) -> dict[str, Any]:
        if isinstance(executor, ExecutionHarness):
            journal = executor.export_state()
            update["harness"] = journal
            if journal["blocked"]:
                reason = (
                    "PERMISSION_DENIED"
                    if journal["stop_code"] in {"PERMISSION_DENIED", "DOCUMENT_ACCESS_DENIED"}
                    else "HARD_GATE_BLOCKED"
                )
                update.update(blocked=True, stop=True, react_stop_reason=reason)
        return update

    def stopped(state: ResearchState, reason: str) -> dict[str, Any]:
        if state.get("react_version") != REACT_VERSION:
            return {"stop": True}
        action = ReactAction(
            id=f"r{state['revision']}-stop-{state['calls']}", kind="stop", reason_code=reason
        ).model_dump(mode="json")
        actions = [item for item in state.get("react_actions", []) if item["id"] != action["id"]]
        return {"stop": True, "react_stop_reason": reason, "react_actions": actions + [action]}

    async def load_data(state: ResearchState):
        if state.get("react_version") not in {None, REACT_VERSION}:
            raise ValueError("Checkpoint agent runtime version is unsupported")
        if state and state.get("strategy_version") != STRATEGY_VERSION:
            raise ValueError("Checkpoint snapshot strategy policy version does not match this deployment")
        if state and state.get("scope_hash") != scope_hash:
            raise ValueError("Checkpoint snapshot belongs to a different private conversation scope")
        if state.get("request") is not None:
            supplied = ResearchRequest.model_validate(state["request"]).model_dump(mode="json")
            if document_digest(supplied) != snapshot_hash:
                raise ValueError("Request snapshot cannot be changed through graph state")
        if state.get("request_hash", snapshot_hash) != snapshot_hash:
            raise ValueError("Checkpoint does not match the authorized request snapshot")
        revision = state.get("revision", 0)
        args = {"dcf": state.get("dcf_override")}
        executor = execution(state, initial=not state)
        batch = await executor.execute_batch(
            [
                ToolCall(id=f"r{revision}-financials", name="compute_financials", args=args, required=True),
                ToolCall(id=f"r{revision}-documents", name="load_documents", args={}, required=False),
            ],
            principal,
            tool_context(state),
        )
        financial = batch.results[f"r{revision}-financials"]
        document = batch.results[f"r{revision}-documents"]
        finance = _empty_finance(snapshot)
        gaps: list[str] = []
        blocked = financial.status != "success"
        if financial.status == "success":
            value = financial.data
            if (
                not isinstance(value, dict)
                or value.get("request_hash") != snapshot_hash
                or not isinstance(value.get("finance"), dict)
                or value["finance"].get("company_id") != snapshot["company_id"]
                or value["finance"].get("as_of") != snapshot["as_of"]
            ):
                blocked = True
                gaps.append("财务输出未通过公司、分析日期或快照绑定门禁。")
            else:
                try:
                    finance = FinancialOutput.model_validate(value["finance"]).model_dump(mode="json")
                    blocked = (
                        finance["status"] == "blocked" or finance["valuation"].get("status") == "blocked"
                    )
                except ValidationError:
                    blocked = True
                    gaps.append("财务工具输出不满足完整报告契约，已阻断派生结论。")
        else:
            gaps.append(f"核心财务工具失败：{financial.status}/{financial.error_code}；估值分支已阻断。")
        documents: list[dict[str, Any]] = []
        document_conflicts: list[dict[str, Any]] = []
        document_provenance: dict[str, Any] = {}
        documents_available = document.status == "success"
        if documents_available:
            try:
                if not isinstance(document.data, dict) or not isinstance(
                    document.data.get("documents"), list
                ):
                    raise TypeError("invalid_document_envelope")
                expected_documents = []
                for resource in snapshot["documents"]:
                    if resource.get("tenant", principal.tenant) != principal.tenant:
                        raise ValueError("source_access_mismatch")
                    source = SourceDocument.model_validate(resource["payload"])
                    if source.company_id != snapshot["company_id"]:
                        raise ValueError("source_company_mismatch")
                    if source.available_at <= date.fromisoformat(snapshot["as_of"]):
                        expected_documents.append(resource)
                documents = document.data["documents"]
                if document_digest({"documents": documents}) != document_digest(
                    {"documents": expected_documents}
                ):
                    raise ValueError("source_snapshot_mismatch")
                # Resolution is verified against the original request, never a
                # filtered/custom loader's unsupported conflict assertion.
                resolution = resolve_document_versions(
                    snapshot["documents"], snapshot["company_id"], date.fromisoformat(snapshot["as_of"])
                )
                document_conflicts = resolution["conflicts"]
                document_provenance = {
                    "active_document_ids": [r["id"] for r in resolution["active_documents"]],
                    "archived_document_ids": [r["id"] for r in resolution["archived_documents"]],
                    "excluded_future_ids": resolution["excluded_future_ids"],
                }
                if document_conflicts:
                    blocked = True
                    gaps.append("资料版本或替代关系存在未解决的结构性冲突；未选择任意版本形成结论。")
                try:
                    # Recheck the immutable snapshot even if a custom loader
                    # omits or forges its resource-budget flag.
                    await asyncio.to_thread(
                        validate_retrieval_budget,
                        snapshot["documents"],
                        snapshot["company_id"],
                        date.fromisoformat(snapshot["as_of"]),
                    )
                except RetrievalLimitError as exc:
                    blocked, documents_available = True, False
                    gaps.append(
                        f"资料检索门禁阻断：{exc.error_code}。有效资料合计超过 "
                        f"{MAX_CANDIDATE_CHUNKS} 个原文块；未截断资料或遗漏后续版本，"
                        "已在模型规划前停止。财务结果与完整来源快照保留；"
                        "请明确缩小研究资料范围后新建任务。"
                    )
            except (ValueError, TypeError, KeyError, DocumentError):
                documents, documents_available, blocked = [], False, True
                gaps.append("资料工具输出未通过授权原始快照绑定，已阻断结论。")
        else:
            gaps.append(f"可选资料分支失败：{document.status}/{document.error_code}；保留已完成财务结果。")
        if documents_available and not documents:
            gaps.append("截至分析日没有可用的授权公司资料；不生成来源选段解释。")
        update = {
            "request": snapshot,
            "strategy_version": STRATEGY_VERSION,
            "request_hash": snapshot_hash,
            "scope_hash": scope_hash,
            "finance": finance,
            "documents": documents,
            "documents_available": documents_available and bool(documents),
            "document_conflicts": document_conflicts,
            "document_provenance": document_provenance,
            "evidence": [],
            "pending_evidence": [],
            "gaps": gaps,
            "seen_topics": [],
            "calls": 0,
            "replans": 0,
            "revision": revision,
            "feedback": state.get("feedback", ""),
            "planning_feedback": "",
            "context_summary": {},
            "blocked": blocked,
            "stop": False,
            "assessment": {
                "status": "unavailable",
                "observations": [],
                "limitations": ["尚未执行定性解读。"],
            },
            "tool_results": state.get("tool_results", []) + [_summary(financial), _summary(document)],
            "trace": state.get("trace", [])
            + [
                {
                    "step": "load_data",
                    "status": "blocked" if blocked else batch.status,
                    "detail": "并行调用核心财务工具与可选资料工具；权限、参数与错误分类均经过工具注册表。",
                }
            ],
        }
        if not state or state.get("react_version") == REACT_VERSION:
            update.update(
                react_version=REACT_VERSION,
                react_actions=state.get("react_actions", []),
                react_observations=state.get("react_observations", []),
                react_pending_result={},
                react_pending_action={},
                react_stop_reason=None,
            )
        return executed(executor, update)

    async def plan(state: ResearchState):
        assert_binding(state)
        if state["calls"] >= MAX_RESEARCH_CALLS:
            return stopped(state, "BUDGET_EXHAUSTED")
        executor = execution(state)
        react = state.get("react_version") == REACT_VERSION
        kwargs = {
            "question": snapshot["question"],
            "company_id": snapshot["company_id"],
            "anomalies": state["finance"].get("anomalies", []),
            "seen_topics": state["seen_topics"],
            "feedback": state.get("feedback", "") + ("" if react else state.get("planning_feedback", "")),
            "max_calls_remaining": MAX_RESEARCH_CALLS - state["calls"],
        }
        required = required_topics(
            snapshot["question"], state["finance"].get("anomalies", []), state.get("feedback", "")
        )
        support = None
        if snapshot["strategy"] == "evidence_first":
            support = lexical_topic_support(
                state["evidence"], {topic: QUERY_CATALOG[topic] for topic in required}
            )
            kwargs["lexical_support"] = support
        policy = None
        if react:
            policy = planner_context(
                required,
                state.get("react_observations", []),
                MAX_RESEARCH_CALLS - state["calls"],
                state["revision"],
                priority_topics=planning_candidates(required, state["seen_topics"], support),
            )
            if policy["stop_reason"]:
                return executed(executor, stopped(state, policy["stop_reason"]))
            kwargs["react_context"] = policy
        trace, results, gaps = list(state["trace"]), list(state["tool_results"]), list(state["gaps"])
        permission_denied = False
        try:
            if inspect.iscoroutinefunction(planner.choose):
                raw = await asyncio.wait_for(planner.choose(**kwargs), MODEL_TIMEOUT_SECONDS)
            else:
                raw = await asyncio.wait_for(
                    asyncio.to_thread(planner.choose, **kwargs), MODEL_TIMEOUT_SECONDS
                )
            value = raw.model_dump(mode="json") if isinstance(raw, BaseModel) else raw
            # The normal model schema only permits a topic. Unknown/unauthorized
            # capabilities proposed by a malformed custom planner still produce
            # a registry error; registered allowed capabilities cannot bypass
            # this graph's plan-stage action allowlist.
            if isinstance(value, dict) and "tool" in value:
                name = value.get("tool")
                spec = registry.get_spec(name) if isinstance(name, str) else None
                if isinstance(name, str) and (spec is None or spec.permission not in principal.permissions):
                    result = await executor.execute(
                        name,
                        value.get("args", {}),
                        principal,
                        tool_context(state),
                        call_id=f"r{state['revision']}-plan-{state['replans']}",
                    )
                    results.append(_summary(result))
                    permission_denied = result.status == "permission_denied"
                    raise ValueError("permission_denied" if permission_denied else "unknown_tool")
                raise ValueError("tool_not_allowed_in_plan")
            decision = PlannerDecision.model_validate(value)
            expected = _template(f"{snapshot['question']} {state.get('feedback', '')}")
            if decision.template != expected:
                raise ValueError("template_mismatch")
            reason = None
            if policy is not None:
                reason = validate_choice(policy, decision.topic, decision.query_profile, decision.reason_code)
            else:
                missing = set(required) - set(state["seen_topics"])
                if decision.topic == "STOP" and missing:
                    raise ValueError("premature_stop")
                if decision.topic != "STOP" and decision.topic in state["seen_topics"]:
                    raise ValueError("repeated_topic")
                if decision.topic != "STOP" and decision.topic not in planning_candidates(
                    required, state["seen_topics"], support
                ):
                    raise ValueError("topic_outside_current_evidence_priority")
                if decision.query_profile != "base":
                    raise ValueError("legacy_query_profile_changed")
            trace.append(
                {
                    "step": "plan",
                    "status": "passed",
                    "detail": f"受控计划选择：{decision.topic}；模型不能变更身份、公司、日期或数值。",
                }
            )
            update = {
                "decision": {
                    "template": decision.template,
                    "topic": decision.topic,
                    "query_profile": decision.query_profile,
                },
                "stop": decision.topic == "STOP",
                "trace": trace,
                "tool_results": results,
                "planning_feedback": "",
            }
            if react:
                action = ReactAction(
                    id=f"r{state['revision']}-research-{state['calls']}",
                    kind="retrieve",
                    topic=decision.topic,
                    query_profile=decision.query_profile,
                    reason_code=reason,
                ).model_dump(mode="json")
                update.update(
                    react_pending_action=action, react_actions=state.get("react_actions", []) + [action]
                )
            return executed(executor, update)
        except (ValueError, TypeError, TimeoutError, AttributeError, RuntimeError):
            # No raw provider message, proposed number, secret, or arbitrary
            # rationale is copied into the report.
            stop = permission_denied or state["replans"] >= MAX_REPLANS
            trace.append(
                {
                    "step": "plan_gate",
                    "status": "permission_denied" if permission_denied else "invalid_plan",
                    "detail": "规划动作被边界拒绝；权限拒绝不会改用其他身份或绕过工具。"
                    if permission_denied
                    else "规划未通过动作或业务覆盖校验；在上限内重新规划。",
                }
            )
            if stop:
                gaps.append("规划边界未通过，已停止补查；保留验证过的结果，需人工处理。")
            update = {
                "stop": stop,
                "decision": {},
                "replans": state["replans"] if stop else state["replans"] + 1,
                "trace": trace,
                "tool_results": results,
                "gaps": gaps,
                "planning_feedback": (
                    "\n规划纠错：上一动作被边界拒绝。只返回当前问题对应模板"
                    "与尚未查询的合法主题，禁止指定工具或提前结束。"
                ),
            }
            if react:
                identifier = f"r{state['revision']}-plan-{state['replans']}"
                action = ReactAction(id=identifier, kind="replan", reason_code="PLAN_REJECTED")
                observation = ReactObservation(
                    action_id=identifier,
                    status="permission_denied" if permission_denied else "invalid_plan",
                    error_code="PERMISSION_DENIED" if permission_denied else "PLAN_REJECTED",
                )
                update.update(
                    react_actions=state.get("react_actions", []) + [action.model_dump(mode="json")],
                    react_observations=state.get("react_observations", [])
                    + [observation.model_dump(mode="json")],
                    react_stop_reason=("PERMISSION_DENIED" if permission_denied else "PLANNER_LIMIT")
                    if stop
                    else None,
                )
            return executed(executor, update)

    async def research(state: ResearchState):
        assert_binding(state)
        topic = state["decision"]["topic"]
        executor = execution(state)
        args = {"topic": topic, "limit": 3}
        if state.get("react_version") == REACT_VERSION:
            args["query_profile"] = state["decision"].get("query_profile", "base")
        result = await executor.execute(
            "retrieve_documents",
            args,
            principal,
            tool_context(state),
            call_id=f"r{state['revision']}-research-{state['calls']}",
        )
        pending, gaps = [], list(state["gaps"])
        invalid_output = False
        if (
            result.status == "success"
            and isinstance(result.data, dict)
            and isinstance(result.data.get("evidence"), list)
        ):
            candidate_items = result.data["evidence"]
            if len(candidate_items) > 5 or not all(
                isinstance(item, dict)
                and isinstance(item.get("doc_id"), str)
                and isinstance(item.get("chunk_id"), str)
                and isinstance(item.get("quote"), str)
                for item in candidate_items
            ):
                invalid_output = True
                gaps.append("检索工具输出结构非法，引用边界已阻断。")
            else:
                pending = candidate_items
            if not pending:
                gaps.append(f"{topic}：未取得匹配上传选段，相关解释未核验。")
        else:
            invalid_output = result.status == "success"
            gaps.append(f"{topic} 可选补查失败：{result.status}/{result.error_code}；保留其他分支结果。")
        update = {
            "pending_evidence": pending,
            "calls": state["calls"] + 1,
            "seen_topics": state["seen_topics"] + [topic],
            "gaps": gaps,
            "blocked": state["blocked"] or invalid_output,
            "stop": result.status == "permission_denied",
            "tool_results": state["tool_results"] + [_summary(result)],
            "trace": state["trace"]
            + [
                {
                    "step": "research",
                    "status": "invalid_tool_output" if invalid_output else result.status,
                    "detail": f"按公司与分析日限定范围检索 {topic}。",
                }
            ],
        }
        if state.get("react_version") == REACT_VERSION:
            update["react_pending_result"] = _summary(result)
        return executed(executor, update)

    async def evidence_gate(state: ResearchState):
        assert_binding(state)
        executor = execution(state)
        candidates = list(
            {
                (item.get("doc_id"), item.get("chunk_id")): item
                for item in state["evidence"] + state["pending_evidence"]
            }.values()
        )
        result = await executor.execute(
            "validate_evidence",
            {},
            principal,
            tool_context(state, candidate_evidence=candidates),
            call_id=f"r{state['revision']}-evidence-gate-{state['calls']}",
        )
        passed = (
            result.status == "success" and isinstance(result.data, dict) and result.data.get("passed") is True
        )
        gaps = list(state["gaps"])
        if not passed:
            gaps.append("引用门禁未通过，拒绝将待验证片段写入报告。")
        update = {
            "evidence": candidates if passed else state["evidence"],
            "pending_evidence": [],
            "blocked": state["blocked"] or not passed,
            "gaps": gaps,
            "tool_results": state["tool_results"] + [_summary(result)],
            "trace": state["trace"]
            + [
                {
                    "step": "evidence_gate",
                    "status": "passed" if passed else "blocked",
                    "detail": (
                        "逐字比对引用、位置、公司、日期与上传来源快照哈希。"
                        "匹配上传选段不代表原始财报已独立核验或主张真实。"
                    ),
                }
            ],
        }
        if state.get("react_version") == REACT_VERSION:
            observation = make_observation(
                state["react_pending_action"],
                state["react_pending_result"],
                state["pending_evidence"],
                passed and not state["blocked"],
            )
            update.update(
                react_observations=state.get("react_observations", []) + [observation],
                react_pending_action={},
                react_pending_result={},
            )
            if observation["status"] == "permission_denied":
                update.update(stop=True, react_stop_reason="PERMISSION_DENIED")
        return executed(executor, update)

    async def assess(state: ResearchState):
        assert_binding(state)
        if state["blocked"] or not state["evidence"]:
            return {
                "assessment": {
                    "status": "unavailable",
                    "observations": [],
                    "limitations": ["没有通过门禁的可用片段，未执行模型定性解读。"],
                }
            }
        executor = execution(state)
        result = await executor.execute(
            "assess_evidence", {}, principal, tool_context(state), call_id=f"r{state['revision']}-assessment"
        )
        assessment = {
            "status": "failed",
            "observations": [],
            "limitations": ["可选定性解读分支失败，保留财务结果与上传选段。"],
        }
        context_summary = {}
        if (
            result.status == "success"
            or (result.status == "permanent_failure" and result.error_code == "ASSESSMENT_FAILED")
        ) and isinstance(result.data, dict):
            try:
                # Independently recheck even a custom registered tool's output.
                packet = _assessment_packet(ResearchRequest.model_validate(snapshot), tool_context(state))
                assessment = validate_assessment(
                    result.data.get("assessment"), state["evidence"], packet, question=snapshot["question"]
                )
                context_summary = _context_summary(packet)
            except (ValueError, TypeError):
                pass
        gaps = list(state["gaps"])
        if assessment.get("status") == "failed":
            gaps.append("定性模型解读未通过，需人工核对上传选段及对应原始资料。")
        elif assessment.get("status") == "unavailable":
            gaps.append("未取得定性模型解读，待审状态不代表研究结论可用。")
        elif not assessment.get("observations"):
            gaps.append(
                "模型未给出已支持的解释；本题已明确列出待核验事项与所需证据。"
                if (assessment.get("question_answer") or {}).get("sections")
                else "定性模型返回空观察，未形成可供审阅的模型解读内容。"
            )
        if context_summary.get("requires_more_evidence"):
            gaps.append("上下文预算未纳入全部引用；原始引用已保留，可据此补查，不能把缺失内容当作不存在。")
        return executed(
            executor,
            {
                "assessment": assessment,
                "context_summary": context_summary,
                "gaps": gaps,
                "tool_results": state["tool_results"] + [_summary(result)],
                "trace": state["trace"]
                + [
                    {
                        "step": "assessment",
                        "status": assessment.get("status", "failed"),
                        "detail": "模型仅暂定解释已核验的引用片段，不参与财务计算。",
                    }
                ],
            },
        )

    def report(state: ResearchState):
        assert_binding(state)
        gaps = list(state["gaps"])
        missing = [
            topic
            for topic in required_topics(
                snapshot["question"], state["finance"].get("anomalies", []), state.get("feedback", "")
            )
            if topic not in state["seen_topics"]
        ]
        if missing:
            gaps.append("必查主题尚未覆盖：" + ", ".join(missing))
        if _template(snapshot["question"]) == "comparison":
            gaps.append("当前仅研究选定公司，未提供经过同口径核验的同业比较。")
        gaps = list(dict.fromkeys(gaps))
        output = {
            "schema_version": "1.0",
            "company_id": snapshot["company_id"],
            "company_name": state["finance"]["company_name"],
            "question": snapshot["question"],
            "as_of": snapshot["as_of"],
            "revision": state["revision"],
            "status": "blocked" if state["blocked"] else "needs_review",
            "planner_mode": getattr(planner, "mode", "custom"),
            "strategy": snapshot["strategy"],
            "strategy_version": STRATEGY_VERSION,
            "assessment_policy_version": ASSESSMENT_POLICY_VERSION,
            "strategy_notes": "词汇命中仅用于补查排序，不代表事实核验；全部必查主题与门禁共用。",
            "synthetic": bool(
                state["finance"].get("synthetic") or any(item.get("synthetic") for item in state["evidence"])
            ),
            "finance": state["finance"],
            "evidence": state["evidence"],
            "assessment": state["assessment"],
            "assessment_summary": report_assessment_summary({"assessment": state["assessment"]}),
            "question_answer": build_question_answer(
                question=snapshot["question"],
                finance=state["finance"],
                evidence=state["evidence"],
                assessment=state["assessment"],
            ),
            "model_usage": summarize_usage(state.get("model_usage_events", [])),
            "gaps": gaps,
            "document_conflicts": state.get("document_conflicts", []),
            "document_provenance": state.get("document_provenance", {}),
            "context_summary": state.get("context_summary", {}),
            "trace": state["trace"],
            "tool_results": state["tool_results"],
            "reviewer_feedback": state.get("feedback", ""),
            "request_hash": snapshot_hash,
            "conclusion": "核心财务或引用门禁未通过；请修正输入后重新研究。"
            if state["blocked"]
            else "已形成可审校的财务与来源选段底板；未核验事项保留给研究员判断。",
            "recommendation": "不自动生成买卖评级，不触发交易。",
            "confidence": {
                "label": "门禁阻断" if state["blocked"] else "证据存在缺口" if gaps else "待人工核验",
                "meaning": "证据完整性状态，不是预测概率。",
            },
            "limitations": [
                "上传数字仍需与原始财报逐项核对。",
                "引用仅逐字匹配上传选段；编制者概述不等于公司原话，匹配不证明来源主张真实或因果正确。",
                "工具权限来自服务端身份，不由模型指定。",
                "规则模式不是已接入大模型。",
            ],
        }
        update = {"report": output, "gaps": gaps}
        if state.get("react_version") == REACT_VERSION:
            reason = state.get("react_stop_reason") or (
                "HARD_GATE_BLOCKED"
                if state["blocked"]
                else "NO_DOCUMENTS"
                if not state["documents_available"]
                else "BUDGET_EXHAUSTED"
                if state["calls"] >= MAX_RESEARCH_CALLS
                else "COVERAGE_ATTEMPTED"
            )
            stop_update = stopped(state, reason)
            update.update(stop_update)
            required = required_topics(
                snapshot["question"], state["finance"].get("anomalies", []), state.get("feedback", "")
            )
            output["react"] = report_summary({**state, **stop_update}, required)
            executor = execution(state)
            output["harness"] = executor.summary()
            update = executed(executor, update)
        return update

    def review(state: ResearchState):
        assert_binding(state)
        # Resume approval must verify the same journal as execution; a corrupt
        # dict is not permission to reset cumulative admission counters.
        if state.get("react_version") == REACT_VERSION:
            execution(state)
        answer = ReviewDecision.model_validate(
            interrupt(
                {
                    "type": "research_review",
                    "revision": state["revision"],
                    "blocked": state["blocked"],
                    "report": state["report"],
                }
            )
        )
        if "research:review" not in principal.permissions or principal.tenant != context.tenant:
            raise PermissionError("Authenticated reviewer permission is required")
        if answer.expected_revision != state["revision"]:
            raise ValueError("Review targets a stale report revision")
        if answer.decision == "approve" and state["blocked"]:
            raise ValueError("Blocked report cannot be approved")
        if answer.decision == "revise":
            if state["revision"] >= MAX_REVISIONS:
                raise ValueError("Revision limit reached")
            return {
                "review_action": "revise",
                "revision": state["revision"] + 1,
                "feedback": answer.feedback,
                "dcf_override": answer.dcf.model_dump(mode="json")
                if answer.dcf is not None
                else state.get("dcf_override"),
                "trace": state["trace"]
                + [
                    {
                        "step": "human_review",
                        "status": "revise",
                        "detail": "研究员要求修订，保留授权原始快照并重新执行门禁。",
                    }
                ],
            }
        outcome = "completed" if answer.decision == "approve" else "rejected"
        return {
            "review_action": answer.decision,
            "outcome": outcome,
            "report": {
                **state["report"],
                "status": outcome,
                "reviewer_feedback": answer.feedback or state.get("feedback", ""),
            },
        }

    builder = StateGraph(ResearchState)
    for name, node in (
        ("load_data", load_data),
        ("plan", track_node_usage(plan)),
        ("research", research),
        ("evidence_gate", evidence_gate),
        ("assess", track_node_usage(assess)),
        ("report", report),
        ("review", review),
    ):
        builder.add_node(name, node)
    builder.add_edge(START, "load_data")
    builder.add_conditional_edges(
        "load_data", lambda s: "report" if s["blocked"] else "plan" if s["documents_available"] else "assess"
    )
    builder.add_conditional_edges(
        "plan", lambda s: "assess" if s["stop"] else "research" if s.get("decision") else "plan"
    )
    builder.add_edge("research", "evidence_gate")
    builder.add_conditional_edges(
        "evidence_gate", lambda s: "report" if s["blocked"] else "assess" if s["stop"] else "plan"
    )
    builder.add_edge("assess", "report")
    builder.add_edge("report", "review")
    builder.add_conditional_edges("review", lambda s: "load_data" if s["review_action"] == "revise" else END)
    return builder.compile(checkpointer=checkpointer)
