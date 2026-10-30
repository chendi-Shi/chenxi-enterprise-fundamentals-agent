import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from fundamentals import worker
from fundamentals.api import create_app
from fundamentals.assessor import GatewayAssessor
from fundamentals.config import Settings
from fundamentals.governance import (
    BudgetExceeded,
    GovernanceDenied,
    ModelAdmissionDenied,
    model_attempt_scope,
    reserve_model_attempt,
)
from fundamentals.planner import GatewayPlanner
from fundamentals.security import sign_request
from fundamentals.storage import Database, StateConflict, canonical_json
from fundamentals.tools import Principal

SECRET = "governance-synthetic-only-secret-123456789012345"
ADMIN = Principal("admin", "team", frozenset({"admin:governance", "research:read"}))
USER = Principal(
    "user", "team", frozenset({"research:read", "research:run", "research:review", "data:read", "data:write"})
)
PEER = Principal("peer", "team", USER.permissions)
OUTSIDE = Principal("outsider", "other-team", USER.permissions)


@pytest.fixture
def env(tmp_path):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'governance.db'}",
        checkpoint_path=str(tmp_path / "checkpoints.db"),
        service_secret=SECRET,
        principal_registry_json=json.dumps(
            [
                {"subject": p.subject, "tenant": p.tenant, "permissions": sorted(p.permissions)}
                for p in (ADMIN, USER, PEER, OUTSIDE)
            ]
        ),
    )
    db = Database(settings.database_url)
    db.setup()
    yield settings, db
    db.close()


def limits(db, **changes):
    old = db.get_governance_limits("team")
    return db.update_governance_limits(ADMIN, old["version"], {**old["limits"], **changes})


def control(db, target=USER, *, revoked=True, allowed=None):
    old = db.principal_control(target.tenant, target.subject)
    return db.update_principal_control(
        ADMIN,
        target,
        {"expected_version": old["version"], "revoked": revoked, "allowed_permissions": allowed},
    )


def signed(client, principal, method, path, payload=None):
    body = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else b""
    now = int(time.time())
    identity, signature = sign_request(
        SECRET,
        {
            "sub": principal.subject,
            "tenant": principal.tenant,
            "permissions": sorted(principal.permissions),
            "iat": now,
            "exp": now + 45,
            "nonce": str(uuid4()),
        },
        method,
        path,
        body,
    )
    return client.request(
        method,
        path,
        content=body,
        headers={
            "X-Gateway-Identity": identity,
            "X-Gateway-Signature": signature,
            "Content-Type": "application/json",
        },
    )


def snapshot(settings):
    return {
        "research": {"question": "synthetic runtime policy test"},
        "identity": {"subject": USER.subject, "tenant": USER.tenant, "permissions": sorted(USER.permissions)},
        "execution_policy": settings.execution_policy,
    }


def test_online_rest_revocation_narrowing_restore_cas_and_tenant_admin_boundary(env):
    settings, db = env
    with TestClient(create_app(settings, db)) as client:
        route = "/v1/admin/principals/user"
        update = {"expected_version": 0, "revoked": False, "allowed_permissions": ["research:read"]}
        assert signed(client, USER, "GET", "/v1/admin/principals").status_code == 403
        assert signed(client, USER, "PATCH", route, update).status_code == 403
        listed = signed(client, ADMIN, "GET", "/v1/admin/principals").json()["principals"]
        assert {row["subject"] for row in listed} == {"admin", "user", "peer"}
        assert signed(client, ADMIN, "PATCH", "/v1/admin/principals/outsider", update).status_code == 404
        assert signed(client, ADMIN, "PATCH", "/v1/admin/principals/admin", update).status_code == 403
        assert (
            signed(
                client, ADMIN, "PATCH", route, {**update, "allowed_permissions": ["admin:governance"]}
            ).status_code
            == 403
        )
        assert signed(client, ADMIN, "PATCH", route, update).status_code == 200
        assert signed(client, ADMIN, "PATCH", route, update).status_code == 409
        status = signed(client, USER, "GET", "/v1/status")
        assert status.status_code == 200 and status.json()["effective_permissions"] == ["research:read"]
        assert signed(client, USER, "GET", "/v1/resources").status_code == 403
        assert (
            signed(client, ADMIN, "PATCH", route, {"expected_version": 1, "revoked": True}).status_code == 200
        )
        assert signed(client, USER, "GET", "/v1/status").status_code == 403
        assert signed(client, PEER, "GET", "/v1/status").status_code == 200
        assert (
            signed(client, ADMIN, "PATCH", route, {"expected_version": 2, "revoked": False}).status_code
            == 200
        )
        assert signed(client, USER, "GET", "/v1/resources").status_code == 200
    reopened = Database(settings.database_url)
    try:
        assert reopened.principal_control("team", "user")["version"] == 3
        assert reopened.verify_audit("team")
    finally:
        reopened.close()


