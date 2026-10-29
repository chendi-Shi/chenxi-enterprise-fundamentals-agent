"""Opt-in real PostgreSQL evaluation test; only a disposable synthetic schema."""

import json
import os
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import create_engine, func, inspect, select
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateSchema, DropSchema
from test_experiment_evaluation import evaluation, stable_sample
from test_experiment_service import OWNER, PEER

from fundamentals.config import Settings
from fundamentals.experiment_service import ExperimentService
from fundamentals.storage import Database, experiment_evaluations, metadata, report_fingerprints


@pytest.mark.skipif(not os.getenv("TEST_POSTGRES_URL"), reason="TEST_POSTGRES_URL not supplied")
def test_postgres_additive_migration_evaluation_replay_and_approval():
    base_url = make_url(os.environ["TEST_POSTGRES_URL"])
    assert base_url.get_backend_name() == "postgresql"
    schema = "evaluation_probe_" + uuid.uuid4().hex
    admin = create_engine(base_url)
    database = None
    created = False
    try:
        with admin.begin() as conn:
            conn.execute(CreateSchema(schema))
        created = True
        options = (base_url.query.get("options", "") + f" -csearch_path={schema}").strip()
        url = base_url.update_query_dict({"options": options, "application_name": schema})
        settings = Settings(
            database_url=url.render_as_string(hide_password=False),
            service_secret="synthetic-evaluation-probe-secret-1234567890123",
            principal_registry_json=json.dumps(
                [
                    {"subject": p.subject, "tenant": p.tenant, "permissions": sorted(p.permissions)}
                    for p in (OWNER, PEER)
                ]
            ),
        )
        database = Database(settings.database_url)
        # Simulate the existing v4 application schema, then exercise additive setup.
        old_tables = [
            table
            for table in metadata.sorted_tables
            if table.name not in {experiment_evaluations.name, report_fingerprints.name}
        ]
        with database.engine.begin() as conn:
            metadata.create_all(conn, tables=old_tables)
        assert experiment_evaluations.name not in inspect(database.engine).get_table_names()
        database.setup()
        assert {experiment_evaluations.name, report_fingerprints.name}.issubset(
            inspect(database.engine).get_table_names()
        )
        service = ExperimentService(database, settings)
        env = settings, database, service
        study, run_id, report = stable_sample(env)
        sample = service.sample(OWNER, study["id"], run_id)
        scores = evaluation(sample)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: service.evaluate(OWNER, study["id"], run_id, scores), range(4)))
        assert all(value == results[0] for value in results)
        with database.engine.connect() as conn:
            assert conn.execute(select(func.count()).select_from(experiment_evaluations)).scalar_one() == 1
        stats = service.detail(OWNER, study["id"])["stats"]["groups"]["baseline"]
        assert stats["evaluated"] == 1 and stats["approved"] == 0
        database.queue_review(
            "team", run_id, "owner", {"decision": "approve", "expected_revision": 0}, 0, owner="owner"
        )
        while True:
            claimed = database.claim_run("synthetic-evaluation-worker")
            if claimed["id"] == run_id:
                break
            assert database.finish_run(claimed["id"], claimed["lease_token"], "failed", None)
        approved = {**report, "status": "completed", "reviewer_feedback": "Synthetic test approval"}
        assert database.finish_run(run_id, claimed["lease_token"], "completed", {"report": approved})
        assert service.sample(OWNER, study["id"], run_id)["report_hash"] == sample["report_hash"]
        assert service.evaluate(OWNER, study["id"], run_id, scores) == results[0]
        stats = service.detail(OWNER, study["id"])["stats"]["groups"]["baseline"]
        assert stats["evaluated"] == stats["approved"] == 1
        assert database.verify_audit("team")
    finally:
        if database is not None:
            database.close()
        if created:
            assert schema.startswith("evaluation_probe_") and len(schema) == 49
            with admin.begin() as conn:
                conn.execute(DropSchema(schema, cascade=True))
        admin.dispose()
