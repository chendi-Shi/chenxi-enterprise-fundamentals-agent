import json
import time
from uuid import uuid4
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from fundamentals.api import create_app
from fundamentals.config import Settings
from fundamentals.security import sign_request, verify_request, AuthenticationError, parse_principal_registry
from fundamentals.storage import Database

SECRET = "a-private-unit-test-service-secret-123456789"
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
REGISTRY = json.dumps(
    [
        {"subject": "alice", "tenant": "team-a", "permissions": PERMISSIONS},
        {"subject": "bob", "tenant": "team-b", "permissions": ["research:read", "data:read"]},
    ]
)


def signed(method, path, payload=None, subject="alice", tenant="team-a", permissions=None, now=None):
    body = (
        json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
        if payload is not None
        else b""
    )
    now = now or int(time.time())
    claims = {
        "sub": subject,
        "tenant": tenant,
        "permissions": permissions if permissions is not None else PERMISSIONS,
        "iat": now,
        "exp": now + 45,
        "nonce": str(uuid4()),
    }
    identity, signature = sign_request(SECRET, claims, method, path, body)
    return body, {
        "X-Gateway-Identity": identity,
        "X-Gateway-Signature": signature,
        "Content-Type": "application/json",
    }


@pytest.fixture
def client(tmp_path):
    db = Database(f"sqlite:///{tmp_path / 'api.db'}")
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'api.db'}",
        service_secret=SECRET,
        principal_registry_json=REGISTRY,
    )
    with TestClient(create_app(settings, db)) as c:
        yield c, db
    db.close()


def test_signature_binds_method_path_body_and_registry():
    body, headers = signed("POST", "/v1/runs", {"question": "test"})
    args = (SECRET, headers["X-Gateway-Identity"], headers["X-Gateway-Signature"])
    assert verify_request(*args, "POST", "/v1/runs", body, REGISTRY)[0].tenant == "team-a"
    for method, path, raw in [
        ("GET", "/v1/runs", body),
        ("POST", "/v1/audit", body),
        ("POST", "/v1/runs", b"{}"),
    ]:
        with pytest.raises(AuthenticationError):
            verify_request(*args, method, path, raw, REGISTRY)
    _, forged = signed("GET", "/v1/runs", tenant="team-b")
    with pytest.raises(AuthenticationError):
        verify_request(
            SECRET,
            forged["X-Gateway-Identity"],
            forged["X-Gateway-Signature"],
            "GET",
            "/v1/runs",
            b"",
            REGISTRY,
        )


def test_unauthenticated_and_replay_denied(client):
    c, _ = client
    assert c.get("/v1/status").status_code == 401
    raw, headers = signed("GET", "/v1/status")
    assert c.get("/v1/status", headers=headers).status_code == 200
    assert c.get("/v1/status", headers=headers).status_code == 401


def test_body_tamper_and_expired_identity_denied(client):
    c, _ = client
    raw, headers = signed("POST", "/v1/runs", {})
    assert c.post("/v1/runs", content=b'{"tenant":"other"}', headers=headers).status_code == 401
    raw, headers = signed("GET", "/v1/status", now=int(time.time()) - 120)
    assert c.get("/v1/status", headers=headers).status_code == 401


def test_upload_task_tenant_boundary_and_authority(client):
    c, db = client
    dataset = json.loads((Path(__file__).parents[1] / "examples/financials.json").read_text(encoding="utf-8"))
    raw, h = signed("POST", "/v1/datasets", dataset)
    response = c.post("/v1/datasets", content=raw, headers=h)
    assert response.status_code == 201, response.text
    dataset_id = response.json()["id"]
    create = {
        "dataset_id": dataset_id,
        "document_ids": [],
        "question": "盈利质量与风险如何？",
        "as_of": "2026-10-28",
    }
    raw, h = signed("POST", "/v1/runs", create)
    response = c.post("/v1/runs", content=raw, headers=h)
    assert response.status_code == 202, response.text
    run_id = response.json()["id"]
    raw, h = signed(
        "GET", f"/v1/runs/{run_id}", subject="bob", tenant="team-b", permissions=["research:read"]
    )
    assert c.get(f"/v1/runs/{run_id}", headers=h).status_code == 404
    raw, h = signed(
        "POST", "/v1/datasets", dataset, subject="bob", tenant="team-b", permissions=["data:read"]
    )
    assert c.post("/v1/datasets", content=raw, headers=h).status_code == 403
    raw, h = signed("POST", "/v1/runs", {**create, "tenant": "team-b"})
    assert c.post("/v1/runs", content=raw, headers=h).status_code == 422
    assert db.verify_audit("team-a") and db.verify_audit("team-b")


def test_production_fail_closed():
    with pytest.raises(ValueError, match="PostgreSQL"):
        Settings(service_secret=SECRET, principal_registry_json=REGISTRY, environment="production").validate()
    with pytest.raises(ValueError, match="model gateway"):
        Settings(
            database_url="postgresql+psycopg://test",
            service_secret=SECRET,
            principal_registry_json=REGISTRY,
            environment="production",
        ).validate()


