"""Verify a deployed HTTPS gateway with two existing synthetic test identities.

Both identities must belong to the same tenant and have data/read/write and
research/read/run/review permissions. No identity or service configuration is
changed. The script uploads only bundled synthetic fixtures and creates two
research tasks; their configured model may run asynchronously.

Example:
    python scripts/cloud_isolation_smoke.py --base-url https://example.onrender.com

Tokens are read from local files, never command-line strings or environment
files. Only check names, test-created IDs and bounded status fields are saved.
This tests access isolation and deduplication, not report/model quality.
"""

from __future__ import annotations

import argparse
import copy
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class IsolationFailure(Exception):
    """A fixed local error code; never a response body or secret."""


def read_token(path: Path) -> str:
    token = path.read_text(encoding="utf-8-sig").strip()
    if not 32 <= len(token) <= 512 or any(character.isspace() for character in token):
        raise IsolationFailure("invalid_token_file")
    return token


class IsolationSmoke:
    def __init__(self, client: httpx.Client, tokens: dict[str, str], summary: dict[str, Any], timeout: float):
        self.client = client
        self.tokens = tokens
        self.summary = summary
        self.timeout = timeout

    def check(self, condition: bool, name: str) -> None:
        self.summary["checks"].append({"name": name, "passed": bool(condition)})
        if not condition:
            raise IsolationFailure(name)

    def request(
        self,
        identity: str | None,
        method: str,
        path: str,
        expected: int,
        payload: Any = None,
        *,
        key: str | None = None,
    ) -> Any:
        headers = {}
        if identity is not None:
            headers["Authorization"] = f"Bearer {self.tokens[identity]}"
        if key is not None:
            headers["Idempotency-Key"] = key
        try:
            response = self.client.request(method, path, headers=headers, json=payload, timeout=self.timeout)
        except httpx.TimeoutException:
            raise IsolationFailure("http_timeout") from None
        except httpx.HTTPError:
            raise IsolationFailure("http_transport_failure") from None
        if response.status_code != expected:
            self.summary["http_failure"] = {
                "identity": identity or "unauthenticated",
                "method": method,
                "path": path,
                "expected_status": expected,
                "actual_status": response.status_code,
            }
            raise IsolationFailure("unexpected_http_status")
        try:
            return response.json()
        except (ValueError, UnicodeError):
            raise IsolationFailure("response_not_json") from None

    @staticmethod
    def resource_id(response: Any) -> str:
        if not isinstance(response, dict):
            raise IsolationFailure("resource_response_not_object")
        return str(UUID(response["id"]))

    def hidden_run(self, reader: str, run_id: str, private_question: str) -> None:
        denied = self.request(reader, "GET", f"/api/runs/{run_id}", 404)
        self.check(
            private_question not in json.dumps(denied, ensure_ascii=False), f"{reader}_cannot_read_other_run"
        )
        listed = self.request(reader, "GET", "/api/runs", 200)
        self.check(
            isinstance(listed, list)
            and all(row.get("id") != run_id for row in listed)
            and private_question not in json.dumps(listed, ensure_ascii=False),
            f"{reader}_cannot_list_other_run",
        )
        self.request(
            reader,
            "POST",
            f"/api/runs/{run_id}/review",
            404,
            {"decision": "approve", "expected_revision": 0, "feedback": "Synthetic isolation probe"},
        )
        self.check(True, f"{reader}_cannot_review_other_run")
        self.request(reader, "POST", f"/api/runs/{run_id}/retry", 404)
        self.check(True, f"{reader}_cannot_retry_other_run")

    def run(self) -> None:
        health = self.request(None, "GET", "/health", 200)
        self.check(isinstance(health, dict) and health.get("status") == "ok", "public_health")
        self.request(None, "GET", "/api/status", 401)
        self.check(True, "unauthenticated_api_rejected")
        statuses = {identity: self.request(identity, "GET", "/api/status", 200) for identity in self.tokens}
        self.check(all(isinstance(status, dict) for status in statuses.values()), "identity_status_objects")
        self.check(
            bool(statuses["owner"].get("tenant"))
            and statuses["owner"]["tenant"] == statuses["peer"].get("tenant"),
            "same_tenant",
        )
        self.check(
            bool(statuses["owner"].get("subject"))
            and bool(statuses["peer"].get("subject"))
            and statuses["owner"]["subject"] != statuses["peer"]["subject"],
            "different_subjects",
        )
        self.check(
            all(
                status.get("environment") == "production" and (
                    status.get("allow_real_data") is False
                    or (status.get("allow_real_data") is True
                        and status.get("data_policy") == "approved_sanitized_only")
                )
                for status in statuses.values()
            ),
            "production_with_restricted_data_policy",
        )
        self.check(
            all(status.get("framework") == "LangGraph Python" for status in statuses.values()),
            "python_langgraph_service",
        )

        batch = uuid4().hex
        dataset = json.loads((PROJECT_ROOT / "examples" / "financials.json").read_text(encoding="utf-8-sig"))
        document = json.loads((PROJECT_ROOT / "examples" / "docs.json").read_text(encoding="utf-8-sig"))[0]
        self.check(
            dataset.get("synthetic") is True
            and document.get("synthetic") is True
            and dataset.get("company_id") == document.get("company_id") == "DEMO-AI",
            "synthetic_inputs_only",
        )
        for record in dataset["records"]:
            record["source_id"] += f"-isolation-{batch}"
        document["source_uri"] = f"internal://synthetic/cloud-isolation/{batch}/owner-note"
        document["title"] = f"完全合成｜隔离验收 {batch[:8]}"
        dataset_id = self.resource_id(self.request("owner", "POST", "/api/datasets", 201, dataset))
        document_id = self.resource_id(self.request("owner", "POST", "/api/documents", 201, document))
        peer_directory = self.request("peer", "GET", "/api/resources", 200)
        self.check(
            isinstance(peer_directory, dict)
            and all(row.get("id") != dataset_id for row in peer_directory.get("datasets", []))
            and all(row.get("id") != document_id for row in peer_directory.get("documents", [])),
            "peer_cannot_list_owner_resources",
        )
        owner_question = f"完全合成隔离验收 {batch}：核对毛利率、现金流和营运资金；保留原文与缺口。"
        submission = {
            "dataset_id": dataset_id,
            "document_ids": [document_id],
            "question": owner_question,
            "as_of": "2026-10-28",
            "strategy": "baseline",
        }
        self.request("peer", "POST", "/api/runs", 404, submission)
        self.check(True, "peer_cannot_use_owner_dataset")

        peer_dataset = copy.deepcopy(dataset)
        for record in peer_dataset["records"]:
            record["source_id"] += "-peer"
        peer_dataset_id = self.resource_id(self.request("peer", "POST", "/api/datasets", 201, peer_dataset))
        self.request("peer", "POST", "/api/runs", 404, {**submission, "dataset_id": peer_dataset_id})
        self.check(True, "peer_cannot_attach_owner_document_to_owned_dataset")
        self.request(
            "owner",
            "POST",
            "/api/runs",
            404,
            {**submission, "dataset_id": peer_dataset_id, "document_ids": []},
        )
        self.check(True, "owner_cannot_use_peer_dataset")

        keys = [f"isolation-{batch}-{index}" for index in range(3)]

        def submit(key: str):
            return self.request("owner", "POST", "/api/runs", 202, submission, key=key)

        # Concurrent HTTPS requests, each with a distinct transport idempotency
        # key, must converge on the server's canonical work key.
        with ThreadPoolExecutor(max_workers=3) as pool:
            submitted = list(pool.map(submit, keys))
        run_ids = {self.resource_id(row) for row in submitted}
        self.check(len(run_ids) == 1, "concurrent_distinct_keys_one_canonical_run")
        owner_run_id = next(iter(run_ids))
        self.summary["run_ids"] = {"owner": owner_run_id}
        for index, key in enumerate(keys):
            replay = self.request("owner", "POST", "/api/runs", 202, submission, key=key)
            self.check(replay.get("id") == owner_run_id, f"submission_alias_{index}_replays_same_run")
        self.request(
            "owner",
            "POST",
            "/api/runs",
            409,
            {**submission, "question": owner_question + "（改变输入）"},
            key=keys[1],
        )
        self.check(True, "aliased_key_cannot_change_input")
        self.hidden_run("peer", owner_run_id, owner_question)

        # Only after the denial checks, the peer independently uploads the exact
        # synthetic bytes. This explicitly grants its own input ownership; it
        # still must not gain the first user's private conversation or work.
        peer_same_dataset = self.resource_id(self.request("peer", "POST", "/api/datasets", 201, dataset))
        peer_same_document = self.resource_id(self.request("peer", "POST", "/api/documents", 201, document))
        self.check(
            peer_same_dataset == dataset_id and peer_same_document == document_id,
            "explicit_reupload_grants_input_access",
        )
        peer_submission = {
            **submission,
            "dataset_id": peer_same_dataset,
            "document_ids": [peer_same_document],
        }
        peer_run = self.request("peer", "POST", "/api/runs", 202, peer_submission, key=keys[0])
        peer_run_id = self.resource_id(peer_run)
        self.check(peer_run_id != owner_run_id, "same_work_and_client_key_isolated_by_subject")
        self.summary["run_ids"]["peer"] = peer_run_id
        # The same question is now visible in each user's OWN run. Check other
        # run IDs and route denials, not a text absence assertion at this point.
        for reader, other_run in (("owner", peer_run_id), ("peer", owner_run_id)):
            self.request(reader, "GET", f"/api/runs/{other_run}", 404)
            self.request(
                reader,
                "POST",
                f"/api/runs/{other_run}/review",
                404,
                {"decision": "approve", "expected_revision": 0},
            )
            self.request(reader, "POST", f"/api/runs/{other_run}/retry", 404)
            listed = self.request(reader, "GET", "/api/runs", 200)
            self.check(
                isinstance(listed, list) and all(row.get("id") != other_run for row in listed),
                f"{reader}_private_run_stays_hidden_after_input_reupload",
            )
        for identity, run_id in self.summary["run_ids"].items():
            own = self.request(identity, "GET", f"/api/runs/{run_id}", 200)
            self.check(own.get("id") == run_id, f"{identity}_can_read_own_run")
            status = own.get("status")
            self.summary.setdefault("observed_run_status", {})[identity] = (
                status
                if status
                in {"queued", "running", "waiting_review", "completed", "rejected", "failed", "blocked"}
                else "unknown"
            )


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--base-url", required=True, help="Deployed HTTPS origin")
    parser.add_argument(
        "--owner-token-file", type=Path, default=PROJECT_ROOT / ".runtime" / "render-client-token.txt"
    )
    parser.add_argument(
        "--peer-token-file", type=Path, default=PROJECT_ROOT / ".runtime" / "render-isolation-token.txt"
    )
    parser.add_argument(
        "--timeout-seconds", type=float, default=90, help="Per-request deadline, 1–180 seconds"
    )
    parser.add_argument(
        "--output", type=Path, default=PROJECT_ROOT / ".runtime" / "cloud-isolation-result.json"
    )
    args = parser.parse_args()
    parsed = urlsplit(args.base_url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        parser.error("--base-url must be an HTTPS origin without credentials, path, query or fragment")
    if not 1 <= args.timeout_seconds <= 180:
        parser.error("--timeout-seconds must be between 1 and 180")
    summary: dict[str, Any] = {
        "schema_version": 1,
        "status": "failed",
        "started_at": datetime.now(UTC).isoformat(),
        "checks": [],
    }
    started = time.monotonic()
    try:
        tokens = {"owner": read_token(args.owner_token_file), "peer": read_token(args.peer_token_file)}
        if tokens["owner"] == tokens["peer"]:
            raise IsolationFailure("two_distinct_token_files_required")
        with httpx.Client(
            base_url=args.base_url.rstrip("/"), follow_redirects=False, trust_env=False
        ) as client:
            IsolationSmoke(client, tokens, summary, args.timeout_seconds).run()
        summary["status"] = "passed"
    except IsolationFailure as error:
        summary["error_code"] = str(error)
    except Exception as error:
        summary["error_code"] = f"runner_{type(error).__name__}"
    summary["finished_at"] = datetime.now(UTC).isoformat()
    summary["duration_seconds"] = round(time.monotonic() - started, 3)
    try:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except OSError:
        print("Cloud isolation FAILED: summary_write_failed", file=sys.stderr)
        return 1
    passed = sum(item["passed"] for item in summary["checks"])
    print(f"Cloud isolation {summary['status'].upper()}: {passed} checks passed; summary: {args.output}")
    if summary["status"] != "passed":
        print(f"Failure code: {summary.get('error_code', 'unknown')}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
