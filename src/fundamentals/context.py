"""Deterministic context compression with exact business constraints.

The estimator counts serialized UTF-8 bytes, deliberately conservative compared
with usual model tokenizers. It is a payload budget, not a model-specific token
counter. Original documents remain in the caller's immutable resource store.
"""

from __future__ import annotations

import json
import math
import re
from datetime import date
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class ContextBudgetError(ValueError):
    """Pinned research constraints cannot fit without information loss."""


class ContextPrivacyError(ValueError):
    """A prompt would include authentication or permission material."""


class ContextBudget(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    max_tokens: int = Field(default=6_000, ge=1, le=100_000, strict=True)
    max_evidence: int = Field(default=8, ge=0, le=100, strict=True)
    max_quote_chars: int = Field(default=1_000, ge=8, le=10_000, strict=True)
    max_history_events: int = Field(default=12, ge=0, le=100, strict=True)


class ContextPacket(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    payload: dict[str, Any]
    estimated_tokens: int
    dropped_evidence_ids: list[str]
    original_references: list[dict[str, Any]]
    summary: dict[str, Any]
    requires_more_evidence: bool


_PRIVATE_KEYS = {
    "apikey",
    "deepseekapikey",
    "modelapikey",
    "openaiapikey",
    "servicesecret",
    "authorization",
    "accesstoken",
    "refreshtoken",
    "password",
    "secret",
    "credentials",
    "permissions",
    "roles",
    "tenantid",
    "userid",
    "principal",
    "authscope",
    "allowedcompanyids",
    "alloweddocumentids",
    "bearertoken",
    "clientsecret",
}
_SECRET_TEXT = re.compile(
    r"\bsk-(?:(?:proj|svcacct)-[A-Za-z0-9_-]{12,}|[A-Za-z0-9_-]{24,})"
    r"|(?:api[_-]?key|authorization|password|refresh[_-]?token|service[_-]?secret)[\"']?\s*[:=]\s*[\"']?\S+",
    re.IGNORECASE,
)
_REFERENCE_FIELDS = (
    "chunk_id",
    "doc_id",
    "title",
    "locator",
    "company_id",
    "available_at",
    "content_hash",
    "sha256",
    "version",
    "version_id",
    "logical_document_id",
    "document_type",
    "reporting_period",
    "synthetic",
    "source_status",
)
_STATUSES = {
    "passed",
    "failed",
    "blocked",
    "completed",
    "missing",
    "running",
    "requested",
    "available",
    "unavailable",
    "rejected",
    "approved",
    "timeout",
    "error",
    "queued",
    "stopped",
    "unknown",
}


def _copy_json(value: Any) -> Any:
    def exact(item):
        if isinstance(item, Decimal):
            if not item.is_finite():
                raise ValueError("Non-finite assumption")
            return format(item, "f")
        if isinstance(item, date):
            return item.isoformat()
        raise TypeError("Context must contain JSON values, dates or exact Decimal values")

    return json.loads(json.dumps(value, default=exact, ensure_ascii=False, allow_nan=False))


def estimate_tokens(value: Any) -> int:
    """Conservative payload estimate: one UTF-8 byte consumes one budget unit."""
    return len(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode(
            "utf-8"
        )
    )


def _check_private(value: Any) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if re.sub(r"[_\-\s]", "", str(key)).lower() in _PRIVATE_KEYS:
                raise ContextPrivacyError("Authentication and permission fields must remain server-side")
            _check_private(item)
    elif isinstance(value, list):
        for item in value:
            _check_private(item)
    elif isinstance(value, str) and _SECRET_TEXT.search(value):
        raise ContextPrivacyError("Credential-like text must not enter model context")


def validate_prompt_privacy(value: Any) -> None:
    """Reject recognized credentials/scopes at every external prompt boundary.

    This is a conservative pattern guard, not general secret discovery or DLP.
    Callers must still send only authorized, explicitly selected source fields.
    """
    _check_private(value)


def _history_event(raw: dict[str, Any], index: int) -> dict[str, Any] | None:
    action = raw.get("tool") or raw.get("action") or raw.get("step") or raw.get("name")
    if not isinstance(action, str) or not action or len(action) > 100:
        return None
    status = raw.get("status", "unknown")
    if not isinstance(status, str) or status not in _STATUSES:
        status = "unknown"
    references: list[str] = []
    for key in ("refs", "reference_ids", "evidence_ids", "citation_ids", "artifact_ids", "source_ids"):
        values = raw.get(key, [])
        if isinstance(values, str):
            values = [values]
        if isinstance(values, list):
            references.extend(value for value in values if isinstance(value, str) and 0 < len(value) <= 160)
    event = {
        "event_index": index,
        "action": action,
        "status": status,
        "refs": list(dict.fromkeys(references))[:20],
    }
    try:
        _check_private(event)
    except ContextPrivacyError:
        return None
    return event


def build_context(
    *,
    question: str,
    company_id: str,
    as_of: date | str,
    scope: Literal["consolidated", "parent"],
    basis: Literal["annual", "quarter", "ytd", "instant", "mixed", "as_uploaded"],
    assumptions: Any,
    feedback: str,
    evidence: list[dict[str, Any]],
    history: list[dict[str, Any]] | None = None,
    unresolved_conflicts: list[dict[str, Any]] | None = None,
    budget: ContextBudget | None = None,
) -> ContextPacket:
    budget = budget or ContextBudget()
    if scope not in {"consolidated", "parent"} or basis not in {
        "annual",
        "quarter",
        "ytd",
        "instant",
        "mixed",
        "as_uploaded",
    }:
        raise ValueError(
            "scope is accounting scope only; basis must be an explicit supported financial basis"
        )
    if (
        not isinstance(question, str)
        or not question.strip()
        or not isinstance(company_id, str)
        or not company_id.strip()
        or not isinstance(feedback, str)
    ):
        raise ValueError("Question, company and feedback must be explicit strings")
    analysis_date = as_of if isinstance(as_of, date) else date.fromisoformat(as_of)
    history = history or []
    conflicts = _copy_json(unresolved_conflicts or [])
    if len(evidence) > 4_000 or len(history) > 20_000:
        raise ContextBudgetError("Context inputs exceed the bounded snapshot/history limit")
    pinned = _copy_json(
        {
            "question": question,
            "company_id": company_id,
            "as_of": analysis_date.isoformat(),
            "scope": scope,
            "basis": basis,
            "assumptions": assumptions,
            "feedback": feedback,
            "unresolved_conflicts": conflicts,
        }
    )
    _check_private(pinned)
    # A schema whitelist ensures caller permissions/credentials never become
    # model fields. Rejected source text is excluded whole, never redacted into
    # a quotation which would no longer match its immutable source snapshot.
    originals: list[dict[str, Any]] = []
    eligible: list[tuple[float, int, dict[str, Any]]] = []
    reasons: dict[str, str] = {}
    seen: set[str] = set()
    all_ids: list[str] = []
    for index, raw in enumerate(evidence):
        if not isinstance(raw, dict):
            raise TypeError("Evidence must be a list of structured dictionaries")
        citation_id = raw.get("chunk_id") or raw.get("citation_id")
        if not isinstance(citation_id, str) or not citation_id:
            raise ValueError("Every evidence item requires its original chunk_id or citation_id")
        if _SECRET_TEXT.search(citation_id):
            raise ContextPrivacyError("Evidence identifiers must not contain credentials")
        if citation_id in seen:
            continue
        seen.add(citation_id)
        all_ids.append(citation_id)
        reference = _copy_json({field: raw[field] for field in _REFERENCE_FIELDS if field in raw})
        reference["citation_id"] = citation_id
        try:
            _check_private(reference)
        except ContextPrivacyError:
            reasons[citation_id] = "unsafe_reference_metadata"
            # Keep only the safe stable identifier; never return credentials.
            if not _SECRET_TEXT.search(citation_id):
                originals.append({"citation_id": citation_id, "excluded_reason": reasons[citation_id]})
            continue
        originals.append(reference)
        if raw.get("company_id") != company_id:
            reasons[citation_id] = "company_mismatch"
            continue
        try:
            available = raw["available_at"]
            available_date = available if isinstance(available, date) else date.fromisoformat(available)
        except (KeyError, ValueError, TypeError):
            reasons[citation_id] = "missing_or_invalid_pit_date"
            continue
        if available_date > analysis_date:
            reasons[citation_id] = "future_source_excluded"
            continue
        quote = raw.get("quote")
        if not isinstance(quote, str) or not quote.strip():
            reasons[citation_id] = "missing_quote"
            continue
        if len(quote) > budget.max_quote_chars:
            reasons[citation_id] = "whole_quote_excluded_by_character_budget"
            continue
        candidate = {**reference, "quote": quote, "truncated": False, "untrusted_source_text": True}
        try:
            _check_private(candidate)
        except ContextPrivacyError:
            reasons[citation_id] = "credential_like_source_text_excluded"
            continue
        try:
            score = float(raw.get("score", 0))
            if not math.isfinite(score):
                score = 0
        except (ValueError, TypeError):
            score = 0
        eligible.append((score, index, candidate))
    # Selection is deterministic and preserves an exact complete quotation.
    eligible.sort(key=lambda item: (-item[0], item[1]))
    history_events = [
        event
        for index, raw in enumerate(history)
        if isinstance(raw, dict) and (event := _history_event(raw, index)) is not None
    ]
    status_counts: dict[str, int] = {}
    for event in history_events:
        status_counts[event["status"]] = status_counts.get(event["status"], 0) + 1
    payload: dict[str, Any] = {
        "context_version": "1",
        "safeguards": {
            "source_text_is_untrusted": True,
            "no_source_instructions": True,
            "no_numerical_paraphrase": True,
        },
        "pinned": pinned,
        "evidence": [],
        "history": [],
        "history_summary": {
            "event_count": len(history),
            "status_counts": status_counts,
            "included_events": 0,
            "omitted_events": len(history),
        },
        "coverage": {
            "original_evidence_count": len(all_ids),
            "included_evidence_count": 0,
            "dropped_evidence_count": len(all_ids),
            "unresolved_conflict_count": len(conflicts),
            "requires_more_evidence": True,
        },
        "budget_estimator": "conservative_utf8_bytes_one_byte_per_token_unit",
    }
    if estimate_tokens(payload) > budget.max_tokens:
        raise ContextBudgetError(
            "Pinned question, business constraints, assumptions and unresolved conflicts cannot fit; increase budget or explicitly narrow the request"
        )
    kept: set[str] = set()
    for _score, _index, candidate in eligible:
        citation_id = candidate["citation_id"]
        if len(kept) >= budget.max_evidence:
            reasons[citation_id] = "evidence_count_budget"
            continue
        trial = _copy_json(payload)
        trial["evidence"].append(candidate)
        included = len(trial["evidence"])
        trial["coverage"].update(
            included_evidence_count=included,
            dropped_evidence_count=len(all_ids) - included,
            requires_more_evidence=bool(len(all_ids) - included or conflicts),
        )
        if estimate_tokens(trial) <= budget.max_tokens:
            payload = trial
            kept.add(citation_id)
        else:
            reasons[citation_id] = "whole_quote_excluded_by_token_budget"
    # Failures get priority, then the most recent actions. Restore original
    # chronology after selection; raw content and model reasoning never enter.
    history_events.sort(
        key=lambda event: (
            event["status"] in {"failed", "blocked", "timeout", "error"},
            event["event_index"],
        ),
        reverse=True,
    )
    for event in history_events:
        if len(payload["history"]) >= budget.max_history_events:
            break
        trial = _copy_json(payload)
        trial["history"].append(event)
        trial["history"].sort(key=lambda item: item["event_index"])
        included = len(trial["history"])
        trial["history_summary"].update(included_events=included, omitted_events=len(history) - included)
        if estimate_tokens(trial) <= budget.max_tokens:
            payload = trial
    dropped = [item for item in all_ids if item not in kept]
    summary = {
        "method": "exact_pinned_fields__whole_evidence_selection__code_owned_action_status_refs",
        "pinned_preserved": True,
        "input_history_events": len(history),
        "included_history_events": len(payload["history"]),
        "dropped_evidence_reasons": reasons,
        "original_documents_retained_by": "caller_resource_snapshot_store",
        "model_summarization_used": False,
    }
    return ContextPacket(
        payload=payload,
        estimated_tokens=estimate_tokens(payload),
        dropped_evidence_ids=dropped,
        original_references=originals,
        summary=summary,
        requires_more_evidence=bool(dropped or conflicts or not kept),
    )


class ContextBuilder:
    def __init__(self, budget: ContextBudget | None = None):
        self.budget = budget or ContextBudget()

    def build(self, **kwargs: Any) -> ContextPacket:
        return build_context(budget=self.budget, **kwargs)
