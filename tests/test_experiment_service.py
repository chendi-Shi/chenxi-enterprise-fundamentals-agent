import copy
import csv
import io
import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

from fundamentals.api import create_app
from fundamentals.config import Settings
from fundamentals.experiment_service import (
    CreateExperiment,
    ExperimentNotFound,
    ExperimentService,
    ReportRating,
)
from fundamentals.retrieval import SourceDocument
from fundamentals.security import sign_request
from fundamentals.storage import (
    Database,
    IdempotencyConflict,
    QueueFull,
    StateConflict,
    assigned_variant,
    experiment_events,
    experiment_samples,
    runs,
)
from fundamentals.tools import Principal
from fundamentals.worker import execute_run, setup_checkpoints

ROOT = Path(__file__).parents[1]
SECRET = "synthetic-experiment-test-secret-123456789012345"
CAPS = frozenset(
    {
        "research:read",
        "research:run",
        "research:review",
        "data:read",
        "data:write",
        "documents:read",
        "financials:read",
    }
)
OWNER = Principal("owner", "team", CAPS | {"experiment:manage"})
PEER = Principal("peer", "team", CAPS)
OTHER = Principal("other", "another-team", CAPS | {"experiment:manage"})


@pytest.fixture
def env(tmp_path):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'experiments.db'}",
        checkpoint_path=str(tmp_path / "checkpoints.db"),
        service_secret=SECRET,
        principal_registry_json=json.dumps(
            [
                {"subject": p.subject, "tenant": p.tenant, "permissions": sorted(p.permissions)}
                for p in (OWNER, PEER, OTHER)
            ]
        ),
    )
    database = Database(settings.database_url)
    database.setup()
    yield settings, database, ExperimentService(database, settings)
    database.close()


def snapshot(settings, database, principal=OWNER, *, synthetic=True, question="毛利率与现金流风险？"):
    dataset = json.loads((ROOT / "examples/financials.json").read_text(encoding="utf-8"))
    dataset["synthetic"] = synthetic
    raw = json.loads((ROOT / "examples/docs.json").read_text(encoding="utf-8"))[0]
    document = database.save_resource(
        principal.tenant,
        "document",
        SourceDocument.model_validate(raw).model_dump(mode="json"),
        actor=principal.subject,
    )
    return {
        "research": {
            "company_id": "DEMO-AI",
            "question": question,
            "as_of": "2026-10-28",
            "dataset": dataset,
            "documents": [document],
            "strategy": "baseline",
        },
        "identity": {
            "subject": principal.subject,
            "tenant": principal.tenant,
            "permissions": sorted(principal.permissions),
        },
        "execution_policy": settings.execution_policy,
    }


def event_count(database, study_id, event):
    with database.engine.connect() as conn:
        return conn.execute(
            select(func.count())
            .select_from(experiment_events)
            .where(experiment_events.c.experiment_id == study_id, experiment_events.c.event == event)
        ).scalar_one()


def test_shared_online_assignment_is_stable_and_aggregate_never_grants_private_context(env):
    settings, db, service = env
    with pytest.raises(PermissionError):
        service.create(PEER, CreateExperiment(name="unauthorized", scope="tenant", mode="online"))
    study = service.create(OWNER, CreateExperiment(name="企业在线测试", scope="tenant", mode="online"))
    assert service.list(PEER)["experiments"][0]["id"] == study["id"]
    with pytest.raises(ExperimentNotFound):
        service.get(OTHER, study["id"])
    for principal in (OWNER, PEER):
        request = snapshot(settings, db, principal, question=principal.subject + " private business question")
        submitted = service.submit(principal, study["id"], request, "same-client-key")
        replay = service.submit(principal, study["id"], request, "another-key")
        assert replay["deduplicated"] and replay["runs"][0]["id"] == submitted["runs"][0]["id"]
        row = db.get_run_for(principal.tenant, principal.subject, submitted["runs"][0]["id"])
        assert row["request"]["research"]["strategy"] == assigned_variant(
            study["id"], principal.tenant, principal.subject, study["version"]
        )
    owner_view = service.detail(OWNER, study["id"])
    peer_view = service.detail(PEER, study["id"])
    assert owner_view["stats"]["visibility"] == "tenant_aggregate"
    assert peer_view["stats"]["visibility"] == "own_samples"
    assert sum(g["samples"] for g in owner_view["stats"]["groups"].values()) == 2
    assert sum(g["samples"] for g in peer_view["stats"]["groups"].values()) == 1
    assert len(owner_view["samples"]) == len(peer_view["samples"]) == 1
    peer_run = peer_view["samples"][0]["run_id"]
    assert peer_run not in json.dumps(owner_view)
    assert "peer private business question" not in json.dumps(owner_view)
    with pytest.raises(ExperimentNotFound):
        service.sample(OWNER, study["id"], peer_run)
    assert event_count(db, study["id"], "submitted") == 2
    arms = {
        assigned_variant(study["id"], "team", f"subject-{index}", study["version"]) for index in range(100)
    }
    assert arms == {"baseline", "evidence_first"}


