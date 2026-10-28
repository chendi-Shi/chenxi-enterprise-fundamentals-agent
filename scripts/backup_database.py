"""Explicit operator CLI: no automatic .env or production credential discovery."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from fundamentals.backup import (
    BackupError,
    DockerPgTools,
    PgTools,
    backup_database,
    create_key,
    restore_database,
)


def environment(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise BackupError("REQUIRED_ENVIRONMENT_VARIABLE_MISSING")
    return value


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="operation", required=True)
    key = sub.add_parser("keygen")
    key.add_argument("--key-file", type=Path, required=True)
    backup = sub.add_parser("backup")
    backup.add_argument("--database-url-env", required=True)
    backup.add_argument("--key-file-env", required=True)
    backup.add_argument("--output-dir", type=Path, required=True)
    backup.add_argument("--confirm-dedicated-database", required=True)
    backup.add_argument("--pg-dump", default="pg_dump")
    restore = sub.add_parser("restore")
    restore.add_argument("--target-url-env", required=True)
    restore.add_argument("--key-file-env", required=True)
    restore.add_argument("--backup", type=Path, required=True)
    restore.add_argument("--manifest", type=Path, required=True)
    restore.add_argument("--confirm-empty-target", required=True)
    restore.add_argument("--scratch-dir", type=Path, required=True)
    restore.add_argument("--pg-restore", default="pg_restore")
    for command in (backup, restore):
        command.add_argument("--postgres-client-image", help="Optional official Docker client, e.g. postgres:17-alpine")
        command.add_argument("--wsl-distribution", help="Optional Windows WSL Docker distribution")
    args = parser.parse_args()
    try:
        if args.operation != "keygen":
            if args.wsl_distribution and not args.postgres_client_image:
                raise BackupError("WSL_REQUIRES_POSTGRES_CLIENT_IMAGE")
            tools = (DockerPgTools(args.postgres_client_image, args.wsl_distribution)
                     if args.postgres_client_image else PgTools(
                         dump=getattr(args, "pg_dump", "pg_dump"),
                         restore=getattr(args, "pg_restore", "pg_restore")))
        if args.operation == "keygen":
            create_key(args.key_file)
            result = {"status": "key_created", "key_file": str(args.key_file)}
        elif args.operation == "backup":
            data, manifest = backup_database(
                environment(args.database_url_env), Path(environment(args.key_file_env)), args.output_dir,
                confirm_database=args.confirm_dedicated_database, tools=tools,
            )
            result = {"status": "backup_created", "backup": str(data), "manifest": str(manifest)}
        else:
            result = restore_database(
                environment(args.target_url_env), args.backup, args.manifest,
                Path(environment(args.key_file_env)), confirm_empty_target=args.confirm_empty_target,
                scratch_dir=args.scratch_dir, tools=tools,
            )
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except BackupError as error:
        print(json.dumps({"status": "failed", "code": str(error)}))
    except Exception as error:  # noqa: BLE001 - never print raw libpq/SQL/credential errors.
        # libpq/pg_dump exceptions can contain endpoint details or sensitive SQL.
        print(json.dumps({"status": "failed", "code": "OPERATION_FAILED_RAW_DETAILS_SUPPRESSED",
                          "error_type": type(error).__name__}))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
