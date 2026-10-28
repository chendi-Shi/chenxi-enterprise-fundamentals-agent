"""Local-only synthetic PostgreSQL backup/restore and LangGraph resume rehearsal.

The operator starts a fresh loopback-published PostgreSQL Docker container first.
This script does not read app .env files, contact a model, or discover cloud DSNs.
It creates two uniquely named databases and never drops or reuses a database.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import time
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import psycopg
from psycopg import sql

from fundamentals import worker
from fundamentals.backup import BackupError, PgTools, backup_database, create_key, restore_database
from fundamentals.config import Settings
from fundamentals.retrieval import SourceDocument
from fundamentals.storage import Database

ROOT = Path(__file__).resolve().parents[1]


class LocalDockerTools(PgTools):
    def __init__(self, container: str, wsl: bool):
        super().__init__()
        if not container.startswith("chenxi-backup-rehearsal-"):
            raise ValueError("Use a dedicated chenxi-backup-rehearsal-* synthetic container")
        self.container, self.wsl = container, wsl

    def spawn(self, command, env, **kwargs):
        env = {**env, "PGHOST": "127.0.0.1", "PGPORT": "5432"}
        names = [name for name in env if name.startswith("PG")]
        prefix = ["wsl.exe", "-d", "Ubuntu-24.04", "-u", "root", "--"] if self.wsl else []
        if self.wsl:
            env["WSLENV"] = ":".join(name + "/u" for name in names)
        docker = prefix + ["docker", "exec", "-i"]
        for name in names:
            docker += ["--env", name]
        return subprocess.Popen(docker + [self.container] + command, env=env, shell=False, **kwargs)


def database_url(base: str, name: str) -> str:
    parts = urlsplit(base)
    return urlunsplit((parts.scheme, parts.netloc, "/" + name, parts.query, ""))


async def run(args) -> dict:
    base = os.environ.get(args.local_admin_url_env, "")
    parsed = urlsplit(base)
    if parsed.scheme != "postgresql" or parsed.hostname not in {"127.0.0.1", "localhost"}:
        raise BackupError("REHEARSAL_REQUIRES_EXPLICIT_LOOPBACK_POSTGRESQL")
    suffix = uuid4().hex[:12]
    source_name, target_name = "chenxi_backup_synthetic_" + suffix, "chenxi_restore_" + suffix
    source_url, target_url = database_url(base, source_name), database_url(base, target_name)
    with psycopg.connect(base, autocommit=True) as admin:
        for name in (source_name, target_name):
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    args.output_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    key = args.output_dir / ("rehearsal-" + suffix + ".key")
    create_key(key)
    permissions = ["research:run", "research:review", "financials:read", "documents:read"]
    settings = Settings(database_url=source_url, environment="test",
                        service_secret="synthetic-rehearsal-not-a-production-secret-0000",
                        principal_registry_json=json.dumps([
                            {"tenant": "synthetic", "subject": "analyst", "permissions": permissions},
                            {"tenant": "synthetic", "subject": "peer", "permissions": permissions},
                        ]))
    settings.validate()
    db = Database(settings.database_url)
    db.setup()
    dataset = json.loads((ROOT / "examples/financials.json").read_text(encoding="utf-8"))
    assert dataset["synthetic"] is True
    db.save_resource("synthetic", "dataset", dataset, actor="analyst")
    documents = [db.save_resource("synthetic", "document",
                                  SourceDocument.model_validate(value).model_dump(mode="json"),
                                  actor="analyst") for value in json.loads(
                                      (ROOT / "examples/docs.json").read_text(encoding="utf-8"))]
    research = {"company_id": "DEMO-AI", "question": "核验毛利率和现金流风险", "as_of": "2026-10-28",
                "dataset": dataset, "documents": documents, "dcf": None}
    request = {"research": research, "identity": {"tenant": "synthetic", "subject": "analyst",
                                                  "permissions": permissions},
               "execution_policy": settings.execution_policy}
    await worker.setup_checkpoints(settings)
    original = db.create_run("synthetic", "analyst", request)
    claimed = db.claim_run("synthetic-backup-rehearsal")
    await worker.execute_run(settings, db, claimed)
    waiting = db.get_run_for("synthetic", "analyst", original["id"])
    assert waiting["status"] == "waiting_review"
    assert db.get_run_for("synthetic", "peer", original["id"]) is None
    assert db.verify_audit("synthetic")
    db.close()
    with psycopg.connect(source_url) as probe:
        probe.execute("CREATE TABLE restore_format_probe (t timestamptz, f double precision, j jsonb, b bytea)")
        probe.execute("INSERT INTO restore_format_probe VALUES (%s,%s,%s,%s)",
                      ("2026-10-28 12:34:56.789123+08", 1.2345678901234567,
                       '{"z": 1.00, "a": [true, null]}', b"\x00\xffsynthetic"))
    with psycopg.connect(base, autocommit=True) as admin:
        admin.execute(sql.SQL("ALTER DATABASE {} SET timezone='Pacific/Honolulu'").format(
            sql.Identifier(target_name)))
        admin.execute(sql.SQL("ALTER DATABASE {} SET DateStyle='German, DMY'").format(
            sql.Identifier(target_name)))
        admin.execute(sql.SQL("ALTER DATABASE {} SET extra_float_digits=0").format(
            sql.Identifier(target_name)))
    tools = LocalDockerTools(args.docker_container, args.wsl)
    started = time.monotonic()
    backup, manifest = backup_database(source_url, key, args.output_dir,
                                       confirm_database=source_name, tools=tools)
    backup_seconds = time.monotonic() - started
    started = time.monotonic()
    restored = restore_database(target_url, backup, manifest, key,
                                confirm_empty_target=target_name, scratch_dir=args.output_dir, tools=tools)
    restore_seconds = time.monotonic() - started
    restored_settings = replace(settings, database_url=target_url)
    restored_db = Database(restored_settings.database_url)
    recovered = restored_db.get_run_for("synthetic", "analyst", original["id"])
    assert recovered["status"] == "waiting_review" and recovered["result"] == waiting["result"]
    assert restored_db.get_run_for("synthetic", "peer", original["id"]) is None
    assert restored_db.verify_audit("synthetic")
    restored_db.queue_review("synthetic", original["id"], "analyst",
                             {"decision": "approve", "expected_revision": 0, "feedback": "合成恢复演练"}, 0)
    claimed = restored_db.claim_run("synthetic-restored-worker")
    await worker.execute_run(restored_settings, restored_db, claimed)
    final = restored_db.get_run_for("synthetic", "analyst", original["id"])
    assert final["status"] == "completed", final["status"]
    assert restored_db.verify_audit("synthetic")
    restored_db.close()
    for url, name, expected in [(source_url, source_name, "ISOLATED_RESTORE_DATABASE_REQUIRED"),
                                (target_url, target_name, "RESTORE_TARGET_NOT_EMPTY")]:
        try:
            restore_database(url, backup, manifest, key, confirm_empty_target=name,
                             scratch_dir=args.output_dir, tools=tools)
        except BackupError as error:
            assert str(error) == expected, str(error)
        else:
            raise AssertionError("unsafe restore target was accepted")
    return {"status": "passed", "synthetic_only": True, "model_calls": 0,
            "backup_seconds": round(backup_seconds, 3), "restore_verify_seconds": round(restore_seconds, 3),
            "encrypted_bytes": backup.stat().st_size, "verified_tables": restored["tables"],
            "application_validation": restored["application_validation"],
            "private_owner_filter": "passed", "resumed_langgraph_review": "completed",
            "cross_session_timestamp_float_jsonb_bytea_digest": "passed",
            "source_and_nonempty_target_refusal": "passed", "backup": str(backup), "manifest": str(manifest),
            "scope": "One local synthetic rehearsal; not a production RPO/RTO or capacity guarantee"}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--local-admin-url-env", required=True)
    parser.add_argument("--docker-container", required=True)
    parser.add_argument("--wsl", action="store_true")
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop if os.name == "nt" else None) as runner:
            result = runner.run(run(args))
    except Exception as error:  # noqa: BLE001 - never print a raw database exception or URL.
        result = {"status": "failed", "error_type": type(error).__name__,
                  "code": str(error) if isinstance(error, BackupError) else "REHEARSAL_FAILED"}
    args.output_dir.mkdir(parents=True, exist_ok=True)
    (args.output_dir / "rehearsal-result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2),
                                                         encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