def test_budget_limits_are_strict_admin_only_and_versioned(env):
    settings, db = env
    original = db.get_governance_limits("team")
    payload = {"expected_version": 0, "limits": original["limits"]}
    with TestClient(create_app(settings, db)) as client:
        assert signed(client, USER, "PATCH", "/v1/admin/limits", payload).status_code == 403
        for invalid in (-1, True, "3"):
            assert (
                signed(
                    client,
                    ADMIN,
                    "PATCH",
                    "/v1/admin/limits",
                    {**payload, "limits": {**payload["limits"], "subject_research_daily": invalid}},
                ).status_code
                == 422
            )
        assert signed(client, ADMIN, "PATCH", "/v1/admin/limits", payload).status_code == 200
        assert signed(client, ADMIN, "PATCH", "/v1/admin/limits", payload).status_code == 409


def test_daily_research_admission_is_atomic_deduplicated_and_durable(env, monkeypatch):
    settings, db = env
    limits(db, subject_research_daily=3, tenant_research_daily=4)
    with ThreadPoolExecutor(max_workers=8) as pool:
        same = list(
            pool.map(lambda index: db.create_run("team", "user", {"same": True}, f"key-{index}"), range(8))
        )
    assert len({row["id"] for row in same}) == 1
    assert db.governance_usage("team", "user")["usage"]["subject"]["research"] == 1

    def admit(index):
        try:
            db.create_run("team", "user", {"different": index})
            return True
        except BudgetExceeded:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(admit, range(8))) == 2
    assert db.create_run("team", "user", {"same": True})["id"] == same[0]["id"]
    reopened = Database(settings.database_url)
    try:
        with pytest.raises(BudgetExceeded):
            reopened.create_run("team", "user", {"another": 1})
        reopened.create_run("team", "peer", {"fourth": True})
        with pytest.raises(BudgetExceeded, match="tenant"):
            reopened.create_run("team", "peer", {"fifth": True})
        monkeypatch.setattr(reopened, "_day", lambda: "2099-01-01")
        assert reopened.create_run("team", "user", {"new_day": True})
    finally:
        reopened.close()


def test_pair_rolls_back_both_research_reservations_when_second_exceeds_budget(env):
    _, db = env
    limits(db, subject_research_daily=1)
    with pytest.raises(BudgetExceeded):
        db.create_run_batch("team", "user", [{"strategy": "a"}, {"strategy": "b"}], [None, None])
    assert db.list_runs("team") == []
    assert db.governance_usage("team", "user")["usage"]["subject"]["research"] == 0


def test_model_attempt_budget_counts_retries_and_survives_restart(env):
    settings, db = env
    limits(db, subject_model_attempts_daily=5, tenant_model_attempts_daily=6)

    def attempt(_):
        try:
            with model_attempt_scope(db, "team", "user", USER.permissions):
                reserve_model_attempt()
            return True
        except ModelAdmissionDenied:
            return False

    with ThreadPoolExecutor(max_workers=12) as pool:
        assert sum(pool.map(attempt, range(24))) == 5
    reopened = Database(settings.database_url)
    try:
        with (
            model_attempt_scope(reopened, "team", "user", USER.permissions),
            pytest.raises(ModelAdmissionDenied),
        ):
            reserve_model_attempt()
        reopened.reserve_model_attempt("team", "peer", PEER.permissions)
        with pytest.raises(BudgetExceeded, match="tenant"):
            reopened.reserve_model_attempt("team", "peer", PEER.permissions)
        assert reopened.governance_usage("team", "user")["usage"]["tenant"]["model_attempts"] == 6
    finally:
        reopened.close()


