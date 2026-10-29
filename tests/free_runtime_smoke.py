"""Manual local Docker smoke: isolated disposable PostgreSQL, no model calls.

Run after building chenxi-fundamentals-free:0.1.0. The free container uses the
actual 512 MB / 0.1 CPU limits. Fixture credentials are test-only, never loaded
from the user's environment. All created containers/network are removed unless
--keep-running preserves the successful fixture at its printed loopback URL.
The reviewer decision is simulated and never counts as human business sign-off.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
DOCKER = ["wsl", "-d", "Ubuntu-24.04", "-u", "root", "--", "docker"] if os.name == "nt" else ["docker"]
TOKEN = "isolated-free-runtime-smoke-only-not-a-real-user-token"
PERMISSIONS = ["data:read", "data:write", "research:read", "research:run", "research:review", "financials:read", "documents:read", "audit:read"]


def docker(*args: str, check: bool = True) -> str:
    result = subprocess.run([*DOCKER, *args], capture_output=True, text=True, timeout=60, check=False)
    if check and result.returncode:
        raise RuntimeError(f"Docker {args[0]} failed (exit {result.returncode})")
    return (result.stdout + (result.stderr if args[0] == "logs" else "")).strip()


def request(base: str, path: str, payload=None, *, authenticated=True):
    headers = {"Content-Type": "application/json"}
    if authenticated:
        headers["Authorization"] = "Bearer " + TOKEN
    raw = json.dumps(payload).encode() if payload is not None else None
    with urlopen(Request(base + path, data=raw, headers=headers), timeout=25) as response:
        return json.load(response)


def wait_health(base: str, container: str):
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        try:
            assert request(base, "/health", authenticated=False)["status"] == "ok"
            return
        except (URLError, TimeoutError, ConnectionError):
            if docker("inspect", "--format", "{{.State.Running}}", container) != "true":
                raise RuntimeError("Free runtime exited before becoming healthy") from None
            time.sleep(1)
    raise TimeoutError("Free runtime did not become healthy within 240 seconds")


def refresh_endpoint(container: str, result: dict, phase: str) -> str:
    # Docker can allocate a different host port after stop/start when HostPort
    # was left empty. Never probe the previously published address after restart.
    published = docker("port", container, "10000/tcp")
    match = re.fullmatch(r"127\.0\.0\.1:(\d{1,5})", published)
    if match is None or not 1 <= int(match.group(1)) <= 65535:
        raise RuntimeError("Expected one explicit loopback publication for the smoke container")
    base = "http://" + published
    result["local_url"] = base
    result.setdefault("published_endpoints", []).append({"phase": phase, "url": base})
    return base


def restart_and_wait(container: str, result: dict, phase: str) -> str:
    docker("start", container)
    base = refresh_endpoint(container, result, phase)
    print(json.dumps({"phase": phase, "local_url": base}), flush=True)
    wait_health(base, container)
    return base


def main():
    suffix = uuid4().hex[:10]
    network, database, app = (f"free-smoke-net-{suffix}", f"free-smoke-db-{suffix}", f"free-smoke-app-{suffix}")
    principal = {"subject": "free-test", "tenant": "free-test", "permissions": PERMISSIONS}
    env = {
        "APP_ENV": "development", "ALLOW_REAL_DATA": "false", "INLINE_WORKER": "true",
        "DATABASE_URL": "postgresql://fundamentals@free-db:5432/fundamentals", "PORT": "10000",
        "SERVICE_SECRET": "isolated-free-smoke-only-service-secret-not-production",
        "PRINCIPALS_JSON": json.dumps([principal]),
        "CLIENTS_JSON": json.dumps([{**principal, "token_sha256": hashlib.sha256(TOKEN.encode()).hexdigest()}]),
    }
    created: list[str] = []
    result = {"model_calls": 0, "cpu_limit": "0.1", "memory_limit_mb": 512, "mode": "rules/synthetic"}
    keep_running = "--keep-running" in sys.argv
    preserve = False
    try:
        docker("network", "create", network)
        docker("run", "-d", "--name", database, "--network", network, "--network-alias", "free-db",
               "-e", "POSTGRES_HOST_AUTH_METHOD=trust", "-e", "POSTGRES_USER=fundamentals", "-e", "POSTGRES_DB=fundamentals", "postgres:17-alpine")
        created.append(database)
        for _ in range(30):
            if "accepting connections" in docker("exec", database, "pg_isready", "-U", "fundamentals", check=False):
                break
            time.sleep(1)
        else:
            raise TimeoutError("Disposable PostgreSQL not ready")
        arguments = ["run", "-d", "--name", app, "--network", network, "--memory", "512m", "--memory-swap", "512m", "--cpus", "0.1",
                     "-p", "127.0.0.1::10000"]
        for key, value in env.items():
            arguments.extend(["-e", key + "=" + value])
        started = time.monotonic()
        created.append(app)
        docker(*arguments, "chenxi-fundamentals-free:0.1.0")
        assert docker("inspect", "--format", "{{.HostConfig.Memory}} {{.HostConfig.NanoCpus}}", app) == "536870912 100000000"
        base = refresh_endpoint(app, result, "initial")
        wait_health(base, app)
        result["startup_seconds"] = round(time.monotonic() - started, 1)
        print(json.dumps({"phase": "ready", **result}), flush=True)
        try:
            request(base, "/api/runs", authenticated=False)
            raise AssertionError("Unauthenticated data request unexpectedly succeeded")
        except HTTPError as error:
            assert error.code == 401
        dataset = json.loads((ROOT / "examples/financials.json").read_text(encoding="utf-8"))
        dataset_id = request(base, "/api/datasets", dataset)["id"]
        document_ids = []
        for document in json.loads((ROOT / "examples/docs.json").read_text(encoding="utf-8")):
            document_ids.append(request(base, "/api/documents", document)["id"])
        run_id = request(base, "/api/runs", {"dataset_id": dataset_id, "document_ids": document_ids,
                                            "question": "毛利率与现金流质量如何？", "as_of": "2026-10-28"})["id"]
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            run = request(base, "/api/runs/" + run_id)
            if run["status"] not in {"queued", "running"}:
                break
            time.sleep(1)
        assert run["status"] == "waiting_review", run["status"]
        result["run_reached_review"] = True
        request(base, f"/api/runs/{run_id}/review", {"decision": "approve", "expected_revision": run["result"]["revision"], "feedback": "合成测试：模拟审核批准，不代表真人业务签批。"})
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            run = request(base, "/api/runs/" + run_id)
            if run["status"] == "completed":
                break
            assert run["status"] in {"queued", "running", "waiting_review"}, run["status"]
            time.sleep(1)
        assert run["status"] == "completed"
        result["review_completed"] = True
        tcp = docker("exec", app, "cat", "/proc/net/tcp")
        assert "0100007F:1F40" in tcp and "00000000:1F40" not in tcp
        result["python_loopback_only"] = True
        result["peak_memory_mb"] = round(int(docker("exec", app, "cat", "/sys/fs/cgroup/memory.peak")) / 1024**2, 1)
        docker("kill", "--signal=TERM", app)
        result["sigterm_exit_code"] = int(docker("wait", app))
        assert result["sigterm_exit_code"] == 143
        assert docker("inspect", "--format", "{{.State.OOMKilled}}", app) == "false"
        base = restart_and_wait(app, result, "after_sigterm")
        # Kill only the supervised Java child. PID 1 must also stop Python.
        kill_java = "import os,signal,pathlib; pids=pathlib.Path('/proc/1/task/1/children').read_text().split(); targets=[int(p) for p in pids if pathlib.Path('/proc/'+p+'/cmdline').read_bytes().startswith(b'/opt/java/openjdk/bin/java')]; assert len(targets)==1; os.kill(targets[0],signal.SIGKILL)"
        docker("exec", app, "python", "-c", kill_java)
        result["child_exit_code"] = int(docker("wait", app))
        assert result["child_exit_code"] == 1
        if keep_running:
            base = restart_and_wait(app, result, "keep_running")
            result.update({"container": app, "database_container": database, "network": network})
            preserve = True
        result["passed"] = True
        print(json.dumps(result, ensure_ascii=False), flush=True)
    except Exception:
        if app in created:
            print(docker("logs", "--tail", "50", app, check=False), flush=True)
        raise
    finally:
        if not preserve:
            for name in reversed(created):
                docker("rm", "-f", name, check=False)
            docker("network", "rm", network, check=False)


if __name__ == "__main__":
    main()
