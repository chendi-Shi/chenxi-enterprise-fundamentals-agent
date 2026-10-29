"""Private Python service. All public requests must pass the Java gateway."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from starlette.concurrency import run_in_threadpool

from .assessor import ASSESSMENT_POLICY_VERSION
from .config import Settings
from .context import ContextPrivacyError, validate_prompt_privacy
from .experiment_service import (
    CreateExperiment,
    ExperimentNotFound,
    ExperimentService,
    ReportEvaluation,
    ReportRating,
)
from .finance import DCFInputs, FinancialDataset, parse_financial_upload
from .governance import ADMIN_PERMISSION, BudgetExceeded, GovernanceDenied, UpdateLimits, UpdatePrincipal
from .operations import install_operations_routes
from .retrieval import SourceDocument
from .security import AuthenticationError, parse_principal_registry, runtime_principal, verify_request
from .storage import (
    EVALUATION_VERSION,
    WORKFLOW_VERSION,
    Database,
    IdempotencyConflict,
    QueueFull,
    StateConflict,
    canonical_json,
)
from .strategies import Strategy

log = logging.getLogger("fundamentals.api")


class ResearchInputs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dataset_id: UUID
    document_ids: list[UUID] = Field(default_factory=list, max_length=20)
    question: str = Field(min_length=4, max_length=2000)
    as_of: date
    dcf: DCFInputs | None = None


class ImportFinancials(BaseModel):
    model_config = ConfigDict(extra="forbid")
    filename: str = Field(min_length=1, max_length=160)
    content: str = Field(min_length=1, max_length=1_000_000)
    approved_sanitized: bool = Field(default=False, strict=True)

    @field_validator("filename")
    @classmethod
    def simple_filename(cls, value: str):
        if any(character in value for character in ("/", "\\", ":", "\x00")) or Path(
            value
        ).suffix.lower() not in {".csv", ".json"}:
            raise ValueError("Use a .csv or .json filename, not a path or URL")
        return value


class ImportDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document: SourceDocument
    approved_sanitized: bool = Field(default=False, strict=True)


class CreateResearch(ResearchInputs):
    strategy: Strategy = "baseline"
    experiment_id: UUID | None = None

    @model_validator(mode="after")
    def assigned_experiment_strategy(self):
        if self.experiment_id is not None and "strategy" in self.model_fields_set:
            raise ValueError("Experiment strategy is assigned by the server")
        return self


class ReviewResearch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=0, le=2)
    decision: Literal["approve", "revise", "reject"]
    feedback: str = Field(default="", max_length=2000)
    dcf: DCFInputs | None = None


def public_run(row: dict[str, Any]) -> dict[str, Any]:
    result = {
        k: v for k, v in row.items() if k not in {"request", "resume_payload", "lease_token", "worker_id"}
    }
    research = row["request"].get("research", {})
    experiment = row["request"].get("experiment", {})
    return {
        **result,
        **{k: research.get(k) for k in ("company_id", "question", "as_of", "strategy")},
        "experiment_id": experiment.get("id"),
        "experiment_mode": experiment.get("mode"),
        "workflow_version": row["request"].get("execution_policy", {}).get("workflow_version", "legacy-v2"),
    }


def create_app(settings: Settings | None = None, database: Database | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    settings.validate()
    if settings.database_url.startswith("sqlite"):
        Path("data").mkdir(exist_ok=True)
    db = database or Database(settings.database_url)
    experiment_service = ExperimentService(db, settings)

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        task = None
        ready_wait = None
        application.state.inline_worker_ready = False
        application.state.shutting_down = False
        try:
            await run_in_threadpool(db.setup)
            if settings.inline_worker:
                from .worker import run_worker

                ready = asyncio.Event()
                wakeup = asyncio.Event()
                application.state.inline_worker_wakeup = wakeup
                application.state.inline_worker_loop = asyncio.get_running_loop()
                task = asyncio.create_task(
                    run_worker(settings, database=db, ready=ready, wakeup=wakeup, idle_seconds=1800),
                    name="fundamentals-inline-worker",
                )
                application.state.inline_worker_task = task

                def observe_exit(completed: asyncio.Task):
                    application.state.inline_worker_ready = False
                    error = None if completed.cancelled() else completed.exception()
                    if not application.state.shutting_down:
                        category = (
                            "CancelledError"
                            if completed.cancelled()
                            else type(error).__name__
                            if error
                            else "UnexpectedReturn"
                        )
                        log.error("inline_worker_stopped category=%s", category)

                task.add_done_callback(observe_exit)
                ready_wait = asyncio.create_task(ready.wait())
                done, _ = await asyncio.wait(
                    {task, ready_wait}, timeout=180, return_when=asyncio.FIRST_COMPLETED
                )
                if task in done or task.done():
                    await task
                    raise RuntimeError("Inline worker exited before startup completed")
                if ready_wait not in done:
                    raise TimeoutError("Inline worker startup deadline exceeded")
                application.state.inline_worker_ready = True
            yield
        finally:
            application.state.shutting_down = True
            application.state.inline_worker_ready = False
            for pending in (ready_wait, task):
                if pending is not None and not pending.done():
                    pending.cancel()
            await asyncio.gather(
                *(pending for pending in (ready_wait, task) if pending is not None), return_exceptions=True
            )
            application.state.inline_worker_wakeup = None
            application.state.inline_worker_loop = None
            if database is None:
                db.close()

    app = FastAPI(
        title="晨曦基本面研究 · Python worker API",
        version="0.1.0",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.db = db
    app.state.settings = settings
    app.state.inline_worker_task = None
    app.state.inline_worker_ready = False
    app.state.inline_worker_wakeup = None
    app.state.inline_worker_loop = None

    def wake_inline_worker():
        wakeup = app.state.inline_worker_wakeup
        loop = app.state.inline_worker_loop
        if wakeup is not None and loop is not None:
            # Synchronous FastAPI endpoints execute in a thread pool.
            loop.call_soon_threadsafe(wakeup.set)

    @app.middleware("http")
    async def authenticate(request: Request, call_next):
        if request.url.path == "/health":
            return await call_next(request)
        if request.url.query:
            return JSONResponse({"error": "query_not_allowed"}, status_code=400)
        chunks = bytearray()
        async for chunk in request.stream():
            chunks.extend(chunk)
            if len(chunks) > 1_500_000:
                return JSONResponse({"error": "body_too_large"}, status_code=413)
        body = bytes(chunks)
        request._body = body
        try:
            principal, claims = verify_request(
                settings.service_secret,
                request.headers.get("x-gateway-identity", ""),
                request.headers.get("x-gateway-signature", ""),
                request.method,
                request.url.path,
                body,
                settings.principal_registry_json,
            )
            if not await run_in_threadpool(db.consume_nonce, claims.nonce, claims.exp):
                raise AuthenticationError("Replayed gateway identity")
        except (AuthenticationError, ValueError):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            request.state.principal = await run_in_threadpool(runtime_principal, principal, db)
        except GovernanceDenied:
            return JSONResponse({"error": "runtime_access_revoked"}, status_code=403)
        except Exception:
            return JSONResponse({"error": "runtime_policy_unavailable"}, status_code=503)
        if body:
            try:
                parsed = json.loads(body)
            except (ValueError, UnicodeError, RecursionError):
                return JSONResponse({"error": "invalid_json"}, status_code=422)
            try:
                validate_prompt_privacy(parsed)
            except ContextPrivacyError:
                # Only authenticated caller JSON is inspected. Server identity
                # registry/headers never enter this content guard or a prompt.
                return JSONResponse({"error": "recognized_credential_in_input"}, status_code=422)
            except RecursionError:
                return JSONResponse({"error": "input_nesting_too_deep"}, status_code=422)
        return await call_next(request)

    def authorized(request: Request, permission: str):
        principal = request.state.principal
        if permission not in principal.permissions:
            db.audit(principal.tenant, principal.subject, "api.denied", "policy", {"permission": permission})
            raise HTTPException(403, "permission_denied")
        return principal

    def require_real_data_environment():
        if not settings.allow_real_data or settings.real_data_policy != "approved_sanitized_only":
            raise HTTPException(403, "approved_sanitized_data_not_enabled")

    def upload_approval(synthetic: bool, approved_sanitized: bool) -> str | None:
        if synthetic:
            return None
        require_real_data_environment()
        if not approved_sanitized:
            raise HTTPException(422, "company_approval_and_sanitization_confirmation_required")
        return settings.real_data_policy

    def resource_approval(resource: dict[str, Any], principal) -> dict[str, Any] | None:
        if resource["payload"].get("synthetic") is True:
            return None
        require_real_data_environment()
        approval = db.get_resource_approval(
            principal.tenant, principal.subject, resource["id"], settings.real_data_policy
        )
        if approval is None:
            raise HTTPException(403, "resource_requires_owner_sanitized_upload_confirmation")
        return approval

    def document_size(document: SourceDocument):
        if len(document.text.encode("utf-8")) > 200_000:
            raise HTTPException(413, "单份资料超过 200 KB，请按报告章节分开上传")

    @app.exception_handler(StateConflict)
    @app.exception_handler(IdempotencyConflict)
    async def conflict(_: Request, exc: ValueError):
        return JSONResponse({"error": str(exc)}, status_code=409)

    @app.exception_handler(QueueFull)
    async def full(_: Request, exc: ValueError):
        return JSONResponse({"error": str(exc)}, status_code=429)

    @app.exception_handler(ExperimentNotFound)
    async def experiment_missing(_: Request, exc: ExperimentNotFound):
        return JSONResponse({"error": str(exc)}, status_code=404)

    @app.exception_handler(PermissionError)
    async def permission_denied(_: Request, exc: PermissionError):
        return JSONResponse({"error": "permission_denied"}, status_code=403)

    @app.exception_handler(BudgetExceeded)
    async def budget_exceeded(_: Request, exc: BudgetExceeded):
        return JSONResponse({"error": str(exc)}, status_code=429)

    @app.get("/health")
    def health():
        if settings.inline_worker:
            task = app.state.inline_worker_task
            if not app.state.inline_worker_ready or task is None or task.done():
                raise HTTPException(503, "inline_worker_unavailable")
            # Free-profile liveness must not wake a sleeping database. Task
            # execution and user API calls still surface database failures.
            return {"status": "ok", "component": "python-api", "worker": "ready"}
        if not db.healthy():
            raise HTTPException(503, "database_unavailable")
        return {"status": "ok", "component": "python-api"}

    @app.get("/v1/status")
    def status(request: Request):
        p = authorized(request, "research:read")
        return {
            "subject": p.subject,
            "tenant": p.tenant,
            "effective_permissions": sorted(p.permissions),
            "model_mode": "gateway" if settings.model_configured else "rules_preview",
            "environment": settings.environment,
            "allow_real_data": settings.allow_real_data,
            "data_policy": settings.real_data_policy,
            "framework": "LangGraph Python",
            "policy_version": "2026-10-28.3",
            "workflow_version": WORKFLOW_VERSION,
            "assessment_policy_version": ASSESSMENT_POLICY_VERSION,
            "evaluation_protocol": EVALUATION_VERSION,
        }

    @app.post("/v1/datasets", status_code=201)
    def upload_financials(payload: FinancialDataset, request: Request):
        p = authorized(request, "data:write")
        if not payload.synthetic:
            raise HTTPException(403, "real_data_requires_confirmed_import")
        return db.save_resource(p.tenant, "financials", payload.model_dump(mode="json"), actor=p.subject)

    @app.post("/v1/datasets/import", status_code=201)
    def import_financials(payload: ImportFinancials, request: Request):
        p = authorized(request, "data:write")
        content = payload.content.encode("utf-8")
        if len(content) > 1_000_000:
            raise HTTPException(413, "financial_import_too_large")
        try:
            dataset = parse_financial_upload(content, payload.filename)
        except (ValueError, UnicodeError):
            raise HTTPException(422, "financial_import_invalid_use_json_or_long_form_csv_template") from None
        approval = upload_approval(dataset.synthetic, payload.approved_sanitized)
        return db.save_resource(
            p.tenant, "financials", dataset.model_dump(mode="json"), actor=p.subject, approval=approval
        )

    @app.post("/v1/documents", status_code=201)
    def upload_document(payload: SourceDocument, request: Request):
        p = authorized(request, "data:write")
        if not payload.synthetic:
            raise HTTPException(403, "real_data_requires_confirmed_import")
        document_size(payload)
        return db.save_resource(p.tenant, "document", payload.model_dump(mode="json"), actor=p.subject)

    @app.post("/v1/documents/import", status_code=201)
    def import_document(payload: ImportDocument, request: Request):
        p = authorized(request, "data:write")
        approval = upload_approval(payload.document.synthetic, payload.approved_sanitized)
        document_size(payload.document)
        return db.save_resource(
            p.tenant,
            "document",
            payload.document.model_dump(mode="json"),
            actor=p.subject,
            approval=approval,
        )

    @app.get("/v1/resources")
    def list_resources(request: Request):
        p = authorized(request, "data:read")
        return {
            "datasets": db.list_resource_metadata(p.tenant, "financials", limit=200, actor=p.subject),
            "documents": db.list_resource_metadata(p.tenant, "document", limit=200, actor=p.subject),
        }

    def research_snapshot(payload: ResearchInputs, p):
        if "data:read" not in p.permissions:
            raise HTTPException(403, "permission_denied")
        dataset = db.get_resource_for(p.tenant, p.subject, "financials", str(payload.dataset_id))
        if dataset is None:
            raise HTTPException(404, "dataset_not_found")
        approvals = []
        if approval := resource_approval(dataset, p):
            approvals.append(approval)
        documents = []
        for document_id in payload.document_ids:
            doc = db.get_resource_for(p.tenant, p.subject, "document", str(document_id))
            if doc is None:
                raise HTTPException(404, "document_not_found")
            if doc["payload"]["company_id"] != dataset["payload"]["company_id"]:
                raise HTTPException(422, "company_mismatch")
            if approval := resource_approval(doc, p):
                approvals.append(approval)
            documents.append(doc)
        research = {
            "company_id": dataset["payload"]["company_id"],
            "question": payload.question,
            "as_of": payload.as_of.isoformat(),
            "dataset": dataset["payload"],
            "documents": documents,
            "strategy": getattr(payload, "strategy", "baseline"),
        }
        if payload.dcf is not None:
            research["dcf"] = payload.dcf.model_dump(mode="json")
        stored = {
            "research": research,
            "identity": {"subject": p.subject, "tenant": p.tenant, "permissions": sorted(p.permissions)},
            "execution_policy": settings.execution_policy,
        }
        if approvals:
            stored["data_approvals"] = approvals
        if len(canonical_json(stored).encode()) > 1_000_000:
            raise HTTPException(413, "research_snapshot_too_large")
        return stored

    @app.post("/v1/runs", status_code=202)
    def submit(payload: CreateResearch, request: Request):
        p = authorized(request, "research:run")
        stored = research_snapshot(payload, p)
        if payload.experiment_id is not None:
            try:
                _, prepared = experiment_service.prepare(
                    p, str(payload.experiment_id), stored, online_only=True
                )
            except ValueError as exc:
                if isinstance(exc, StateConflict):
                    raise
                raise HTTPException(422, str(exc)) from None
            stored = prepared[0]
        row = db.create_run(
            p.tenant, p.subject, stored, idempotency_key=request.headers.get("idempotency-key")
        )
        wake_inline_worker()
        return public_run(row)

    @app.get("/v1/experiments")
    def list_experiments(request: Request):
        return experiment_service.list(authorized(request, "research:read"))

    @app.post("/v1/experiments", status_code=201)
    def create_experiment(payload: CreateExperiment, request: Request):
        return experiment_service.create(authorized(request, "research:run"), payload)

    @app.get("/v1/experiments/{experiment_id}")
    def get_experiment(experiment_id: UUID, request: Request):
        return experiment_service.detail(authorized(request, "research:read"), str(experiment_id))

    @app.post("/v1/experiments/{experiment_id}/runs", status_code=202)
    def submit_experiment(experiment_id: UUID, payload: ResearchInputs, request: Request):
        p = authorized(request, "research:run")
        # Resolve access before source loading, so guessing another study ID
        # does not expose its existence or configuration.
        experiment_service.get(p, str(experiment_id))
        response = experiment_service.submit(
            p, str(experiment_id), research_snapshot(payload, p), request.headers.get("idempotency-key")
        )
        wake_inline_worker()
        return response

    @app.get("/v1/experiments/{experiment_id}/samples/{run_id}")
    def experiment_sample(experiment_id: UUID, run_id: UUID, request: Request):
        return experiment_service.sample(
            authorized(request, "research:read"), str(experiment_id), str(run_id)
        )

    @app.post("/v1/experiments/{experiment_id}/samples/{run_id}/rating", status_code=201)
    def rate_experiment_sample(experiment_id: UUID, run_id: UUID, payload: ReportRating, request: Request):
        return experiment_service.rate(
            authorized(request, "research:review"), str(experiment_id), str(run_id), payload
        )

    @app.post("/v1/experiments/{experiment_id}/samples/{run_id}/evaluation", status_code=201)
    def evaluate_experiment_sample(
        experiment_id: UUID, run_id: UUID, payload: ReportEvaluation, request: Request
    ):
        return experiment_service.evaluate(
            authorized(request, "research:review"), str(experiment_id), str(run_id), payload
        )

    @app.get("/v1/runs")
    def list_runs(request: Request):
        p = authorized(request, "research:read")
        return db.list_run_metadata(p.tenant, actor=p.subject)

    @app.get("/v1/runs/{run_id}")
    def get_run(run_id: UUID, request: Request):
        p = authorized(request, "research:read")
        row = db.get_run_for(p.tenant, p.subject, str(run_id))
        if row is None:
            raise HTTPException(404, "run_not_found")
        if row["status"] in {"queued", "running"}:
            wake_inline_worker()
        return public_run(row)

    @app.post("/v1/runs/{run_id}/review", status_code=202)
    def review(run_id: UUID, payload: ReviewResearch, request: Request):
        p = authorized(request, "research:review")
        row = db.get_run_for(p.tenant, p.subject, str(run_id))
        if row is None:
            raise HTTPException(404, "run_not_found")
        if row["request"].get("execution_policy") != settings.execution_policy:
            if payload.decision != "reject":
                raise HTTPException(409, "legacy_report_requires_new_run")
            return public_run(
                db.reject_legacy_run(
                    p.tenant, p.subject, str(run_id), payload.expected_revision, payload.feedback
                )
            )
        report = (row.get("result") or {}).get("report", {})
        if payload.decision == "approve" and report.get("status") == "blocked":
            raise HTTPException(422, "blocked_report")
        if payload.decision == "revise" and payload.expected_revision >= 2:
            raise HTTPException(422, "revision_budget_exhausted")
        if payload.dcf is not None and payload.decision != "revise":
            raise HTTPException(422, "dcf_requires_revision")
        updated = db.queue_review(
            p.tenant,
            str(run_id),
            p.subject,
            payload.model_dump(mode="json", exclude_none=True),
            expected_revision=payload.expected_revision,
            owner=p.subject,
        )
        wake_inline_worker()
        return public_run(updated)

    @app.post("/v1/runs/{run_id}/retry", status_code=202)
    def retry(run_id: UUID, request: Request):
        p = authorized(request, "research:run")
        row = db.get_run_for(p.tenant, p.subject, str(run_id))
        if row is None:
            raise HTTPException(404, "run_not_found")
        if row["request"].get("execution_policy") != settings.execution_policy:
            raise HTTPException(409, "legacy_report_requires_new_run")
        updated = db.retry_run(p.tenant, str(run_id), p.subject, owner=p.subject)
        wake_inline_worker()
        return public_run(updated)

    @app.get("/v1/audit")
    def audit(request: Request):
        p = authorized(request, "audit:read")
        return {"verified": db.verify_audit(p.tenant), "events": db.list_audit(p.tenant)}

    @app.get("/v1/usage")
    def usage(request: Request):
        p = authorized(request, "research:read")
        return db.governance_usage(p.tenant, p.subject)

    @app.get("/v1/admin/principals")
    def principal_policies(request: Request):
        p = authorized(request, ADMIN_PERMISSION)
        records = []
        for identity in parse_principal_registry(settings.principal_registry_json):
            if identity.tenant == p.tenant:
                control = db.principal_control(p.tenant, identity.subject)
                allowed = control["allowed_permissions"]
                records.append(
                    {
                        **control,
                        "registered_permissions": sorted(identity.permissions),
                        "effective_permissions": []
                        if control["revoked"]
                        else sorted(
                            identity.permissions if allowed is None else identity.permissions & set(allowed)
                        ),
                    }
                )
        return {"principals": records}

    @app.patch("/v1/admin/principals/{subject}")
    def change_principal(subject: str, payload: UpdatePrincipal, request: Request):
        p = authorized(request, ADMIN_PERMISSION)
        target = next(
            (
                identity
                for identity in parse_principal_registry(settings.principal_registry_json)
                if identity.tenant == p.tenant and identity.subject == subject
            ),
            None,
        )
        if target is None:
            raise HTTPException(404, "principal_not_found")
        return db.update_principal_control(p, target, payload.model_dump())

    @app.get("/v1/admin/limits")
    def get_limits(request: Request):
        p = authorized(request, ADMIN_PERMISSION)
        return db.governance_usage(p.tenant, p.subject)

    @app.patch("/v1/admin/limits")
    def change_limits(payload: UpdateLimits, request: Request):
        p = authorized(request, ADMIN_PERMISSION)
        return db.update_governance_limits(p, payload.expected_version, payload.limits.model_dump())

    install_operations_routes(app, db, settings, authorized)
    return app