def test_model_admission_requires_active_lease_and_fails_closed_on_database_error(env, monkeypatch):
    settings, db = env
    run = db.create_run("team", "user", snapshot(settings))
    claimed = db.claim_run("worker")
    with (
        model_attempt_scope(db, "team", "user", USER.permissions, run_id=run["id"], lease_token="stale"),
        pytest.raises(ModelAdmissionDenied),
    ):
        reserve_model_attempt()
    with model_attempt_scope(
        db, "team", "user", USER.permissions, run_id=run["id"], lease_token=claimed["lease_token"]
    ):
        reserve_model_attempt()
        control(db)
        with pytest.raises(ModelAdmissionDenied):
            reserve_model_attempt()
    assert db.governance_usage("team", "user")["usage"]["subject"]["model_attempts"] == 1
    monkeypatch.setattr(
        db, "reserve_model_attempt", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("private DB detail"))
    )
    with (
        model_attempt_scope(db, "team", "peer", PEER.permissions),
        pytest.raises(ModelAdmissionDenied, match="model_admission_denied"),
    ):
        reserve_model_attempt()


def test_source_quota_counts_existing_private_grants_and_content_dedup(env):
    _, db = env
    payload = {"text": "synthetic"}
    size = len(canonical_json(payload).encode())
    limits(db, subject_source_bytes=size, tenant_source_bytes=size)
    first = db.save_resource("team", "document", payload, actor="user")
    assert db.save_resource("team", "document", payload, actor="user")["id"] == first["id"]
    assert db.save_resource("team", "document", payload, actor="peer")["id"] == first["id"]
    for actor in ("user", "peer"):
        with pytest.raises(BudgetExceeded):
            db.save_resource("team", "document", {"text": "different"}, actor=actor)
    usage = db.governance_usage("team", "peer")["usage"]
    assert usage["tenant"]["source_bytes"] == usage["subject"]["source_bytes"] == size
    assert len(db.list_resources("team", "document")) == 1


def test_revocation_or_permission_narrowing_fences_final_result_atomically(env):
    settings, db = env
    db.create_run("team", "user", snapshot(settings))
    claimed = db.claim_run("worker")
    control(db, revoked=False, allowed=["research:read"])
    with pytest.raises(GovernanceDenied):
        db.finish_run(claimed["id"], claimed["lease_token"], "completed", {"secret": "must not commit"})
    assert db.get_run("team", claimed["id"])["result"] is None
    assert db.finish_run(claimed["id"], claimed["lease_token"], "failed", None, "revoked")


@pytest.mark.asyncio
async def test_queued_and_running_work_stops_after_persistent_revocation(env, monkeypatch):
    settings, db = env
    db.create_run("team", "user", snapshot(settings))
    claimed = db.claim_run("worker")
    control(db)
    with pytest.raises(GovernanceDenied):
        await worker.execute_run(settings, db, claimed)
    assert db.get_run("team", claimed["id"])["status"] == "failed"
    control(db, revoked=False)
    db.create_run("team", "user", {**snapshot(settings), "new_request": True})
    claimed = db.claim_run("worker")
    started, stopped = asyncio.Event(), asyncio.Event()

    class SlowGraph:
        async def aget_state(self, _):
            return SimpleNamespace(tasks=[], values={})

        async def ainvoke(self, *args, **kwargs):
            started.set()
            try:
                await asyncio.sleep(20)
            finally:
                stopped.set()

    monkeypatch.setattr(worker, "build_graph", lambda *a, **kw: SlowGraph())
    task = asyncio.create_task(worker.execute_run(settings, db, claimed))
    await asyncio.wait_for(started.wait(), 3)
    control(db)
    with pytest.raises(StateConflict, match="lease lost"):
        await asyncio.wait_for(task, 5)
    assert stopped.is_set() and db.get_run("team", claimed["id"])["status"] == "failed"


