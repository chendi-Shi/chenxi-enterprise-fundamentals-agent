import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from sqlalchemy import delete, update

from fundamentals.api import create_app
from fundamentals.config import Settings
from fundamentals.graph import build_graph
from fundamentals.security import sign_request
from fundamentals.storage import (
    Database,
    IdempotencyConflict,
    StateConflict,
    canonical_work_key,
    checkpoint_scope,
    resource_access,
    runs,
)
from fundamentals.tools import Principal, ToolContext
from fundamentals.worker import checkpoint_thread_id

SECRET = "private-scope-test-secret-12345678901234567890"
PERMISSIONS = [
    "data:read",
    "data:write",
    "research:read",
    "research:run",
    "research:review",
    "financials:read",
    "documents:read",
]
EXAMPLES = Path(__file__).parents[1] / "examples"


@pytest.fixture
def db(tmp_path):
    database = Database(f"sqlite:///{tmp_path / 'private.db'}", lease_seconds=5)
    database.setup()
    yield database
    database.close()


def signed(client, subject, method, path, payload=None):
    body = (
        json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
        if payload is not None
        else b""
    )
    now = int(time.time())
    claims = {
        "sub": subject,
        "tenant": "team",
        "permissions": PERMISSIONS,
        "iat": now,
        "exp": now + 45,
        "nonce": str(uuid4()),
    }
    identity, signature = sign_request(SECRET, claims, method, path, body)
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


def test_same_tenant_users_cannot_list_read_review_retry_or_research_private_context(db):
    settings = Settings(
        database_url=str(db.engine.url),
        service_secret=SECRET,
        principal_registry_json=json.dumps(
            [
                {"subject": subject, "tenant": "team", "permissions": PERMISSIONS}
                for subject in ("alice", "bob")
            ]
        ),
    )
    with TestClient(create_app(settings, db)) as client:
        payload = json.loads((EXAMPLES / "financials.json").read_text(encoding="utf-8"))
        uploaded = signed(client, "alice", "POST", "/v1/datasets", payload)
        assert uploaded.status_code == 201
        dataset_id = uploaded.json()["id"]
        submission = {
            "dataset_id": dataset_id,
            "question": "Alice private investment question",
            "as_of": "2026-10-28",
        }
        assert signed(client, "bob", "POST", "/v1/runs", submission).status_code == 404
        assert signed(client, "bob", "GET", "/v1/resources").json() == {"datasets": [], "documents": []}
        created = signed(client, "alice", "POST", "/v1/runs", submission)
        assert created.status_code == 202
        run_id = created.json()["id"]
        claimed = db.claim_run("worker")
        assert db.finish_run(
            run_id,
            claimed["lease_token"],
            "waiting_review",
            {"report": {"revision": 0, "status": "needs_review", "feedback": "Alice private context"}},
        )
        assert signed(client, "bob", "GET", "/v1/runs").json() == []
        for method, suffix, data in [
            ("GET", "", None),
            ("POST", "/review", {"decision": "approve", "expected_revision": 0}),
            ("POST", "/retry", None),
        ]:
            denied = signed(client, "bob", method, f"/v1/runs/{run_id}{suffix}", data)
            assert denied.status_code == 404
            assert "Alice" not in denied.text
        assert db.get_run("team", run_id)["status"] == "waiting_review"
        assert signed(client, "alice", "GET", f"/v1/runs/{run_id}").status_code == 200
        approved = signed(
            client,
            "alice",
            "POST",
            f"/v1/runs/{run_id}/review",
            {"decision": "approve", "expected_revision": 0},
        )
        assert approved.status_code == 202
        # Identical content uploaded by Bob grants Bob the bytes he supplied,
        # but grants no access to Alice's separate report/conversation.
        assert signed(client, "bob", "POST", "/v1/datasets", payload).status_code == 201
        assert len(signed(client, "bob", "GET", "/v1/resources").json()["datasets"]) == 1
        bob_run = signed(client, "bob", "POST", "/v1/runs", submission)
        assert bob_run.status_code == 202 and bob_run.json()["id"] != run_id


def test_legacy_resources_without_explicit_ownership_are_private_by_default(db):
    resource = db.save_resource("team", "document", {"text": "private"}, actor="alice")
    assert db.get_resource_for("team", "alice", "document", resource["id"])
    assert db.get_resource_for("team", "bob", "document", resource["id"]) is None
    with db.engine.begin() as conn:
        conn.execute(delete(resource_access).where(resource_access.c.resource_id == resource["id"]))
    assert db.get_resource_for("team", "alice", "document", resource["id"]) is None
    assert db.list_resource_metadata("team", "document", actor="alice") == []


