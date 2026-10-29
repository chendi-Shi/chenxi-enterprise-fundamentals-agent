"""Manual 10-identity / 2-worker synthetic capacity probe, never a production SLA.

Creates a dedicated local Docker network, PostgreSQL and constrained app, with
fresh synthetic credentials. Does not read .env files or call any model API.
Created fixtures are removed on exit, unless --keep-failed preserves this
probe's isolated failed fixture for diagnosis. No other container is changed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import statistics
import subprocess
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
DOCKER = ["wsl.exe", "-d", "Ubuntu-24.04", "-u", "root", "--", "docker"] if os.name == "nt" else ["docker"]
PERMISSIONS = [
    "data:read",
    "data:write",
    "research:read",
    "research:run",
    "research:review",
    "financials:read",
    "documents:read",
]
HTTP_FAILURES = []
PROGRESS = {}
# Cover one 20-second admitted upstream request plus a small scheduling margin.
MAX_GATEWAY_BUSY_RETRIES = 12
GATEWAY_BUSY_BACKOFF_SECONDS = 2
HTTP_METRICS_LOCK = threading.Lock()
HTTP_METRICS = {
    "requests": 0,
    "attempts": 0,
    "gateway_busy_rejections": 0,
    "gateway_busy_retries": 0,
    "exhausted_requests": 0,
    "max_attempts_per_request": 0,
    "routes": {},
}


def record_http(route, counter, attempt=0):
    with HTTP_METRICS_LOCK:
        HTTP_METRICS[counter] += 1
        per_route = HTTP_METRICS["routes"].setdefault(route, {})
        per_route[counter] = per_route.get(counter, 0) + 1
        HTTP_METRICS["max_attempts_per_request"] = max(HTTP_METRICS["max_attempts_per_request"], attempt)


def http_metrics():
    with HTTP_METRICS_LOCK:
        return {
            **json.loads(json.dumps(HTTP_METRICS)),
            "max_gateway_busy_retries": MAX_GATEWAY_BUSY_RETRIES,
            "gateway_busy_backoff_seconds": GATEWAY_BUSY_BACKOFF_SECONDS,
            "retry_scope": "Only HTTP 503 with error=gateway_busy; the gateway has not forwarded it",
        }


def docker(*args, check=True):
    result = subprocess.run([*DOCKER, *args], capture_output=True, text=True, timeout=90, check=False)
    if check and result.returncode:
        raise RuntimeError("SYNTHETIC_DOCKER_OPERATION_FAILED")
    return result.stdout.strip()


def request(base, path, token=None, body=None, expected=200):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    route = ("POST " if payload is not None else "GET ") + (
        "/api/runs/{id}" if path.startswith("/api/runs/") else path
    )
    record_http(route, "requests")
    for attempt in range(1, MAX_GATEWAY_BUSY_RETRIES + 2):
        record_http(route, "attempts", attempt)
        try:
            with urlopen(Request(base + path, data=payload, headers=headers), timeout=90) as response:
                assert response.status == expected, "UNEXPECTED_HTTP_STATUS"
                return json.load(response)
        except HTTPError as error:
            try:
                value = json.load(error)
            except (ValueError, UnicodeDecodeError):
                value = {}
            if error.code == expected:
                return value
            admission_refused = (
                error.code == 503 and isinstance(value, dict) and value.get("error") == "gateway_busy"
            )
            if admission_refused:
                record_http(route, "gateway_busy_rejections")
                if attempt <= MAX_GATEWAY_BUSY_RETRIES:
                    # This exact response is generated before the gateway reads
                    # or forwards the body. Unknown write outcomes never retry.
                    record_http(route, "gateway_busy_retries")
                    time.sleep(GATEWAY_BUSY_BACKOFF_SECONDS)
                    continue
                record_http(route, "exhausted_requests")
            detail = value.get("detail", value.get("error")) if isinstance(value, dict) else None
            with HTTP_METRICS_LOCK:
                HTTP_FAILURES.append(
                    {
                        "status": error.code,
                        "expected": expected,
                        "route": route,
                        "attempts": attempt,
                        "detail_code": detail
                        if isinstance(detail, str) and re.fullmatch(r"[a-zA-Z0-9_: -]{1,140}", detail)
                        else "redacted",
                    }
                )
            raise AssertionError(
                "GATEWAY_BUSY_RETRY_EXHAUSTED" if admission_refused else "UNEXPECTED_HTTP_ERROR"
            ) from None


def wait_health(base, app, timeout):
    start = last_notice = time.monotonic()
    while time.monotonic() - start < timeout:
        try:
            if request(base, "/health")["status"] == "ok":
                return round(time.monotonic() - start, 3)
        except (URLError, TimeoutError, ConnectionError, AssertionError):
            if docker("inspect", "--format", "{{.State.Running}}", app) != "true":
                raise RuntimeError("APP_EXITED_DURING_STARTUP") from None
        if time.monotonic() - last_notice >= 30:
            print(
                json.dumps({"phase": "starting", "elapsed_seconds": round(time.monotonic() - start)}),
                flush=True,
            )
            last_notice = time.monotonic()
        time.sleep(1)
    raise TimeoutError("APP_STARTUP_TIMEOUT")


def run(args):
    suffix = uuid4().hex[:10]
    network, database, app = (f"capacity-net-{suffix}", f"capacity-db-{suffix}", f"capacity-app-{suffix}")
    credentials = [
        {
            "subject": f"analyst-{index:02d}",
            "tenant": "capacity-synthetic",
            "permissions": PERMISSIONS,
            "token": "synthetic-capacity-only-" + uuid4().hex,
        }
        for index in range(10)
    ]
    principals = [{key: value for key, value in item.items() if key != "token"} for item in credentials]
    clients = [
        {**principal, "token_sha256": hashlib.sha256(credentials[index]["token"].encode()).hexdigest()}
        for index, principal in enumerate(principals)
    ]
    env = {
        "APP_ENV": "development",
        "ALLOW_REAL_DATA": "false",
        "INLINE_WORKER": "true",
        "WORKER_CONCURRENCY": "2",
        "DATABASE_URL": "postgresql://capacity@capacity-db:5432/capacity",
        "PORT": "10000",
        "SERVICE_SECRET": "isolated-capacity-only-never-production-" + uuid4().hex,
        "PRINCIPALS_JSON": json.dumps(principals),
        "CLIENTS_JSON": json.dumps(clients),
    }
    created = []
    result = {
        "synthetic_only": True,
        "model_calls": 0,
        "users": 10,
        "configured_worker_concurrency": 2,
        "app_cpu_limit": 0.1,
        "app_memory_limit_mib": 512,
        "database_outside_app_resource_budget": True,
        "scope": "Local synthetic rules-mode sample; not production throughput, latency or SLA",
    }
    PROGRESS.update(result)
    preserve = False
    try:
        docker("network", "create", network)
        docker(
            "run",
            "-d",
            "--name",
            database,
            "--network",
            network,
            "--network-alias",
            "capacity-db",
            "-e",
            "POSTGRES_HOST_AUTH_METHOD=trust",
            "-e",
            "POSTGRES_USER=capacity",
            "-e",
            "POSTGRES_DB=capacity",
            "postgres:17-alpine",
        )
        created.append(database)
        for _ in range(30):
            if "accepting connections" in docker(
                "exec", database, "pg_isready", "-U", "capacity", check=False
            ):
                break
            time.sleep(1)
        else:
            raise TimeoutError("POSTGRES_STARTUP_TIMEOUT")
        command = [
            "run",
            "-d",
            "--name",
            app,
            "--network",
            network,
            "--memory",
            "512m",
            "--memory-swap",
            "512m",
            "--cpus",
            "0.1",
            "-p",
            "127.0.0.1::10000",
        ]
        for key, value in env.items():
            command += ["-e", key + "=" + value]  # Only generated, synthetic test configuration.
        docker(*command, args.image)
        created.append(app)
        assert docker("inspect", "--format", "{{.HostConfig.Memory}} {{.HostConfig.NanoCpus}}", app) == (
            "536870912 100000000"
        )
        base = "http://127.0.0.1:" + docker("port", app, "10000/tcp").split(":")[-1]
        result["image_id"] = docker("inspect", "--format", "{{.Image}}", app)
        result["startup_seconds"] = wait_health(base, app, args.startup_timeout)
        PROGRESS.update(result)
        status = request(base, "/api/status", credentials[0]["token"])
        assert status["model_mode"] == "rules_preview", "MODEL_MUST_BE_DISABLED"
        result["workflow_version"] = status.get("workflow_version")
        print(json.dumps({"phase": "ready", "startup_seconds": result["startup_seconds"]}), flush=True)
        raw_dataset = json.loads((ROOT / "examples/financials.json").read_text(encoding="utf-8"))
        raw_documents = json.loads((ROOT / "examples/docs.json").read_text(encoding="utf-8"))[:2]
        assert raw_dataset["synthetic"] is True and all(doc["synthetic"] is True for doc in raw_documents)

        def provision(index):
            token = credentials[index]["token"]
            dataset = json.loads(json.dumps(raw_dataset))
            for record in dataset["records"]:
                record["source_id"] += f"-capacity-{suffix}-{index}"
            dataset_id = request(base, "/api/datasets", token, dataset, 201)["id"]
            documents = []
            for item, document in enumerate(raw_documents):
                document = {
                    **document,
                    "source_uri": f"internal://synthetic/capacity/{suffix}/{index}/{item}",
                }
                documents.append(request(base, "/api/documents", token, document, 201)["id"])
            return {
                "dataset_id": dataset_id,
                "document_ids": documents,
                "question": "核验毛利率、现金流和债务风险，仅使用完全虚构样例。",
                "as_of": "2026-10-28",
            }

        with ThreadPoolExecutor(max_workers=10) as pool:
            inputs = list(pool.map(provision, range(10)))
        barrier = threading.Barrier(10)

        def submit(index):
            barrier.wait(timeout=30)
            started = time.monotonic()
            row = request(base, "/api/runs", credentials[index]["token"], inputs[index], 202)
            return {"id": row["id"], "started": started, "ack_seconds": time.monotonic() - started}

        with ThreadPoolExecutor(max_workers=10) as pool:
            submitted = list(pool.map(submit, range(10)))
        assert len({row["id"] for row in submitted}) == 10, "DISTINCT_USERS_MUST_HAVE_DISTINCT_RUNS"
        PROGRESS["submitted_distinct_runs"] = 10
        result["submit_start_spread_seconds"] = round(
            max(r["started"] for r in submitted) - min(r["started"] for r in submitted), 3
        )
        print(json.dumps({"phase": "submitted", "distinct_runs": 10}), flush=True)

        def replay_and_isolation(index):
            token = credentials[index]["token"]
            replay = request(base, "/api/runs", token, inputs[index], 202)
            assert replay["id"] == submitted[index]["id"], "OWNER_REPLAY_NOT_DEDUPLICATED"
            request(base, "/api/runs/" + submitted[(index + 1) % 10]["id"], token, expected=404)
            return True

        with ThreadPoolExecutor(max_workers=10) as pool:
            assert all(pool.map(replay_and_isolation, range(10)))
        finished = {}
        deadline, last_notice = time.monotonic() + args.research_timeout, time.monotonic()
        while len(finished) < 10 and time.monotonic() < deadline:
            remaining = [index for index in range(10) if index not in finished]

            def fetch(index):
                return index, request(
                    base, "/api/runs/" + submitted[index]["id"], credentials[index]["token"]
                )

            with ThreadPoolExecutor(max_workers=10) as pool:
                for index, row in pool.map(fetch, remaining):
                    if row["status"] not in {"queued", "running"}:
                        finished[index] = row
            if time.monotonic() - last_notice >= 30:
                print(
                    json.dumps({"phase": "researching", "at_review": len(finished), "total": 10}), flush=True
                )
                last_notice = time.monotonic()
            if len(finished) < 10:
                time.sleep(2)
        assert len(finished) == 10, "CAPACITY_RESEARCH_TIMEOUT"
        issues = []
        for index, row in finished.items():
            report = (row.get("result") or {}).get("report") or {}
            tool_failures = [
                item for item in report.get("tool_results", []) if item.get("status") != "success"
            ]
            if row["status"] != "waiting_review" or report.get("status") == "blocked" or tool_failures:
                finance = report.get("finance") or {}
                issues.append(
                    {
                        "synthetic_user_index": index,
                        "run_status": row["status"],
                        "report_status": report.get("status"),
                        "finance_status": finance.get("status"),
                        "failure_kind": "core_blocked"
                        if report.get("status") == "blocked"
                        else "execution_failed"
                        if row["status"] != "waiting_review"
                        else "optional_tool_failed",
                        "finance_conflict_codes": [
                            entry.get("code") for entry in finance.get("conflicts", [])
                        ],
                        "gaps": report.get("gaps", []),
                        "trace": report.get("trace", []),
                        "tool_results": report.get("tool_results", []),
                        "tool_failures": tool_failures,
                    }
                )
            assert report.get("model_usage", {}).get("attempt_count", 0) == 0
        timeline = json.loads(
            docker(
                "exec",
                database,
                "psql",
                "-U",
                "capacity",
                "-d",
                "capacity",
                "-At",
                "-c",
                "SELECT json_agg(e ORDER BY sequence) FROM "
                "(SELECT sequence,action,resource_id FROM fund_audit_events "
                "WHERE action IN ('run.claimed','run.finished')) e",
            )
        )
        active, peak, claims = set(), 0, 0
        for event in timeline:
            if event["action"] == "run.claimed":
                assert event["resource_id"] not in active, "DUPLICATE_ACTIVE_CLAIM"
                active.add(event["resource_id"])
                claims += 1
                peak = max(peak, len(active))
            else:
                active.remove(event["resource_id"])
        assert not active and claims == 10 and peak == 2, "WORKER_CONCURRENCY_OR_DEDUP_REGRESSION"
        latencies = sorted(
            (
                datetime.fromisoformat(row["updated_at"]) - datetime.fromisoformat(row["created_at"])
            ).total_seconds()
            for row in finished.values()
        )
        result.update(
            {
                "status": "failed" if issues else "passed",
                "runs_reached_review": sum(row["status"] == "waiting_review" for row in finished.values()),
                "terminal_status_counts": dict(Counter(row["status"] for row in finished.values())),
                "reports_with_failures": issues,
                "failure_kind_counts": dict(Counter(item["failure_kind"] for item in issues)),
                "distinct_canonical_runs": 10,
                "same_owner_replay_checks": 10,
                "cross_user_read_denials": 10,
                "audit_max_simultaneous_claims": peak,
                "claim_attempts": claims,
                "research_to_review_seconds": {
                    "min": round(min(latencies), 3),
                    "median": round(statistics.median(latencies), 3),
                    "p95_nearest_rank": round(latencies[math.ceil(0.95 * 10) - 1], 3),
                    "max": round(max(latencies), 3),
                },
                "submit_ack_seconds_max": round(max(r["ack_seconds"] for r in submitted), 3),
                "peak_memory_mib": round(
                    int(docker("exec", app, "cat", "/sys/fs/cgroup/memory.peak")) / 1024**2, 3
                ),
                "oom_killed": docker("inspect", "--format", "{{.State.OOMKilled}}", app) == "true",
            }
        )
        assert result["oom_killed"] is False, "APP_OOM"
        if issues and args.keep_failed:
            preserve = True
            result["isolated_diagnostic_fixture"] = {"app": app, "database": database, "network": network}
        return result
    finally:
        if args.keep_failed and HTTP_FAILURES:
            preserve = True
            PROGRESS["isolated_diagnostic_fixture"] = {"app": app, "database": database, "network": network}
        if not preserve:
            for name in reversed(created):
                docker("rm", "-f", name, check=False)
            docker("network", "rm", network, check=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default="chenxi-fundamentals-free:0.1.0")
    parser.add_argument("--startup-timeout", type=int, default=480)
    parser.add_argument("--research-timeout", type=int, default=600)
    parser.add_argument(
        "--keep-failed",
        action="store_true",
        help="Preserve only this isolated failed fixture for diagnostics",
    )
    parser.add_argument("--output", type=Path, default=ROOT / "outputs/free-capacity-probe.json")
    args = parser.parse_args()
    try:
        result = run(args)
    except Exception as error:  # noqa: BLE001 - generated fixture only; no raw Docker/env output.
        result = {
            **PROGRESS,
            "status": "failed",
            "error_type": type(error).__name__,
            "code": str(error)[:120],
            "http_failures": HTTP_FAILURES,
        }
    result["http_admission"] = http_metrics()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(result, ensure_ascii=False, indent=2)
    args.output.write_text(rendered, encoding="utf-8")
    archived = args.output.with_name(args.output.stem + "-" + uuid4().hex[:12] + args.output.suffix)
    with archived.open("x", encoding="utf-8") as stream:
        stream.write(rendered)
    summary = {key: value for key, value in result.items() if key != "reports_with_failures"}
    summary["reports_with_failure_count"] = len(result.get("reports_with_failures", []))
    summary["full_result"] = str(archived)
    print(json.dumps(summary, ensure_ascii=False), flush=True)
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