@pytest.mark.asyncio
async def test_two_inline_consumers_fill_two_slots_without_running_third(env, monkeypatch):
    settings, db = env
    settings = replace(settings, worker_concurrency=2)
    for index in range(3):
        db.create_run("team", "user", {"index": index})
    started, release = [], asyncio.Event()

    async def no_setup(_):
        pass

    async def execute(_settings, database, claimed):
        started.append(claimed["id"])
        await release.wait()
        database.finish_run(claimed["id"], claimed["lease_token"], "completed", {})

    monkeypatch.setattr(worker, "setup_checkpoints", no_setup)
    monkeypatch.setattr(worker, "execute_run", execute)
    task = asyncio.create_task(
        worker.run_worker(settings, database=db, wakeup=asyncio.Event(), idle_seconds=1800)
    )
    try:
        for _ in range(100):
            if len(started) == 2:
                break
            await asyncio.sleep(0.01)
        assert len(started) == 2
        await asyncio.sleep(0.05)
        assert len(started) == 2
        release.set()
        for _ in range(100):
            if len(started) == 3:
                break
            await asyncio.sleep(0.01)
        assert len(started) == 3
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("adapter", ["planner", "assessor"])
@pytest.mark.parametrize("budget", [0, 1, 2])
def test_adapters_admit_each_http_retry_and_send_zero_requests_when_denied(env, adapter, budget):
    _, db = env
    limits(db, subject_model_attempts_daily=budget)
    sent = []

    def handler(request):
        sent.append(request)
        if len(sent) == 1:
            return httpx.Response(503, text="synthetic temporary failure")
        result = {"template": "risk", "topic": "cashflow"} if adapter == "planner" else {
            "observations": [], "question_answer": {"sections": [{
                "topic": "cashflow", "observation_indices": [], "cannot_determine": ["collection_quality"],
                "needed_evidence": ["receivable_aging"]
            }]}
        }
        return httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(result)}}]}
        )

    kwargs = {"transport": httpx.MockTransport(handler)}
    if adapter == "planner":
        model = GatewayPlanner("https://synthetic.invalid/v1", "test-key", "test-model", **kwargs)

        def invoke():
            return model.choose("现金流风险", "DEMO-AI", [], [])
    else:
        model = GatewayAssessor("https://synthetic.invalid/v1", "test-key", "test-model", **kwargs)

        def invoke():
            return model.assess(
                [
                    {
                        "chunk_id": "synthetic-1",
                        "quote": "合成样例的现金回收情况尚待核查。",
                        "title": "合成测试",
                        "locator": "page 1",
                    }
                ],
                "现金流风险",
            )

    with model_attempt_scope(db, "team", "user", USER.permissions):
        if budget < 2:
            with pytest.raises(ModelAdmissionDenied):
                invoke()
        else:
            invoke()
    assert len(sent) == budget
    assert db.governance_usage("team", "user")["usage"]["subject"]["model_attempts"] == budget


def test_source_byte_cap_is_atomic_under_parallel_different_uploads(env):
    _, db = env
    size = len(canonical_json({"n": 0}).encode())
    limits(db, subject_source_bytes=2 * size, tenant_source_bytes=2 * size)

    def upload(index):
        try:
            db.save_resource("team", "document", {"n": index}, actor="user")
            return True
        except BudgetExceeded:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(upload, range(8))) == 2
    assert db.governance_usage("team", "user")["usage"]["tenant"]["source_bytes"] == 2 * size


@pytest.mark.parametrize("adapter", ["planner", "assessor"])
@pytest.mark.parametrize("cancellation", ["scope_closed", "deadline"])
def test_late_budget_reservation_cannot_send_model_http(env, monkeypatch, adapter, cancellation):
    import threading
    from contextvars import copy_context

    _, db = env
    entered, release = threading.Event(), threading.Event()
    original = db.reserve_model_attempt
    sent = []

    def delayed_reservation(*args, **kwargs):
        original(*args, **kwargs)
        entered.set()
        assert release.wait(3)

    monkeypatch.setattr(db, "reserve_model_attempt", delayed_reservation)

    def handler(request):
        sent.append(request)
        return httpx.Response(200, json={})

    kwargs = {"transport": httpx.MockTransport(handler)}
    if adapter == "planner":
        model = GatewayPlanner("https://synthetic.invalid/v1", "test-key", "test-model", **kwargs)

        def invoke():
            return model.choose("synthetic cashflow risk", "DEMO-AI", [], [])
    else:
        model = GatewayAssessor("https://synthetic.invalid/v1", "test-key", "test-model", **kwargs)

        def invoke():
            return model.assess(
                [
                    {
                        "chunk_id": "synthetic-1",
                        "quote": "Synthetic cashflow evidence.",
                        "title": "Synthetic document",
                        "locator": "page 1",
                    }
                ],
                "synthetic cashflow risk",
            )

    with ThreadPoolExecutor(max_workers=1) as pool:
        deadline = time.time() + 0.15 if cancellation == "deadline" else None
        with model_attempt_scope(db, "team", "user", USER.permissions, deadline=deadline):
            future = pool.submit(copy_context().run, invoke)
            assert entered.wait(2)
            if cancellation == "deadline":
                time.sleep(max(0, deadline - time.time()) + 0.03)
                release.set()
                with pytest.raises(ModelAdmissionDenied, match="scope_closed"):
                    future.result(timeout=2)
        if cancellation == "scope_closed":
            release.set()
            with pytest.raises(ModelAdmissionDenied, match="scope_closed"):
                future.result(timeout=2)
    assert sent == []
    assert db.governance_usage("team", "user")["usage"]["subject"]["model_attempts"] == 1
