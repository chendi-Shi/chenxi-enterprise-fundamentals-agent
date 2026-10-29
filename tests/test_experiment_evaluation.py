"""Preapproval quality evaluation is separate from research approval."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, insert, select, update
from test_experiment_service import OTHER, OWNER, PEER, signed, snapshot
from test_experiment_service import env as env

from fundamentals.api import create_app
from fundamentals.assessor import ASSESSMENT_POLICY_VERSION
from fundamentals.experiment_service import CreateExperiment, ExperimentNotFound, ReportEvaluation
from fundamentals.governance import GovernanceDenied
from fundamentals.storage import (
    EVALUATION_VERSION,
    StateConflict,
    canonical_work_key,
    content_hash,
    evaluation_report_hash,
    experiment_evaluations,
    experiments,
    principal_controls,
    report_fingerprints,
    runs,
)


def stable_sample(env, *, status="waiting_review", blocked=False, scope="personal", actor=OWNER):
    settings, db, service = env
    study = service.create(
        OWNER,
        CreateExperiment(
            name="Synthetic evaluation contract",
            scope=scope,
            mode="online" if scope == "tenant" else "paired",
        ),
    )
    submitted = service.submit(actor, study["id"], snapshot(settings, db, actor))
    run_id = submitted["runs"][0]["id"]
    claimed = db.claim_run("evaluation-test-worker")
    assert claimed["id"] == run_id
    report = {
        "schema_version": "1.0",
        "revision": 0,
        "status": "blocked" if blocked else "needs_review" if status == "waiting_review" else status,
        "company_id": "DEMO-AI",
        "question": "Synthetic case",
        "finance": {"status": "blocked" if blocked else "passed", "metrics": []},
        "evidence": [],
        "gaps": ["Synthetic missing source"] if blocked else [],
        "reviewer_feedback": "",
        "strategy": "baseline",
        "strategy_notes": "hidden strategy clue",
        "model_usage": {"status": "unavailable", "totals": None},
    }
    assert db.finish_run(run_id, claimed["lease_token"], status, {"report": report})
    return study, run_id, report


def evaluation(sample, **changes):
    return ReportEvaluation.model_validate(
        {
            "expected_revision": sample["revision"],
            "expected_report_hash": sample["report_hash"],
            "business_correctness": 2,
            "citation_faithfulness": 3,
            "usefulness": 4,
            "comment": "Synthetic interface test, not a human research judgment.",
            **changes,
        }
    )


def test_draft_evaluation_does_not_approve_and_retains_exact_snapshot(env):
    _, db, service = env
    study, run_id, report = stable_sample(env)
    before = db.get_run_for("team", "owner", run_id)
    sample = service.sample(OWNER, study["id"], run_id)
    assert sample["can_evaluate"] and sample["evaluation"] is None
    assert "model_usage" not in sample["report"] and "strategy_notes" not in sample["report"]
    value = service.evaluate(OWNER, study["id"], run_id, evaluation(sample))
    assert "report_snapshot" not in value and "actor" not in value
    assert db.get_run_for("team", "owner", run_id) == before
    assert service.sample(OWNER, study["id"], run_id)["evaluation"] == value
    assert not service.sample(OWNER, study["id"], run_id)["can_evaluate"]
    with db.engine.connect() as conn:
        retained = conn.execute(select(experiment_evaluations)).mappings().one()
    assert retained["report_snapshot"] == report
    assert retained["raw_report_hash"] == content_hash(report)
    assert retained["report_hash"] == evaluation_report_hash(report)
    group = service.detail(OWNER, study["id"])["stats"]["groups"]["baseline"]
    assert group["evaluated"] == 1 and group["approved"] == group["rated"] == 0
    assert group["mean_evaluation_business_correctness"] == 2
    assert group["mean_business_correctness"] is None
    assert db.verify_audit("team")


@pytest.mark.parametrize(
    "status,blocked",
    [
        ("waiting_review", True),
        ("blocked", True),
        ("rejected", False),
        ("completed", False),
    ],
)
def test_stable_blocked_rejected_and_completed_reports_can_be_evaluated(env, status, blocked):
    _, _, service = env
    study, run_id, _ = stable_sample(env, status=status, blocked=blocked)
    sample = service.sample(OWNER, study["id"], run_id)
    assert sample["can_evaluate"]
    value = service.evaluate(OWNER, study["id"], run_id, evaluation(sample))
    assert value["run_status_at_evaluation"] == status


@pytest.mark.parametrize(
    "status,report",
    [
        ("queued", None),
        ("running", None),
        ("failed", None),
        ("failed", {"schema_version": "1.0", "revision": 0}),
    ],
)
def test_unstable_or_failed_report_cannot_be_evaluated(env, status, report):
    _, db, service = env
    study, run_id, _ = stable_sample(env)
    with db.engine.begin() as conn:
        conn.execute(update(runs).where(runs.c.id == run_id).values(status=status, result={"report": report}))
    sample = service.sample(OWNER, study["id"], run_id)
    assert not sample["can_evaluate"] and sample["report_hash"] is None
    scores = evaluation({"revision": 0, "report_hash": "0" * 64})
    with pytest.raises(StateConflict):
        service.evaluate(OWNER, study["id"], run_id, scores)


def test_stale_revision_hash_and_changed_payload_rejected_but_identical_replay_is_safe(env):
    _, db, service = env
    study, run_id, _ = stable_sample(env)
    sample = service.sample(OWNER, study["id"], run_id)
    for changes in ({"expected_revision": 1}, {"expected_report_hash": "0" * 64}):
        with pytest.raises(StateConflict):
            service.evaluate(OWNER, study["id"], run_id, evaluation(sample, **changes))
    scores = evaluation(sample)
    first = service.evaluate(OWNER, study["id"], run_id, scores)
    assert service.evaluate(OWNER, study["id"], run_id, scores) == first
    with pytest.raises(StateConflict):
        service.evaluate(OWNER, study["id"], run_id, evaluation(sample, usefulness=1))
    with db.engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(experiment_evaluations)).scalar_one() == 1


def test_approval_only_preserves_hash_and_evaluation_in_current_statistics(env):
    _, db, service = env
    study, run_id, report = stable_sample(env)
    sample = service.sample(OWNER, study["id"], run_id)
    scores = evaluation(sample)
    first = service.evaluate(OWNER, study["id"], run_id, scores)
    db.queue_review(
        "team", run_id, "owner", {"decision": "approve", "expected_revision": 0}, 0, owner="owner"
    )
    assert (
        sum(group["evaluated"] for group in service.detail(OWNER, study["id"])["stats"]["groups"].values())
        == 0
    )
    # Finish the other pair member, then the review, using normal fenced storage.
    while True:
        claimed = db.claim_run("worker")
        if claimed["id"] == run_id:
            break
        assert db.finish_run(claimed["id"], claimed["lease_token"], "failed", None)
    approved = {**report, "status": "completed", "reviewer_feedback": "Human approval annotation"}
    assert db.finish_run(run_id, claimed["lease_token"], "completed", {"report": approved})
    after = service.sample(OWNER, study["id"], run_id)
    assert after["report_hash"] == sample["report_hash"] and after["evaluation"] == first
    assert service.evaluate(OWNER, study["id"], run_id, scores) == first
    group = service.detail(OWNER, study["id"])["stats"]["groups"]["baseline"]
    assert group["approved"] == group["evaluated"] == group["evaluated_before_approval_or_rejection"] == 1


def test_revision_or_content_change_excludes_previous_evaluation_without_deleting_it(env):
    _, db, service = env
    study, run_id, report = stable_sample(env)
    sample = service.sample(OWNER, study["id"], run_id)
    service.evaluate(OWNER, study["id"], run_id, evaluation(sample))
    for revision in (0, 1):
        changed = {**report, "revision": revision, "gaps": ["New source changed research content"]}
        with db.engine.begin() as conn:
            conn.execute(update(runs).where(runs.c.id == run_id).values(result={"report": changed}))
            current = dict(conn.execute(select(runs).where(runs.c.id == run_id)).mappings().one())
            db._report_fingerprint(conn, current)
        current = service.sample(OWNER, study["id"], run_id)
        assert current["evaluation"] is None
        assert current["can_evaluate"] is (revision != 0)
        assert current["report_hash"] != sample["report_hash"]
        assert service.detail(OWNER, study["id"])["stats"]["groups"]["baseline"]["evaluated"] == 0
    with db.engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(experiment_evaluations)).scalar_one() == 1
    service.evaluate(OWNER, study["id"], run_id, evaluation(current))
    assert service.detail(OWNER, study["id"])["stats"]["groups"]["baseline"]["evaluated"] == 1


def test_old_v4_report_can_be_evaluated_with_original_policy_label_but_cannot_accept_new_run(env):
    settings, db, service = env
    study, run_id, report = stable_sample(env)
    legacy = dict(study["configuration"])
    legacy.pop("assessment_policy_version")
    legacy.pop("evaluation_protocol")
    with db.engine.begin() as conn:
        conn.execute(update(experiments).where(experiments.c.id == study["id"]).values(config=legacy))
        conn.execute(report_fingerprints.delete().where(report_fingerprints.c.run_id == run_id))
    sample = service.sample(OWNER, study["id"], run_id)
    assert sample["can_evaluate"] and sample["assessment_policy_version"] == "legacy-unspecified"
    result = service.evaluate(OWNER, study["id"], run_id, evaluation(sample))
    assert result["assessment_policy_version"] == "legacy-unspecified"
    assert db.get_run_for("team", "owner", run_id)["result"]["report"] == report
    with pytest.raises(StateConflict):
        service.submit(OWNER, study["id"], snapshot(settings, db))


def test_owner_and_live_permission_gates_apply_even_inside_shared_experiment(env):
    _, db, service = env
    study, run_id, _ = stable_sample(env, scope="tenant", actor=PEER)
    sample = service.sample(PEER, study["id"], run_id)
    for principal in (OWNER, OTHER):
        with pytest.raises(ExperimentNotFound):
            service.evaluate(principal, study["id"], run_id, evaluation(sample))
    with pytest.raises(PermissionError):
        service.evaluate(
            replace(PEER, permissions=frozenset({"research:read"})), study["id"], run_id, evaluation(sample)
        )
    with db.engine.begin() as conn:
        conn.execute(
            insert(principal_controls).values(
                tenant="team",
                subject="peer",
                version=1,
                revoked=True,
                allowed_permissions=None,
                updated_by="test-operator",
                updated_at="2026-10-29T00:00:00+00:00",
            )
        )
    with pytest.raises(GovernanceDenied):
        service.evaluate(PEER, study["id"], run_id, evaluation(sample))


def test_concurrent_evaluation_replay_has_one_snapshot_and_one_audit_event(env):
    _, db, service = env
    study, run_id, _ = stable_sample(env)
    scores = evaluation(service.sample(OWNER, study["id"], run_id))
    with ThreadPoolExecutor(max_workers=4) as pool:
        values = list(pool.map(lambda _: service.evaluate(OWNER, study["id"], run_id, scores), range(4)))
    assert all(value == values[0] for value in values)
    with db.engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(experiment_evaluations)).scalar_one() == 1
    assert db.verify_audit("team")


def test_http_evaluation_strict_payload_and_readonly_view(env):
    settings, db, service = env
    study, run_id, _ = stable_sample(env)
    path = f"/v1/experiments/{study['id']}/samples/{run_id}"
    with TestClient(create_app(settings, db)) as client:
        sample = signed(client, OWNER, "GET", path).json()
        status = signed(client, OWNER, "GET", "/v1/status").json()
        assert status["assessment_policy_version"] == ASSESSMENT_POLICY_VERSION
        assert status["evaluation_protocol"] == EVALUATION_VERSION
        scores = evaluation(sample).model_dump(mode="json")
        for changes in (
            {"actor": "other"},
            {"comment": "  "},
            {"comment": "ab"},
            {"usefulness": True},
            {"business_correctness": "5"},
            {"expected_report_hash": "bad"},
            {"expected_revision": False},
        ):
            assert (
                signed(client, OWNER, "POST", path + "/evaluation", {**scores, **changes}).status_code == 422
            )
        assert signed(client, PEER, "POST", path + "/evaluation", scores).status_code == 404
        response = signed(client, OWNER, "POST", path + "/evaluation", scores)
        assert response.status_code == 201
        assert signed(client, OWNER, "POST", path + "/evaluation", scores).json() == response.json()
        assert signed(client, OWNER, "GET", path).json()["status"] == "waiting_review"
        assert (
            signed(
                client,
                OWNER,
                "POST",
                path + "/rating",
                {k: v for k, v in scores.items() if k != "expected_report_hash"},
            ).status_code
            == 409
        )


def test_tenant_aggregate_contains_only_current_scores_not_private_snapshots_or_comments(env):
    _, _, service = env
    study, run_id, _ = stable_sample(env, scope="tenant", actor=PEER)
    sample = service.sample(PEER, study["id"], run_id)
    service.evaluate(PEER, study["id"], run_id, evaluation(sample, comment="Private synthetic rationale"))
    aggregate = service.detail(OWNER, study["id"])
    assert aggregate["samples"] == []
    assert aggregate["stats"]["visibility"] == "tenant_aggregate"
    assert sum(group["evaluated"] for group in aggregate["stats"]["groups"].values()) == 1
    assert "Private synthetic rationale" not in str(aggregate)
    assert "report_snapshot" not in str(aggregate)
    assert run_id not in str(aggregate)
    own = service.detail(PEER, study["id"])
    assert own["samples"][0]["evaluated"]


def test_semantic_hash_excludes_only_approval_annotations():
    original = {
        "revision": 0,
        "status": "needs_review",
        "reviewer_feedback": "",
        "finance": {},
        "model_usage": {"status": "unavailable"},
        "assessment_policy_version": "original",
    }
    expected = evaluation_report_hash(original)
    assert (
        evaluation_report_hash({**original, "status": "completed", "reviewer_feedback": "approved"})
        == expected
    )
    for field in ("revision", "finance", "model_usage", "assessment_policy_version", "new_research_field"):
        assert evaluation_report_hash({**original, field: "changed"}) != expected


def test_assessment_policy_changes_only_new_work_salt_not_execution_policy(env, monkeypatch):
    settings, db, _ = env
    request = snapshot(settings, db)
    original_policy = dict(request["execution_policy"])
    original_key = canonical_work_key("team", "owner", request)
    monkeypatch.setattr("fundamentals.assessor.ASSESSMENT_POLICY_VERSION", "synthetic-test-policy")
    assert canonical_work_key("team", "owner", request) != original_key
    assert request["execution_policy"] == original_policy


def test_report_policy_metadata_takes_precedence_and_old_workflow_cannot_be_evaluated(env):
    _, db, service = env
    study, run_id, report = stable_sample(env)
    actual = {**report, "assessment_policy_version": "exact-generated-policy"}
    with db.engine.begin() as conn:
        conn.execute(update(runs).where(runs.c.id == run_id).values(result={"report": actual}))
    sample = service.sample(OWNER, study["id"], run_id)
    assert sample["assessment_policy_version"] == "exact-generated-policy"
    result = service.evaluate(OWNER, study["id"], run_id, evaluation(sample))
    assert result["assessment_policy_version"] == "exact-generated-policy"
    with db.engine.begin() as conn:
        conn.execute(
            update(experiments)
            .where(experiments.c.id == study["id"])
            .values(config={**study["configuration"], "workflow_version": "fundamentals-python/3"})
        )
    assert not service.sample(OWNER, study["id"], run_id)["can_evaluate"]
    with pytest.raises(StateConflict):
        service.evaluate(OWNER, study["id"], run_id, evaluation(sample))


def test_concurrent_different_evaluations_cannot_overwrite_first(env):
    _, db, service = env
    study, run_id, _ = stable_sample(env)
    sample = service.sample(OWNER, study["id"], run_id)

    def submit(score):
        try:
            return service.evaluate(OWNER, study["id"], run_id, evaluation(sample, usefulness=score))
        except StateConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        values = list(pool.map(submit, (1, 5)))
    assert sum(value is not None for value in values) == 1
    with db.engine.connect() as conn:
        stored = conn.execute(select(experiment_evaluations)).mappings().one()
    assert stored["usefulness"] == next(value["usefulness"] for value in values if value)
    assert db.verify_audit("team")
