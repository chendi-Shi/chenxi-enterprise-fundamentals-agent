"""Presentation and aggregate classification, never a business-quality verdict."""

from __future__ import annotations

from typing import Any


def assessment_summary(status: Any, observation_count: Any = 0) -> dict[str, Any]:
    known = (
        status if isinstance(status, str) and status in {"available", "failed", "unavailable"} else "unknown"
    )
    count = observation_count if type(observation_count) is int and observation_count >= 0 else 0
    return {
        "status": known,
        "observation_count": count,
        "content_available": known == "available" and count > 0,
    }


def report_assessment_summary(report: Any) -> dict[str, Any]:
    assessment = report.get("assessment") if isinstance(report, dict) else None
    if not isinstance(assessment, dict):
        return assessment_summary(None)
    observations = assessment.get("observations")
    return assessment_summary(
        assessment.get("status"), len(observations) if isinstance(observations, list) else 0
    )
