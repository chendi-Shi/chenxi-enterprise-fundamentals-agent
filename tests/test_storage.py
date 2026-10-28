import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import delete, select, update

from fundamentals.storage import (
    Database,
    IdempotencyConflict,
    QueueFull,
    StateConflict,
    audit_events,
    auth_nonces,
    content_hash,
    runs,
)


@pytest.fixture
def db(tmp_path):
    result = Database(f"sqlite:///{tmp_path / 'storage.db'}", lease_seconds=5)
    result.setup()
    yield result
    result.close()


def test_resource_deduplicates_but_never_crosses_team(db):
    payload = {"company": "示例公司", "value": "1500.10"}
    first = db.save_resource("team-a", "dataset", payload, actor="alice")
    assert first["content_hash"] == content_hash(payload)
    assert db.save_resource("team-a", "dataset", payload)["id"] == first["id"]
    second = db.save_resource("team-b", "dataset", payload)
    assert second["id"] != first["id"]
    assert db.get_resource("team-b", "dataset", first["id"]) is None
    assert db.get_resource("team-a", "document", first["id"]) is None
    assert len(db.list_resources("team-a", "dataset")) == 1
    payload["value"] = "9999"
    assert db.get_resource("team-a", "dataset", first["id"])["payload"]["value"] == "1500.10"
    assert db.verify_audit("team-a")


def test_data_is_durable_across_instances(tmp_path):
    url = f"sqlite:///{tmp_path / 'durable.db'}"
    before = Database(url)
    before.setup()
    record = before.create_run("team", "alice", {"question": "估值"})
    before.close()
    after = Database(url)
    assert after.get_run("team", record["id"])["status"] == "queued"
    assert after.verify_audit("team")
    after.close()


def test_idempotency_is_team_scoped_and_conflicts_fail(db):
    first = db.create_run("team-a", "alice", {"company": "x"}, "request-1")
    assert db.create_run("team-a", "alice", {"company": "x"}, "request-1")["id"] == first["id"]
    with pytest.raises(IdempotencyConflict):
        db.create_run("team-a", "alice", {"company": "y"}, "request-1")
    other = db.create_run("team-b", "bob", {"company": "x"}, "request-1")
    assert other["id"] != first["id"]
    assert db.get_run("team-b", first["id"]) is None
    assert len(db.list_runs("team-a")) == 1


def test_claim_is_atomic_with_multiple_consumers(db):
    expected = {db.create_run("team", "alice", {"n": i})["id"] for i in range(8)}
    with ThreadPoolExecutor(max_workers=12) as pool:
        claimed = list(pool.map(lambda i: db.claim_run(f"worker-{i}"), range(12)))
    found = [job["id"] for job in claimed if job]
    assert len(found) == len(set(found)) == 2
    assert set(found).issubset(expected)
    for job in claimed:
        if job:
            assert db.finish_run(job["id"], job["lease_token"], "completed", {})
    remaining = set(found)
    while job := db.claim_run("bounded-consumer"):
        assert job["id"] not in remaining
        remaining.add(job["id"])
        assert db.finish_run(job["id"], job["lease_token"], "completed", {})
    assert remaining == expected
    assert db.verify_audit("team")


def test_only_lease_owner_can_renew_or_finish(db):
    run = db.create_run("team", "alice", {})
    claimed = db.claim_run("worker")
    assert not db.renew_lease(run["id"], "wrong-token")
    assert not db.finish_run(run["id"], "wrong-token", "completed", {})
    assert db.renew_lease(run["id"], claimed["lease_token"])
    assert db.finish_run(run["id"], claimed["lease_token"], "completed", {"value": "12.00"})
    assert not db.finish_run(run["id"], claimed["lease_token"], "failed", None)
    assert db.get_run("team", run["id"])["result"] == {"value": "12.00"}


