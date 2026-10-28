import json
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from fundamentals.api import create_app
from fundamentals.config import Settings
from fundamentals.operations import AlertAction, act, collect
from fundamentals.security import sign_request
from fundamentals.storage import Database
from fundamentals.tools import Principal


@pytest.fixture
def env(tmp_path):
    db = Database(f"sqlite:///{tmp_path / 'ops.db'}")
    db.setup()
    admin = Principal(subject="admin", tenant="team-a", permissions=frozenset({"admin:governance"}))
    settings = Settings(inline_worker=True)
    state = SimpleNamespace(inline_worker_ready=False, inline_worker_task=None)
    yield db, admin, settings, state
    db.close()


def test_alert_ack_does_not_hide_active_and_recurrence_reopens(env):
    db, admin, settings, state = env
    first = collect(db, admin, settings, state)["alerts"][0]
    assert first["code"] == "worker_unavailable" and first["active"]
    ack = act(db, admin, first["id"], "ack", AlertAction(expected_version=1))
    assert ack["active"] and ack["state"] == "acknowledged"
    with pytest.raises(HTTPException) as failure:
        act(db, admin, first["id"], "resolve", AlertAction(expected_version=2, note="fixed"))
    assert failure.value.status_code == 409
    state.inline_worker_ready = True
    state.inline_worker_task = SimpleNamespace(done=lambda: False)
    cleared = collect(db, admin, settings, state)["alerts"][0]
    assert not cleared["active"] and cleared["state"] == "acknowledged"
    with pytest.raises(HTTPException):
        act(db, admin, first["id"], "resolve", AlertAction(expected_version=2, note="stale"))
    resolved = act(
        db,
        admin,
        first["id"],
        "resolve",
        AlertAction(expected_version=cleared["version"], note="worker recovered"),
    )
    assert resolved["state"] == "resolved"
    state.inline_worker_ready = False
    recurrence = collect(db, admin, settings, state)["alerts"][0]
    assert recurrence["state"] == "open" and recurrence["occurrences"] == 2
    assert recurrence["acknowledged_by"] is None
    assert db.verify_audit(admin.tenant)


def test_alerts_tenant_isolated_and_quota_zero_is_visible(env):
    db, admin, settings, state = env
    row = collect(db, admin, settings, state)["alerts"][0]
    other = Principal(subject="other", tenant="team-b", permissions=admin.permissions)
    with pytest.raises(HTTPException) as failure:
        act(db, other, row["id"], "ack", AlertAction(expected_version=1))
    assert failure.value.status_code == 404
    assert collect(db, other, settings, state)["alerts"][0]["id"] != row["id"]
    limits = db.get_governance_limits(admin.tenant)["limits"]
    limits["tenant_model_attempts_daily"] = 0
    db.update_governance_limits(admin, 0, limits)
    observed = collect(db, admin, settings, state)
    assert any(a["code"] == "quota_model_attempts" for a in observed["alerts"])
    assert observed["delivery"] == "dashboard_only"


def test_http_admin_only_and_fail_closed(tmp_path):
    secret = "synthetic-test-operations-service-secret-123456789"
    registry = [
        {"subject": "admin", "tenant": "a", "permissions": ["admin:governance"]},
        {"subject": "staff", "tenant": "a", "permissions": ["research:read"]},
    ]
    db = Database(f"sqlite:///{tmp_path / 'routes.db'}")
    settings = Settings(
        database_url=str(db.engine.url), service_secret=secret, principal_registry_json=json.dumps(registry)
    )

    def headers(who):
        record = next(p for p in registry if p["subject"] == who)
        now = int(time.time())
        claims = {
            "sub": who,
            "tenant": "a",
            "permissions": record["permissions"],
            "iat": now,
            "exp": now + 45,
            "nonce": str(uuid4()),
        }
        identity, signature = sign_request(secret, claims, "GET", "/v1/admin/operations", b"")
        return {"X-Gateway-Identity": identity, "X-Gateway-Signature": signature}

    with TestClient(create_app(settings, db)) as client:
        assert client.get("/v1/admin/operations", headers=headers("staff")).status_code == 403
        ok = client.get("/v1/admin/operations", headers=headers("admin"))
        assert ok.status_code == 200
        assert ok.json()["summary"]["worker"] == "external_unobserved"
        original = db.governance_usage
        db.governance_usage = lambda *args: (_ for _ in ()).throw(RuntimeError("SECRET DATABASE ERROR"))
        failure = client.get("/v1/admin/operations", headers=headers("admin"))
        assert failure.status_code == 503 and "SECRET" not in failure.text
        db.governance_usage = original
    db.close()
