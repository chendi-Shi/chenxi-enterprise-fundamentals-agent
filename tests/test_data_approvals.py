"""Synthetic fixtures exercise the real-data declaration gate; no real data is used."""

import csv
import io
import json
import time
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from fundamentals.api import create_app
from fundamentals.config import Settings
from fundamentals.security import sign_request
from fundamentals.storage import Database, data_approvals

ROOT = Path(__file__).parents[1]
SECRET = "synthetic-data-approval-test-secret-123456789012345"
CAPS = ["research:read", "research:run", "data:read", "data:write"]


@pytest.fixture
def env(tmp_path):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'approvals.db'}",
        service_secret=SECRET,
        allow_real_data=True,
        real_data_policy="approved_sanitized_only",
        principal_registry_json=json.dumps(
            [
                {"subject": actor, "tenant": "team", "permissions": permissions}
                for actor, permissions in (("alice", CAPS), ("bob", CAPS), ("reader", ["data:read"]))
            ]
        ),
    )
    db = Database(settings.database_url)
    db.setup()
    dataset = json.loads((ROOT / "examples/financials.json").read_text(encoding="utf-8"))
    document = json.loads((ROOT / "examples/docs.json").read_text(encoding="utf-8"))[0]
    dataset["synthetic"] = False
    document["synthetic"] = False
    yield settings, db, dataset, document
    db.close()


