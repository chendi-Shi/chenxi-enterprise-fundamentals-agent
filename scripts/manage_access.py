"""Prepare local credentials, never change a running service.

Apply BOTH registries to every gateway/API/worker and redeploy for add/rotate/
revoke to take effect. Immediate revocation requires an authorized governance
administrator. Tokens are never overwritten or printed. The adjacent audit is
local-only, not a deployment setting. Recover reconciles interrupted local writes.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import secrets
import subprocess
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

from fundamentals.security import parse_principal_registry

ROOT = Path(__file__).resolve().parents[1]
BASE = ["data:read", "research:read", "financials:read", "documents:read"]
ROLES = {
    "reader": BASE,
    "researcher": [*BASE, "data:write", "research:run", "research:review"],
    "experiment_manager": [*BASE, "data:write", "research:run", "research:review", "experiment:manage"],
    "governance_admin": [*BASE, "admin:governance"],
}
ZERO_HASH = "0" * 64


def digest(value):
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def validate_registries(principals, clients):
    parse_principal_registry(json.dumps(principals))
    if not isinstance(clients, list):
        raise ValueError("identity_registry_mismatch")
    records = {item["subject"]: item for item in principals}
    if len(clients) != len(records):
        raise ValueError("identity_registry_mismatch")
    subjects, hashes = set(), set()
    for client in clients:
        if not isinstance(client, dict) or set(client) != {
            "subject",
            "tenant",
            "permissions",
            "token_sha256",
        }:
            raise ValueError("identity_registry_mismatch")
        identity = {k: client[k] for k in ("subject", "tenant", "permissions")}
        token_hash = client["token_sha256"]
        if (
            identity != records.get(client["subject"])
            or not isinstance(token_hash, str)
            or not re.fullmatch("[a-f0-9]{64}", token_hash)
            or client["subject"] in subjects
        ):
            raise ValueError("identity_registry_mismatch")
        if token_hash in hashes:
            raise ValueError("ambiguous_token_hashes")
        subjects.add(client["subject"])
        hashes.add(token_hash)


def load_config(path: Path):
    if path.is_symlink():
        raise ValueError("configuration_symlink_refused")
    config = json.loads(path.read_text(encoding="utf-8-sig"))
    principals, clients = json.loads(config["PRINCIPALS_JSON"]), json.loads(config["CLIENTS_JSON"])
    validate_registries(principals, clients)
    return config, principals, clients


def registry_hash(principals, clients):
    return digest({"principals": principals, "clients": clients})


@lru_cache(maxsize=1)
def _windows_sid():
    result = subprocess.run(
        ["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True, timeout=10
    )
    values = list(csv.reader(result.stdout.splitlines()))
    if (
        result.returncode
        or len(values) != 1
        or len(values[0]) != 2
        or not re.fullmatch(r"S-1-[0-9-]+", values[0][1])
    ):
        raise OSError("private_file_identity_unavailable")
    return values[0][1]


def _restrict_empty_file(path: Path):
    if os.name == "nt":
        result = subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"*{_windows_sid()}:(F)"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode:
            raise OSError("private_file_permissions_failed")
    else:
        os.chmod(path, 0o600)


def _write_private(path: Path, text: str):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        # Apply NTFS ACL while the new file is still empty; chmod alone does not
        # make a Windows file private. POSIX mode is restrictive from creation.
        _restrict_empty_file(path)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as target:
            fd = -1
            target.write(text)
            target.flush()
            os.fsync(target.fileno())
    finally:
        if fd >= 0:
            os.close(fd)


def _atomic_private_json(path: Path, value, *, expected_bytes=None):
    if path.is_symlink():
        raise ValueError("configuration_symlink_refused")
    pending = path.with_name(path.name + ".pending-" + uuid4().hex)
    created = False
    try:
        _write_private(pending, json.dumps(value, indent=2, ensure_ascii=False) + "\n")
        created = True
        if expected_bytes is not None and path.read_bytes() != expected_bytes:
            raise ValueError("configuration_changed_during_operation")
        os.replace(pending, path)
        if os.name != "nt":
            descriptor = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    finally:
        if created and pending.exists():
            pending.unlink()  # Only this newly created staging file.


def save_config(path: Path, config: dict, principals: list, clients: list, *, expected_bytes=None):
    validate_registries(principals, clients)
    prepared = {
        **config,
        "PRINCIPALS_JSON": json.dumps(principals, separators=(",", ":")),
        "CLIENTS_JSON": json.dumps(clients, separators=(",", ":")),
    }
    _atomic_private_json(path, prepared, expected_bytes=expected_bytes)


@contextmanager
def configuration_lock(path: Path):
    lock = path.with_name(path.name + ".access.lock")
    if lock.is_symlink():
        raise ValueError("configuration_lock_invalid")
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"0")
        os.lseek(fd, 0, os.SEEK_SET)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        # OS locks release on process death; never unlink the shared lock inode.
        os.close(fd)


def audit_path(path: Path):
    return path.with_name(path.name + ".access-audit.json")


def load_audit(path: Path):
    target = audit_path(path)
    if target.is_symlink():
        raise ValueError("local_audit_invalid")
    events = json.loads(target.read_text(encoding="utf-8")) if target.exists() else []
    if not isinstance(events, list) or len(events) > 10000:
        raise ValueError("local_audit_invalid")
    previous, pending = ZERO_HASH, None
    for number, event in enumerate(events, 1):
        if (
            not isinstance(event, dict)
            or event.get("sequence") != number
            or event.get("previous_hash") != previous
            or event.get("event_hash") != digest({k: v for k, v in event.items() if k != "event_hash"})
        ):
            raise ValueError("local_audit_invalid")
        if event.get("phase") == "prepared" and pending is None:
            pending = event
        elif (
            event.get("phase") in {"committed", "aborted"}
            and pending
            and event.get("operation_id") == pending["operation_id"]
        ):
            pending = None
        else:
            raise ValueError("local_audit_transition_invalid")
        previous = event["event_hash"]
    return events, pending


def append_audit(path, events, **values):
    if len(events) >= 10000:
        raise ValueError("local_audit_capacity_exceeded")
    event = {
        "sequence": len(events) + 1,
        "at": datetime.now(UTC).isoformat(),
        **values,
        "previous_hash": events[-1]["event_hash"] if events else ZERO_HASH,
    }
    event["event_hash"] = digest(event)
    updated = [*events, event]
    _atomic_private_json(audit_path(path), updated)
    return updated


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / ".runtime" / "render-config.json")
    parser.add_argument(
        "--expected-registry-hash", help="Optional compare-and-set digest from local validate"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="Local configured identities, not currently deployed access")
    sub.add_parser("validate", help="Validate registries and local audit; no network requests")
    sub.add_parser("recover", help="Reconcile an interrupted local write, never a deployment")
    add = sub.add_parser("add", help="Prepare a new identity; apply both registries to activate")
    add.add_argument("--subject", required=True)
    add.add_argument("--tenant", required=True)
    add.add_argument("--role", choices=ROLES, default="researcher")
    rotate = sub.add_parser("rotate", help="Replace only the selected token; no privilege changes")
    rotate.add_argument("--subject", required=True)
    for command in (add, rotate):
        command.add_argument("--token-dir", type=Path, default=ROOT / ".runtime" / "access-tokens")
    revoke = sub.add_parser("revoke", help="Remove local registration; old deployments must also be updated")
    revoke.add_argument("--subject", required=True)
    args = parser.parse_args()
    try:
        with configuration_lock(args.config):
            original = args.config.read_bytes()
            config, principals, clients = load_config(args.config)
            before = registry_hash(principals, clients)
            if args.expected_registry_hash is not None and args.expected_registry_hash != before:
                raise ValueError("registry_compare_and_set_failed")
            events, pending = load_audit(args.config)
            if args.command == "recover":
                if pending:
                    phase = (
                        "committed"
                        if before == pending["after_registry_hash"]
                        else "aborted"
                        if before == pending["before_registry_hash"]
                        else None
                    )
                    if phase is None:
                        raise ValueError("recovery_registry_unknown")
                    append_audit(
                        args.config,
                        events,
                        phase=phase,
                        operation_id=pending["operation_id"],
                        action=pending["action"],
                        subject=pending["subject"],
                        recovered=True,
                    )
                print(
                    json.dumps(
                        {
                            "recovered": bool(pending),
                            "local_only": True,
                            "applied_to_running_service": False,
                            "token_file": pending.get("token_file") if pending else None,
                            "local_outcome": phase if pending else "no_pending_change",
                        }
                    )
                )
                return 0
            if pending:
                raise ValueError("interrupted_local_change_run_recover")
            if events:
                prepared, finalized = events[-2:]
                expected = prepared[
                    "after_registry_hash" if finalized["phase"] == "committed" else "before_registry_hash"
                ]
                if expected != before:
                    raise ValueError("local_registry_changed_outside_audited_lifecycle")
            if args.command in {"list", "validate"}:
                result = {
                    "valid": True,
                    "registry_hash": before,
                    "audit_events": len(events),
                    "audit_verified": True,
                    "applied_to_running_service": False,
                }
                if args.command == "list":
                    result["identities"] = principals
                print(json.dumps(result))
                return 0
            if not re.fullmatch(r"[A-Za-z0-9_.@-]{1,128}", args.subject) or args.subject in {".", ".."}:
                raise ValueError("invalid_subject")
            identity = next((p for p in principals if p["subject"] == args.subject), None)
            if args.command == "add":
                if identity is not None:
                    raise ValueError("subject_already_exists")
                if not re.fullmatch(r"[A-Za-z0-9_.:@-]{1,128}", args.tenant):
                    raise ValueError("invalid_tenant")
                identity = {
                    "subject": args.subject,
                    "tenant": args.tenant,
                    "permissions": list(ROLES[args.role]),
                }
                updated_principals = [*principals, identity]
            elif identity is None:
                raise ValueError("subject_not_found")
            else:
                updated_principals = (
                    [p for p in principals if p["subject"] != args.subject]
                    if args.command == "revoke"
                    else principals
                )
            updated_clients = [c for c in clients if c["subject"] != args.subject]
            token_path = None
            if args.command != "revoke":
                if args.token_dir.is_symlink():
                    raise ValueError("token_directory_symlink_refused")
                args.token_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                suffix = "-rotation-" + uuid4().hex[:12] if args.command == "rotate" else ""
                token_path = args.token_dir / (args.subject + suffix + ".txt")
                token = secrets.token_urlsafe(48)
                updated_clients.append(
                    {**identity, "token_sha256": hashlib.sha256(token.encode()).hexdigest()}
                )
            validate_registries(updated_principals, updated_clients)
            if token_path is not None:
                _write_private(token_path, token)
            operation = uuid4().hex
            events = append_audit(
                args.config,
                events,
                phase="prepared",
                operation_id=operation,
                action=args.command,
                subject=args.subject,
                tenant=identity["tenant"],
                permissions_hash=digest(identity["permissions"]),
                before_registry_hash=before,
                after_registry_hash=registry_hash(updated_principals, updated_clients),
                token_file=str(token_path.resolve()) if token_path else None,
            )
            save_config(args.config, config, updated_principals, updated_clients, expected_bytes=original)
            append_audit(
                args.config,
                events,
                phase="committed",
                operation_id=operation,
                action=args.command,
                subject=args.subject,
                recovered=False,
            )
            print(
                json.dumps(
                    {
                        "operation": args.command,
                        "subject": args.subject,
                        "token_file": str(token_path.resolve()) if token_path else None,
                        "applied_to_running_service": False,
                        "local_audit_only": True,
                    }
                )
            )
            print(
                "Apply BOTH registries to every gateway/API/worker and redeploy. "
                "Old access remains until then. "
                "Deliver tokens only to named owners. Do not deploy the adjacent local audit file."
            )
            return 0
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        print(
            "Local access change did not finish. No running service was changed. "
            "Validate paths and registries; use recover for a prepared audit event before retrying. "
            "Existing token files were preserved and must not be assumed active."
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
