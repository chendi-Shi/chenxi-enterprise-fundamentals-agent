"""Server-owned production experiments, with private samples and descriptive metrics.

Tenant online studies assign by subject; personal paired studies compare the
same authorized snapshot. Neither mode reads another user's conversation.
"""

from __future__ import annotations

from datetime import datetime
from statistics import mean
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .assessment_state import assessment_summary, report_assessment_summary
from .assessor import ASSESSMENT_POLICY_VERSION
from .config import Settings
from .storage import (
    EVALUATION_VERSION,
    REPORT_HASH_VERSION,
    WORKFLOW_VERSION,
    Database,
    StateConflict,
    assigned_variant,
    content_hash,
    evaluable_report,
    evaluation_report_hash,
)
from .strategies import STRATEGIES, STRATEGY_VERSION
from .tools import Principal


class ExperimentNotFound(LookupError):
    pass


class CreateExperiment(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=120)
    scope: Literal["personal", "tenant"] = "personal"
    mode: Literal["paired", "online"] = "paired"

    @model_validator(mode="after")
    def valid_mode(self):
        if (self.scope, self.mode) not in {("personal", "paired"), ("tenant", "online")}:
            raise ValueError("Personal experiments are paired; tenant experiments are online")
        return self


class ReportRating(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=0, le=2, strict=True)
    business_correctness: int = Field(ge=1, le=5, strict=True)
    citation_faithfulness: int = Field(ge=1, le=5, strict=True)
    usefulness: int = Field(ge=1, le=5, strict=True)
    comment: str = Field(default="", max_length=1000)


class ReportEvaluation(ReportRating):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    expected_report_hash: str = Field(pattern=r"^[0-9a-f]{64}$", strict=True)
    comment: str = Field(min_length=3, max_length=1000)


