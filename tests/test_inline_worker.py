import asyncio
import json
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from fundamentals import worker
from fundamentals.api import create_app
from fundamentals.config import Settings
from fundamentals.security import sign_request
from fundamentals.storage import Database

SECRET = "inline-worker-synthetic-test-secret-123456789"
PERMISSIONS = [
    "data:read",
    "data:write",
    "research:read",
    "research:run",
    "research:review",
    "audit:read",
    "financials:read",
    "documents:read",
]
REGISTRY = json.dumps([{"subject": "alice", "tenant": "team-a", "permissions": PERMISSIONS}])
EXAMPLES = Path(__file__).parents[1] / "examples"


@pytest.fixture
def deployment(tmp_path):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'application.db'}",
        checkpoint_path=str(tmp_path / "checkpoints.db"),
        service_secret=SECRET,
        principal_registry_json=REGISTRY,
        inline_worker=True,
    )
    db = Database(settings.database_url)
    yield settings, db
    db.close()


async def signed(client, method, path, payload=None):
    body = (
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        if payload is not None
        else b""
    )
    now = int(time.time())
    claims = {
        "sub": "alice",
        "tenant": "team-a",
        "permissions": PERMISSIONS,
        "iat": now,
        "exp": now + 45,
        "nonce": str(uuid4()),
    }
    identity, signature = sign_request(SECRET, claims, method, path, body)
    return await client.request(
        method,
        path,
        content=body,
        headers={
            "X-Gateway-Identity": identity,
            "X-Gateway-Signature": signature,
            "Content-Type": "application/json",
        },
    )


async def wait_status(db, run_id, status):
    async with asyncio.timeout(8):
        while True:
            # Do not use the GET endpoint here: it is also a wakeup trigger and
            # could hide a missing signal from submit/review/retry.
            row = db.get_run("team-a", run_id)
            if row["status"] == status:
                return row
            assert row["status"] in {"queued", "running"}
            await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_inline_http_submission_review_retry_and_shutdown(deployment, monkeypatch):
    settings, db = deployment
    idle = asyncio.Event()
    loop = asyncio.get_running_loop()
    original_claim = db.claim_run

    def observed_claim(worker_id):
        result = original_claim(worker_id)
        if result is None:
            loop.call_soon_threadsafe(idle.set)
        return result

    monkeypatch.setattr(db, "claim_run", observed_claim)
    app = create_app(settings, db)
    async with app.router.lifespan_context(app):
        task = app.state.inline_worker_task
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            # Liveness probing must never wake the database in the free profile.
            monkeypatch.setattr(db, "healthy", lambda: pytest.fail("Inline health queried the database"))
            assert (await client.get("/health")).status_code == 200
            dataset = json.loads((EXAMPLES / "financials.json").read_text(encoding="utf-8"))
            response = await signed(client, "POST", "/v1/datasets", dataset)
            assert response.status_code == 201
            dataset_id = response.json()["id"]
            document_ids = []
            for document in json.loads((EXAMPLES / "docs.json").read_text(encoding="utf-8")):
                response = await signed(client, "POST", "/v1/documents", document)
                assert response.status_code == 201
                document_ids.append(response.json()["id"])
            response = await signed(
                client,
                "POST",
                "/v1/runs",
                {
                    "dataset_id": dataset_id,
                    "document_ids": document_ids,
                    "question": "毛利率与现金流有哪些风险？",
                    "as_of": "2026-10-28",
                },
            )
            assert response.status_code == 202
            run_id = response.json()["id"]
            draft = await wait_status(db, run_id, "waiting_review")
            assert draft["result"]["report"]["status"] == "needs_review"
            idle.clear()
            response = await signed(
                client, "POST", f"/v1/runs/{run_id}/review", {"expected_revision": 0, "decision": "approve"}
            )
            assert response.status_code == 202
            final = await wait_status(db, run_id, "completed")
            assert final["result"]["report"]["status"] == "completed"
            await asyncio.wait_for(idle.wait(), timeout=2)
            # A separately failed task must wake immediately when explicitly
            # retried, rather than waiting for the thirty-minute recovery scan.
            original = db.get_run("team-a", run_id)
            distinct_request = {
                **original["request"],
                "research": {
                    **original["request"]["research"],
                    "question": "独立失败恢复验收：检查现金流风险。",
                },
            }
            failed = db.create_run("team-a", "alice", distinct_request)
            claim = db.claim_run("test-failure")
            assert claim["id"] == failed["id"]
            assert db.finish_run(claim["id"], claim["lease_token"], "failed", None, "synthetic failure")
            response = await signed(client, "POST", f"/v1/runs/{failed['id']}/retry")
            assert response.status_code == 202
            await wait_status(db, failed["id"], "waiting_review")
            assert db.verify_audit("team-a")
    assert task.done() and task.cancelled()
    assert app.state.inline_worker_wakeup is None
    assert db.get_run("team-a", run_id)["status"] == "completed"  # Borrowed DB remains open.


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [True, False])
async def test_background_exit_makes_health_fail_closed_without_leaking_error(
    deployment, monkeypatch, caplog, failure
):
    settings, db = deployment
    stop = asyncio.Event()

    async def exits(settings, *, database, ready, **kwargs):
        ready.set()
        await stop.wait()
        if failure:
            raise RuntimeError("sensitive-upstream-detail")

    monkeypatch.setattr(worker, "run_worker", exits)
    app = create_app(settings, db)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            assert (await client.get("/health")).status_code == 200
            stop.set()
            await asyncio.gather(app.state.inline_worker_task, return_exceptions=True)
            response = await client.get("/health")
            assert response.status_code == 503
            assert response.json()["detail"] == "inline_worker_unavailable"
    assert "sensitive-upstream-detail" not in caplog.text


