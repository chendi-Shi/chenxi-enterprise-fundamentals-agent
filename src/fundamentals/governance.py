"""Runtime policy and conservative admission budgets; never a provider bill."""

from __future__ import annotations

import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Iterator

from pydantic import BaseModel, ConfigDict, Field, field_validator

ADMIN_PERMISSION = "admin:governance"


class GovernanceDenied(PermissionError):
    pass


class BudgetExceeded(RuntimeError):
    pass


class ModelAdmissionDenied(PermissionError):
    """Do not retry or send HTTP after this local admission failure."""


class GovernanceLimits(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    subject_research_daily: int = Field(default=30, ge=0, le=10000)
    tenant_research_daily: int = Field(default=100, ge=0, le=100000)
    subject_model_attempts_daily: int = Field(default=100, ge=0, le=100000)
    tenant_model_attempts_daily: int = Field(default=500, ge=0, le=1000000)
    subject_source_bytes: int = Field(default=20 * 1024 * 1024, ge=0, le=1024**4)
    tenant_source_bytes: int = Field(default=100 * 1024 * 1024, ge=0, le=1024**4)


class UpdateLimits(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_version: int = Field(ge=0)
    limits: GovernanceLimits


class UpdatePrincipal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_version: int = Field(ge=0)
    revoked: bool
    allowed_permissions: list[str] | None = Field(default=None, max_length=32)

    @field_validator("allowed_permissions")
    @classmethod
    def valid_permissions(cls, value):
        if value is not None:
            from .security import PrincipalRecord

            PrincipalRecord.explicit_permissions(value)
        return value


@dataclass
class _ModelScope:
    database: Any
    tenant: str
    subject: str
    permissions: frozenset[str]
    run_id: str | None
    lease_token: str | None
    deadline: float | None = None
    active: bool = True


_model_scope: ContextVar[_ModelScope | None] = ContextVar("governance_model_scope", default=None)


@contextmanager
def model_attempt_scope(
    database,
    tenant: str,
    subject: str,
    base_permissions,
    *,
    run_id: str | None = None,
    lease_token: str | None = None,
    deadline: float | None = None,
) -> Iterator[None]:
    scope = _ModelScope(database, tenant, subject, frozenset(base_permissions), run_id, lease_token, deadline)
    token = _model_scope.set(scope)
    try:
        yield
    finally:
        scope.active = False
        _model_scope.reset(token)


def reserve_model_attempt() -> None:
    """Called immediately before EACH provider HTTP attempt, including retries.

    Standalone unit adapters may omit a scope. The production worker always
    installs one. Reservations persist even if HTTP times out or a process dies;
    this intentionally overcounts unconfirmed attempts rather than refunding them.
    """
    scope = _model_scope.get()
    if scope is None:
        return
    if not scope.active or (scope.deadline is not None and time.time() >= scope.deadline):
        raise ModelAdmissionDenied("model_execution_scope_closed")
    try:
        scope.database.reserve_model_attempt(
            scope.tenant,
            scope.subject,
            scope.permissions,
            run_id=scope.run_id,
            lease_token=scope.lease_token,
        )
    except Exception as exc:
        # Storage outages are also fail-closed; do not leak backend exceptions.
        raise ModelAdmissionDenied("model_admission_denied") from exc
    # A to_thread reservation may return after its graph was cancelled. Keep
    # the durable reservation, but do not let a late thread start provider I/O.
    if not scope.active or (scope.deadline is not None and time.time() >= scope.deadline):
        raise ModelAdmissionDenied("model_execution_scope_closed")
