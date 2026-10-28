"""Opt-in PostgreSQL verification; synthetic fixtures in a disposable schema only."""

import asyncio
import json
import os
import subprocess
import sys
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from sqlalchemy import create_engine, func, select, update
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateSchema, DropSchema

from fundamentals.config import Settings
from fundamentals.experiment_service import (
    CreateExperiment,
    ExperimentNotFound,
    ExperimentService,
    ReportRating,
)
from fundamentals.governance import GovernanceDenied
from fundamentals.retrieval import SourceDocument
from fundamentals.storage import Database, StateConflict, data_approvals, experiment_events, runs
from fundamentals.tools import Principal
from fundamentals.worker import execute_run, setup_checkpoints


@unittest.skipUnless(os.getenv("TEST_POSTGRES_URL"), "TEST_POSTGRES_URL not supplied")
class PostgreSQLExperimentsTest(unittest.TestCase):
    def test_approvals_paired_execution_and_tenant_aggregate_on_postgresql(self):
        base_url = make_url(os.environ["TEST_POSTGRES_URL"])
        self.assertEqual(base_url.get_backend_name(), "postgresql")
        schema = "experiment_probe_" + uuid.uuid4().hex
        admin = create_engine(base_url)
        database = None
        created = False
        try:
            with admin.begin() as conn:
                conn.execute(CreateSchema(schema))
            created = True
            options = (base_url.query.get("options", "") + f" -csearch_path={schema}").strip()
            url = base_url.update_query_dict({"options": options, "application_name": schema})
            permissions = frozenset(
                {
                    "research:run",
                    "research:read",
                    "research:review",
                    "data:read",
                    "documents:read",
                    "financials:read",
                }
            )
            owner = Principal("owner", "team", permissions | {"experiment:manage"})
            peer = Principal("peer", "team", permissions)
            settings = Settings(
                database_url=url.render_as_string(hide_password=False),
                service_secret="synthetic-postgres-probe-service-secret-12345",
                principal_registry_json=json.dumps(
                    [
                        {"subject": p.subject, "tenant": p.tenant, "permissions": sorted(p.permissions)}
                        for p in (owner, peer)
                    ]
                ),
            )
            database = Database(settings.database_url)
            database.setup()
            self._approvals(database)
            service = ExperimentService(database, settings)
            root = Path(__file__).parents[1]
            dataset = json.loads((root / "examples/financials.json").read_text(encoding="utf-8"))
            raw_doc = json.loads((root / "examples/docs.json").read_text(encoding="utf-8"))[0]
            document = database.save_resource(
                "team",
                "document",
                SourceDocument.model_validate(raw_doc).model_dump(mode="json"),
                actor="owner",
            )
            request = {
                "research": {
                    "company_id": dataset["company_id"],
                    "question": "Synthetic PostgreSQL test: cash flow and margins?",
                    "as_of": "2026-10-28",
                    "dataset": dataset,
                    "documents": [document],
                    "strategy": "baseline",
                },
                "identity": {
                    "subject": owner.subject,
                    "tenant": owner.tenant,
                    "permissions": sorted(owner.permissions),
                },
                "execution_policy": settings.execution_policy,
            }
            study = service.create(owner, CreateExperiment(name="合成数据库验收，非业务评价"))
            with ThreadPoolExecutor(max_workers=6) as pool:
                submissions = list(
                    pool.map(
                        lambda index: service.submit(owner, study["id"], request, f"key-{index}"), range(6)
                    )
                )
            run_ids = {row["id"] for item in submissions for row in item["runs"]}
            self.assertEqual(len(run_ids), 2)
            self.assertEqual(sum(not item["deduplicated"] for item in submissions), 1)

            async def run_pair():
                await setup_checkpoints(settings)
                for _ in range(2):
                    claimed = database.claim_run("pg-probe-worker")
                    self.assertIsNotNone(claimed)
                    await execute_run(settings, database, claimed)
                for run_id in run_ids:
                    sample = service.sample(owner, study["id"], run_id)
                    self.assertEqual(sample["status"], "waiting_review")
                    with self.assertRaises(ExperimentNotFound):
                        service.sample(peer, study["id"], run_id)
                    database.queue_review(
                        "team",
                        run_id,
                        "owner",
                        {"decision": "approve", "expected_revision": 0},
                        0,
                        owner="owner",
                    )
                for _ in range(2):
                    claimed = database.claim_run("pg-probe-worker")
                    await execute_run(settings, database, claimed)

            asyncio.run(run_pair())
            rating = ReportRating(
                expected_revision=0,
                business_correctness=4,
                citation_faithfulness=5,
                usefulness=3,
                comment="自动数据库验收，非研究员评价",
            )
            for run_id in run_ids:
                with self.assertRaises(StateConflict):
                    service.rate(
                        owner, study["id"], run_id, rating.model_copy(update={"expected_revision": 1})
                    )
                first = service.rate(owner, study["id"], run_id, rating)
                self.assertEqual(service.rate(owner, study["id"], run_id, rating), first)
                self.assertFalse(database.finish_run(run_id, "expired-owner-token", "failed", None))
            stats = service.detail(owner, study["id"])["stats"]
            self.assertEqual(stats["data_basis"], "synthetic_only")
            for group in stats["groups"].values():
                self.assertEqual(group["samples"], 1)
                self.assertEqual(group["completed"], 1)
                self.assertEqual(group["rated"], 1)
                self.assertEqual(group["mean_business_correctness"], 4)
                self.assertIsNone(group["known_model_tokens"])
            with database.engine.connect() as conn:
                for event in ("submitted", "waiting_review", "review_submitted", "completed", "rated"):
                    count = conn.execute(
                        select(func.count())
                        .select_from(experiment_events)
                        .where(
                            experiment_events.c.experiment_id == study["id"],
                            experiment_events.c.event == event,
                        )
                    ).scalar_one()
                    self.assertEqual(count, 2, event)
            online = service.create(
                owner, CreateExperiment(name="合成在线分桶验收", scope="tenant", mode="online")
            )
            for principal in (owner, peer):
                own_request = {
                    **request,
                    "identity": {
                        "subject": principal.subject,
                        "tenant": principal.tenant,
                        "permissions": sorted(principal.permissions),
                    },
                }
                if principal == peer:
                    own_document = database.save_resource(
                        "team", "document", document["payload"], actor="peer"
                    )
                    own_request["research"] = {**request["research"], "documents": [own_document]}
                service.submit(principal, online["id"], own_request)
            aggregate = service.detail(owner, online["id"])
            own = service.detail(peer, online["id"])
            self.assertEqual(aggregate["stats"]["visibility"], "tenant_aggregate")
            self.assertEqual(sum(group["samples"] for group in aggregate["stats"]["groups"].values()), 2)
            self.assertEqual(len(aggregate["samples"]), 1)
            self.assertEqual(own["stats"]["visibility"], "own_samples")
            self.assertEqual(sum(group["samples"] for group in own["stats"]["groups"].values()), 1)
            self.assertTrue(database.verify_audit("team"))
            self._governance(database, settings.database_url)
        finally:
            if database:
                database.close()
            if created:
                with admin.begin() as conn:
                    conn.execute(DropSchema(schema, cascade=True))
            admin.dispose()

    def _governance(self, database, url):
        # The previous scenario left two queued online samples. Close only
        # those synthetic rows in this disposable schema before a global cap probe.
        with database.engine.begin() as conn:
            conn.execute(update(runs).where(runs.c.status == "queued").values(status="failed"))
        admin = Principal("governor", "governance-team", frozenset({"admin:governance"}))
        user = Principal("user", "governance-team", frozenset({"research:run"}))
        limits = database.get_governance_limits(admin.tenant)["limits"]
        database.update_governance_limits(admin, 0, {**limits, "subject_model_attempts_daily": 2})
        for index in range(4):
            database.create_run(
                user.tenant, user.subject, {"probe": index, "identity": {"permissions": ["research:run"]}}
            )
        code = """
import os,sys
from fundamentals.storage import Database
from fundamentals.governance import BudgetExceeded
db=Database(os.environ['TEST_GOV_URL'])
try:
    if sys.argv[1]=='claim':
        row=db.claim_run('process-'+sys.argv[2])
        print(row['id'] if row else 'NONE')
    else:
        try:
            db.reserve_model_attempt('governance-team','peer',{'research:run'})
            print('ADMITTED')
        except BudgetExceeded:
            print('DENIED')
finally:
    db.close()
"""

        def compete(operation):
            children = [
                subprocess.Popen(
                    [sys.executable, "-c", code, operation, str(index)],
                    env={**os.environ, "TEST_GOV_URL": url},
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                )
                for index in range(6)
            ]
            try:
                outputs = []
                for child in children:
                    output, _ = child.communicate(timeout=30)
                    self.assertEqual(child.returncode, 0, "PostgreSQL governance subprocess failed")
                    outputs.append(output.strip())
                return outputs
            finally:
                for child in children:
                    if child.poll() is None:
                        child.kill()
                    child.communicate(timeout=5)

        claimed = [value for value in compete("claim") if value != "NONE"]
        self.assertEqual(len(claimed), 2)
        self.assertEqual(len(set(claimed)), 2)
        database.update_principal_control(admin, user, {"expected_version": 0, "revoked": True})
        for run_id in claimed:
            row = database.get_run(user.tenant, run_id)
            with self.assertRaises(GovernanceDenied):
                database.finish_run(run_id, row["lease_token"], "completed", {})
            self.assertTrue(database.finish_run(run_id, row["lease_token"], "failed", None))
        attempts = compete("attempt")
        self.assertEqual(attempts.count("ADMITTED"), 2)
        self.assertEqual(attempts.count("DENIED"), 4)
        self.assertEqual(
            database.governance_usage(user.tenant, "peer")["usage"]["subject"]["model_attempts"], 2
        )
        self.assertTrue(database.verify_audit(user.tenant))

    def _approvals(self, database):
        payload = {"synthetic": False, "text": "Synthetic fixture testing a real-data declaration only"}
        first = database.save_resource(
            "team", "document", payload, actor="owner", approval="approved_sanitized_only"
        )
        self.assertIsNone(
            database.get_resource_approval("team", "peer", first["id"], "approved_sanitized_only")
        )
        duplicate = database.save_resource("team", "document", payload, actor="peer")
        self.assertEqual(duplicate["id"], first["id"])
        self.assertIsNone(
            database.get_resource_approval("team", "peer", first["id"], "approved_sanitized_only")
        )
        original = database.get_resource_approval("team", "owner", first["id"], "approved_sanitized_only")
        with ThreadPoolExecutor(max_workers=2) as pool:
            rows = list(
                pool.map(
                    lambda actor: database.save_resource(
                        "team", "document", payload, actor=actor, approval="approved_sanitized_only"
                    ),
                    ("owner", "peer"),
                )
            )
        self.assertEqual({row["id"] for row in rows}, {first["id"]})
        self.assertEqual(
            database.get_resource_approval("team", "owner", first["id"], "approved_sanitized_only"), original
        )
        self.assertEqual(
            database.get_resource_approval("team", "peer", first["id"], "approved_sanitized_only")["actor"],
            "peer",
        )
        with database.engine.connect() as conn:
            self.assertEqual(conn.execute(select(func.count()).select_from(data_approvals)).scalar_one(), 3)


if __name__ == "__main__":
    unittest.main()
