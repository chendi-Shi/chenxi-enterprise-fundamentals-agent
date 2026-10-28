"""Real PostgreSQL cross-process startup test, isolated in a disposable schema.

Set TEST_POSTGRES_URL to an explicitly authorized test PostgreSQL connection.
This also runs with stdlib unittest in the application image (no pytest needed).
It creates/drops only a random startup_probe_* schema and never logs the URL.
"""

import asyncio
import json
import os
import subprocess
import sys
import time
import unittest
import uuid
from unittest.mock import patch

from sqlalchemy import create_engine, inspect, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateSchema, DropSchema

from fundamentals.config import Settings
from fundamentals.storage import (
    SCHEMA_LOCK_KEY,
    Database,
    StateConflict,
    metadata,
    normalize_database_url,
    runs,
)
from fundamentals.worker import checkpointer

CHILD = r"""
import asyncio, runpy, sys
from fundamentals.config import Settings
from fundamentals.storage import Database
from fundamentals.worker import setup_checkpoints

async def initialize(role):
    settings = Settings.from_env()
    if role == 'api':
        from fundamentals.api import create_app
        app = create_app(settings)
        async with app.router.lifespan_context(app):
            pass
    else:
        db = Database(settings.database_url)
        try:
            await asyncio.to_thread(db.setup)
            await setup_checkpoints(settings)
        finally:
            db.close()

try:
    if sys.argv[1] == 'migrate':
        runpy.run_module('fundamentals.migrate', run_name='__main__')
    else:
        asyncio.run(initialize(sys.argv[1]))
except Exception as error:
    print(type(error).__name__, getattr(getattr(error, 'orig', error), 'sqlstate', None), flush=True)
    sys.exit(1)
print('READY', flush=True)
"""

SUBMIT_CHILD = r"""
import os, sys
from fundamentals.storage import Database
database = Database(os.environ['DATABASE_URL'])
try:
    run = database.create_run('test-team', 'test-actor',
        {'research': {'question': 'synthetic duplicate work', 'strategy': 'baseline'}}, sys.argv[1])
    print(run['id'], flush=True)
finally:
    database.close()
"""