def test_paired_submission_is_atomic_deduplicated_and_configuration_is_frozen(env):
    settings, db, service = env
    study = service.create(OWNER, CreateExperiment(name="personal comparison"))
    with pytest.raises(ExperimentNotFound):
        service.get(PEER, study["id"])
    request = snapshot(settings, db)
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(
            pool.map(lambda index: service.submit(OWNER, study["id"], request, f"client-{index}"), range(6))
        )
    assert len({row["id"] for result in results for row in result["runs"]}) == 2
    assert sum(not result["deduplicated"] for result in results) == 1
    assert event_count(db, study["id"], "submitted") == 2
    actual = [db.get_run_for("team", "owner", row["id"])["request"] for row in results[0]["runs"]]
    assert {row["research"]["strategy"] for row in actual} == {"baseline", "evidence_first"}
    left, right = (copy.deepcopy(row["research"]) for row in actual)
    left.pop("strategy")
    right.pop("strategy")
    assert left == right
    with pytest.raises(IdempotencyConflict):
        changed = {**request, "research": {**request["research"], "question": "different real work"}}
        service.submit(OWNER, study["id"], changed, "client-0")
    changed_service = ExperimentService(
        db,
        replace(
            settings,
            model_base_url="https://different.invalid/v1",
            model_name="changed",
            model_api_key="test-only",
        ),
    )
    with pytest.raises(StateConflict, match="configuration changed"):
        changed_service.submit(OWNER, study["id"], request)
    assert service.detail(OWNER, study["id"])["stats"]["data_basis"] == "synthetic_only"


def test_pair_rolls_back_when_second_run_would_exceed_subject_capacity(env):
    settings, db, service = env
    for number in range(19):
        db.create_run("team", "owner", {"task": number})
    study = service.create(OWNER, CreateExperiment(name="capacity"))
    with pytest.raises(QueueFull):
        service.submit(OWNER, study["id"], snapshot(settings, db))
    assert len(db.list_runs("team")) == 19
    assert event_count(db, study["id"], "submitted") == 0
    with db.engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(experiment_samples)).scalar_one() == 0


@pytest.mark.asyncio
async def test_real_graph_pair_records_completion_review_and_revision_bound_quality_once(env):
    settings, db, service = env
    study = service.create(OWNER, CreateExperiment(name="合成接口验收，不是业务质量"))
    submitted = service.submit(OWNER, study["id"], snapshot(settings, db))
    await setup_checkpoints(settings)
    for _ in range(2):
        claimed = db.claim_run("worker")
        await execute_run(settings, db, claimed)
    scores = ReportRating(
        expected_revision=0,
        business_correctness=4,
        citation_faithfulness=5,
        usefulness=3,
        comment="自动接口验收，非研究员评价",
    )
    for run in submitted["runs"]:
        execution_report = db.get_run_for("team", "owner", run["id"])["result"]["report"]
        assert execution_report["react"]["version"] == "react-v1"
        assert execution_report["harness"]["version"] == "harness-v1"
        sample = service.sample(OWNER, study["id"], run["id"])
        assert sample["status"] == "waiting_review"
        assert "strategy" not in sample["report"] and "trace" not in sample["report"]
        assert "react" not in sample["report"] and "harness" not in sample["report"]
        with pytest.raises(StateConflict):
            service.rate(OWNER, study["id"], run["id"], scores)
        db.queue_review(
            "team", run["id"], "owner", {"decision": "approve", "expected_revision": 0}, 0, owner="owner"
        )
    for _ in range(2):
        await execute_run(settings, db, db.claim_run("worker"))
    for run in submitted["runs"]:
        with pytest.raises(StateConflict):
            service.rate(OWNER, study["id"], run["id"], scores.model_copy(update={"expected_revision": 1}))
        first = service.rate(OWNER, study["id"], run["id"], scores)
        assert service.rate(OWNER, study["id"], run["id"], scores) == first
        with pytest.raises(StateConflict):
            service.rate(OWNER, study["id"], run["id"], scores.model_copy(update={"usefulness": 5}))
        with pytest.raises(ExperimentNotFound):
            service.rate(PEER, study["id"], run["id"], scores)
    metrics = service.detail(OWNER, study["id"])["stats"]
    assert metrics["data_basis"] == "synthetic_only" and metrics["inference"] == "descriptive_only"
    for group in metrics["groups"].values():
        assert group["samples"] == group["completed"] == group["approved"] == group["rated"] == 1
        assert group["mean_business_correctness"] == 4
        assert group["mean_citation_faithfulness"] == 5
        assert group["mean_usefulness"] == 3
        assert group["mean_completion_seconds"] >= 0
    for event in ("submitted", "waiting_review", "review_submitted", "completed", "rated"):
        assert event_count(db, study["id"], event) == 2
    assert db.verify_audit("team")