def call(client, path, payload=None, *, actor="alice", method="POST"):
    body = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else b""
    now = int(time.time())
    identity, signature = sign_request(
        SECRET,
        {
            "sub": actor,
            "tenant": "team",
            "permissions": CAPS if actor != "reader" else ["data:read"],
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


def financial_import(dataset, **extra):
    return {"filename": "fixture.json", "content": json.dumps(dataset), **extra}


def count_approvals(db):
    with db.engine.connect() as conn:
        return conn.execute(select(func.count()).select_from(data_approvals)).scalar_one()


def test_environment_gate_precedes_confirmation_and_synthetic_remains_available(env):
    settings, db, dataset, document = env
    settings = replace(settings, allow_real_data=False, real_data_policy="synthetic_only")
    with TestClient(create_app(settings, db)) as client:
        for path, payload in (
            ("/v1/datasets/import", financial_import(dataset, approved_sanitized=True)),
            ("/v1/documents/import", {"document": document, "approved_sanitized": True}),
        ):
            assert call(client, path, payload).status_code == 403
        assert count_approvals(db) == 0
        synthetic = {**dataset, "synthetic": True}
        result = call(client, "/v1/datasets/import", financial_import(synthetic))
        assert result.status_code == 201
        assert count_approvals(db) == 0
        status = call(client, "/v1/status", method="GET").json()
        assert status["data_policy"] == "synthetic_only" and not status["allow_real_data"]


def test_confirmations_are_strict_and_legacy_routes_cannot_bypass_them(env):
    settings, db, dataset, document = env
    with TestClient(create_app(settings, db)) as client:
        for invalid in (None, False, "true", 1, "false"):
            field = {} if invalid is None else {"approved_sanitized": invalid}
            assert call(client, "/v1/datasets/import", financial_import(dataset, **field)).status_code == 422
            assert call(client, "/v1/documents/import", {"document": document, **field}).status_code == 422
        assert call(client, "/v1/datasets", dataset).status_code == 403
        assert call(client, "/v1/documents", document).status_code == 403
        for path, payload in (
            ("/v1/datasets/import", financial_import(dataset, approved_sanitized=True)),
            ("/v1/documents/import", {"document": document, "approved_sanitized": True}),
        ):
            assert call(client, path, payload, actor="reader").status_code == 403
        assert db.list_resources("team", "financials") == []
        assert db.list_resources("team", "document") == []
        assert count_approvals(db) == 0


def test_owner_confirmation_does_not_follow_content_dedup_and_reconfirmation_is_audited(env):
    settings, db, dataset, document = env
    with TestClient(create_app(settings, db)) as client:
        uploaded = call(client, "/v1/datasets/import", financial_import(dataset, approved_sanitized=True))
        assert uploaded.status_code == 201
        financial_id = uploaded.json()["id"]
        uploaded_doc = call(
            client, "/v1/documents/import", {"document": document, "approved_sanitized": True}
        )
        assert uploaded_doc.status_code == 201
        document_id = uploaded_doc.json()["id"]
        assert count_approvals(db) == 2
        request = {
            "dataset_id": financial_id,
            "document_ids": [document_id],
            "question": "Synthetic fixture used only to exercise authorization?",
            "as_of": "2026-10-28",
        }
        first = call(client, "/v1/runs", request)
        assert first.status_code == 202
        run_id = first.json()["id"]
        assert call(client, "/v1/runs", request, actor="bob").status_code == 404

        # Simulate a pre-upgrade resource grant with identical bytes, but no
        # confirmation from Bob. Alice's declaration must never transfer.
        for kind, uploaded_payload in (
            ("financials", uploaded.json()["payload"]),
            ("document", uploaded_doc.json()["payload"]),
        ):
            db.save_resource("team", kind, uploaded_payload, actor="bob")
        assert db.get_resource_approval("team", "bob", financial_id, "approved_sanitized_only") is None
        assert call(client, "/v1/runs", request, actor="bob").status_code == 403
        assert call(client, "/v1/datasets/import", financial_import(dataset), actor="bob").status_code == 422
        bob_financial = call(
            client, "/v1/datasets/import", financial_import(dataset, approved_sanitized=True), actor="bob"
        )
        assert bob_financial.status_code == 201 and bob_financial.json()["id"] == financial_id
        assert call(client, "/v1/runs", request, actor="bob").status_code == 403  # document unconfirmed
        bob_document = call(
            client, "/v1/documents/import", {"document": document, "approved_sanitized": True}, actor="bob"
        )
        assert bob_document.status_code == 201 and bob_document.json()["id"] == document_id
        assert call(client, "/v1/runs", request, actor="bob").status_code == 202

        before = db.get_resource_approval("team", "alice", financial_id, "approved_sanitized_only")
        assert (
            call(
                client, "/v1/datasets/import", financial_import(dataset, approved_sanitized=True)
            ).status_code
            == 201
        )
        assert count_approvals(db) == 5
        assert db.get_resource_approval("team", "alice", financial_id, "approved_sanitized_only") == before
        assert call(client, "/v1/runs", request).json()["id"] == run_id
        stored = db.get_run_for("team", "alice", run_id)["request"]
        assert len(stored["data_approvals"]) == 2
        assert {row["actor"] for row in stored["data_approvals"]} == {"alice"}
        assert {row["resource_id"] for row in stored["data_approvals"]} == {financial_id, document_id}
        assert db.verify_audit("team")


def test_long_form_csv_requires_and_persists_confirmation(env):
    settings, db, dataset, _ = env
    buffer = io.StringIO()
    metadata = {
        key: dataset[key]
        for key in ("company_id", "company_name", "reporting_currency", "industry", "synthetic")
    }
    writer = csv.DictWriter(
        buffer, fieldnames=list(metadata) + sorted({key for row in dataset["records"] for key in row})
    )
    writer.writeheader()
    for row in dataset["records"]:
        writer.writerow({**metadata, **row})
    with TestClient(create_app(settings, db)) as client:
        payload = {"filename": "fixture.csv", "content": buffer.getvalue()}
        assert call(client, "/v1/datasets/import", payload).status_code == 422
        result = call(client, "/v1/datasets/import", {**payload, "approved_sanitized": True})
        assert result.status_code == 201
        assert result.json()["payload"]["synthetic"] is False
        assert db.get_resource_approval("team", "alice", result.json()["id"], "approved_sanitized_only")
        assert count_approvals(db) == 1