class ExperimentService:
    def __init__(self, database: Database, settings: Settings):
        self.db = database
        self.settings = settings

    def configuration(self) -> dict[str, Any]:
        return {
            "strategy_version": STRATEGY_VERSION,
            "workflow_version": WORKFLOW_VERSION,
            "execution_policy": self.settings.execution_policy,
            "allocation": {"baseline": 0.5, "evidence_first": 0.5},
            "assignment_unit": "tenant_subject",
            "assignment_algorithm": "sha256-10000-v1",
            "evaluation_version": "quality-1to5-v1",
            "evaluation_protocol": EVALUATION_VERSION,
            "assessment_policy_version": ASSESSMENT_POLICY_VERSION,
        }

    @staticmethod
    def metadata(row: dict[str, Any]) -> dict[str, Any]:
        return {key: row[key] for key in ("id", "name", "scope", "mode", "version", "created_at")} | {
            "configuration": row["config"]
        }

    def create(self, principal: Principal, request: CreateExperiment) -> dict[str, Any]:
        if "research:run" not in principal.permissions:
            raise PermissionError("Research execution permission is required")
        if request.scope == "tenant" and "experiment:manage" not in principal.permissions:
            raise PermissionError("Tenant experiments require experiment:manage")
        return self.metadata(
            self.db.create_experiment(
                principal.tenant,
                principal.subject,
                request.name,
                request.scope,
                request.mode,
                self.configuration(),
            )
        )

    def get(self, principal: Principal, experiment_id: str) -> dict[str, Any]:
        row = self.db.get_experiment(principal.tenant, principal.subject, experiment_id)
        if row is None:
            raise ExperimentNotFound("experiment_not_found")
        return row

    def list(self, principal: Principal) -> dict[str, Any]:
        return {
            "experiments": [
                self.metadata(row) for row in self.db.list_experiments(principal.tenant, principal.subject)
            ]
        }

    def prepare(
        self,
        principal: Principal,
        experiment_id: str,
        stored_request: dict[str, Any],
        *,
        online_only: bool = False,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        if "research:run" not in principal.permissions:
            raise PermissionError("Research execution permission is required")
        study = self.get(principal, experiment_id)
        if online_only and study["mode"] != "online":
            raise ValueError("Paired studies use the experiment submission endpoint")
        if study["config"] != self.configuration():
            raise StateConflict("Experiment model or strategy configuration changed; create a new study")
        research = {key: value for key, value in stored_request["research"].items() if key != "strategy"}
        base = {**stored_request, "research": research}
        pair_key = content_hash(
            {"study": study["id"], "tenant": principal.tenant, "subject": principal.subject, "input": base}
        )
        variants = (
            list(STRATEGIES)
            if study["mode"] == "paired"
            else [assigned_variant(study["id"], principal.tenant, principal.subject, study["version"])]
        )
        # Labels are fixed for this pair, but reveal no strategy in the review
        # packet. The owner can still inspect the normal run: not strict blinding.
        first = int(pair_key[:8], 16) % 2
        requests = []
        for variant in variants:
            label = "报告 A" if (list(STRATEGIES).index(variant) + first) % 2 == 0 else "报告 B"
            requests.append(
                {
                    **base,
                    "research": {**research, "strategy": variant},
                    "experiment": {
                        "id": study["id"],
                        "mode": study["mode"],
                        "version": study["version"],
                        "config_hash": content_hash(study["config"]),
                        "pair_key": pair_key,
                        "blind_label": label,
                    },
                }
            )
        return study, requests

    def submit(
        self,
        principal: Principal,
        experiment_id: str,
        stored_request: dict[str, Any],
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        study, requests = self.prepare(principal, experiment_id, stored_request)
        keys = [
            None
            if idempotency_key is None
            else "experiment:"
            + content_hash(
                {"client": idempotency_key, "study": study["id"], "variant": request["research"]["strategy"]}
            )
            for request in requests
        ]
        rows, deduplicated = self.db.create_run_batch(principal.tenant, principal.subject, requests, keys)
        return {
            "experiment_id": study["id"],
            "mode": study["mode"],
            "deduplicated": deduplicated,
            "runs": [
                {
                    "id": row["id"],
                    "blind_label": row["request"]["experiment"]["blind_label"],
                    "status": row["status"],
                }
                for row in rows
            ],
        }

    @staticmethod
    def _sample(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "run_id": row["run_id"],
            "blind_label": row["blind_label"],
            "status": row["status"],
            "revision": row["revision"],
            "rated": row["business_correctness"] is not None,
            "evaluated": row.get("evaluation_business_correctness") is not None,
            "created_at": row["created_at"],
            "blocked": row["report_status"] == "blocked",
            "workflow_version": row["workflow_version"] or "legacy-v2",
            "assessment_summary": assessment_summary(
                row.get("assessment_status"), row.get("assessment_observation_count")
            ),
        }

    @staticmethod
    def _basis(rows: list[dict[str, Any]]) -> str:
        if not rows:
            return "no_samples"
        if all(row["synthetic"] is True for row in rows):
            return "synthetic_only"
        if all(row["synthetic"] is False for row in rows):
            return "real_only"
        return "mixed"

    @staticmethod
    def _stats(rows: list[dict[str, Any]], visibility: str) -> dict[str, Any]:
        groups = {}
        for variant in STRATEGIES:
            selected = [row for row in rows if row["variant"] == variant]
            metrics = {
                "samples": len(selected),
                **{
                    status: sum(row["status"] == status for row in selected)
                    for status in ("queued", "running", "waiting_review", "completed", "failed", "rejected")
                },
            }
            metrics["data_basis"] = ExperimentService._basis(selected)
            metrics["participants"] = len({row["actor"] for row in selected})
            metrics["blocked"] = sum(
                row["status"] == "blocked" or row["report_status"] == "blocked" for row in selected
            )
            metrics["approved"] = metrics["completed"]
            assessments = [
                assessment_summary(row.get("assessment_status"), row.get("assessment_observation_count"))
                for row in selected
            ]
            for status in ("available", "failed", "unavailable", "unknown"):
                metrics["assessment_" + status] = sum(item["status"] == status for item in assessments)
            metrics["assessment_with_content"] = sum(item["content_available"] for item in assessments)
            metrics["assessment_empty"] = sum(
                item["status"] == "available" and not item["content_available"] for item in assessments
            )
            for status in ("available", "evidence_limited", "partial", "unavailable", "open"):
                metrics["answer_" + status] = sum(row.get("answer_status") == status for row in selected)
            metrics["answer_unknown"] = sum(
                row.get("answer_status")
                not in {"available", "evidence_limited", "partial", "unavailable", "open"}
                for row in selected
            )
            metrics["answer_full_structure"] = sum(row.get("answer_coverage") == "full" for row in selected)
            metrics["rated"] = sum(row["business_correctness"] is not None for row in selected)
            for field in ("business_correctness", "citation_faithfulness", "usefulness"):
                values = [row[field] for row in selected if row[field] is not None]
                metrics["mean_" + field] = mean(values) if values else None
                evaluated = [
                    row.get("evaluation_" + field)
                    for row in selected
                    if row.get("evaluation_" + field) is not None
                ]
                metrics["mean_evaluation_" + field] = mean(evaluated) if evaluated else None
            metrics["evaluated"] = sum(
                row.get("evaluation_business_correctness") is not None for row in selected
            )
            metrics["evaluated_before_approval_or_rejection"] = sum(
                row.get("evaluation_business_correctness") is not None
                and row.get("evaluation_run_status") in {"waiting_review", "blocked"}
                for row in selected
            )
            elapsed = [
                max(
                    0.0,
                    (
                        datetime.fromisoformat(row["updated_at"]) - datetime.fromisoformat(row["created_at"])
                    ).total_seconds(),
                )
                for row in selected
                if row["status"] == "completed"
            ]
            metrics["mean_completion_seconds"] = mean(elapsed) if elapsed else None
            usages = [row["model_usage"] for row in selected if isinstance(row["model_usage"], dict)]
            reported = [
                usage
                for usage in usages
                if isinstance(usage.get("totals"), dict) and type(usage["totals"].get("total_tokens")) is int
            ]
            metrics["known_model_tokens"] = (
                sum(usage["totals"]["total_tokens"] for usage in reported) if reported else None
            )
            metrics["usage_reported_samples"] = len(reported)
            metrics["usage_incomplete_samples"] = len(selected) - sum(
                usage.get("status") == "available" for usage in usages
            )
            groups[variant] = metrics
        return {
            "visibility": visibility,
            "groups": groups,
            "inference": "descriptive_only",
            "data_basis": ExperimentService._basis(rows),
            "note": (
                "仅描述实际样本。50/50是用户分桶设定，不保证已观测样本均衡；"
                "样本数不等于独立用户数。无样本均值为空，不提供显著性或因果结论。"
                "旧评分均值仅含已评分的完成报告，存在审批选择偏差。"
                "独立评价均值包含当前版本、内容哈希匹配的稳定报告，可在审批前评价；"
                "评价不等于批准，未评价与失败样本不能当作零分，仍可能存在自选择偏差。"
                "待审或审校完成仅表示流程状态，不表示模型解读成功或业务可用。"
                "模型返回成功与有解读内容分开计数；失败、未取得、空观察及历史未知不计为有解读内容。"
            ),
            "evaluation_version": EVALUATION_VERSION,
            "token_note": "Token仅汇总供应商已报告用量；缺失不作零，partial仅为已知下限，金额未估算。",
        }

    def detail(self, principal: Principal, experiment_id: str) -> dict[str, Any]:
        study = self.get(principal, experiment_id)
        aggregate = study["scope"] == "tenant" and "experiment:manage" in principal.permissions
        own = self.db.experiment_sample_rows(principal.tenant, principal.subject, experiment_id)
        rows = (
            self.db.experiment_sample_rows(principal.tenant, principal.subject, experiment_id, aggregate=True)
            if aggregate
            else own
        )
        return {
            "experiment": self.metadata(study),
            "stats": self._stats(rows, "tenant_aggregate" if aggregate else "own_samples"),
            "samples": [self._sample(row) for row in own[-100:]],
            "samples_truncated": len(own) > 100,
            "review_note": "评价视图隐藏组名和执行轨迹；本人仍可打开原任务，不属于强制盲法。",
        }

    def sample(self, principal: Principal, experiment_id: str, run_id: str) -> dict[str, Any]:
        study = self.get(principal, experiment_id)
        data = self.db.get_experiment_sample(principal.tenant, principal.subject, experiment_id, run_id)
        if data is None:
            raise ExperimentNotFound("sample_not_found")
        report = (data["run"]["result"] or {}).get("report", {})
        if not isinstance(report, dict):
            report = {}
        sanitized = {
            key: value
            for key, value in report.items()
            if key
            not in {
                "strategy",
                "strategy_version",
                "trace",
                "tool_results",
                "planner_mode",
                "react",
                "harness",
                "model_usage",
                "strategy_notes",
            }
        }
        eligible = evaluable_report(data["run"])
        compatible = (
            study["config"].get("workflow_version") == WORKFLOW_VERSION
            and study["config"].get("execution_policy") == self.settings.execution_policy
            and data["run"]["request"].get("execution_policy") == self.settings.execution_policy
        )
        reason = (
            "review_permission_required"
            if "research:review" not in principal.permissions
            else "incompatible_workflow_or_execution_policy"
            if not compatible
            else "report_not_stable"
            if eligible is None
            else "revision_already_evaluated_with_different_content"
            if data["evaluation_conflict"]
            else "already_evaluated"
            if data["evaluation"]
            else None
        )
        return {
            "run_id": run_id,
            "blind_label": data["sample"]["blind_label"],
            "status": data["run"]["status"],
            "revision": report.get("revision"),
            "workflow_version": data["run"]["request"]
            .get("execution_policy", {})
            .get("workflow_version", "legacy-v2"),
            "report": sanitized,
            "assessment_summary": report_assessment_summary(report),
            "rating": data["rating"],
            "evaluation": self.public_evaluation(data["evaluation"]),
            "report_hash": evaluation_report_hash(eligible) if eligible is not None else None,
            "report_hash_version": REPORT_HASH_VERSION,
            "can_evaluate": reason is None,
            "evaluation_eligibility_reason": reason,
            "evaluation_version": EVALUATION_VERSION,
            "assessment_policy_version": report.get(
                "assessment_policy_version",
                study["config"].get("assessment_policy_version", "legacy-unspecified"),
            ),
            "events": data["events"],
        }

    @staticmethod
    def public_evaluation(value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is None:
            return None
        # Full unblinded report remains private storage evidence, never the
        # hidden-strategy evaluation view or a tenant administrator's aggregate.
        return {key: item for key, item in value.items() if key not in {"report_snapshot", "tenant", "actor"}}

    def evaluate(
        self, principal: Principal, experiment_id: str, run_id: str, evaluation: ReportEvaluation
    ) -> dict[str, Any]:
        if "research:review" not in principal.permissions:
            raise PermissionError("Research review permission is required")
        # Visibility check prevents another user's private sample from being
        # distinguished by write status, including tenant experiment managers.
        self.sample(principal, experiment_id, run_id)
        result = self.db.evaluate_experiment_sample(
            principal.tenant,
            principal.subject,
            experiment_id,
            run_id,
            evaluation.model_dump(mode="json"),
            execution_policy=self.settings.execution_policy,
        )
        return self.public_evaluation(result)

    def rate(
        self, principal: Principal, experiment_id: str, run_id: str, rating: ReportRating
    ) -> dict[str, Any]:
        if "research:review" not in principal.permissions:
            raise PermissionError("Research review permission is required")
        if self.get(principal, experiment_id)["config"] != self.configuration():
            raise StateConflict("Historical experiment is read-only; create a new study")
        self.sample(principal, experiment_id, run_id)
        return self.db.rate_experiment_sample(
            principal.tenant, principal.subject, experiment_id, run_id, rating.model_dump(mode="json")
        )