def test_expired_lease_is_recovered_and_stale_result_rejected(db):
    run = db.create_run("team", "alice", {})
    old = db.claim_run("old-worker")
    with db.engine.begin() as conn:
        conn.execute(update(runs).where(runs.c.id == run["id"]).values(lease_expires_at=0))
    assert not db.renew_lease(run["id"], old["lease_token"])
    assert not db.finish_run(run["id"], old["lease_token"], "completed", {})
    new = db.claim_run("new-worker")
    assert new["id"] == run["id"] and new["attempts"] == 2
    assert old["lease_token"] != new["lease_token"]
    assert not db.finish_run(run["id"], old["lease_token"], "completed", {})
    assert db.finish_run(run["id"], new["lease_token"], "completed", {})
    assert db.verify_audit("team")


def test_review_resumes_once_and_is_tenant_scoped(db):
    run = db.create_run("team", "alice", {})
    claimed = db.claim_run("worker")
    with pytest.raises(StateConflict):
        db.queue_review("team", run["id"], "reviewer", {"decision": "approve"})
    assert db.finish_run(run["id"], claimed["lease_token"], "waiting_review", {"draft": True})
    with pytest.raises(StateConflict):
        db.queue_review("other", run["id"], "reviewer", {"decision": "approve"})
    reviewed = db.queue_review("team", run["id"], "reviewer", {"decision": "revise", "note": "复核口径"})
    assert reviewed["status"] == "queued"
    assert reviewed["attempts"] == 0
    with pytest.raises(StateConflict):
        db.queue_review("team", run["id"], "reviewer", {"decision": "approve"})
    resumed = db.claim_run("worker")
    assert resumed["resume_payload"] == {"decision": "revise", "note": "复核口径"}
    assert resumed["reviewer"] == "reviewer"
    assert db.verify_audit("team")


def test_queue_is_bounded_and_idempotent_replay_still_works(tmp_path):
    db = Database(f"sqlite:///{tmp_path / 'bounded.db'}", max_pending_per_tenant=1)
    db.setup()
    run = db.create_run("team", "alice", {}, "same")
    with pytest.raises(QueueFull):
        db.create_run("team", "alice", {"second": True})
    assert db.create_run("team", "alice", {}, "same")["id"] == run["id"]
    job = db.claim_run("worker")
    assert db.finish_run(job["id"], job["lease_token"], "completed", {})
    assert db.create_run("team", "alice", {"second": True})
    db.close()


def test_attempt_exhaustion_stops_poison_job_and_claims_next(tmp_path):
    db = Database(f"sqlite:///{tmp_path / 'attempt.db'}", max_attempts=1)
    db.setup()
    poisoned = db.create_run("team", "alice", {"poisoned": True})
    db.claim_run("worker")
    with db.engine.begin() as conn:
        conn.execute(update(runs).where(runs.c.id == poisoned["id"]).values(lease_expires_at=0))
    next_run = db.create_run("team", "alice", {"poisoned": False})
    assert db.claim_run("other")["id"] == next_run["id"]
    assert db.get_run("team", poisoned["id"])["status"] == "failed"
    assert db.verify_audit("team")
    db.close()


def test_concurrent_audit_appends_form_one_valid_chain(db):
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda i: db.audit("team", "alice", "test.event", "resource", {"i": i}), range(20)))
    assert db.verify_audit("team")
    records = db.list_audit("team", limit=100)
    assert [item["sequence"] for item in records] == list(range(1, 21))
    assert len(db.list_audit("team", limit=3, after=5)) == 3
    assert db.list_audit("other") == []


def test_audit_mutation_is_detected(db):
    db.audit("team", "alice", "test.event", "resource", {"value": "10"})
    assert db.verify_audit("team")
    with db.engine.begin() as conn:
        conn.execute(
            update(audit_events).where(audit_events.c.tenant == "team").values(payload={"value": "100"})
        )
    assert not db.verify_audit("team")


def test_audit_tail_deletion_is_detected_against_head(db):
    db.audit("team", "alice", "test.event", "resource", {})
    with db.engine.begin() as conn:
        conn.execute(delete(audit_events).where(audit_events.c.tenant == "team"))
    assert not db.verify_audit("team")


