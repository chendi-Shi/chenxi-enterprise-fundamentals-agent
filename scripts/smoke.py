"""Exercise the running Java gateway, Python API, worker and durable review flow.

Run from any directory with the project's Python environment::

    python scripts/smoke.py --base-url http://127.0.0.1:8080

Only the synthetic examples are uploaded. The token is read from a local file;
neither credentials nor response bodies are printed or written to the summary.
Each worker wait has a hard deadline of at most 900 seconds. Failed requests are
not retried implicitly; a new invocation creates a separate synthetic run.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ANALYSIS_DATE = date(2026, 10, 28)
QUESTION = "核验毛利率变化、现金流与营运资金、行业供需和债务风险；保留原文证据与待核验事项。"


class SmokeFailure(Exception):
    """Contains only a script-defined error code, never a server response."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def digest(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class Smoke:
    def __init__(self, client: httpx.Client, token: str, wait_seconds: float, summary: dict[str, Any]):
        self.client = client
        self.token = token
        self.wait_seconds = wait_seconds
        self.summary = summary

    def check(self, condition: bool, name: str) -> None:
        self.summary["checks"].append({"name": name, "passed": bool(condition)})
        if not condition:
            raise SmokeFailure(name)

    def request(
        self,
        method: str,
        path: str,
        expected: int,
        *,
        authenticated: bool = True,
        payload: Any = None,
        headers: dict[str, str] | None = None,
        timeout: float = 20,
    ) -> httpx.Response:
        request_headers = dict(headers or {})
        if authenticated:
            request_headers["Authorization"] = f"Bearer {self.token}"
        try:
            response = self.client.request(
                method, path, headers=request_headers, json=payload, timeout=timeout
            )
        except httpx.TimeoutException:
            raise SmokeFailure("http_request_timeout") from None
        except httpx.HTTPError:
            raise SmokeFailure("http_transport_failure") from None
        if response.status_code != expected:
            self.summary["http_failure"] = {
                "method": method,
                "path": path,
                "expected_status": expected,
                "actual_status": response.status_code,
            }
            raise SmokeFailure("unexpected_http_status")
        return response

    @staticmethod
    def object_response(response: httpx.Response) -> dict[str, Any]:
        try:
            data = response.json()
        except (ValueError, UnicodeError):
            raise SmokeFailure("response_not_json") from None
        if not isinstance(data, dict):
            raise SmokeFailure("response_not_object")
        return data

    def wait_for(self, run_id: str, target: str, revision: int) -> dict[str, Any]:
        started = time.monotonic()
        deadline = started + self.wait_seconds
        polls = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SmokeFailure(f"worker_deadline_{target}_revision_{revision}")
            row = self.object_response(
                self.request("GET", f"/api/runs/{run_id}", 200, timeout=min(20, remaining))
            )
            polls += 1
            if time.monotonic() > deadline:
                raise SmokeFailure(f"worker_deadline_{target}_revision_{revision}")
            result = row.get("result") or {}
            report = result.get("report") or {}
            status = row.get("status")
            if status == target and report.get("revision") == revision:
                self.summary.setdefault("waits", []).append(
                    {
                        "target": target,
                        "revision": revision,
                        "seconds": round(time.monotonic() - started, 3),
                        "polls": polls,
                    }
                )
                self.check(True, f"worker_{target}_revision_{revision}")
                return row
            if status not in {"queued", "running"}:
                # Store only bounded known status fields, without errors/report text.
                self.summary["worker_failure"] = {
                    "status": status
                    if status in {"waiting_review", "completed", "rejected", "failed", "blocked"}
                    else "unknown",
                    "expected_status": target,
                    "expected_revision": revision,
                }
                raise SmokeFailure("unexpected_worker_state")
            time.sleep(min(0.5, max(0, deadline - time.monotonic())))

    def verify_report(
        self,
        row: dict[str, Any],
        resources: dict[str, dict[str, Any]],
        revision: int,
        expected_status: str = "needs_review",
    ) -> dict[str, Any]:
        report = (row.get("result") or {}).get("report")
        self.check(isinstance(report, dict), f"report_exists_revision_{revision}_{expected_status}")
        assert isinstance(report, dict)  # type narrowing; check() enforces the contract even under -O.
        self.check(
            report.get("revision") == revision and report.get("status") == expected_status,
            f"report_state_revision_{revision}_{expected_status}",
        )
        self.check(
            report.get("company_id") == "DEMO-AI"
            and report.get("as_of") == ANALYSIS_DATE.isoformat()
            and report.get("synthetic") is True,
            f"report_snapshot_revision_{revision}_{expected_status}",
        )
        finance = report.get("finance") or {}
        self.check(
            finance.get("status") != "blocked" and bool(finance.get("metrics")),
            f"financial_results_revision_{revision}_{expected_status}",
        )
        evidence = report.get("evidence")
        self.check(
            isinstance(evidence, list) and len(evidence) > 0,
            f"sources_present_revision_{revision}_{expected_status}",
        )
        future_ids = {
            key
            for key, resource in resources.items()
            if date.fromisoformat(resource["payload"]["available_at"]) > ANALYSIS_DATE
        }
        source_ids: set[str] = set()
        for citation in evidence:
            if not isinstance(citation, dict):
                raise SmokeFailure("invalid_citation_shape")
            resource = resources.get(citation.get("doc_id"))
            if resource is None or citation.get("doc_id") in future_ids:
                raise SmokeFailure("citation_outside_authorized_as_of_snapshot")
            payload = resource["payload"]
            if (
                citation.get("available_at") != payload["available_at"]
                or date.fromisoformat(citation["available_at"]) > ANALYSIS_DATE
                or citation.get("company_id") != payload["company_id"]
                or citation.get("title") != payload["title"]
                or citation.get("source_uri") != payload["source_uri"]
                or citation.get("sha256") != resource["content_hash"]
                or citation.get("content_hash") != resource["content_hash"]
                or not isinstance(citation.get("quote"), str)
                or not citation["quote"]
                or citation["quote"] not in payload["text"]
                or not citation.get("locator")
                or not citation.get("chunk_id")
            ):
                raise SmokeFailure("citation_source_binding_invalid")
            source_ids.add(citation["doc_id"])
        self.check(True, f"citations_match_uploaded_sources_revision_{revision}_{expected_status}")
        provenance = report.get("document_provenance") or {}
        self.check(
            set(provenance.get("excluded_future_ids", [])) == future_ids
            and bool(future_ids)
            and not future_ids.intersection(provenance.get("active_document_ids", [])),
            f"future_documents_excluded_revision_{revision}_{expected_status}",
        )
        self.summary["report"] = {
            "revision": revision,
            "status": expected_status,
            "evidence_count": len(evidence),
            "source_count": len(source_ids),
            "excluded_future_count": len(future_ids),
        }
        return report

    def run(self) -> None:
        health = self.object_response(self.request("GET", "/health", 200, authenticated=False))
        self.check(
            health.get("status") == "ok" and health.get("component") == "java-gateway", "gateway_health"
        )
        shell = self.request("GET", "/", 200, authenticated=False)
        self.check(
            "text/html" in shell.headers.get("content-type", "") and "<html" in shell.text.lower(),
            "public_shell",
        )
        self.request("GET", "/api/status", 401, authenticated=False)
        self.check(True, "unauthenticated_protected_route_401")
        status = self.object_response(self.request("GET", "/api/status", 200))
        self.check(status.get("framework") == "LangGraph Python", "authenticated_python_api")
        self.summary["model_mode"] = (
            status.get("model_mode")
            if status.get("model_mode") in {"gateway", "rules_preview"}
            else "unknown"
        )

        dataset = json.loads((PROJECT_ROOT / "examples" / "financials.json").read_text(encoding="utf-8-sig"))
        documents = json.loads((PROJECT_ROOT / "examples" / "docs.json").read_text(encoding="utf-8-sig"))
        self.check(
            dataset.get("synthetic") is True
            and isinstance(documents, list)
            and len(documents) == 3
            and all(document.get("synthetic") is True for document in documents),
            "synthetic_fixtures_only",
        )
        uploaded = self.object_response(self.request("POST", "/api/datasets", 201, payload=dataset))
        dataset_id = str(UUID(uploaded["id"]))
        self.check(uploaded.get("content_hash") == digest(uploaded["payload"]), "dataset_content_hash")
        resources: dict[str, dict[str, Any]] = {}
        for document in documents:
            resource = self.object_response(self.request("POST", "/api/documents", 201, payload=document))
            resource_id = str(UUID(resource["id"]))
            self.check(
                resource.get("content_hash") == digest(resource["payload"]),
                f"document_content_hash_{len(resources) + 1}",
            )
            resources[resource_id] = resource
        self.summary["uploads"] = {"datasets": 1, "documents": len(resources)}

        batch_id = str(uuid4())
        self.summary["batch_id"] = batch_id
        submission = {
            "dataset_id": dataset_id,
            "document_ids": list(resources),
            "question": QUESTION + f" 本次合成验收批次：{batch_id}。",
            "as_of": ANALYSIS_DATE.isoformat(),
        }
        headers = {"Idempotency-Key": f"smoke-{uuid4()}"}
        initial = self.object_response(
            self.request("POST", "/api/runs", 202, payload=submission, headers=headers)
        )
        run_id = str(UUID(initial["id"]))
        self.summary["run_id"] = run_id
        repeated = self.object_response(
            self.request("POST", "/api/runs", 202, payload=submission, headers=headers)
        )
        self.check(repeated.get("id") == run_id, "idempotent_submission_same_run")

        first = self.wait_for(run_id, "waiting_review", 0)
        self.verify_report(first, resources, 0)
        feedback = "合成验收修订：复核现金流与营运资金的原文证据，保留尚未核验事项。"
        self.request(
            "POST",
            f"/api/runs/{run_id}/review",
            202,
            payload={"decision": "revise", "expected_revision": 0, "feedback": feedback},
        )
        revised = self.wait_for(run_id, "waiting_review", 1)
        report = self.verify_report(revised, resources, 1)
        self.check(report.get("reviewer_feedback") == feedback, "revision_preserves_reviewer_feedback")

        self.request(
            "POST",
            f"/api/runs/{run_id}/review",
            409,
            payload={"decision": "approve", "expected_revision": 0, "feedback": "stale smoke review"},
        )
        self.check(True, "stale_review_revision_409")
        unchanged = self.object_response(self.request("GET", f"/api/runs/{run_id}", 200))
        self.check(
            unchanged.get("status") == "waiting_review"
            and (unchanged.get("result") or {}).get("report", {}).get("revision") == 1,
            "stale_review_does_not_enqueue",
        )
        self.request(
            "POST",
            f"/api/runs/{run_id}/review",
            202,
            payload={"decision": "approve", "expected_revision": 1, "feedback": "合成流程验收通过。"},
        )
        final = self.wait_for(run_id, "completed", 1)
        self.verify_report(final, resources, 1, "completed")
        audit = self.object_response(self.request("GET", "/api/audit", 200))
        self.check(
            audit.get("verified") is True
            and isinstance(audit.get("events"), list)
            and len(audit["events"]) > 0,
            "audit_hash_chain_verified",
        )
        self.check(any(event.get("resource_id") == run_id for event in audit["events"]), "run_audit_recorded")
        self.summary["audit_event_count"] = len(audit["events"])


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    parser.add_argument("--token-file", type=Path, default=PROJECT_ROOT / ".runtime" / "client-token.txt")
    parser.add_argument(
        "--wait-seconds", type=float, default=90, help="Maximum per worker wait, 1–900 seconds"
    )
    parser.add_argument("--output", type=Path, default=PROJECT_ROOT / ".runtime" / "smoke-result.json")
    args = parser.parse_args()
    parsed = urlsplit(args.base_url)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
    ):
        parser.error("--base-url must be an HTTP(S) origin without credentials, path, query or fragment")
    if not 1 <= args.wait_seconds <= 900:
        parser.error("--wait-seconds must be between 1 and 900")
    summary: dict[str, Any] = {"schema_version": 1, "started_at": utc_now(), "status": "failed", "checks": []}
    started = time.monotonic()
    try:
        token = args.token_file.read_text(encoding="utf-8-sig").strip()
        if not 32 <= len(token) <= 512 or any(character.isspace() for character in token):
            raise SmokeFailure("invalid_token_file")
        # No ambient proxy/auth configuration and no redirects carrying credentials.
        with httpx.Client(
            base_url=args.base_url.rstrip("/"), follow_redirects=False, trust_env=False
        ) as client:
            Smoke(client, token, args.wait_seconds, summary).run()
        summary["status"] = "passed"
    except SmokeFailure as error:
        summary["error_code"] = str(error)
    except Exception as error:
        # Paths, credentials and response contents can occur in exception messages.
        summary["error_code"] = f"runner_{type(error).__name__}"
    summary["finished_at"] = utc_now()
    summary["duration_seconds"] = round(time.monotonic() - started, 3)
    try:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except OSError:
        print("Smoke FAILED: summary_write_failed", file=sys.stderr)
        return 1
    passed = sum(check["passed"] for check in summary["checks"])
    print(f"Smoke {summary['status'].upper()}: {passed} checks passed; summary: {args.output}")
    if summary["status"] != "passed":
        print(f"Failure code: {summary.get('error_code', 'unknown')}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