@pytest.mark.parametrize("environment", ["prod", "Production", "", "staging", "test-production"])
def test_unknown_environment_cannot_bypass_production_guards(environment):
    with pytest.raises(ValueError, match="APP_ENV"):
        Settings(service_secret=SECRET, principal_registry_json=REGISTRY, environment=environment).validate()


@pytest.mark.parametrize(
    "registry",
    [
        [],
        {},
        [None],
        [{"subject": "alice", "tenant": "team-a"}],
        [{"subject": "alice", "tenant": "team-a", "permissions": "research:run"}],
        [{"subject": "alice", "tenant": "team-a", "permissions": ["research:run", "research:run"]}],
        [{"subject": "alice", "tenant": "team-a", "permissions": ["*"]}],
        [{"subject": "alice", "tenant": "team-a", "permissions": [12]}],
        [{"subject": "alice", "tenant": "team-a", "permissions": [], "api_key": "secret-do-not-echo"}],
        [
            {"subject": "alice", "tenant": "team-a", "permissions": []},
            {"subject": "alice", "tenant": "team-b", "permissions": []},
        ],
    ],
)
def test_invalid_or_ambiguous_registry_is_rejected_at_startup_without_echo(registry):
    with pytest.raises(ValueError, match="PRINCIPALS_JSON") as caught:
        Settings(service_secret=SECRET, principal_registry_json=json.dumps(registry)).validate()
    assert "secret-do-not-echo" not in str(caught.value)


def test_explicit_test_environment_and_revoked_identity_registry_are_valid():
    Settings(service_secret=SECRET, principal_registry_json=REGISTRY, environment="test").validate()
    registry = json.dumps([{"subject": "revoked", "tenant": "team-a", "permissions": []}])
    assert parse_principal_registry(registry)[0].permissions == frozenset()


def test_resource_listing_projects_metadata_without_loading_source_payloads(client):
    c, db = client
    financial = db.save_resource(
        "team-a",
        "financials",
        {
            "company_id": "DEMO-AI",
            "company_name": "演示公司",
            "synthetic": True,
            "records": [{"secret_financial_body": "x" * 10000}],
        },
        actor="alice",
    )
    document = db.save_resource(
        "team-a",
        "document",
        {
            "company_id": "DEMO-AI",
            "title": "报告",
            "available_at": "2026-03-31",
            "synthetic": True,
            "text": "confidential-source-body" * 1000,
        },
        actor="alice",
    )
    db.save_resource(
        "team-b",
        "document",
        {"company_id": "OTHER", "title": "Other private source", "text": "other-tenant-secret"},
        actor="bob",
    )
    _, headers = signed("GET", "/v1/resources")
    response = c.get("/v1/resources", headers=headers)
    assert response.status_code == 200
    listed = response.json()
    assert listed["datasets"][0]["id"] == financial["id"]
    assert listed["datasets"][0]["company_name"] == "演示公司"
    assert listed["documents"][0]["id"] == document["id"]
    assert listed["documents"][0]["available_at"] == "2026-03-31"
    assert listed["documents"][0]["title"] == "报告"
    for row in listed["datasets"] + listed["documents"]:
        assert set(row) == {
            "id",
            "kind",
            "created_at",
            "content_hash",
            "company_id",
            "company_name",
            "title",
            "available_at",
            "synthetic",
        }
    assert len(response.content) < 3000
    assert "confidential-source-body" not in response.text
    assert "other-tenant-secret" not in response.text
    # Existing internal snapshot access remains unchanged.
    assert "payload" in db.list_resources("team-a", "financials")[0]


def test_run_listing_omits_result_while_single_run_preserves_report(client):
    c, db = client
    row = db.create_run(
        "team-a",
        "alice",
        {
            "research": {
                "company_id": "DEMO-AI",
                "question": "估值与现金流风险如何？",
                "as_of": "2026-10-28",
                "dataset": {"records": "private-dataset" * 1000},
            }
        },
    )
    claimed = db.claim_run("test-worker")
    assert claimed["id"] == row["id"]
    assert db.finish_run(
        row["id"],
        claimed["lease_token"],
        "waiting_review",
        {"report": {"revision": 0, "source_text": "private-report-body" * 1000}},
    )
    _, headers = signed("GET", "/v1/runs")
    response = c.get("/v1/runs", headers=headers)
    assert response.status_code == 200
    listed = response.json()[0]
    assert listed["id"] == row["id"]
    assert listed["question"] == "估值与现金流风险如何？"
    assert "result" not in listed and "request" not in listed
    assert "private-report-body" not in response.text and "private-dataset" not in response.text
    assert len(response.content) < 3000
    _, headers = signed("GET", f"/v1/runs/{row['id']}")
    single = c.get(f"/v1/runs/{row['id']}", headers=headers)
    assert single.status_code == 200
    assert "private-report-body" in single.json()["result"]["report"]["source_text"]
