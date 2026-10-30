"""Opt-in synthetic PostgreSQL projection test, isolated and removed by schema."""

import copy
import json
import os
import unittest
import uuid
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateSchema, DropSchema

from fundamentals.config import Settings
from fundamentals.experiment_service import CreateExperiment, ExperimentService
from fundamentals.retrieval import SourceDocument
from fundamentals.storage import Database
from fundamentals.tools import Principal


@unittest.skipUnless(os.getenv("TEST_POSTGRES_URL"), "TEST_POSTGRES_URL not supplied")
class PostgresAssessmentVisibilityTest(unittest.TestCase):
    def test_historical_failed_empty_and_missing_reports_remain_distinct(self):
        base = make_url(os.environ["TEST_POSTGRES_URL"])
        self.assertEqual(base.get_backend_name(), "postgresql")
        schema = "assessment_probe_" + uuid.uuid4().hex
        admin, db, created = create_engine(base), None, False
        try:
            with admin.begin() as conn:
                conn.execute(CreateSchema(schema))
            created = True
            options = (base.query.get("options", "") + f" -csearch_path={schema}").strip()
            url = base.update_query_dict({"options": options, "application_name": schema})
            owner = Principal(
                "synthetic-owner",
                "synthetic-team",
                frozenset(
                    {
                        "research:run",
                        "research:read",
                        "research:review",
                        "data:read",
                        "data:write",
                        "documents:read",
                        "financials:read",
                        "experiment:manage",
                    }
                ),
            )
            settings = Settings(
                database_url=url.render_as_string(hide_password=False),
                service_secret="synthetic-postgres-visibility-secret-1234567890",
                principal_registry_json=json.dumps(
                    [
                        {
                            "subject": owner.subject,
                            "tenant": owner.tenant,
                            "permissions": sorted(owner.permissions),
                        }
                    ]
                ),
            )
            db = Database(settings.database_url)
            db.setup()
            service = ExperimentService(db, settings)
            root = Path(__file__).parents[1]
            dataset = json.loads((root / "examples/financials.json").read_text(encoding="utf-8"))
            raw = json.loads((root / "examples/docs.json").read_text(encoding="utf-8"))[0]
            document = db.save_resource(
                owner.tenant,
                "document",
                SourceDocument.model_validate(raw).model_dump(mode="json"),
                actor=owner.subject,
            )
            study = service.create(owner, CreateExperiment(name="Synthetic legacy assessment projection"))
            originals = {}
            for pair in range(5):
                request = {
                    "research": {
                        "company_id": dataset["company_id"],
                        "question": f"Synthetic read projection {pair}",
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
                submitted = service.submit(owner, study["id"], request)
                for index, _ in enumerate(submitted["runs"]):
                    claimed = db.claim_run("synthetic-projection-worker")
                    report = {"status": "needs_review", "revision": 0, "finance": {"status": "passed"}}
                    if pair < 4:
                        report["assessment"] = {
                            "status": "failed" if index == 0 else "available",
                            "observations": [] if index == 0 or pair == 0 else [{"explanation": "Synthetic"}],
                        }
                    elif index == 0:
                        report["assessment"] = {"status": "unavailable", "observations": None}
                    # Deliberately no diagnostics or new summary in any historical report.
                    originals[claimed["id"]] = copy.deepcopy(report)
                    self.assertTrue(
                        db.finish_run(
                            claimed["id"], claimed["lease_token"], "waiting_review", {"report": report}
                        )
                    )
            detail = service.detail(owner, study["id"])
            groups = list(detail["stats"]["groups"].values())
            for field, expected in {
                "samples": 10,
                "waiting_review": 10,
                "assessment_failed": 4,
                "assessment_available": 4,
                "assessment_empty": 1,
                "assessment_with_content": 3,
                "assessment_unavailable": 1,
                "assessment_unknown": 1,
                "answer_unknown": 10,
            }.items():
                self.assertEqual(sum(group[field] for group in groups), expected, field)
            for sample in detail["samples"]:
                saved = db.get_run_for(owner.tenant, owner.subject, sample["run_id"])["result"]["report"]
                self.assertEqual(saved, originals[sample["run_id"]])
                self.assertNotIn("diagnostics", saved.get("assessment", {}))
                self.assertIsNotNone(service.sample(owner, study["id"], sample["run_id"]))
            self.assertEqual(db.experiment_sample_rows(owner.tenant, "synthetic-peer", study["id"]), [])
            rows = db.experiment_sample_rows(owner.tenant, owner.subject, study["id"])
            self.assertTrue(all("report" not in row and "observations" not in row for row in rows))
            self.assertTrue(db.verify_audit(owner.tenant))
        finally:
            if db is not None:
                db.close()
            if created:
                assert schema.startswith("assessment_probe_") and len(schema) == 49
                with admin.begin() as conn:
                    conn.execute(DropSchema(schema, cascade=True))
            admin.dispose()