@pytest.mark.asyncio
async def test_startup_failure_propagates_and_shutdown_awaits_cleanup(deployment, monkeypatch):
    settings, db = deployment

    async def fails(*args, **kwargs):
        raise RuntimeError("synthetic startup failure")

    monkeypatch.setattr(worker, "run_worker", fails)
    app = create_app(settings, db)
    with pytest.raises(RuntimeError, match="synthetic startup failure"):
        async with app.router.lifespan_context(app):
            pytest.fail("Application started with a failed worker")
    cleaned = asyncio.Event()

    async def waiting(settings, *, ready, **kwargs):
        ready.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.01)
            cleaned.set()

    monkeypatch.setattr(worker, "run_worker", waiting)
    app = create_app(settings, db)
    async with app.router.lifespan_context(app):
        assert not cleaned.is_set()
    assert cleaned.is_set()


@pytest.mark.asyncio
async def test_default_api_has_no_worker_and_standalone_cannot_double_start_inline(deployment, monkeypatch):
    settings, db = deployment
    run = AsyncMock()
    monkeypatch.setattr(worker, "run_worker", run)
    separated = replace(settings, inline_worker=False)
    app = create_app(separated, db)
    async with app.router.lifespan_context(app):
        assert app.state.inline_worker_task is None
        run.assert_not_called()
    with pytest.raises(ValueError, match="separate worker"):
        await worker.main(settings)
    run.assert_not_called()
    await worker.main(separated)
    run.assert_awaited_once_with(separated)


@pytest.mark.asyncio
async def test_wakeup_during_empty_claim_is_not_lost_and_idle_does_not_poll(deployment, monkeypatch):
    settings, _ = deployment
    wakeup = asyncio.Event()
    rescanned = asyncio.Event()
    loop = asyncio.get_running_loop()
    count = 0

    class EmptyDatabase:
        def claim_run(self, worker_id):
            nonlocal count
            count += 1
            if count == 1:
                loop.call_soon_threadsafe(wakeup.set)
            else:
                loop.call_soon_threadsafe(rescanned.set)
            return None

    monkeypatch.setattr(worker, "setup_checkpoints", AsyncMock())
    task = asyncio.create_task(
        worker.run_worker(settings, database=EmptyDatabase(), wakeup=wakeup, idle_seconds=1800)
    )
    try:
        await asyncio.wait_for(rescanned.wait(), timeout=1)
        await asyncio.sleep(0.05)
        assert count == 2
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_queue_consumer_failure_is_not_swallowed_and_readiness_clears(deployment, monkeypatch):
    settings, _ = deployment
    ready = asyncio.Event()

    class FailingDatabase:
        def claim_run(self, worker_id):
            raise RuntimeError("synthetic claim failure")

    monkeypatch.setattr(worker, "setup_checkpoints", AsyncMock())
    with pytest.raises(RuntimeError, match="synthetic claim failure"):
        await worker.run_worker(settings, database=FailingDatabase(), ready=ready)
    assert not ready.is_set()


def test_inline_preview_keeps_production_and_explicit_data_policy_guards(deployment):
    settings, _ = deployment
    with pytest.raises(ValueError, match="synthetic"):
        replace(settings, allow_real_data=True).validate()
    replace(settings, allow_real_data=True, real_data_policy="approved_sanitized_only").validate()
    with pytest.raises(ValueError, match="PostgreSQL"):
        replace(settings, environment="production").validate()
    with pytest.raises(ValueError, match="model gateway"):
        replace(settings, environment="production", database_url="postgres://user:pass@db/test").validate()


@pytest.mark.asyncio
async def test_authorized_run_read_wakes_recovery_but_health_and_unauthorized_read_do_not(
    deployment, monkeypatch
):
    settings, db = deployment
    db.setup()
    queued = db.create_run("team-a", "alice", {})
    received = asyncio.Event()

    async def waiting(settings, *, ready, wakeup, **kwargs):
        ready.set()
        await wakeup.wait()
        received.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(worker, "run_worker", waiting)
    app = create_app(settings, db)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            assert (await client.get("/health")).status_code == 200
            assert (await client.get(f"/v1/runs/{queued['id']}")).status_code == 401
            assert not received.is_set()
            response = await signed(client, "GET", f"/v1/runs/{queued['id']}")
            assert response.status_code == 200
            await asyncio.wait_for(received.wait(), timeout=1)


@pytest.mark.asyncio
async def test_standalone_loop_initializes_polls_and_closes_its_own_database(deployment, monkeypatch):
    settings, _ = deployment
    loop = asyncio.get_running_loop()
    repeated = asyncio.Event()

    class OwnedDatabase:
        setups = 0
        polls = 0
        closed = False

        def setup(self):
            self.setups += 1

        def claim_run(self, worker_id):
            assert worker_id == "python-worker"
            self.polls += 1
            if self.polls == 2:
                loop.call_soon_threadsafe(repeated.set)
            return None

        def close(self):
            self.closed = True

    owned = OwnedDatabase()
    monkeypatch.setattr(worker, "Database", lambda url: owned)
    monkeypatch.setattr(worker, "setup_checkpoints", AsyncMock())
    ready = asyncio.Event()
    task = asyncio.create_task(
        worker.run_worker(replace(settings, inline_worker=False), ready=ready, idle_seconds=0.01)
    )
    try:
        await asyncio.wait_for(repeated.wait(), timeout=1)
        assert ready.is_set() and owned.setups == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert owned.closed and not ready.is_set()