def test_failure_event_and_empty_statistics_are_actual_not_invented(env):
    settings, db, service = env
    study = service.create(OWNER, CreateExperiment(name="empty then failed"))
    empty = service.detail(OWNER, study["id"])["stats"]
    assert empty["data_basis"] == "no_samples"
    assert all(g["samples"] == 0 and g["mean_usefulness"] is None for g in empty["groups"].values())
    service.submit(OWNER, study["id"], snapshot(settings, db, synthetic=False))
    claimed = db.claim_run("worker")
    assert db.finish_run(claimed["id"], claimed["lease_token"], "failed", None, "synthetic test failure")
    assert not db.finish_run(claimed["id"], claimed["lease_token"], "failed", None)
    assert event_count(db, study["id"], "failed") == 1
    detail = service.detail(OWNER, study["id"])["stats"]
    assert detail["data_basis"] == "real_only"  # Derived from the frozen dataset flag, not the study name.
    assert sum(g["failed"] for g in detail["groups"].values()) == 1


def signed(client, principal, method, path, payload=None):
    body = (
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        if payload is not None
        else b""
    )
    now = int(time.time())
    claims = {
        "sub": principal.subject,
        "tenant": principal.tenant,
        "permissions": sorted(principal.permissions),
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


def test_http_strategy_override_visibility_permissions_and_rating_schema(env):
    settings, db, _ = env
    with TestClient(create_app(settings, db)) as client:
        create = {"name": "shared", "scope": "tenant", "mode": "online"}
        assert signed(client, PEER, "POST", "/v1/experiments", create).status_code == 403
        study = signed(client, OWNER, "POST", "/v1/experiments", create).json()
        assert signed(client, OTHER, "GET", f"/v1/experiments/{study['id']}").status_code == 404
        dataset = json.loads((ROOT / "examples/financials.json").read_text(encoding="utf-8"))
        dataset_id = signed(client, PEER, "POST", "/v1/datasets", dataset).json()["id"]
        payload = {"dataset_id": dataset_id, "question": "检查现金流风险", "as_of": "2026-10-28"}
        assert (
            signed(
                client,
                PEER,
                "POST",
                "/v1/runs",
                {**payload, "experiment_id": study["id"], "strategy": "baseline"},
            ).status_code
            == 422
        )
        response = signed(client, PEER, "POST", "/v1/runs", {**payload, "experiment_id": study["id"]})
        assert response.status_code == 202 and response.json()["experiment_id"] == study["id"]
        assert (
            signed(
                client,
                PEER,
                "POST",
                f"/v1/experiments/{study['id']}/runs",
                {**payload, "strategy": "evidence_first"},
            ).status_code
            == 422
        )
        run_id = response.json()["id"]
        assert (
            signed(client, OWNER, "GET", f"/v1/experiments/{study['id']}/samples/{run_id}").status_code == 404
        )
        base_score = {
            "expected_revision": 0,
            "business_correctness": 4,
            "citation_faithfulness": 5,
            "usefulness": 4,
        }
        path = f"/v1/experiments/{study['id']}/samples/{run_id}/rating"
        for invalid in (0, 6, True, "5", 2.5):
            assert (
                signed(client, PEER, "POST", path, {**base_score, "usefulness": invalid}).status_code == 422
            )
        assert signed(client, PEER, "POST", path, base_score).status_code == 409


def test_import_reuses_finance_parser_owner_gate_and_explicit_real_data_policy(env):
    settings, db, _ = env
    dataset = json.loads((ROOT / "examples/financials.json").read_text(encoding="utf-8"))
    with TestClient(create_app(settings, db)) as client:
        response = signed(
            client,
            OWNER,
            "POST",
            "/v1/datasets/import",
            {"filename": "synthetic.json", "content": json.dumps(dataset)},
        )
        assert response.status_code == 201
        assert db.get_resource_for("team", "peer", "financials", response.json()["id"]) is None
        for filename in ("../a.json", "C:\\a.csv", "https://example.test/a.json", "input.xlsx"):
            assert (
                signed(
                    client, OWNER, "POST", "/v1/datasets/import", {"filename": filename, "content": "{}"}
                ).status_code
                == 422
            )
        real = {**dataset, "synthetic": False}
        assert (
            signed(
                client,
                OWNER,
                "POST",
                "/v1/datasets/import",
                {"filename": "real.json", "content": json.dumps(real)},
            ).status_code
            == 403
        )
        buffer = io.StringIO()
        metadata = {
            key: dataset[key]
            for key in ("company_id", "company_name", "reporting_currency", "industry", "synthetic")
        }
        fields = list(metadata) + sorted({key for row in dataset["records"] for key in row})
        writer = csv.DictWriter(buffer, fieldnames=fields)
        writer.writeheader()
        for row in dataset["records"]:
            writer.writerow({**metadata, **row})
        csv_result = signed(
            client,
            OWNER,
            "POST",
            "/v1/datasets/import",
            {"filename": "synthetic.csv", "content": buffer.getvalue()},
        )
        assert csv_result.status_code == 201
        assert csv_result.json()["payload"]["company_id"] == "DEMO-AI"


def test_recognized_credentials_are_rejected_before_persistence_without_echo(env):
    settings, db, service = env
    secret_text = "sk-proj-syntheticCredentialMarker123456789"
    with TestClient(create_app(settings, db)) as client:
        response = signed(
            client,
            OWNER,
            "POST",
            "/v1/documents",
            {
                "company_id": "DEMO-AI",
                "title": "synthetic",
                "available_at": "2026-10-28",
                "source_uri": "internal://synthetic/privacy",
                "synthetic": True,
                "text": secret_text,
            },
        )
        assert response.status_code == 422
        assert response.json() == {"error": "recognized_credential_in_input"}
        assert secret_text not in response.text
        assert db.list_resources("team", "document") == []
        study = service.create(OWNER, CreateExperiment(name="privacy"))
        response = signed(
            client,
            OWNER,
            "POST",
            f"/v1/experiments/{study['id']}/runs",
            {"dataset_id": str(uuid4()), "question": secret_text, "as_of": "2026-10-28"},
        )
        assert response.status_code == 422 and response.json()["error"] == "recognized_credential_in_input"
        assert db.list_runs("team") == []


def test_legacy_owner_rejection_frees_capacity_without_resuming_graph_or_altering_snapshot(env):
    settings, db, _ = env
    # This case isolates concurrent queue capacity from the separate daily cap.
    limits = db.get_governance_limits("team")["limits"]
    db.update_governance_limits(
        Principal("test-admin", "team", frozenset({"admin:governance"})),
        0,
        {**limits, "subject_research_daily": 30},
    )
    legacy_request = {"research": {"question": "historical synthetic question"}}
    old = db.create_run("team", "owner", legacy_request)
    previous = {"report": {"status": "needs_review", "revision": 0, "conclusion": "historical report"}}
    with db.engine.begin() as conn:
        conn.execute(
            update(runs).where(runs.c.id == old["id"]).values(status="waiting_review", result=previous)
        )
    for index in range(19):
        db.create_run("team", "owner", {"distinct": index})
    with pytest.raises(QueueFull):
        db.create_run("team", "owner", {"distinct": 20})
    path = f"/v1/runs/{old['id']}/review"
    with TestClient(create_app(settings, db)) as client:
        assert signed(client, OWNER, "GET", f"/v1/runs/{old['id']}").json()["workflow_version"] == "legacy-v2"
        assert (
            signed(client, OWNER, "POST", path, {"decision": "approve", "expected_revision": 0}).status_code
            == 409
        )
        assert (
            signed(client, PEER, "POST", path, {"decision": "reject", "expected_revision": 0}).status_code
            == 404
        )
        assert (
            signed(client, OWNER, "POST", path, {"decision": "reject", "expected_revision": 1}).status_code
            == 409
        )
        rejected = signed(
            client,
            OWNER,
            "POST",
            path,
            {"decision": "reject", "expected_revision": 0, "feedback": "End historical synthetic test"},
        )
        assert rejected.status_code == 202 and rejected.json()["status"] == "rejected"
        assert rejected.json()["result"]["report"]["conclusion"] == "historical report"
        assert (
            signed(client, OWNER, "POST", path, {"decision": "reject", "expected_revision": 0}).status_code
            == 409
        )
    assert db.get_run_for("team", "owner", old["id"])["request"] == legacy_request
    assert db.create_run("team", "owner", {"distinct": 20})["status"] == "queued"
    assert db.verify_audit("team")