@pytest.mark.parametrize("value", [float("nan"), float("inf"), object()])
def test_non_json_or_nonfinite_payload_is_rejected(db, value):
    with pytest.raises(ValueError):
        db.save_resource("team", "dataset", {"value": value})


def test_health_and_empty_chain(db):
    assert db.healthy()
    assert db.verify_audit("empty")
    with db.execution_lock("sqlite-local-only"):
        assert db.healthy()
    with pytest.raises(ValueError):
        db.finish_run("run", "token", "queued", None)


def test_review_is_bound_to_rendered_report_revision(db):
    run = db.create_run("team", "alice", {})
    claimed = db.claim_run("worker")
    db.finish_run(
        run["id"], claimed["lease_token"], "waiting_review", {"report": {"revision": 1, "status": "draft"}}
    )
    with pytest.raises(StateConflict):
        db.queue_review("team", run["id"], "reviewer", {"decision": "approve"}, expected_revision=0)
    assert db.get_run("team", run["id"])["status"] == "waiting_review"
    queued = db.queue_review("team", run["id"], "reviewer", {"decision": "approve"}, expected_revision=1)
    assert queued["resume_payload"] == {"review": {"decision": "approve"}, "expected_revision": 1}
    assert db.verify_audit("team")


def test_retry_is_scoped_and_only_requeues_failed_or_expired_runs(db):
    run = db.create_run("team", "alice", {})
    with pytest.raises(StateConflict):
        db.retry_run("team", run["id"], "alice")
    claimed = db.claim_run("worker")
    with pytest.raises(StateConflict):
        db.retry_run("team", run["id"], "alice")
    db.finish_run(run["id"], claimed["lease_token"], "failed", {"report": {"revision": 0}}, "temporary")
    with pytest.raises(StateConflict):
        db.retry_run("another-team", run["id"], "bob")
    retried = db.retry_run("team", run["id"], "alice")
    assert retried["status"] == "queued" and retried["attempts"] == 1
    assert retried["result"] == {"report": {"revision": 0}}
    assert retried["error"] is None
    second = db.claim_run("worker-2")
    with db.engine.begin() as conn:
        conn.execute(update(runs).where(runs.c.id == run["id"]).values(lease_expires_at=0))
    expired = db.retry_run("team", run["id"], "alice")
    assert expired["attempts"] == 2 and expired["lease_token"] is None
    assert not db.finish_run(run["id"], second["lease_token"], "completed", {})
    with db.engine.begin() as conn:
        conn.execute(
            update(runs).where(runs.c.id == run["id"]).values(status="failed", attempts=db.max_attempts)
        )
    with pytest.raises(StateConflict):
        db.retry_run("team", run["id"], "alice")
    assert db.verify_audit("team")


def test_auth_nonce_is_consumed_once_across_concurrent_requests(db):
    expiry = time.time() + 60
    with ThreadPoolExecutor(max_workers=8) as pool:
        accepted = list(pool.map(lambda _: db.consume_nonce("signed-auth-nonce", expiry), range(8)))
    assert accepted.count(True) == 1 and accepted.count(False) == 7
    assert not db.consume_nonce("expired-auth-nonce", time.time() - 1)
    with pytest.raises(ValueError):
        db.consume_nonce("bad-auth-nonce", float("inf"))


def test_nonce_replay_protection_survives_database_reopen_and_expired_rows_are_removed(tmp_path):
    url = f"sqlite:///{tmp_path / 'replay.db'}"
    before = Database(url)
    before.setup()
    assert before.consume_nonce("already-consumed", time.time() + 60)
    with before.engine.begin() as conn:
        conn.execute(auth_nonces.insert().values(nonce="expired-row", expires_at=0))
    before.close()
    after = Database(url)
    assert not after.consume_nonce("already-consumed", time.time() + 60)
    assert after.consume_nonce("new-request", time.time() + 60)
    with after.engine.connect() as conn:
        assert conn.execute(select(auth_nonces).where(auth_nonces.c.nonce == "expired-row")).first() is None
    after.close()
