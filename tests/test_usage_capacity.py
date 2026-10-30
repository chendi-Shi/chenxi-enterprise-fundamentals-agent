"""Synthetic API checks for current capacity, separately from daily accounting."""

import json
import time
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from fundamentals.api import create_app
from fundamentals.config import Settings
from fundamentals.security import sign_request
from fundamentals.storage import Database, QueueFull, runs

SECRET = "capacity-tests-synthetic-secret-123456789012345"
IDENTITIES = {
    "alice": ("team", ["research:read", "research:run"]),
    "bob": ("team", ["research:read", "research:run"]),
    "outside": ("other-team", ["research:read", "research:run"]),
    "no-read": ("team", ["research:run"]),
}


@pytest.fixture
def environment(tmp_path):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'capacity.db'}",
        checkpoint_path=str(tmp_path / "checkpoints.db"),
        service_secret=SECRET,
        principal_registry_json=json.dumps(
            [
                {"subject": subject, "tenant": tenant, "permissions": permissions}
                for subject, (tenant, permissions) in IDENTITIES.items()
            ]
        ),
    )
    db = Database(settings.database_url)
    db.setup()
    with TestClient(create_app(settings, db)) as client:
        yield db, client
    db.close()


def get(client, subject, path="/v1/usage"):
    tenant, permissions = IDENTITIES[subject]
    now = int(time.time())
    identity, signature = sign_request(
        SECRET,
        {
            "sub": subject,
            "tenant": tenant,
            "permissions": permissions,
            "iat": now,
            "exp": now + 45,
            "nonce": str(uuid4()),
        },
        "GET",
        path,
        b"",
    )
    return client.get(path, headers={"X-Gateway-Identity": identity, "X-Gateway-Signature": signature})


def seed(db, subject, status):
    """Seed a synthetic lifecycle state without running tools or a model."""
    tenant = IDENTITIES[subject][0]
    row = db.create_run(tenant, subject, {"fixture": str(uuid4()), "private": "not returned by usage"})
    with db.engine.begin() as conn:
        conn.execute(update(runs).where(runs.c.id == row["id"]).values(status=status))
    return row["id"]


def usage(client, subject="alice"):
    response = get(client, subject)
    assert response.status_code == 200
    return response.json()


def test_api_capacity_counts_pending_states_and_isolates_subject_and_tenant(environment):
    db, client = environment
    identifiers = [seed(db, "alice", status) for status in ("queued", "running", "waiting_review")]
    identifiers += [seed(db, "alice", status) for status in ("completed", "rejected", "failed", "blocked")]
    identifiers += [seed(db, "bob", "waiting_review") for _ in range(2)]
    identifiers += [seed(db, "outside", "waiting_review") for _ in range(4)]
    before = db.list_runs("team")
    audits = db.list_audit("team")

    own = usage(client)
    counts = own["outstanding"]
    assert counts["included_statuses"] == ["queued", "running", "waiting_review"]
    assert counts["subject"] == {
        "count": 3, "limit": 20, "remaining": 17,
        "status_counts": {"queued": 1, "running": 1, "waiting_review": 1},
    }
    assert counts["tenant"] == {
        "count": 5, "limit": 100, "remaining": 95,
        "status_counts": {"queued": 1, "running": 1, "waiting_review": 3},
    }
    assert counts["available_slots"] == 17 and counts["pair_fits"] is True
    assert usage(client, "bob")["outstanding"]["subject"]["count"] == 2
    assert usage(client, "outside")["outstanding"]["tenant"]["count"] == 4
    assert all(identifier not in json.dumps(own) for identifier in identifiers)
    assert "not returned by usage" not in json.dumps(own)
    assert db.list_runs("team") == before
    assert db.list_audit("team") == audits


def test_api_shows_full_review_backlog_even_with_positive_daily_headroom(environment):
    db, client = environment
    for _ in range(20):
        seed(db, "alice", "waiting_review")
    current = usage(client)
    assert current["limits"]["subject_research_daily"] - current["usage"]["subject"]["research"] == 10
    assert current["outstanding"]["subject"]["count"] == 20
    assert current["outstanding"]["subject"]["remaining"] == 0
    assert current["outstanding"]["available_slots"] == 0
    assert current["outstanding"]["pair_fits"] is False
    with pytest.raises(QueueFull, match="User outstanding task limit reached"):
        db.create_run("team", "alice", {"fresh": True})
    assert usage(client) == current


def test_pair_snapshot_does_not_replace_atomic_admission_or_deduplication(environment):
    db, client = environment
    for _ in range(19):
        seed(db, "alice", "waiting_review")
    before = usage(client)
    assert before["outstanding"]["available_slots"] == 1
    assert before["outstanding"]["pair_fits"] is False
    with pytest.raises(QueueFull):
        db.create_run_batch(
            "team", "alice", [{"pair": "baseline"}, {"pair": "evidence_first"}], [None, None]
        )
    assert usage(client) == before  # Neither sample nor daily reservation survived rollback.
    final = db.create_run("team", "alice", {"last_slot": True}, "last-slot")
    assert usage(client)["outstanding"]["available_slots"] == 0
    assert db.create_run("team", "alice", {"last_slot": True}, "last-slot")["id"] == final["id"]
    assert usage(client)["usage"]["subject"]["research"] == 20


@pytest.mark.parametrize("tenant_limit, expected_slots", [(3, 1), (2, 0), (1, 0)])
def test_api_uses_actual_tenant_cap_and_clamps_existing_over_capacity(
    environment, tenant_limit, expected_slots
):
    db, client = environment
    seed(db, "bob", "queued")
    seed(db, "bob", "waiting_review")
    db.max_pending_per_tenant = tenant_limit
    counts = usage(client)["outstanding"]
    assert counts["subject"]["remaining"] == 20
    assert counts["tenant"]["limit"] == tenant_limit
    assert counts["tenant"]["remaining"] == expected_slots
    assert counts["available_slots"] == expected_slots
    assert counts["pair_fits"] is False


def test_capacity_does_not_grant_read_permission_or_admin_access(environment):
    _, client = environment
    assert client.get("/v1/usage").status_code == 401
    assert get(client, "no-read").status_code == 403
    assert get(client, "alice", "/v1/admin/limits").status_code == 403
    assert usage(client)["outstanding"]["subject"]["limit"] == 20


def test_retry_cannot_bypass_the_same_unchanged_twenty_task_limit(environment):
    db, client = environment
    failed_id = seed(db, "alice", "failed")
    for _ in range(20):
        seed(db, "alice", "waiting_review")
    before = usage(client)
    with pytest.raises(QueueFull):
        db.retry_run("team", failed_id, "alice", owner="alice")
    assert usage(client) == before
    assert db.get_run_for("team", "alice", failed_id)["status"] == "failed"