@unittest.skipUnless(os.getenv("TEST_POSTGRES_URL"), "TEST_POSTGRES_URL not supplied")
class PostgreSQLStartupTest(unittest.TestCase):
    def test_six_api_worker_migration_processes_wait_and_initialize_empty_schema(self):
        base_url = make_url(normalize_database_url(os.environ["TEST_POSTGRES_URL"]))
        if base_url.get_backend_name() != "postgresql":
            self.skipTest("PostgreSQL integration requires PostgreSQL")
        schema = "startup_probe_" + uuid.uuid4().hex
        admin = create_engine(base_url)
        children = []
        created = False
        lock = None
        try:
            with admin.begin() as conn:
                conn.execute(CreateSchema(schema))
            created = True
            options = (base_url.query.get("options", "") + f" -csearch_path={schema}").strip()
            url = base_url.update_query_dict({"options": options, "application_name": schema})
            env = {
                **os.environ,
                "DATABASE_URL": url.render_as_string(hide_password=False),
                "APP_ENV": "test",
                "SERVICE_SECRET": "test-only-service-secret-" * 2,
                "PRINCIPALS_JSON": json.dumps(
                    [{"subject": "probe", "tenant": "probe", "permissions": ["research:read"]}]
                ),
            }
            lock = admin.connect()
            lock.execute(text("SELECT pg_advisory_lock(:key)"), {"key": SCHEMA_LOCK_KEY})
            for role in ("api", "worker", "migrate") * 2:
                children.append(
                    subprocess.Popen(
                        [sys.executable, "-c", CHILD, role],
                        env=env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        text=True,
                    )
                )
            # Hold the schema lock until six live initializer connections are
            # polling while idle (no open transaction). A server-side blocking
            # transaction can deadlock CREATE INDEX CONCURRENTLY in the holder.
            deadline = time.monotonic() + 30
            blocked = 0
            while time.monotonic() < deadline:
                with admin.connect() as conn:
                    blocked = conn.execute(
                        text(
                            "SELECT count(*) FROM pg_stat_activity "
                            "WHERE application_name=:name AND state='idle' AND xact_start IS NULL"
                        ),
                        {"name": schema},
                    ).scalar_one()
                if blocked == len(children):
                    break
                if any(child.poll() is not None for child in children):
                    break
                time.sleep(0.05)
            exited = []
            for child in children:
                if child.poll() is not None:
                    output, _ = child.communicate(timeout=1)
                    exited.append((child.args[-1], child.returncode, output.strip()))
            self.assertEqual(
                blocked,
                6,
                f"All initializers must wait without an open transaction; exited category/SQLSTATE={exited}",
            )
            self.assertTrue(all(child.poll() is None for child in children))
            with admin.connect() as conn:
                self.assertEqual(inspect(conn).get_table_names(schema=schema), [])
            lock.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": SCHEMA_LOCK_KEY})
            lock.close()
            lock = None
            deadline = time.monotonic() + 45
            for child in children:
                output, _ = child.communicate(timeout=max(0.1, deadline - time.monotonic()))
                self.assertEqual(
                    child.returncode,
                    0,
                    f"Initializer {child.args[-1]} failed; category/SQLSTATE: {output.strip()}",
                )
                self.assertEqual(output.strip(), "READY")
            with admin.connect() as conn:
                tables = set(inspect(conn).get_table_names(schema=schema))
                self.assertTrue(set(metadata.tables).issubset(tables))
                self.assertTrue(
                    {
                        "checkpoints",
                        "checkpoint_blobs",
                        "checkpoint_writes",
                        "checkpoint_migrations",
                    }.issubset(tables)
                )
                self.assertEqual(
                    conn.execute(
                        text(
                            "SELECT count(*) FROM pg_locks "
                            "WHERE locktype='advisory' AND pid IN (SELECT pid FROM pg_stat_activity "
                            "WHERE application_name=:name)"
                        ),
                        {"name": schema},
                    ).scalar_one(),
                    0,
                )
            # Failed DDL must roll back and release the session lock before its
            # connection returns to the pool, so later startups can recover.
            database = Database(url.render_as_string(hide_password=False))
            try:
                with patch.object(metadata, "create_all", side_effect=RuntimeError("synthetic DDL failure")):
                    with self.assertRaises(RuntimeError):
                        database.setup()
                with database.engine.connect() as conn:
                    self.assertEqual(
                        conn.execute(
                            text(
                                "SELECT count(*) FROM pg_locks "
                                "WHERE locktype='advisory' AND pid=pg_backend_pid()"
                            )
                        ).scalar_one(),
                        0,
                    )
                database.setup()
            finally:
                database.close()

            async def check_execution_fence():
                settings = Settings(database_url=url.render_as_string(hide_password=False))
                async with checkpointer(settings, "startup-probe-run"):
                    with self.assertRaises(StateConflict):
                        async with checkpointer(settings, "startup-probe-run"):
                            self.fail("A second PostgreSQL session entered the same graph")
                async with checkpointer(settings, "startup-probe-run"):
                    pass

            asyncio.run(check_execution_fence())
            # Different agents/transport keys must converge before creating
            # work, not merely fence the same run after duplicate work exists.
            submitters = [
                subprocess.Popen(
                    [sys.executable, "-c", SUBMIT_CHILD, f"agent-{index}"],
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                )
                for index in range(6)
            ]
            children.extend(submitters)
            submitted_ids = []
            for child in submitters:
                output, _ = child.communicate(timeout=20)
                self.assertEqual(child.returncode, 0, "Concurrent canonical submission failed")
                submitted_ids.append(str(uuid.UUID(output.strip())))
            self.assertEqual(len(set(submitted_ids)), 1)
            database = Database(url.render_as_string(hide_password=False))
            try:
                original = database.claim_run("old-agent")
                self.assertEqual(original["id"], submitted_ids[0])
                self.assertIsNone(database.claim_run("duplicate-agent"))
                with database.engine.begin() as conn:
                    conn.execute(update(runs).where(runs.c.id == original["id"]).values(lease_expires_at=0))
                recovered = database.claim_run("replacement-agent")
                self.assertEqual(recovered["id"], original["id"])
                self.assertNotEqual(recovered["lease_token"], original["lease_token"])
                self.assertFalse(
                    database.finish_run(original["id"], original["lease_token"], "completed", {})
                )
                self.assertTrue(
                    database.finish_run(recovered["id"], recovered["lease_token"], "completed", {})
                )
                self.assertTrue(database.verify_audit("test-team"))
            finally:
                database.close()
        finally:
            if lock is not None:
                lock.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": SCHEMA_LOCK_KEY})
                lock.close()
            for child in children:
                if child.poll() is None:
                    child.kill()
                child.communicate(timeout=5)
            if created:
                with admin.begin() as conn:
                    conn.execute(DropSchema(schema, cascade=True))
            admin.dispose()


if __name__ == "__main__":
    unittest.main()
