"""Tenant-scoped operational observations and a durable administrator inbox.

Collection happens on an authenticated dashboard request, not on a keep-alive
timer. It cannot detect a completely unreachable/sleeping service. External
notification delivery and backup scheduling are deliberately not implied.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    Integer,
    String,
    Table,
    UniqueConstraint,
    func,
    insert,
    select,
    text,
    update,
)

from .governance import ADMIN_PERMISSION
from .storage import _now, metadata, runs

alerts = Table(
    "fund_operations_alerts",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("tenant", String(128), nullable=False),
    Column("code", String(64), nullable=False),
    Column("severity", String(16), nullable=False),
    Column("state", String(16), nullable=False),
    Column("active", Boolean, nullable=False),
    Column("occurrences", Integer, nullable=False),
    Column("version", Integer, nullable=False),
    Column("first_seen", String(40), nullable=False),
    Column("last_seen", String(40), nullable=False),
    Column("observed_at", String(40), nullable=False),
    Column("evidence", JSON, nullable=False),
    Column("acknowledged_by", String(128), nullable=True),
    Column("acknowledged_at", String(40), nullable=True),
    Column("resolved_by", String(128), nullable=True),
    Column("resolved_at", String(40), nullable=True),
    Column("resolution", String(500), nullable=True),
    UniqueConstraint("tenant", "code", name="uq_fund_operations_alert"),
)


class AlertAction(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_version: int = Field(ge=1)
    note: str = Field(default="", max_length=500)


def observations(db, tenant, settings, app_state, now=None):
    now = now or datetime.now(UTC)
    hour = (now - timedelta(hours=1)).isoformat()
    with db.engine.connect() as conn:
        counts = dict(
            conn.execute(
                select(runs.c.status, func.count()).where(runs.c.tenant == tenant).group_by(runs.c.status)
            ).all()
        )
        oldest = conn.execute(
            select(func.min(runs.c.created_at)).where(runs.c.tenant == tenant, runs.c.status == "queued")
        ).scalar_one()
        expired = conn.execute(
            select(func.count())
            .select_from(runs)
            .where(
                runs.c.tenant == tenant,
                runs.c.status == "running",
                runs.c.lease_expires_at <= now.timestamp(),
            )
        ).scalar_one()
        failed_hour = conn.execute(
            select(func.count())
            .select_from(runs)
            .where(runs.c.tenant == tenant, runs.c.status == "failed", runs.c.updated_at >= hour)
        ).scalar_one()
        # Aggregate counters only; never return another employee's questions,
        # documents, model content, or run IDs to the operations administrator.
        recent = conn.execute(
            select(runs.c.result)
            .where(runs.c.tenant == tenant, runs.c.updated_at >= hour, runs.c.result.is_not(None))
            .order_by(runs.c.updated_at.desc())
            .limit(100)
        ).scalars()
        model_failed = 0
        for result in recent:
            report = result.get("report", result) if isinstance(result, dict) else {}
            # A failed assessment is explicit; missing telemetry is not success.
            assessment = report.get("assessment", {})
            if assessment.get("status") == "failed":
                model_failed += 1
        db_bytes = (
            conn.execute(text("SELECT pg_database_size(current_database())")).scalar_one()
            if db.is_postgres
            else None
        )
    task = getattr(app_state, "inline_worker_task", None)
    ready = bool(getattr(app_state, "inline_worker_ready", False))
    worker = (
        "ready"
        if settings.inline_worker and ready and task is not None and not task.done()
        else "unavailable"
        if settings.inline_worker
        else "external_unobserved"
    )
    age = max(0, (now - datetime.fromisoformat(oldest)).total_seconds()) if oldest else 0
    summary = {
        "database": "reachable",
        "database_bytes": db_bytes,
        "database_bytes_scope": "whole_dedicated_database_including_checkpoints_indexes",
        "worker": worker,
        "configured_concurrency": settings.worker_concurrency,
        "run_counts": counts,
        "oldest_queued_seconds": round(age),
        "expired_running_leases": expired,
        "failed_runs_last_hour": failed_hour,
        "failed_assessments_in_100_reports_updated_last_hour": model_failed,
    }
    conditions = {}
    if worker == "unavailable":
        conditions["worker_unavailable"] = ("critical", {"worker": worker})
    if age >= 300:
        conditions["queue_delay"] = (
            "warning",
            {"oldest_queued_seconds": round(age), "threshold_seconds": 300},
        )
    if expired:
        conditions["expired_execution_lease"] = ("critical", {"count": expired})
    if failed_hour >= 3:
        conditions["research_failures"] = ("warning", {"failed_runs_last_hour": failed_hour, "threshold": 3})
    if model_failed >= 3:
        conditions["model_assessment_failures"] = (
            "warning",
            {
                "failed_assessments": model_failed,
                "threshold": 3,
                "scope": "100_latest_reports_updated_last_hour_not_model_failure_event_times",
            },
        )
    if db_bytes is not None and db_bytes >= 800_000_000:
        conditions["database_capacity"] = ("critical", {"bytes": db_bytes, "threshold_bytes": 800_000_000})
    return summary, conditions


def collect(db, principal, settings, app_state):
    summary, conditions = observations(db, principal.tenant, settings, app_state)
    budget = db.governance_usage(principal.tenant, principal.subject)
    for metric, limit_key in (
        ("research", "tenant_research_daily"),
        ("model_attempts", "tenant_model_attempts_daily"),
        ("source_bytes", "tenant_source_bytes"),
    ):
        used, limit = budget["usage"]["tenant"][metric], budget["limits"][limit_key]
        if limit == 0 or used >= limit * 0.8:
            conditions["quota_" + metric] = (
                "warning",
                {"used": used, "limit": limit, "day_utc": budget["day_utc"]},
            )
    now = _now()
    with db._write() as conn:
        db._head(conn, principal.tenant)
        db._runtime_allowed(conn, principal.tenant, principal.subject, ADMIN_PERMISSION)
        existing = {
            row["code"]: dict(row)
            for row in conn.execute(select(alerts).where(alerts.c.tenant == principal.tenant)).mappings()
        }
        for code, (severity, evidence) in conditions.items():
            previous = existing.get(code)
            if previous is None:
                record = {
                    "id": str(uuid4()),
                    "tenant": principal.tenant,
                    "code": code,
                    "severity": severity,
                    "state": "open",
                    "active": True,
                    "occurrences": 1,
                    "version": 1,
                    "first_seen": now,
                    "last_seen": now,
                    "observed_at": now,
                    "evidence": evidence,
                }
                conn.execute(insert(alerts).values(**record))
                db._audit(
                    conn,
                    principal.tenant,
                    principal.subject,
                    "operations.alert_opened",
                    record["id"],
                    {"code": code},
                )
            else:
                changes = {
                    "active": True,
                    "severity": severity,
                    "last_seen": now,
                    "observed_at": now,
                    "evidence": evidence,
                }
                if not previous["active"] or previous["state"] == "resolved":
                    changes.update(
                        state="open",
                        version=previous["version"] + 1,
                        occurrences=previous["occurrences"] + 1,
                        acknowledged_by=None,
                        acknowledged_at=None,
                        resolved_by=None,
                        resolved_at=None,
                        resolution=None,
                    )
                    db._audit(
                        conn,
                        principal.tenant,
                        principal.subject,
                        "operations.alert_reopened",
                        previous["id"],
                        {"code": code},
                    )
                conn.execute(update(alerts).where(alerts.c.id == previous["id"]).values(**changes))
        for code, previous in existing.items():
            if code not in conditions:
                conn.execute(
                    update(alerts)
                    .where(alerts.c.id == previous["id"])
                    .values(
                        active=False, observed_at=now, version=previous["version"] + int(previous["active"])
                    )
                )
        inbox = [
            dict(row)
            for row in conn.execute(
                select(alerts).where(alerts.c.tenant == principal.tenant).order_by(alerts.c.last_seen.desc())
            ).mappings()
        ]
    return {
        "observed_at": now,
        "summary": summary,
        "budget": budget,
        "alerts": inbox,
        "delivery": "dashboard_only",
        "collection": "on_authenticated_admin_refresh",
        "limitations": [
            "休眠或服务不可达期间，本服务无法自行发送告警；未配置外部监控及通知。",
            "数据库容量为当前整库观测；源资料配额不涵盖 checkpoint、索引及审计增长。",
            "调用次数是保守的请求预留计数，不是金额或服务商账单。",
        ],
    }


def act(db, principal, identifier, action, payload):
    with db._write() as conn:
        db._head(conn, principal.tenant)
        db._runtime_allowed(conn, principal.tenant, principal.subject, ADMIN_PERMISSION)
        row = (
            conn.execute(select(alerts).where(alerts.c.id == identifier, alerts.c.tenant == principal.tenant))
            .mappings()
            .first()
        )
        if row is None:
            raise HTTPException(404, "alert_not_found")
        if row["version"] != payload.expected_version or row["state"] == "resolved":
            raise HTTPException(409, "alert_changed_refresh_required")
        if action == "resolve" and row["active"]:
            raise HTTPException(409, "condition_still_active")
        if action == "resolve" and not payload.note.strip():
            raise HTTPException(422, "resolution_note_required")
        now = _now()
        values = {"version": row["version"] + 1}
        if action == "ack":
            values.update(state="acknowledged", acknowledged_by=principal.subject, acknowledged_at=now)
        else:
            values.update(
                state="resolved",
                resolved_by=principal.subject,
                resolved_at=now,
                resolution=payload.note.strip(),
            )
        conn.execute(update(alerts).where(alerts.c.id == identifier).values(**values))
        db._audit(
            conn,
            principal.tenant,
            principal.subject,
            "operations.alert_" + action,
            identifier,
            {"version": values["version"]},
        )
        return {**dict(row), **values}


def install_operations_routes(app, db, settings, authorized):
    @app.get("/v1/admin/operations")
    def operations(request: Request):
        principal = authorized(request, ADMIN_PERMISSION)
        try:
            return collect(db, principal, settings, app.state)
        except HTTPException:
            raise
        except Exception:  # noqa: BLE001 - public boundary must not disclose backend diagnostics
            raise HTTPException(503, "operations_observation_unavailable") from None

    @app.post("/v1/admin/alerts/{identifier}/ack")
    def acknowledge(identifier: UUID, payload: AlertAction, request: Request):
        return act(db, authorized(request, ADMIN_PERMISSION), str(identifier), "ack", payload)

    @app.post("/v1/admin/alerts/{identifier}/resolve")
    def resolve(identifier: UUID, payload: AlertAction, request: Request):
        principal = authorized(request, ADMIN_PERMISSION)
        collect(db, principal, settings, app.state)  # refresh before accepting resolution
        return act(db, principal, str(identifier), "resolve", payload)
