"""Durable team-scoped storage and queue. No financial arithmetic occurs here.

The audit chain detects changes relative to its stored head; it is not a WORM
archive and a database administrator can rewrite it. Production should export
signed heads to independently controlled retention storage.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    Float,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    UniqueConstraint,
    and_,
    case,
    create_engine,
    delete,
    event,
    func,
    insert,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import StaticPool

from .db_safety import POOL_TIMEOUT_SECONDS, BoundedConnection, postgres_connect_args
from .governance import ADMIN_PERMISSION, BudgetExceeded, GovernanceDenied, GovernanceLimits
from .strategies import STRATEGY_VERSION


class StateConflict(ValueError):
    """The persisted state no longer permits this transition."""


class QueueFull(ValueError):
    """The team's bounded outstanding task capacity has been reached."""


class IdempotencyConflict(ValueError):
    """An idempotency key was reused for different input."""


class ExecutionBusy(StateConflict):
    """Another process owns the PostgreSQL execution lock for this run."""


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def content_hash(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


WORKFLOW_VERSION = "fundamentals-python/4"
WORK_POLICY_VERSION = "runtime-governance/1"
EVALUATION_VERSION = "preapproval-quality-v1"
REPORT_HASH_VERSION = "research-content-v1"
EVALUABLE_STATUSES = frozenset({"waiting_review", "completed", "rejected", "blocked"})


def evaluation_report_hash(report: dict[str, Any]) -> str:
    """Hash research content; approval changes only status and reviewer_feedback.

    The exact full report is retained separately with its own raw hash. This
    hash remains stable when approval alone changes, so evaluating a draft does
    not disappear from quality statistics merely because it was approved.
    """
    return content_hash(
        {
            "version": REPORT_HASH_VERSION,
            "report": {
                key: value for key, value in report.items() if key not in {"status", "reviewer_feedback"}
            },
        }
    )


def evaluable_report(run: dict[str, Any]) -> dict[str, Any] | None:
    result = run.get("result")
    report = result.get("report") if isinstance(result, dict) else None
    if (
        run.get("status") not in EVALUABLE_STATUSES
        or run.get("lease_token") is not None
        or not isinstance(report, dict)
        or report.get("schema_version") != "1.0"
        or type(report.get("revision")) is not int
        or not 0 <= report["revision"] <= 2
        or not isinstance(report.get("finance"), dict)
        or not isinstance(report.get("evidence"), list)
    ):
        return None
    allowed = {
        "waiting_review": {"needs_review", "blocked"},
        "completed": {"completed"},
        "rejected": {"rejected"},
        "blocked": {"blocked"},
    }
    return report if report.get("status") in allowed[run["status"]] else None


def canonical_work_key(tenant: str, actor: str, request: dict[str, Any]) -> str:
    """Deduplicate exact authorized work, never a different user's context."""
    from .assessor import ASSESSMENT_POLICY_VERSION
    from .harness import AGENT_RUNTIME_VERSION

    inputs = {
        key: value for key, value in request.items() if key not in {"trace", "request_id", "idempotency_key"}
    }
    if isinstance(inputs.get("research"), dict):
        inputs["research"] = {"strategy": "baseline", **inputs["research"]}
    return content_hash(
        {
            "tenant": tenant,
            "actor": actor,
            "inputs": inputs,
            "workflow_version": WORKFLOW_VERSION,
            "policy_version": WORK_POLICY_VERSION,
            "strategy_version": STRATEGY_VERSION,
            "agent_runtime_version": AGENT_RUNTIME_VERSION,
            "assessment_policy_version": ASSESSMENT_POLICY_VERSION,
        }
    )


def checkpoint_scope(tenant: str, actor: str, run_id: str) -> str:
    return content_hash({"tenant": tenant, "subject": actor, "run_id": run_id})


def assigned_variant(study_id: str, tenant: str, actor: str, version: str) -> str:
    bucket = (
        int(
            content_hash({"study": study_id, "tenant": tenant, "subject": actor, "version": version})[:16], 16
        )
        % 10000
    )
    return "baseline" if bucket < 5000 else "evidence_first"


def normalize_database_url(url: str) -> str:
    """Select psycopg 3 without decoding credentials or changing query options."""
    for prefix in ("postgres://", "postgresql://", "postgresql+psycopg://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix) :]
    return url


def postgres_connection_string(url: str) -> str:
    """Adapt the SQLAlchemy URL for the same direct psycopg connection."""
    normalized = normalize_database_url(url)
    prefix = "postgresql+psycopg://"
    if not normalized.startswith(prefix):
        raise ValueError("A PostgreSQL connection URL is required")
    return "postgresql://" + normalized[len(prefix) :]


# Every application/checkpoint initializer takes this session lock before DDL.
# Contenders poll in autocommit mode: a transaction blocked on an advisory lock
# can deadlock with the holder's CREATE INDEX CONCURRENTLY snapshot wait.
# Run execution locks remain separate and unchanged.
SCHEMA_LOCK_KEY = int.from_bytes(
    hashlib.sha256(b"chenxi:fundamentals:schema:v1").digest()[:8], "big", signed=True
)
SCHEMA_LOCK_TIMEOUT_MS = 120_000


def _copy(value: Any) -> Any:
    try:
        return json.loads(canonical_json(value))
    except (TypeError, ValueError) as exc:
        raise ValueError("Storage payload must be finite JSON data") from exc


def _identity(value: str, field: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}", value):
        raise ValueError(f"Invalid {field}")
    return value


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


metadata = MetaData()
principal_controls = Table(
    "fund_principal_controls",
    metadata,
    Column("tenant", String(128), primary_key=True),
    Column("subject", String(128), primary_key=True),
    Column("version", Integer, nullable=False),
    Column("revoked", Boolean, nullable=False),
    Column("allowed_permissions", JSON, nullable=True),
    Column("updated_by", String(128), nullable=False),
    Column("updated_at", String(40), nullable=False),
)
governance_limits = Table(
    "fund_governance_limits",
    metadata,
    Column("tenant", String(128), primary_key=True),
    Column("version", Integer, nullable=False),
    Column("limits", JSON, nullable=False),
    Column("updated_by", String(128), nullable=False),
    Column("updated_at", String(40), nullable=False),
)
daily_usage = Table(
    "fund_daily_usage",
    metadata,
    Column("tenant", String(128), primary_key=True),
    Column("subject", String(128), primary_key=True),
    Column("day", String(10), primary_key=True),
    Column("kind", String(32), primary_key=True),
    Column("count", BigInteger, nullable=False),
)
resource_sizes = Table(
    "fund_resource_sizes",
    metadata,
    Column("resource_id", String(36), primary_key=True),
    Column("tenant", String(128), nullable=False),
    Column("size_bytes", BigInteger, nullable=False),
)
auth_nonces = Table(
    "fund_auth_nonces",
    metadata,
    Column("nonce", String(128), primary_key=True),
    Column("expires_at", Float, nullable=False),
)
Index("ix_fund_auth_nonces_expiry", auth_nonces.c.expires_at)
resources = Table(
    "fund_resources",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("tenant", String(128), nullable=False),
    Column("kind", String(128), nullable=False),
    Column("payload", JSON, nullable=False),
    Column("content_hash", String(64), nullable=False),
    Column("created_at", String(40), nullable=False),
    UniqueConstraint("tenant", "kind", "content_hash", name="uq_fund_resource_content"),
)
Index("ix_fund_resources_scope", resources.c.tenant, resources.c.kind)
resource_access = Table(
    "fund_resource_access",
    metadata,
    Column("tenant", String(128), primary_key=True),
    Column("subject", String(128), primary_key=True),
    Column("resource_id", String(36), primary_key=True),
    Column("access", String(16), nullable=False),
    Column("created_at", String(40), nullable=False),
)
data_approvals = Table(
    "fund_data_approvals",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("tenant", String(128), nullable=False),
    Column("actor", String(128), nullable=False),
    Column("resource_id", String(36), nullable=False),
    Column("policy", String(64), nullable=False),
    Column("created_at", String(40), nullable=False),
)
Index(
    "ix_fund_data_approvals_owner",
    data_approvals.c.tenant,
    data_approvals.c.actor,
    data_approvals.c.resource_id,
    data_approvals.c.policy,
)

runs = Table(
    "fund_runs",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("tenant", String(128), nullable=False),
    Column("actor", String(128), nullable=False),
    Column("request", JSON, nullable=False),
    Column("request_hash", String(64), nullable=False),
    Column("idempotency_key", String(128), nullable=True),
    Column("status", String(32), nullable=False),
    Column("result", JSON, nullable=True),
    Column("error", String(500), nullable=True),
    Column("resume_payload", JSON, nullable=True),
    Column("reviewer", String(128), nullable=True),
    Column("lease_token", String(36), nullable=True),
    Column("lease_expires_at", Float, nullable=True),
    Column("worker_id", String(128), nullable=True),
    Column("attempts", Integer, nullable=False, default=0),
    Column("created_at", String(40), nullable=False),
    Column("updated_at", String(40), nullable=False),
    UniqueConstraint("tenant", "idempotency_key", name="uq_fund_run_idempotency"),
)
Index("ix_fund_runs_claim", runs.c.status, runs.c.lease_expires_at, runs.c.created_at)
Index("ix_fund_runs_tenant", runs.c.tenant, runs.c.created_at)
work_keys = Table(
    "fund_work_keys",
    metadata,
    Column("tenant", String(128), primary_key=True),
    Column("actor", String(128), primary_key=True),
    Column("key_kind", String(16), primary_key=True),
    Column("work_key", String(128), primary_key=True),
    Column("run_id", String(36), nullable=False),
    Column("request_hash", String(64), nullable=False),
    Column("created_at", String(40), nullable=False),
)
experiments = Table(
    "fund_experiments",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("tenant", String(128), nullable=False),
    Column("owner", String(128), nullable=False),
    Column("name", String(120), nullable=False),
    Column("scope", String(16), nullable=False),
    Column("mode", String(16), nullable=False),
    Column("version", String(64), nullable=False),
    Column("config", JSON, nullable=False),
    Column("created_at", String(40), nullable=False),
)
Index("ix_fund_experiments_scope", experiments.c.tenant, experiments.c.owner)
experiment_samples = Table(
    "fund_experiment_samples",
    metadata,
    Column("experiment_id", String(36), primary_key=True),
    Column("run_id", String(36), primary_key=True),
    Column("tenant", String(128), nullable=False),
    Column("actor", String(128), nullable=False),
    Column("variant", String(32), nullable=False),
    Column("blind_label", String(20), nullable=False),
    Column("pair_key", String(64), nullable=False),
    Column("created_at", String(40), nullable=False),
)
experiment_events = Table(
    "fund_experiment_events",
    metadata,
    Column("id", String(64), primary_key=True),
    Column("experiment_id", String(36), nullable=False),
    Column("run_id", String(36), nullable=False),
    Column("event", String(32), nullable=False),
    Column("payload", JSON, nullable=False),
    Column("created_at", String(40), nullable=False),
)
Index("ix_fund_experiment_events_run", experiment_events.c.experiment_id, experiment_events.c.run_id)
experiment_ratings = Table(
    "fund_experiment_ratings",
    metadata,
    Column("experiment_id", String(36), primary_key=True),
    Column("run_id", String(36), primary_key=True),
    Column("actor", String(128), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("business_correctness", Integer, nullable=False),
    Column("citation_faithfulness", Integer, nullable=False),
    Column("usefulness", Integer, nullable=False),
    Column("comment", String(1000), nullable=False),
    Column("created_at", String(40), nullable=False),
)
report_fingerprints = Table(
    "fund_report_fingerprints",
    metadata,
    Column("run_id", String(36), primary_key=True),
    Column("tenant", String(128), nullable=False),
    Column("actor", String(128), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("report_hash", String(64), nullable=False),
    Column("hash_version", String(64), nullable=False),
)
experiment_evaluations = Table(
    "fund_experiment_evaluations",
    metadata,
    Column("experiment_id", String(36), primary_key=True),
    Column("run_id", String(36), primary_key=True),
    Column("revision", Integer, primary_key=True),
    Column("tenant", String(128), nullable=False),
    Column("actor", String(128), nullable=False),
    Column("version", String(64), nullable=False),
    Column("report_hash", String(64), nullable=False),
    Column("raw_report_hash", String(64), nullable=False),
    Column("report_snapshot", JSON, nullable=False),
    Column("run_status_at_evaluation", String(32), nullable=False),
    Column("workflow_version", String(64), nullable=False),
    Column("assessment_policy_version", String(64), nullable=False),
    Column("business_correctness", Integer, nullable=False),
    Column("citation_faithfulness", Integer, nullable=False),
    Column("usefulness", Integer, nullable=False),
    Column("comment", String(1000), nullable=False),
    Column("created_at", String(40), nullable=False),
)

audit_heads = Table(
    "fund_audit_heads",
    metadata,
    Column("tenant", String(128), primary_key=True),
    Column("sequence", Integer, nullable=False),
    Column("event_hash", String(64), nullable=False),
)
audit_events = Table(
    "fund_audit_events",
    metadata,
    Column("tenant", String(128), primary_key=True),
    Column("sequence", Integer, primary_key=True),
    Column("actor", String(128), nullable=False),
    Column("action", String(128), nullable=False),
    Column("resource_id", String(128), nullable=False),
    Column("payload", JSON, nullable=False),
    Column("created_at", String(40), nullable=False),
    Column("previous_hash", String(64), nullable=False),
    Column("event_hash", String(64), nullable=False),
)
ZERO_HASH = "0" * 64
PENDING_STATUSES = ("queued", "running", "waiting_review")
MAX_PENDING_PER_SUBJECT = 20
FINISH_STATUSES = ("waiting_review", "completed", "rejected", "failed", "blocked")


class Database:
    def __init__(
        self,
        url: str,
        *,
        lease_seconds: int = 120,
        max_pending_per_tenant: int = 100,
        max_attempts: int = 5,
    ) -> None:
        url = normalize_database_url(url)
        if not 5 <= lease_seconds <= 3600:
            raise ValueError("lease_seconds must be between 5 and 3600")
        if not 1 <= max_pending_per_tenant <= 10000 or not 1 <= max_attempts <= 20:
            raise ValueError("Invalid queue limits")
        options: dict[str, Any] = {"pool_pre_ping": True}
        if url.startswith("sqlite"):
            options["connect_args"] = {"check_same_thread": False, "timeout": 30}
            if url in ("sqlite://", "sqlite:///:memory:"):
                options["poolclass"] = StaticPool
        else:
            options["connect_args"] = postgres_connect_args(url)
            options["pool_timeout"] = POOL_TIMEOUT_SECONDS
        self.engine = create_engine(url, **options)
        if self.engine.dialect.name not in ("sqlite", "postgresql"):
            raise ValueError("Only SQLite and PostgreSQL are supported")
        self.is_postgres = self.engine.dialect.name == "postgresql"
        if self.is_postgres:

            @event.listens_for(self.engine, "do_connect")
            def bounded_connect(_dialect, _record, args, parameters):
                return BoundedConnection.connect(*args, **parameters)

        self.lease_seconds = lease_seconds
        self.max_pending_per_tenant = max_pending_per_tenant
        self.max_attempts = max_attempts
        if not self.is_postgres:

            @event.listens_for(self.engine, "connect")
            def configure_sqlite(dbapi_connection: Any, _: Any) -> None:
                dbapi_connection.execute("PRAGMA busy_timeout = 30000")
                dbapi_connection.execute("PRAGMA foreign_keys = ON")

    def setup(self) -> None:
        if self.is_postgres:
            with self.engine.connect() as conn:
                driver = conn.connection.driver_connection
                driver.io_timeout_seconds = 130
                isolation = conn.default_isolation_level
                conn.execution_options(isolation_level="AUTOCOMMIT")
                deadline = time.monotonic() + SCHEMA_LOCK_TIMEOUT_MS / 1000
                locked = False
                try:
                    while not locked:
                        locked = conn.execute(
                            text("SELECT pg_try_advisory_lock(:key)"), {"key": SCHEMA_LOCK_KEY}
                        ).scalar_one()
                        # Clear SQLAlchemy's logical autobegin; PostgreSQL has
                        # already ended this statement's autocommit transaction.
                        conn.commit()
                        if not locked:
                            if time.monotonic() >= deadline:
                                raise TimeoutError("Schema initialization lock wait exceeded 120 seconds")
                            time.sleep(0.1)
                    conn.execution_options(isolation_level=isolation)
                    with conn.begin():
                        conn.execute(text("SET LOCAL statement_timeout = '120s'"))
                        metadata.create_all(conn)
                finally:
                    driver.io_timeout_seconds = None
                    if locked:
                        try:
                            conn.execution_options(isolation_level="AUTOCOMMIT")
                            conn.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": SCHEMA_LOCK_KEY})
                            conn.commit()
                        except Exception:
                            # Never return a session with an uncertain lock to
                            # the pool; closing it releases PostgreSQL locks.
                            conn.invalidate()
                            raise
        else:
            metadata.create_all(self.engine)

    def close(self) -> None:
        self.engine.dispose()

    def _lease_now(self):
        # Existing lease/deadline epochs are application-clock timestamps. Do
        # not mix in a database server clock; re-read after locks and before
        # committing instead. Execution hosts must keep their clocks in sync.
        return time.time()

    def healthy(self) -> bool:
        try:
            with self.engine.connect() as conn:
                conn.execute(select(func.count()).select_from(audit_heads))
            return True
        except Exception:
            return False

    @staticmethod
    def _control(conn: Connection, tenant: str, actor: str) -> dict[str, Any]:
        row = (
            conn.execute(
                select(principal_controls).where(
                    principal_controls.c.tenant == tenant, principal_controls.c.subject == actor
                )
            )
            .mappings()
            .first()
        )
        return (
            dict(row)
            if row
            else {
                "tenant": tenant,
                "subject": actor,
                "version": 0,
                "revoked": False,
                "allowed_permissions": None,
                "updated_by": None,
                "updated_at": None,
            }
        )

    def _runtime_allowed(self, conn, tenant, actor, required=None, expected_permissions=None):
        control = self._control(conn, tenant, actor)
        allowed = control["allowed_permissions"]
        if control["revoked"] or (
            allowed is not None
            and (
                required is not None
                and required not in allowed
                or expected_permissions is not None
                and not set(expected_permissions).issubset(allowed)
            )
        ):
            raise GovernanceDenied("runtime_access_revoked_or_narrowed")
        return control

    def effective_permissions(self, tenant: str, actor: str, base_permissions) -> frozenset[str]:
        with self.engine.connect() as conn:
            control = self._runtime_allowed(conn, tenant, actor)
            allowed = control["allowed_permissions"]
            return (
                frozenset(base_permissions) if allowed is None else frozenset(base_permissions) & set(allowed)
            )

    def assert_execution_allowed(self, tenant: str, actor: str, expected_permissions) -> None:
        with self.engine.connect() as conn:
            self._runtime_allowed(conn, tenant, actor, "research:run", expected_permissions)

    def principal_control(self, tenant: str, actor: str) -> dict[str, Any]:
        with self.engine.connect() as conn:
            return self._control(conn, tenant, actor)

    def update_principal_control(self, administrator, target, values: dict[str, Any]) -> dict[str, Any]:
        from .governance import UpdatePrincipal

        values = UpdatePrincipal.model_validate(values).model_dump()
        if administrator.tenant != target.tenant or administrator.subject == target.subject:
            raise GovernanceDenied("cannot_modify_self_or_another_tenant")
        if ADMIN_PERMISSION not in administrator.permissions:
            raise GovernanceDenied("governance_admin_required")
        allowed = values["allowed_permissions"]
        if allowed is not None and not set(allowed).issubset(target.permissions):
            raise GovernanceDenied("runtime_policy_cannot_expand_registered_permissions")
        with self._write() as conn:
            self._head(conn, target.tenant)
            self._runtime_allowed(conn, administrator.tenant, administrator.subject, ADMIN_PERMISSION)
            previous = self._control(conn, target.tenant, target.subject)
            if previous["version"] != values["expected_version"]:
                raise StateConflict("principal_policy_version_changed")
            record = {
                "tenant": target.tenant,
                "subject": target.subject,
                "version": previous["version"] + 1,
                "revoked": values["revoked"],
                "allowed_permissions": sorted(allowed) if allowed is not None else None,
                "updated_by": administrator.subject,
                "updated_at": _now(),
            }
            if previous["version"]:
                conn.execute(
                    update(principal_controls)
                    .where(
                        principal_controls.c.tenant == target.tenant,
                        principal_controls.c.subject == target.subject,
                    )
                    .values(**record)
                )
            else:
                conn.execute(insert(principal_controls).values(**record))
            self._audit(
                conn,
                target.tenant,
                administrator.subject,
                "governance.principal_updated",
                target.subject,
                {
                    "version": record["version"],
                    "revoked": record["revoked"],
                    "allowed_permissions": record["allowed_permissions"],
                },
            )
            return record

    @staticmethod
    def _limits(conn: Connection, tenant: str) -> dict[str, Any]:
        row = (
            conn.execute(select(governance_limits).where(governance_limits.c.tenant == tenant))
            .mappings()
            .first()
        )
        return (
            dict(row)
            if row
            else {
                "tenant": tenant,
                "version": 0,
                "limits": GovernanceLimits().model_dump(),
                "updated_by": None,
                "updated_at": None,
            }
        )

    def get_governance_limits(self, tenant: str) -> dict[str, Any]:
        with self.engine.connect() as conn:
            return self._limits(conn, tenant)

    def update_governance_limits(self, administrator, expected_version: int, values: dict[str, Any]):
        values = GovernanceLimits.model_validate(values).model_dump()
        if ADMIN_PERMISSION not in administrator.permissions:
            raise GovernanceDenied("governance_admin_required")
        with self._write() as conn:
            self._head(conn, administrator.tenant)
            self._runtime_allowed(conn, administrator.tenant, administrator.subject, ADMIN_PERMISSION)
            previous = self._limits(conn, administrator.tenant)
            if previous["version"] != expected_version:
                raise StateConflict("governance_limits_version_changed")
            record = {
                "tenant": administrator.tenant,
                "version": previous["version"] + 1,
                "limits": values,
                "updated_by": administrator.subject,
                "updated_at": _now(),
            }
            if previous["version"]:
                conn.execute(
                    update(governance_limits)
                    .where(governance_limits.c.tenant == administrator.tenant)
                    .values(**record)
                )
            else:
                conn.execute(insert(governance_limits).values(**record))
            self._audit(
                conn,
                administrator.tenant,
                administrator.subject,
                "governance.limits_updated",
                "limits",
                {
                    "version": record["version"],
                    "limits": values,
                },
            )
            return record

    @staticmethod
    def _day() -> str:
        return datetime.now(UTC).date().isoformat()

    def _daily_count(self, conn, tenant, actor, kind, day):
        value = conn.execute(
            select(daily_usage.c.count).where(
                daily_usage.c.tenant == tenant,
                daily_usage.c.subject == actor,
                daily_usage.c.kind == kind,
                daily_usage.c.day == day,
            )
        ).scalar_one_or_none()
        if value is None and kind == "research":
            query = (
                select(func.count())
                .select_from(runs)
                .where(runs.c.tenant == tenant, runs.c.created_at.like(day + "%"))
            )
            if actor:
                query = query.where(runs.c.actor == actor)
            return conn.execute(query).scalar_one(), False
        return value or 0, value is not None

    def _reserve_daily(self, conn, tenant, actor, kind):
        limits = self._limits(conn, tenant)["limits"]
        day = self._day()
        for scope, subject in (("tenant", ""), ("subject", actor)):
            count, exists = self._daily_count(conn, tenant, subject, kind, day)
            limit = limits[f"{scope}_{'model_attempts' if kind == 'model' else 'research'}_daily"]
            if count >= limit:
                raise BudgetExceeded(f"{scope}_{kind}_daily_budget_exceeded")
            key = {"tenant": tenant, "subject": subject, "day": day, "kind": kind}
            if exists:
                conn.execute(
                    update(daily_usage)
                    .where(*[daily_usage.c[k] == v for k, v in key.items()])
                    .values(count=count + 1)
                )
            else:
                conn.execute(insert(daily_usage).values(**key, count=count + 1))

    def reserve_model_attempt(self, tenant, actor, permissions, *, run_id=None, lease_token=None):
        if "research:run" not in permissions:
            raise GovernanceDenied("research_permission_required")
        with self._write() as conn:
            self._head(conn, tenant)
            self._runtime_allowed(conn, tenant, actor, "research:run", permissions)
            if run_id is not None:
                active = conn.execute(
                    select(runs.c.id).where(
                        runs.c.id == run_id,
                        runs.c.tenant == tenant,
                        runs.c.actor == actor,
                        runs.c.status == "running",
                        runs.c.lease_token == lease_token,
                        runs.c.lease_expires_at > self._lease_now(),
                    )
                ).first()
                if active is None:
                    raise GovernanceDenied("model_execution_lease_inactive")
            self._reserve_daily(conn, tenant, actor, "model")
            self._audit(
                conn,
                tenant,
                actor,
                "governance.model_attempt_reserved",
                run_id or "standalone",
                {"day": self._day()},
            )

    def _source_sizes(self, conn, tenant):
        # Additive migration: account for historic payloads before admission.
        missing = conn.execute(
            select(resources.c.id, resources.c.payload)
            .outerjoin(resource_sizes, resource_sizes.c.resource_id == resources.c.id)
            .where(resources.c.tenant == tenant, resource_sizes.c.resource_id.is_(None))
        ).mappings()
        for row in missing:
            conn.execute(
                insert(resource_sizes).values(
                    resource_id=row["id"],
                    tenant=tenant,
                    size_bytes=len(canonical_json(row["payload"]).encode("utf-8")),
                )
            )

    def _source_usage(self, conn, tenant, actor=None):
        query = select(func.coalesce(func.sum(resource_sizes.c.size_bytes), 0)).where(
            resource_sizes.c.tenant == tenant
        )
        if actor is not None:
            query = query.join(
                resource_access, resource_access.c.resource_id == resource_sizes.c.resource_id
            ).where(resource_access.c.tenant == tenant, resource_access.c.subject == actor)
        return conn.execute(query).scalar_one()

    def _admit_source(self, conn, tenant, actor, size_bytes, found):
        self._source_sizes(conn, tenant)
        limits = self._limits(conn, tenant)["limits"]
        owned = (
            found is not None
            and conn.execute(
                select(resource_access.c.resource_id).where(
                    resource_access.c.tenant == tenant,
                    resource_access.c.subject == actor,
                    resource_access.c.resource_id == found["id"],
                )
            ).first()
            is not None
        )
        if (
            not owned
            and self._source_usage(conn, tenant, actor) + size_bytes > limits["subject_source_bytes"]
        ):
            raise BudgetExceeded("subject_source_storage_budget_exceeded")
        if found is None and self._source_usage(conn, tenant) + size_bytes > limits["tenant_source_bytes"]:
            raise BudgetExceeded("tenant_source_storage_budget_exceeded")

    def _outstanding_usage(self, conn: Connection, tenant: str, actor: str) -> dict[str, Any]:
        # A single aggregate query keeps both scopes on the same capacity snapshot.
        # It never returns another researcher's identifiers or report contents.
        counts = {scope: dict.fromkeys(PENDING_STATUSES, 0) for scope in ("subject", "tenant")}
        for status, total, own in conn.execute(
            select(
                runs.c.status,
                func.count(),
                func.sum(case((runs.c.actor == actor, 1), else_=0)),
            )
            .where(runs.c.tenant == tenant, runs.c.status.in_(PENDING_STATUSES))
            .group_by(runs.c.status)
        ):
            counts["tenant"][status] = int(total)
            counts["subject"][status] = int(own)
        result: dict[str, Any] = {"included_statuses": list(PENDING_STATUSES)}
        for scope, limit in (
            ("subject", MAX_PENDING_PER_SUBJECT),
            ("tenant", self.max_pending_per_tenant),
        ):
            count = sum(counts[scope].values())
            result[scope] = {
                "count": count,
                "limit": limit,
                "remaining": max(0, limit - count),
                "status_counts": counts[scope],
            }
        available = min(result["subject"]["remaining"], result["tenant"]["remaining"])
        return {
            **result,
            "available_slots": available,
            "pair_fits": available >= 2,
            "note": "容量快照，提交时仍原子复核；日额度独立限制",
        }

    def governance_usage(self, tenant, actor):
        with self._write() as conn:
            self._head(conn, tenant)
            self._source_sizes(conn, tenant)
            day = self._day()
            usage = {}
            for scope, subject in (("tenant", ""), ("subject", actor)):
                usage[scope] = {
                    "research": self._daily_count(conn, tenant, subject, "research", day)[0],
                    "model_attempts": self._daily_count(conn, tenant, subject, "model", day)[0],
                    "source_bytes": self._source_usage(conn, tenant, subject or None),
                }
            return {
                "day_utc": day,
                "usage": usage,
                "outstanding": self._outstanding_usage(conn, tenant, actor),
                **self._limits(conn, tenant),
                "accounting": {
                    "model": "HTTP attempt reservations, not provider invoices; no timeout refunds",
                    "storage": "Source bytes only; excludes checkpoints, indexes and DB overhead",
                },
            }

    @contextmanager
    def _write(self) -> Iterator[Connection]:
        with self.engine.connect() as conn:
            # SQLite's deferred BEGIN permits concurrent read-then-write races.
            # IMMEDIATE serializes queue claims and audit-chain appends.
            if not self.is_postgres:
                conn.exec_driver_sql("BEGIN IMMEDIATE")
            else:
                conn.begin()
            try:
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    def _head(self, conn: Connection, tenant: str) -> dict[str, Any]:
        if self.is_postgres:
            from sqlalchemy.dialects.postgresql import insert as upsert
        else:
            from sqlalchemy.dialects.sqlite import insert as upsert
        conn.execute(
            upsert(audit_heads)
            .values(
                tenant=tenant,
                sequence=0,
                event_hash=ZERO_HASH,
            )
            .on_conflict_do_nothing(index_elements=["tenant"])
        )
        query = select(audit_heads).where(audit_heads.c.tenant == tenant)
        if self.is_postgres:
            query = query.with_for_update()
        return dict(conn.execute(query).mappings().one())

    def _audit(
        self,
        conn: Connection,
        tenant: str,
        actor: str,
        action: str,
        resource_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        head = self._head(conn, tenant)
        record = {
            "tenant": tenant,
            "sequence": head["sequence"] + 1,
            "actor": actor,
            "action": action,
            "resource_id": resource_id,
            "payload": _copy(payload),
            "created_at": _now(),
            "previous_hash": head["event_hash"],
        }
        record["event_hash"] = content_hash(record)
        conn.execute(insert(audit_events).values(**record))
        conn.execute(
            update(audit_heads)
            .where(audit_heads.c.tenant == tenant)
            .values(
                sequence=record["sequence"],
                event_hash=record["event_hash"],
            )
        )
        return record

    def audit(
        self,
        tenant: str,
        actor: str,
        action: str,
        resource_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        for value, name in (
            (tenant, "tenant"),
            (actor, "actor"),
            (action, "action"),
            (resource_id, "resource_id"),
        ):
            _identity(value, name)
        with self._write() as conn:
            return self._audit(conn, tenant, actor, action, resource_id, payload)

    def list_audit(self, tenant: str, *, limit: int = 1000, after: int = 0) -> list[dict[str, Any]]:
        _identity(tenant, "tenant")
        if not 1 <= limit <= 10000 or after < 0:
            raise ValueError("Invalid pagination")
        with self.engine.connect() as conn:
            return [
                dict(row)
                for row in conn.execute(
                    select(audit_events)
                    .where(
                        audit_events.c.tenant == tenant,
                        audit_events.c.sequence > after,
                    )
                    .order_by(audit_events.c.sequence)
                    .limit(limit)
                ).mappings()
            ]

    def verify_audit(self, tenant: str) -> bool:
        _identity(tenant, "tenant")
        # A head lock prevents an append between reading the head and its events.
        with self._write() as conn:
            head = self._head(conn, tenant)
            previous = ZERO_HASH
            sequence = 0
            rows = conn.execute(
                select(audit_events)
                .where(
                    audit_events.c.tenant == tenant,
                )
                .order_by(audit_events.c.sequence)
            ).mappings()
            for raw in rows:
                record = dict(raw)
                actual_hash = record.pop("event_hash")
                sequence += 1
                if record["sequence"] != sequence or record["previous_hash"] != previous:
                    return False
                if content_hash(record) != actual_hash:
                    return False
                previous = actual_hash
            return head["sequence"] == sequence and head["event_hash"] == previous

    def save_resource(
        self,
        tenant: str,
        kind: str,
        payload: dict[str, Any],
        *,
        actor: str = "system",
        approval: str | None = None,
    ) -> dict[str, Any]:
        _identity(tenant, "tenant")
        _identity(kind, "kind")
        _identity(actor, "actor")
        payload = _copy(payload)
        if not isinstance(payload, dict):
            raise ValueError("Resource payload must be an object")
        if approval is not None and approval != "approved_sanitized_only":
            raise ValueError("Unsupported resource approval policy")
        digest = content_hash(payload)
        with self._write() as conn:
            self._head(conn, tenant)
            self._runtime_allowed(conn, tenant, actor, "data:write")
            found = (
                conn.execute(
                    select(resources).where(
                        resources.c.tenant == tenant,
                        resources.c.kind == kind,
                        resources.c.content_hash == digest,
                    )
                )
                .mappings()
                .first()
            )
            size_bytes = len(canonical_json(payload).encode("utf-8"))
            self._admit_source(conn, tenant, actor, size_bytes, found)
            if found:
                self._own_resource(conn, tenant, actor, found["id"])
                if approval is not None:
                    self._approve_resource(conn, tenant, actor, found["id"], approval)
                return dict(found)
            resource = {
                "id": str(uuid.uuid4()),
                "tenant": tenant,
                "kind": kind,
                "payload": payload,
                "content_hash": digest,
                "created_at": _now(),
            }
            conn.execute(insert(resources).values(**resource))
            conn.execute(
                insert(resource_sizes).values(
                    resource_id=resource["id"], tenant=tenant, size_bytes=size_bytes
                )
            )
            self._own_resource(conn, tenant, actor, resource["id"])
            self._audit(
                conn,
                tenant,
                actor,
                "resource.created",
                resource["id"],
                {"kind": kind, "content_hash": digest},
            )
            if approval is not None:
                self._approve_resource(conn, tenant, actor, resource["id"], approval)
            return resource

    def _approve_resource(
        self, conn: Connection, tenant: str, actor: str, resource_id: str, policy: str
    ) -> None:
        # An upload confirmation belongs to this actor, not to content dedup.
        # Reconfirmations append records so the original declaration is retained.
        approval = {
            "id": str(uuid.uuid4()),
            "tenant": tenant,
            "actor": actor,
            "resource_id": resource_id,
            "policy": policy,
            "created_at": _now(),
        }
        conn.execute(insert(data_approvals).values(**approval))
        self._audit(
            conn,
            tenant,
            actor,
            "resource.sanitized_upload_confirmed",
            resource_id,
            {"approval_id": approval["id"], "policy": policy},
        )

    def get_resource_approval(
        self, tenant: str, actor: str, resource_id: str, policy: str
    ) -> dict[str, Any] | None:
        _identity(tenant, "tenant")
        _identity(actor, "actor")
        with self.engine.connect() as conn:
            row = (
                conn.execute(
                    select(data_approvals)
                    .join(resources, resources.c.id == data_approvals.c.resource_id)
                    .where(
                        data_approvals.c.tenant == tenant,
                        data_approvals.c.actor == actor,
                        data_approvals.c.resource_id == resource_id,
                        data_approvals.c.policy == policy,
                        resources.c.tenant == tenant,
                        self._resource_owned(tenant, actor),
                    )
                    # Original still-valid authorization remains stable for work
                    # deduplication; later reconfirmations remain in the audit log.
                    .order_by(data_approvals.c.created_at, data_approvals.c.id)
                    .limit(1)
                )
                .mappings()
                .first()
            )
            return dict(row) if row else None

    def _own_resource(self, conn: Connection, tenant: str, actor: str, resource_id: str) -> None:
        # Called under the tenant write lock, only after this actor supplied the
        # exact resource contents. Knowing an ID never grants access.
        granted = conn.execute(
            select(resource_access.c.resource_id).where(
                resource_access.c.tenant == tenant,
                resource_access.c.subject == actor,
                resource_access.c.resource_id == resource_id,
            )
        ).first()
        if granted is None:
            conn.execute(
                insert(resource_access).values(
                    tenant=tenant, subject=actor, resource_id=resource_id, access="owner", created_at=_now()
                )
            )
            self._audit(conn, tenant, actor, "resource.owner_granted", resource_id, {"access": "owner"})

    @staticmethod
    def _resource_owned(tenant: str, actor: str):
        _identity(actor, "actor")
        return (
            select(resource_access.c.resource_id)
            .where(
                resource_access.c.tenant == tenant,
                resource_access.c.subject == actor,
                resource_access.c.resource_id == resources.c.id,
            )
            .exists()
        )

    def get_resource_for(self, tenant: str, actor: str, kind: str, resource_id: str) -> dict[str, Any] | None:
        _identity(tenant, "tenant")
        with self.engine.connect() as conn:
            row = (
                conn.execute(
                    select(resources).where(
                        resources.c.tenant == tenant,
                        resources.c.kind == kind,
                        resources.c.id == resource_id,
                        self._resource_owned(tenant, actor),
                    )
                )
                .mappings()
                .first()
            )
            return dict(row) if row else None

    def get_resource(self, tenant: str, kind: str, resource_id: str) -> dict[str, Any] | None:
        """Trusted internal snapshot access; HTTP callers must use get_resource_for."""
        _identity(tenant, "tenant")
        with self.engine.connect() as conn:
            row = (
                conn.execute(
                    select(resources).where(
                        resources.c.tenant == tenant,
                        resources.c.kind == kind,
                        resources.c.id == resource_id,
                    )
                )
                .mappings()
                .first()
            )
            return dict(row) if row else None

    def list_resources(self, tenant: str, kind: str, *, limit: int = 1000) -> list[dict[str, Any]]:
        _identity(tenant, "tenant")
        if not 1 <= limit <= 10000:
            raise ValueError("Invalid limit")
        with self.engine.connect() as conn:
            return [
                dict(row)
                for row in conn.execute(
                    select(resources)
                    .where(
                        resources.c.tenant == tenant,
                        resources.c.kind == kind,
                    )
                    .order_by(resources.c.created_at.desc())
                    .limit(limit)
                ).mappings()
            ]

    def list_resource_metadata(
        self, tenant: str, kind: str, *, limit: int = 200, actor: str | None = None
    ) -> list[dict[str, Any]]:
        """Project directory metadata in SQL; never load full source bodies."""
        _identity(tenant, "tenant")
        _identity(kind, "kind")
        if not 1 <= limit <= 1000:
            raise ValueError("Invalid limit")
        payload = resources.c.payload
        query = (
            select(
                resources.c.id,
                resources.c.kind,
                resources.c.created_at,
                resources.c.content_hash,
                payload["company_id"].as_string().label("company_id"),
                payload["company_name"].as_string().label("company_name"),
                payload["title"].as_string().label("title"),
                payload["available_at"].as_string().label("available_at"),
                payload["synthetic"].as_boolean().label("synthetic"),
            )
            .where(resources.c.tenant == tenant, resources.c.kind == kind)
            .order_by(resources.c.created_at.desc())
            .limit(limit)
        )
        if actor is not None:
            query = query.where(self._resource_owned(tenant, actor))
        with self.engine.connect() as conn:
            return [dict(row) for row in conn.execute(query).mappings()]

    def create_run(
        self, tenant: str, actor: str, request: dict[str, Any], idempotency_key: str | None = None
    ) -> dict[str, Any]:
        with self._write() as conn:
            return self._create_run_locked(conn, tenant, actor, request, idempotency_key)

    def create_run_batch(
        self, tenant: str, actor: str, requests: list[dict[str, Any]], keys: list[str | None]
    ) -> tuple[list[dict[str, Any]], bool]:
        if not 1 <= len(requests) <= 2 or len(keys) != len(requests):
            raise ValueError("A research batch must contain one or two runs")
        created_ids: set[str] = set()
        with self._write() as conn:
            rows = [
                self._create_run_locked(conn, tenant, actor, request, key, created_ids)
                for request, key in zip(requests, keys, strict=True)
            ]
            return rows, not created_ids

    def _create_run_locked(
        self,
        conn: Connection,
        tenant: str,
        actor: str,
        request: dict[str, Any],
        idempotency_key: str | None,
        created_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        _identity(tenant, "tenant")
        _identity(actor, "actor")
        if idempotency_key is not None:
            _identity(idempotency_key, "idempotency_key")
        request = _copy(request)
        if not isinstance(request, dict):
            raise ValueError("Run request must be an object")
        if len(canonical_json(request).encode("utf-8")) > 1_000_000:
            raise ValueError("Research snapshot exceeds the storage limit")
        digest = content_hash(request)
        work_key = canonical_work_key(tenant, actor, request)
        # Head row also serializes tenant capacity and idempotency checks.
        self._head(conn, tenant)
        self._runtime_allowed(conn, tenant, actor, "research:run")
        experiment = self._validate_experiment_request(conn, tenant, actor, request)
        if idempotency_key is not None:
            alias = (
                conn.execute(
                    select(work_keys).where(
                        work_keys.c.tenant == tenant,
                        work_keys.c.actor == actor,
                        work_keys.c.key_kind == "idempotency",
                        work_keys.c.work_key == idempotency_key,
                    )
                )
                .mappings()
                .first()
            )
            if alias:
                if alias["request_hash"] != digest:
                    raise IdempotencyConflict("Idempotency key belongs to a different request")
                return self._canonical_run(conn, tenant, actor, alias["run_id"])
            # Read legacy aliases only for the original actor. New aliases
            # live in work_keys so unrelated subjects cannot collide.
            found = (
                conn.execute(
                    select(runs).where(
                        runs.c.tenant == tenant,
                        runs.c.actor == actor,
                        runs.c.idempotency_key == idempotency_key,
                    )
                )
                .mappings()
                .first()
            )
            if found:
                if found["request_hash"] != digest:
                    raise IdempotencyConflict("Idempotency key belongs to a different request")
                return dict(found)
        existing = conn.execute(
            select(work_keys.c.run_id).where(
                work_keys.c.tenant == tenant,
                work_keys.c.actor == actor,
                work_keys.c.key_kind == "work",
                work_keys.c.work_key == work_key,
            )
        ).scalar_one_or_none()
        if existing is not None:
            canonical = self._canonical_run(conn, tenant, actor, existing)
            if idempotency_key is not None:
                self._add_work_key(conn, tenant, actor, "idempotency", idempotency_key, existing, digest)
            self._audit(conn, tenant, actor, "run.deduplicated", existing, {"work_key": work_key})
            return canonical
        pending = conn.execute(
            select(func.count())
            .select_from(runs)
            .where(
                runs.c.tenant == tenant,
                runs.c.status.in_(PENDING_STATUSES),
            )
        ).scalar_one()
        if pending >= self.max_pending_per_tenant:
            raise QueueFull("Team outstanding task limit reached")
        if (
            experiment is not None
            and conn.execute(
                select(func.count())
                .select_from(experiment_samples)
                .where(experiment_samples.c.experiment_id == experiment["id"])
            ).scalar_one()
            >= 5000
        ):
            raise QueueFull("Experiment sample capacity reached (5000)")
        own_pending = conn.execute(
            select(func.count())
            .select_from(runs)
            .where(
                runs.c.tenant == tenant,
                runs.c.actor == actor,
                runs.c.status.in_(PENDING_STATUSES),
            )
        ).scalar_one()
        if own_pending >= MAX_PENDING_PER_SUBJECT:
            raise QueueFull("User outstanding task limit reached (20)")
        self._reserve_daily(conn, tenant, actor, "research")
        now = _now()
        run = {
            "id": str(uuid.uuid4()),
            "tenant": tenant,
            "actor": actor,
            "request": request,
            "request_hash": digest,
            "idempotency_key": None,
            "status": "queued",
            "result": None,
            "error": None,
            "resume_payload": None,
            "reviewer": None,
            "lease_token": None,
            "lease_expires_at": None,
            "worker_id": None,
            "attempts": 0,
            "created_at": now,
            "updated_at": now,
        }
        conn.execute(insert(runs).values(**run))
        if created_ids is not None:
            created_ids.add(run["id"])
        if experiment is not None:
            conn.execute(
                insert(experiment_samples).values(
                    experiment_id=experiment["id"],
                    run_id=run["id"],
                    tenant=tenant,
                    actor=actor,
                    variant=request["research"]["strategy"],
                    blind_label=request["experiment"]["blind_label"],
                    pair_key=request["experiment"]["pair_key"],
                    created_at=now,
                )
            )
            self._experiment_event(conn, run["id"], "submitted", {"status": "queued"}, "submitted")
        self._add_work_key(conn, tenant, actor, "work", work_key, run["id"], digest)
        if idempotency_key is not None:
            self._add_work_key(conn, tenant, actor, "idempotency", idempotency_key, run["id"], digest)
        self._audit(
            conn, tenant, actor, "run.created", run["id"], {"request_hash": digest, "work_key": work_key}
        )
        return run

    @staticmethod
    def _add_work_key(
        conn: Connection, tenant: str, actor: str, kind: str, key: str, run_id: str, request_hash: str
    ) -> None:
        conn.execute(
            insert(work_keys).values(
                tenant=tenant,
                actor=actor,
                key_kind=kind,
                work_key=key,
                run_id=run_id,
                request_hash=request_hash,
                created_at=_now(),
            )
        )

    @staticmethod
    def _canonical_run(conn: Connection, tenant: str, actor: str, run_id: str) -> dict[str, Any]:
        row = (
            conn.execute(
                select(runs).where(runs.c.tenant == tenant, runs.c.actor == actor, runs.c.id == run_id)
            )
            .mappings()
            .first()
        )
        if row is None:
            raise StateConflict("Canonical work reference is unavailable")
        return dict(row)

    def get_run_for(self, tenant: str, actor: str, run_id: str) -> dict[str, Any] | None:
        _identity(tenant, "tenant")
        _identity(actor, "actor")
        with self.engine.connect() as conn:
            row = (
                conn.execute(
                    select(runs).where(runs.c.tenant == tenant, runs.c.actor == actor, runs.c.id == run_id)
                )
                .mappings()
                .first()
            )
            return dict(row) if row else None

    def get_run(self, tenant: str, run_id: str) -> dict[str, Any] | None:
        """Trusted internal worker/maintenance access; HTTP uses get_run_for."""
        _identity(tenant, "tenant")
        with self.engine.connect() as conn:
            row = (
                conn.execute(select(runs).where(runs.c.tenant == tenant, runs.c.id == run_id))
                .mappings()
                .first()
            )
            return dict(row) if row else None

    def list_runs(self, tenant: str, *, limit: int = 100) -> list[dict[str, Any]]:
        _identity(tenant, "tenant")
        if not 1 <= limit <= 1000:
            raise ValueError("Invalid limit")
        with self.engine.connect() as conn:
            return [
                dict(row)
                for row in conn.execute(
                    select(runs)
                    .where(
                        runs.c.tenant == tenant,
                    )
                    .order_by(runs.c.created_at.desc())
                    .limit(limit)
                ).mappings()
            ]

    def list_run_metadata(
        self, tenant: str, *, limit: int = 100, actor: str | None = None
    ) -> list[dict[str, Any]]:
        """List job status without selecting request snapshots or result reports."""
        _identity(tenant, "tenant")
        if not 1 <= limit <= 1000:
            raise ValueError("Invalid limit")
        research = runs.c.request["research"]
        query = (
            select(
                runs.c.id,
                runs.c.status,
                runs.c.created_at,
                runs.c.updated_at,
                runs.c.attempts,
                runs.c.actor,
                runs.c.reviewer,
                runs.c.error,
                research["company_id"].as_string().label("company_id"),
                research["question"].as_string().label("question"),
                research["as_of"].as_string().label("as_of"),
            )
            .where(runs.c.tenant == tenant)
            .order_by(runs.c.created_at.desc())
            .limit(limit)
        )
        if actor is not None:
            _identity(actor, "actor")
            query = query.where(runs.c.actor == actor)
        with self.engine.connect() as conn:
            return [dict(row) for row in conn.execute(query).mappings()]

    def claim_run(self, worker_id: str) -> dict[str, Any] | None:
        _identity(worker_id, "worker_id")
        with self._write() as conn:
            if self.is_postgres:
                # Global two-execution cap is atomic across processes/tenants.
                conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": 72642004188967171})
            while True:
                now = time.time()
                active = conn.execute(
                    select(func.count())
                    .select_from(runs)
                    .where(runs.c.status == "running", runs.c.lease_expires_at > now)
                ).scalar_one()
                if active >= 2:
                    return None
                query = (
                    select(runs)
                    .where(
                        or_(
                            runs.c.status == "queued",
                            and_(runs.c.status == "running", runs.c.lease_expires_at <= now),
                        )
                    )
                    .order_by(runs.c.created_at, runs.c.id)
                    .limit(1)
                )
                row = conn.execute(query).mappings().first()
                if not row:
                    return None
                self._head(conn, row["tenant"])
                locked = query.where(runs.c.id == row["id"])
                if self.is_postgres:
                    locked = locked.with_for_update(skip_locked=True)
                row = conn.execute(locked).mappings().first()
                if not row:
                    continue
                run = dict(row)
                if run["attempts"] >= self.max_attempts:
                    conn.execute(
                        update(runs)
                        .where(runs.c.id == run["id"])
                        .values(
                            status="failed",
                            error="Execution attempt limit reached",
                            lease_token=None,
                            lease_expires_at=None,
                            worker_id=None,
                            updated_at=_now(),
                        )
                    )
                    self._audit(
                        conn,
                        run["tenant"],
                        worker_id,
                        "run.exhausted",
                        run["id"],
                        {"attempts": run["attempts"]},
                    )
                    self._experiment_event(
                        conn,
                        run["id"],
                        "failed",
                        {"status": "failed", "reason": "attempt_limit"},
                        f"exhausted:{run['attempts']}",
                    )
                    continue
                values = {
                    "status": "running",
                    "lease_token": str(uuid.uuid4()),
                    "lease_expires_at": now + self.lease_seconds,
                    "worker_id": worker_id,
                    "attempts": run["attempts"] + 1,
                    "updated_at": _now(),
                }
                conn.execute(update(runs).where(runs.c.id == run["id"]).values(**values))
                self._experiment_event(
                    conn, run["id"], "started", {"attempt": values["attempts"]}, values["lease_token"]
                )
                self._audit(
                    conn,
                    run["tenant"],
                    worker_id,
                    "run.claimed",
                    run["id"],
                    {"attempt": values["attempts"], "recovered": run["status"] == "running"},
                )
                return {**run, **values}

    def renew_lease(self, run_id: str, lease_token: str, *, deadline: float | None = None) -> bool:
        now = time.time()
        if deadline is not None and (not math.isfinite(deadline) or deadline <= now):
            return False
        expires = (
            min(now + self.lease_seconds, deadline) if deadline is not None else now + self.lease_seconds
        )
        with self._write() as conn:
            query = select(runs.c.lease_expires_at).where(
                runs.c.id == run_id, runs.c.status == "running", runs.c.lease_token == lease_token
            )
            if self.is_postgres:
                query = query.with_for_update()
            previous = conn.execute(query).scalar_one_or_none()
            # Check again after acquiring the row. An UPDATE's predicate can
            # have been evaluated before waiting on an unchanged locked row.
            if previous is None or min(previous, expires) <= time.time():
                return False
            live_now = self._lease_now()
            changed = conn.execute(
                update(runs)
                .where(
                    runs.c.id == run_id,
                    runs.c.status == "running",
                    runs.c.lease_token == lease_token,
                    runs.c.lease_expires_at > live_now,
                    expires > live_now,
                )
                .values(lease_expires_at=expires, updated_at=_now())
            )
            return changed.rowcount == 1

    def finish_run(
        self,
        run_id: str,
        lease_token: str,
        status: str,
        result: dict[str, Any] | None,
        error: str | None = None,
    ) -> bool:
        if status not in FINISH_STATUSES:
            raise ValueError("Invalid finish status")
        result = _copy(result)
        if error is not None:
            error = str(error)[:500]
        with self._write() as conn:
            tenant = conn.execute(select(runs.c.tenant).where(runs.c.id == run_id)).scalar_one_or_none()
            if tenant is None:
                return False
            self._head(conn, tenant)
            query = select(runs).where(
                runs.c.id == run_id,
                runs.c.status == "running",
                runs.c.lease_token == lease_token,
                runs.c.lease_expires_at > self._lease_now(),
            )
            if self.is_postgres:
                query = query.with_for_update()
            row = conn.execute(query).mappings().first()
            if not row or row["lease_expires_at"] <= time.time():
                return False
            if status != "failed":
                self._runtime_allowed(
                    conn,
                    row["tenant"],
                    row["actor"],
                    "research:run",
                    row["request"].get("identity", {}).get("permissions"),
                )
                if row["resume_payload"] and row["reviewer"]:
                    self._runtime_allowed(conn, row["tenant"], row["reviewer"], "research:review")
            changed = conn.execute(
                update(runs)
                .where(
                    runs.c.id == run_id,
                    runs.c.lease_token == lease_token,
                    runs.c.status == "running",
                    runs.c.lease_expires_at > self._lease_now(),
                )
                .values(
                    status=status,
                    result=result,
                    error=error,
                    lease_token=None,
                    lease_expires_at=None,
                    worker_id=None,
                    updated_at=_now(),
                )
            )
            if changed.rowcount != 1:
                return False
            self._report_fingerprint(
                conn, {**dict(row), "status": status, "result": result, "lease_token": None}
            )
            self._audit(
                conn,
                row["tenant"],
                row["worker_id"],
                "run.finished",
                run_id,
                {"status": status, "result_hash": content_hash(result), "has_error": error is not None},
            )
            self._experiment_event(
                conn,
                run_id,
                status,
                {
                    "status": status,
                    "revision": (result or {}).get("report", {}).get("revision"),
                    "elapsed_seconds": max(
                        0.0, time.time() - datetime.fromisoformat(row["created_at"]).timestamp()
                    ),
                },
                lease_token,
            )
            if row["lease_expires_at"] <= time.time():
                # Roll back the report AND its audit/events if the lease expired
                # during persistence. A later recovery retains the checkpoint.
                raise StateConflict("Execution lease expired before result commit")
            return True

    def queue_review(
        self,
        tenant: str,
        run_id: str,
        reviewer: str,
        payload: dict[str, Any],
        expected_revision: int | None = None,
        *,
        owner: str | None = None,
    ) -> dict[str, Any]:
        _identity(tenant, "tenant")
        _identity(reviewer, "reviewer")
        payload = _copy(payload)
        if not isinstance(payload, dict):
            raise ValueError("Review payload must be an object")
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 0):
            raise StateConflict("Invalid expected report revision")
        with self._write() as conn:
            self._head(conn, tenant)
            self._runtime_allowed(conn, tenant, reviewer, "research:review")
            query = select(runs).where(runs.c.tenant == tenant, runs.c.id == run_id)
            if owner is not None:
                _identity(owner, "owner")
                query = query.where(runs.c.actor == owner)
            if self.is_postgres:
                query = query.with_for_update()
            row = conn.execute(query).mappings().first()
            if not row or row["status"] != "waiting_review":
                raise StateConflict("Run is unavailable or is not waiting for review")
            if expected_revision is not None:
                report = (row["result"] or {}).get("report", {})
                observed = report.get("revision") if isinstance(report, dict) else None
                if type(observed) is not int or observed != expected_revision:
                    raise StateConflict(
                        "Report revision changed; review the current report before submitting"
                    )
                resume_payload = {"review": payload, "expected_revision": expected_revision}
            else:
                # Backward-compatible internal callers only. Public review
                # endpoints must supply a revision from the rendered draft.
                resume_payload = payload
            values = {
                "status": "queued",
                "resume_payload": resume_payload,
                "reviewer": reviewer,
                "updated_at": _now(),
                "error": None,
                "attempts": 0,
            }
            conn.execute(update(runs).where(runs.c.id == run_id).values(**values))
            self._report_fingerprint(conn, {**dict(row), **values})
            self._audit(
                conn,
                tenant,
                reviewer,
                "run.review_submitted",
                run_id,
                {"review_hash": content_hash(resume_payload), "expected_revision": expected_revision},
            )
            self._experiment_event(
                conn,
                run_id,
                "review_submitted",
                {"decision": payload.get("decision"), "expected_revision": expected_revision},
                row["updated_at"] + ":" + content_hash(resume_payload),
            )
            return {**dict(row), **values}

    def retry_run(self, tenant: str, run_id: str, actor: str, *, owner: str | None = None) -> dict[str, Any]:
        """Requeue a failed/expired execution without resetting its retry budget."""
        _identity(tenant, "tenant")
        _identity(actor, "actor")
        with self._write() as conn:
            self._head(conn, tenant)
            self._runtime_allowed(conn, tenant, actor, "research:run")
            query = select(runs).where(runs.c.tenant == tenant, runs.c.id == run_id)
            if owner is not None:
                _identity(owner, "owner")
                query = query.where(runs.c.actor == owner)
            if self.is_postgres:
                query = query.with_for_update()
            row = conn.execute(query).mappings().first()
            expired = bool(
                row
                and row["status"] == "running"
                and row["lease_expires_at"] is not None
                and row["lease_expires_at"] <= time.time()
            )
            if not row or not (row["status"] == "failed" or expired):
                raise StateConflict("Only failed or expired executions may be retried")
            if row["attempts"] >= self.max_attempts:
                raise StateConflict("Execution attempt limit reached; create a new reviewed request")
            if row["status"] == "failed":
                self._head(conn, tenant)
                own_pending = conn.execute(
                    select(func.count())
                    .select_from(runs)
                    .where(
                        runs.c.tenant == tenant,
                        runs.c.actor == row["actor"],
                        runs.c.status.in_(PENDING_STATUSES),
                    )
                ).scalar_one()
                pending = conn.execute(
                    select(func.count())
                    .select_from(runs)
                    .where(runs.c.tenant == tenant, runs.c.status.in_(PENDING_STATUSES))
                ).scalar_one()
                if own_pending >= MAX_PENDING_PER_SUBJECT or pending >= self.max_pending_per_tenant:
                    raise QueueFull("Outstanding task capacity reached")
            values = {
                "status": "queued",
                "error": None,
                "lease_token": None,
                "lease_expires_at": None,
                "worker_id": None,
                "updated_at": _now(),
            }
            conn.execute(update(runs).where(runs.c.id == run_id).values(**values))
            self._audit(
                conn,
                tenant,
                actor,
                "run.retry_requested",
                run_id,
                {"previous_status": row["status"], "attempts": row["attempts"]},
            )
            self._experiment_event(
                conn, run_id, "retry_requested", {"previous_status": row["status"]}, row["updated_at"]
            )
            return {**dict(row), **values}

    def reject_legacy_run(
        self, tenant: str, actor: str, run_id: str, expected_revision: int, feedback: str
    ) -> dict[str, Any]:
        """Close an owned paused historical report without restoring its graph."""
        _identity(tenant, "tenant")
        _identity(actor, "actor")
        with self._write() as conn:
            self._head(conn, tenant)
            self._runtime_allowed(conn, tenant, actor, "research:review")
            query = select(runs).where(runs.c.tenant == tenant, runs.c.actor == actor, runs.c.id == run_id)
            if self.is_postgres:
                query = query.with_for_update()
            row = conn.execute(query).mappings().first()
            if (
                row is None
                or row["status"] != "waiting_review"
                or row["lease_token"] is not None
                or row["lease_expires_at"] is not None
            ):
                raise StateConflict("Only an owned paused report without an active lease can be ended")
            result = _copy(row["result"] or {})
            report = result.get("report", {})
            if type(expected_revision) is not int or report.get("revision") != expected_revision:
                raise StateConflict("Report revision changed")
            result["report"] = {**report, "status": "rejected", "reviewer_feedback": str(feedback)[:2000]}
            values = {
                "status": "rejected",
                "result": result,
                "reviewer": actor,
                "resume_payload": None,
                "error": None,
                "updated_at": _now(),
            }
            conn.execute(update(runs).where(runs.c.id == run_id).values(**values))
            self._report_fingerprint(conn, {**dict(row), **values})
            self._audit(
                conn,
                tenant,
                actor,
                "run.legacy_rejected",
                run_id,
                {"revision": expected_revision, "feedback_hash": content_hash(feedback)},
            )
            self._experiment_event(
                conn,
                run_id,
                "rejected",
                {"revision": expected_revision, "reason": "owner_closed_legacy_report"},
                "legacy-rejection:" + row["updated_at"],
            )
            return {**dict(row), **values}

    def consume_nonce(self, nonce: str, expires_at: float) -> bool:
        """Atomically consume a verified signed-auth nonce once until expiry.

        Signature, audience, claims and expiry policy must be verified before
        this method. It stores no credential material. Multiple API processes
        share the uniqueness constraint through the persistent database.
        """
        _identity(nonce, "nonce")
        if (
            isinstance(expires_at, bool)
            or not isinstance(expires_at, (int, float))
            or not math.isfinite(expires_at)
        ):
            raise ValueError("Nonce expiry must be a finite Unix timestamp")
        now = time.time()
        if expires_at <= now:
            return False
        try:
            with self._write() as conn:
                conn.execute(delete(auth_nonces).where(auth_nonces.c.expires_at <= now))
                conn.execute(insert(auth_nonces).values(nonce=nonce, expires_at=expires_at))
            return True
        except IntegrityError:
            return False

    def create_experiment(
        self, tenant: str, actor: str, name: str, scope: str, mode: str, config: dict[str, Any]
    ) -> dict[str, Any]:
        _identity(tenant, "tenant")
        _identity(actor, "actor")
        if (scope, mode) not in {("personal", "paired"), ("tenant", "online")}:
            raise ValueError("Personal studies are paired; tenant studies are online")
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 120:
            raise ValueError("Experiment name must contain 1 to 120 characters")
        with self._write() as conn:
            self._head(conn, tenant)
            self._runtime_allowed(conn, tenant, actor, "research:run")
            if scope == "tenant":
                self._runtime_allowed(conn, tenant, actor, "experiment:manage")
            total = conn.execute(
                select(func.count()).select_from(experiments).where(experiments.c.tenant == tenant)
            ).scalar_one()
            own = conn.execute(
                select(func.count())
                .select_from(experiments)
                .where(experiments.c.tenant == tenant, experiments.c.owner == actor)
            ).scalar_one()
            if total >= 200 or own >= 50:
                raise QueueFull("Experiment capacity reached")
            row = {
                "id": str(uuid.uuid4()),
                "tenant": tenant,
                "owner": actor,
                "name": name.strip(),
                "scope": scope,
                "mode": mode,
                "version": "experiment-v1",
                "config": _copy(config),
                "created_at": _now(),
            }
            conn.execute(insert(experiments).values(**row))
            self._audit(
                conn,
                tenant,
                actor,
                "experiment.created",
                row["id"],
                {"scope": scope, "mode": mode, "config_hash": content_hash(config)},
            )
            return row

    @staticmethod
    def _experiment_visible(tenant: str, actor: str):
        return and_(
            experiments.c.tenant == tenant, or_(experiments.c.owner == actor, experiments.c.scope == "tenant")
        )

    def get_experiment(self, tenant: str, actor: str, experiment_id: str) -> dict[str, Any] | None:
        with self.engine.connect() as conn:
            row = (
                conn.execute(
                    select(experiments).where(
                        self._experiment_visible(tenant, actor), experiments.c.id == experiment_id
                    )
                )
                .mappings()
                .first()
            )
            return dict(row) if row else None

    def list_experiments(self, tenant: str, actor: str) -> list[dict[str, Any]]:
        with self.engine.connect() as conn:
            return [
                dict(row)
                for row in conn.execute(
                    select(experiments)
                    .where(self._experiment_visible(tenant, actor))
                    .order_by(experiments.c.created_at.desc())
                    .limit(200)
                ).mappings()
            ]

    def _validate_experiment_request(
        self, conn: Connection, tenant: str, actor: str, request: dict[str, Any]
    ) -> dict[str, Any] | None:
        context = request.get("experiment")
        if context is None:
            return None
        if not isinstance(context, dict):
            raise StateConflict("Invalid experiment context")
        study = (
            conn.execute(
                select(experiments).where(
                    self._experiment_visible(tenant, actor), experiments.c.id == context.get("id")
                )
            )
            .mappings()
            .first()
        )
        variant = request.get("research", {}).get("strategy")
        if (
            study is None
            or variant not in {"baseline", "evidence_first"}
            or context.get("config_hash") != content_hash(study["config"])
            or context.get("mode") != study["mode"]
            or context.get("version") != study["version"]
            or study["config"].get("strategy_version") != STRATEGY_VERSION
            or study["config"].get("workflow_version") != WORKFLOW_VERSION
            or context.get("blind_label") not in {"报告 A", "报告 B"}
            or not re.fullmatch(r"[0-9a-f]{64}", str(context.get("pair_key", "")))
            or request.get("execution_policy") != study["config"].get("execution_policy")
        ):
            raise StateConflict("Experiment configuration or authorized assignment does not match")
        if study["mode"] == "online" and variant != assigned_variant(
            study["id"], tenant, actor, study["version"]
        ):
            raise StateConflict("Experiment arm must be assigned by the server")
        return dict(study)

    @staticmethod
    def _experiment_event(
        conn: Connection, run_id: str, event_name: str, payload: dict[str, Any], occurrence: str
    ) -> None:
        for sample in conn.execute(
            select(experiment_samples.c.experiment_id).where(experiment_samples.c.run_id == run_id)
        ).mappings():
            event_id = content_hash(
                {
                    "study": sample["experiment_id"],
                    "run": run_id,
                    "event": event_name,
                    "occurrence": occurrence,
                }
            )
            if conn.execute(select(experiment_events.c.id).where(experiment_events.c.id == event_id)).first():
                continue
            conn.execute(
                insert(experiment_events).values(
                    id=event_id,
                    experiment_id=sample["experiment_id"],
                    run_id=run_id,
                    event=event_name,
                    payload=_copy(payload),
                    created_at=_now(),
                )
            )

    def experiment_sample_rows(
        self, tenant: str, actor: str, experiment_id: str, *, aggregate: bool = False
    ) -> list[dict[str, Any]]:
        """Internal metric projection. Aggregate permission is enforced by the service.

        Even aggregate reads never select questions, documents, feedback or full reports.
        """
        observations = runs.c.result["report"]["assessment"]["observations"]
        observation_type = (
            func.json_typeof(observations) if self.is_postgres else func.json_type(observations)
        )
        query = (
            select(
                experiment_samples,
                runs.c.status,
                runs.c.updated_at,
                runs.c.request["research"]["dataset"]["synthetic"].as_boolean().label("synthetic"),
                runs.c.result["report"]["revision"].as_integer().label("revision"),
                runs.c.result["report"]["status"].as_string().label("report_status"),
                runs.c.result["report"]["model_usage"].label("model_usage"),
                runs.c.result["report"]["assessment"]["status"].as_string().label("assessment_status"),
                runs.c.result["report"]["question_answer"]["status"].as_string().label("answer_status"),
                runs.c.result["report"]["question_answer"]["structure_coverage"]
                .as_string()
                .label("answer_coverage"),
                case((observation_type == "array", func.json_array_length(observations)), else_=0).label(
                    "assessment_observation_count"
                ),
                runs.c.request["execution_policy"]["workflow_version"].as_string().label("workflow_version"),
                experiment_ratings.c.business_correctness,
                experiment_ratings.c.citation_faithfulness,
                experiment_ratings.c.usefulness,
                experiment_evaluations.c.business_correctness.label("evaluation_business_correctness"),
                experiment_evaluations.c.citation_faithfulness.label("evaluation_citation_faithfulness"),
                experiment_evaluations.c.usefulness.label("evaluation_usefulness"),
                experiment_evaluations.c.run_status_at_evaluation.label("evaluation_run_status"),
            )
            .select_from(
                experiment_samples.join(runs, experiment_samples.c.run_id == runs.c.id)
                .outerjoin(
                    experiment_ratings,
                    and_(
                        experiment_ratings.c.experiment_id == experiment_samples.c.experiment_id,
                        experiment_ratings.c.run_id == runs.c.id,
                        experiment_ratings.c.revision == runs.c.result["report"]["revision"].as_integer(),
                        experiment_ratings.c.actor == runs.c.actor,
                    ),
                )
                .outerjoin(
                    report_fingerprints,
                    and_(
                        report_fingerprints.c.run_id == runs.c.id,
                        report_fingerprints.c.tenant == runs.c.tenant,
                        report_fingerprints.c.actor == runs.c.actor,
                        report_fingerprints.c.revision == runs.c.result["report"]["revision"].as_integer(),
                        report_fingerprints.c.hash_version == REPORT_HASH_VERSION,
                    ),
                )
                .outerjoin(
                    experiment_evaluations,
                    and_(
                        experiment_evaluations.c.experiment_id == experiment_samples.c.experiment_id,
                        experiment_evaluations.c.run_id == runs.c.id,
                        experiment_evaluations.c.tenant == runs.c.tenant,
                        experiment_evaluations.c.actor == runs.c.actor,
                        experiment_evaluations.c.revision == report_fingerprints.c.revision,
                        experiment_evaluations.c.report_hash == report_fingerprints.c.report_hash,
                        experiment_evaluations.c.version == EVALUATION_VERSION,
                        runs.c.status.in_(EVALUABLE_STATUSES),
                    ),
                )
            )
            .where(
                experiment_samples.c.experiment_id == experiment_id,
                experiment_samples.c.tenant == tenant,
                runs.c.tenant == tenant,
                runs.c.actor == experiment_samples.c.actor,
            )
        )
        if not aggregate:
            query = query.where(experiment_samples.c.actor == actor)
        with self.engine.connect() as conn:
            return [
                dict(row) for row in conn.execute(query.order_by(experiment_samples.c.created_at)).mappings()
            ]

    def get_experiment_sample(
        self, tenant: str, actor: str, experiment_id: str, run_id: str
    ) -> dict[str, Any] | None:
        with self.engine.connect() as conn:
            sample = (
                conn.execute(
                    select(experiment_samples).where(
                        experiment_samples.c.tenant == tenant,
                        experiment_samples.c.actor == actor,
                        experiment_samples.c.experiment_id == experiment_id,
                        experiment_samples.c.run_id == run_id,
                    )
                )
                .mappings()
                .first()
            )
            if sample is None:
                return None
            run = (
                conn.execute(
                    select(runs).where(runs.c.tenant == tenant, runs.c.actor == actor, runs.c.id == run_id)
                )
                .mappings()
                .first()
            )
            if run is None:
                return None
            rating = (
                conn.execute(
                    select(experiment_ratings).where(
                        experiment_ratings.c.experiment_id == experiment_id,
                        experiment_ratings.c.run_id == run_id,
                        experiment_ratings.c.actor == actor,
                    )
                )
                .mappings()
                .first()
            )
            report = evaluable_report(dict(run))
            evaluation = None
            evaluation_conflict = False
            if report is not None:
                previous_evaluation = (
                    conn.execute(
                        select(experiment_evaluations).where(
                            experiment_evaluations.c.experiment_id == experiment_id,
                            experiment_evaluations.c.run_id == run_id,
                            experiment_evaluations.c.tenant == tenant,
                            experiment_evaluations.c.actor == actor,
                            experiment_evaluations.c.revision == report["revision"],
                            experiment_evaluations.c.version == EVALUATION_VERSION,
                        )
                    )
                    .mappings()
                    .first()
                )
                if previous_evaluation is not None:
                    evaluation_conflict = previous_evaluation["report_hash"] != evaluation_report_hash(report)
                    if not evaluation_conflict:
                        evaluation = previous_evaluation
            events = [
                dict(row)
                for row in conn.execute(
                    select(
                        experiment_events.c.event, experiment_events.c.payload, experiment_events.c.created_at
                    )
                    .where(
                        experiment_events.c.experiment_id == experiment_id,
                        experiment_events.c.run_id == run_id,
                    )
                    .order_by(experiment_events.c.created_at)
                ).mappings()
            ]
            return {
                "sample": dict(sample),
                "run": dict(run),
                "rating": dict(rating) if rating else None,
                "evaluation": dict(evaluation) if evaluation else None,
                "evaluation_conflict": evaluation_conflict,
                "events": events,
            }

    @staticmethod
    def _report_fingerprint(conn: Connection, run: dict[str, Any]) -> None:
        """Small transactional projection; aggregates never fetch private reports."""
        if not run.get("request", {}).get("experiment"):
            return
        conn.execute(delete(report_fingerprints).where(report_fingerprints.c.run_id == run["id"]))
        report = evaluable_report(run)
        if report is not None:
            conn.execute(
                insert(report_fingerprints).values(
                    run_id=run["id"],
                    tenant=run["tenant"],
                    actor=run["actor"],
                    revision=report["revision"],
                    report_hash=evaluation_report_hash(report),
                    hash_version=REPORT_HASH_VERSION,
                )
            )

    def evaluate_experiment_sample(
        self,
        tenant: str,
        actor: str,
        experiment_id: str,
        run_id: str,
        values: dict[str, Any],
        *,
        execution_policy: dict[str, Any],
    ) -> dict[str, Any]:
        """Evaluate a stable owned report without approving or resuming its graph."""
        for field in ("business_correctness", "citation_faithfulness", "usefulness"):
            if type(values.get(field)) is not int or not 1 <= values[field] <= 5:
                raise ValueError("Quality scores must be integers from 1 to 5")
        if (
            type(values.get("expected_revision")) is not int
            or not 0 <= values["expected_revision"] <= 2
            or not isinstance(values.get("expected_report_hash"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", values["expected_report_hash"])
            or not isinstance(values.get("comment", ""), str)
            or not 3 <= len(values.get("comment", "").strip()) <= 1000
        ):
            raise ValueError("Invalid version-bound evaluation")
        with self._write() as conn:
            self._head(conn, tenant)
            self._runtime_allowed(conn, tenant, actor, "research:review")
            query = select(runs).where(
                runs.c.tenant == tenant,
                runs.c.actor == actor,
                runs.c.id == run_id,
                select(experiment_samples.c.run_id)
                .where(
                    experiment_samples.c.experiment_id == experiment_id,
                    experiment_samples.c.run_id == runs.c.id,
                    experiment_samples.c.actor == actor,
                    experiment_samples.c.tenant == tenant,
                )
                .exists(),
            )
            if self.is_postgres:
                query = query.with_for_update()
            run = conn.execute(query).mappings().first()
            if run is None:
                raise StateConflict("Experiment sample is unavailable")
            study = (
                conn.execute(
                    select(experiments).where(
                        experiments.c.id == experiment_id, self._experiment_visible(tenant, actor)
                    )
                )
                .mappings()
                .first()
            )
            if (
                study is None
                or study["config"].get("workflow_version") != WORKFLOW_VERSION
                or study["config"].get("execution_policy") != execution_policy
                or run["request"].get("execution_policy") != execution_policy
            ):
                raise StateConflict("Report workflow or execution policy is incompatible with evaluation")
            report = evaluable_report(dict(run))
            if report is None:
                raise StateConflict("Only a stable current report can be evaluated")
            semantic_hash = evaluation_report_hash(report)
            if (
                values["expected_revision"] != report["revision"]
                or values["expected_report_hash"] != semantic_hash
            ):
                raise StateConflict("Evaluation targets a stale report revision or content hash")
            self._report_fingerprint(conn, dict(run))
            row = {
                "experiment_id": experiment_id,
                "run_id": run_id,
                "revision": report["revision"],
                "tenant": tenant,
                "actor": actor,
                "version": EVALUATION_VERSION,
                "report_hash": semantic_hash,
                **{
                    key: values[key]
                    for key in ("business_correctness", "citation_faithfulness", "usefulness")
                },
                "comment": values["comment"].strip(),
            }
            found = (
                conn.execute(
                    select(experiment_evaluations).where(
                        experiment_evaluations.c.experiment_id == experiment_id,
                        experiment_evaluations.c.run_id == run_id,
                        experiment_evaluations.c.revision == report["revision"],
                    )
                )
                .mappings()
                .first()
            )
            if found:
                if any(found[key] != value for key, value in row.items()):
                    raise StateConflict("An evaluation of this revision cannot be changed")
                return dict(found)
            row.update(
                raw_report_hash=content_hash(report),
                report_snapshot=_copy(report),
                run_status_at_evaluation=run["status"],
                workflow_version=WORKFLOW_VERSION,
                assessment_policy_version=report.get(
                    "assessment_policy_version",
                    study["config"].get("assessment_policy_version", "legacy-unspecified"),
                ),
                created_at=_now(),
            )
            conn.execute(insert(experiment_evaluations).values(**row))
            self._experiment_event(
                conn,
                run_id,
                "evaluated",
                {
                    "revision": report["revision"],
                    "report_hash": semantic_hash,
                    "version": EVALUATION_VERSION,
                },
                f"evaluation:{report['revision']}",
            )
            self._audit(
                conn,
                tenant,
                actor,
                "experiment.evaluated",
                run_id,
                {
                    "experiment_id": experiment_id,
                    "revision": report["revision"],
                    "report_hash": semantic_hash,
                    "evaluation_hash": content_hash(row),
                },
            )
            return row

    def rate_experiment_sample(
        self, tenant: str, actor: str, experiment_id: str, run_id: str, values: dict[str, Any]
    ) -> dict[str, Any]:
        for field in ("business_correctness", "citation_faithfulness", "usefulness"):
            if type(values.get(field)) is not int or not 1 <= values[field] <= 5:
                raise ValueError("Quality scores must be integers from 1 to 5")
        with self._write() as conn:
            self._head(conn, tenant)
            self._runtime_allowed(conn, tenant, actor, "research:review")
            query = select(runs).where(
                runs.c.tenant == tenant,
                runs.c.actor == actor,
                runs.c.id == run_id,
                select(experiment_samples.c.run_id)
                .where(
                    experiment_samples.c.experiment_id == experiment_id,
                    experiment_samples.c.run_id == runs.c.id,
                    experiment_samples.c.actor == actor,
                    experiment_samples.c.tenant == tenant,
                )
                .exists(),
            )
            if self.is_postgres:
                query = query.with_for_update()
            run = conn.execute(query).mappings().first()
            if run is None:
                raise StateConflict("Experiment sample is unavailable")
            report = (run["result"] or {}).get("report", {})
            if (
                run["status"] != "completed"
                or report.get("status") != "completed"
                or type(values.get("expected_revision")) is not int
                or values["expected_revision"] != report.get("revision")
            ):
                raise StateConflict("Only the current completed report may be rated")
            row = {
                "experiment_id": experiment_id,
                "run_id": run_id,
                "actor": actor,
                "revision": values["expected_revision"],
                **{
                    key: values[key]
                    for key in ("business_correctness", "citation_faithfulness", "usefulness")
                },
                "comment": str(values.get("comment", ""))[:1000],
            }
            found = (
                conn.execute(
                    select(experiment_ratings).where(
                        experiment_ratings.c.experiment_id == experiment_id,
                        experiment_ratings.c.run_id == run_id,
                    )
                )
                .mappings()
                .first()
            )
            if found:
                if any(found[key] != value for key, value in row.items()):
                    raise StateConflict("A completed evaluation cannot be changed")
                return dict(found)
            row["created_at"] = _now()
            conn.execute(insert(experiment_ratings).values(**row))
            self._experiment_event(conn, run_id, "rated", {"revision": row["revision"]}, "rating")
            self._audit(
                conn,
                tenant,
                actor,
                "experiment.rated",
                run_id,
                {"experiment_id": experiment_id, "rating_hash": content_hash(row)},
            )
            return row

    @contextmanager
    def execution_lock(self, run_id: str) -> Iterator[None]:
        """Fence duplicate graph executions across PostgreSQL worker processes.

        Hold this session-level advisory lock while driving the graph. Its
        connection must stay checked out until graph execution has stopped.
        SQLite is a single-worker development deployment; this is a no-op there.
        """
        if not self.is_postgres:
            yield
            return
        key = int.from_bytes(hashlib.sha256(run_id.encode()).digest()[:8], "big", signed=True)
        with self.engine.connect() as conn:
            acquired = conn.exec_driver_sql("SELECT pg_try_advisory_lock(%s)", (key,)).scalar_one()
            if not acquired:
                raise ExecutionBusy("Run is executing in another worker")
            try:
                yield
            finally:
                conn.exec_driver_sql("SELECT pg_advisory_unlock(%s)", (key,))