def test_simultaneous_distinct_submission_keys_create_one_canonical_run_and_one_claim(db):
    request = {"research": {"question": "same authorized work", "strategy": "baseline"}}
    with ThreadPoolExecutor(max_workers=12) as pool:
        submitted = list(
            pool.map(lambda i: db.create_run("team", "alice", request, f"caller-{i}"), range(24))
        )
    assert len({row["id"] for row in submitted}) == 1
    with ThreadPoolExecutor(max_workers=8) as pool:
        claims = list(pool.map(lambda i: db.claim_run(f"worker-{i}"), range(8)))
    assert sum(row is not None for row in claims) == 1
    assert len(db.list_runs("team")) == 1
    assert db.verify_audit("team")
    for index in range(24):
        assert db.create_run("team", "alice", request, f"caller-{index}")["id"] == submitted[0]["id"]
        with pytest.raises(IdempotencyConflict):
            db.create_run("team", "alice", {"question": "changed input"}, f"caller-{index}")


def test_work_keys_isolate_actor_tenant_strategy_and_input_versions(db, monkeypatch):
    request = {"research": {"question": "same work"}}
    first = db.create_run("team", "alice", request, "same-client-key")
    explicit = {"research": {"question": "same work", "strategy": "baseline"}}
    assert db.create_run("team", "alice", explicit, "other-key")["id"] == first["id"]
    assert db.create_run("team", "bob", request, "same-client-key")["id"] != first["id"]
    assert db.create_run("other-team", "alice", request, "same-client-key")["id"] != first["id"]
    alternate = {"research": {"question": "same work", "strategy": "evidence_first"}}
    assert db.create_run("team", "alice", alternate)["id"] != first["id"]
    gateway = {**request, "execution_policy": {"mode": "gateway", "model_config_hash": "different-model"}}
    assert db.create_run("team", "alice", gateway)["id"] != first["id"]
    assert canonical_work_key("team", "alice", request) == canonical_work_key(
        "team",
        "alice",
        {
            **request,
            "trace": ["other agent"],
            "request_id": "another-transport",
            "idempotency_key": "different",
        },
    )
    monkeypatch.setattr("fundamentals.storage.WORK_POLICY_VERSION", "future-policy-version")
    assert db.create_run("team", "alice", request)["id"] != first["id"]


def test_duplicate_work_recovery_rejects_stale_lease_result_and_cross_owner_mutations(db):
    request = {"question": "same recoverable work"}
    first = db.create_run("team", "alice", request)
    old = db.claim_run("old-agent")
    assert db.create_run("team", "alice", request, "another-agent")["id"] == first["id"]
    with db.engine.begin() as conn:
        conn.execute(update(runs).where(runs.c.id == first["id"]).values(lease_expires_at=0))
    resumed = db.claim_run("replacement-agent")
    assert resumed["id"] == first["id"] and resumed["lease_token"] != old["lease_token"]
    assert not db.finish_run(first["id"], old["lease_token"], "completed", {"stale": True})
    assert db.finish_run(first["id"], resumed["lease_token"], "waiting_review", {"report": {"revision": 0}})
    with pytest.raises(StateConflict):
        db.queue_review("team", first["id"], "bob", {"decision": "approve"}, 0, owner="bob")
    with pytest.raises(StateConflict):
        db.retry_run("team", first["id"], "bob", owner="bob")


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["subject", "tenant", "run_id"])
async def test_identical_business_snapshot_cannot_resume_another_private_scope(changed):
    snapshot = {
        "company_id": "DEMO-AI",
        "question": "毛利率与现金流风险？",
        "as_of": "2026-10-28",
        "dataset": json.loads((EXAMPLES / "financials.json").read_text(encoding="utf-8")),
        "documents": [],
    }
    saver = InMemorySaver()
    principal = Principal("alice", "team", frozenset(PERMISSIONS))
    context = ToolContext(tenant="team", request_id="private-run", resources={"request": snapshot})
    config = {"configurable": {"thread_id": "deliberately-reused-thread"}}
    original = build_graph(saver, principal=principal, context=context)
    await original.ainvoke({}, config)
    subject = "bob" if changed == "subject" else "alice"
    tenant = "other-team" if changed == "tenant" else "team"
    run_id = "other-run" if changed == "run_id" else "private-run"
    other = build_graph(
        saver,
        principal=Principal(subject, tenant, frozenset(PERMISSIONS)),
        context=ToolContext(tenant=tenant, request_id=run_id, resources={"request": snapshot}),
    )
    with pytest.raises(ValueError, match="authenticated request snapshot"):
        await other.ainvoke(Command(resume={"expected_revision": 0, "decision": "approve"}), config)
    assert checkpoint_scope(tenant, subject, run_id) != checkpoint_scope("team", "alice", "private-run")
    assert checkpoint_thread_id({"tenant": tenant, "actor": subject, "id": run_id}) != checkpoint_thread_id(
        {"tenant": "team", "actor": "alice", "id": "private-run"}
    )
