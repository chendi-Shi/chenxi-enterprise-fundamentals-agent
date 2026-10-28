"""Verify Java gateway identity; never accept model-supplied identity or roles."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from functools import lru_cache

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator

from .tools import Principal


class AuthenticationError(ValueError):
    pass


class Claims(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    sub: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:@-]+$")
    tenant: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:@-]+$")
    permissions: list[str] = Field(max_length=32)
    iat: int
    exp: int
    nonce: str = Field(min_length=16, max_length=100)


class PrincipalRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    subject: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:@-]+$")
    tenant: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:@-]+$")
    permissions: list[str] = Field(max_length=32)

    @field_validator("permissions")
    @classmethod
    def explicit_permissions(cls, values: list[str]) -> list[str]:
        if len(set(values)) != len(values) or any(
            not re.fullmatch(r"[a-z][a-z0-9_-]*:[a-z][a-z0-9_-]*", value) for value in values
        ):
            raise ValueError("Permissions must be unique explicit capability names")
        return values


@lru_cache(maxsize=16)
def parse_principal_registry(registry_json: str) -> tuple[Principal, ...]:
    """Fail at startup for ambiguous/invalid policy, without echoing raw config."""
    try:
        records = TypeAdapter(list[PrincipalRecord]).validate_json(registry_json)
    except (ValueError, TypeError):
        raise ValueError("PRINCIPALS_JSON must be a strict identity registry") from None
    if not 1 <= len(records) <= 10_000:
        raise ValueError("PRINCIPALS_JSON must contain between 1 and 10000 identities")
    if len({record.subject for record in records}) != len(records):
        raise ValueError("PRINCIPALS_JSON contains duplicate subjects")
    return tuple(
        Principal(subject=record.subject, tenant=record.tenant, permissions=frozenset(record.permissions))
        for record in records
    )


def sign_request(secret: str, claims: dict, method: str, path: str, body: bytes) -> tuple[str, str]:
    encoded = (
        base64.urlsafe_b64encode(json.dumps(claims, separators=(",", ":"), ensure_ascii=False).encode())
        .decode()
        .rstrip("=")
    )
    message = "\n".join((encoded, method.upper(), path, hashlib.sha256(body).hexdigest()))
    return encoded, hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


def verify_request(
    secret: str,
    encoded: str,
    signature: str,
    method: str,
    path: str,
    body: bytes,
    registry_json: str,
    now: int | None = None,
) -> tuple[Principal, Claims]:
    if len(encoded) > 8192 or len(signature) != 64:
        raise AuthenticationError("Invalid service identity")
    message = "\n".join((encoded, method.upper(), path, hashlib.sha256(body).hexdigest()))
    expected = hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        raise AuthenticationError("Invalid gateway signature")
    try:
        claims = Claims.model_validate_json(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
    except Exception as exc:
        raise AuthenticationError("Invalid service claims") from exc
    current = int(time.time()) if now is None else now
    if not claims.iat - 5 <= current < claims.exp or not 0 < claims.exp - claims.iat <= 60:
        raise AuthenticationError("Expired service identity")
    principal = resolve_principal(registry_json, claims.sub)
    if principal.tenant != claims.tenant or not set(claims.permissions).issubset(principal.permissions):
        raise AuthenticationError("Identity or permission mismatch")
    return Principal(
        subject=principal.subject, tenant=principal.tenant, permissions=frozenset(claims.permissions)
    ), claims


def resolve_principal(registry_json: str, subject: str) -> Principal:
    for principal in parse_principal_registry(registry_json):
        if principal.subject == subject:
            return principal
    raise AuthenticationError("Identity revoked or unavailable")


def runtime_principal(principal: Principal, database) -> Principal:
    """Persistent policy only subtracts from signed/registered capabilities."""
    return Principal(
        principal.subject,
        principal.tenant,
        database.effective_permissions(principal.tenant, principal.subject, principal.permissions),
    )
