"""Synthetic-only local credential lifecycle; no deployed configuration is used."""

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

SPEC = importlib.util.spec_from_file_location(
    "lifecycle_access", Path(__file__).parents[1] / "scripts/manage_access.py"
)
access = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(access)
OWNER_TOKEN = "synthetic-owner-token-never-production-123456789"


def prepare(tmp_path):
    owner = {"subject": "synthetic-owner", "tenant": "synthetic-team", "permissions": ["research:read"]}
    config = {
        "PRINCIPALS_JSON": json.dumps([owner]),
        "CLIENTS_JSON": json.dumps(
            [{**owner, "token_sha256": hashlib.sha256(OWNER_TOKEN.encode()).hexdigest()}]
        ),
        "UNCHANGED_NON_AUTH_SETTING": "synthetic-preserved-value",
    }
    path = tmp_path / "registry.json"
    access._write_private(path, json.dumps(config))
    return path, config


def invoke(monkeypatch, path, *args):
    monkeypatch.setattr(sys, "argv", ["manage_access", "--config", str(path), *args])
    return access.main()


def first_json(capsys):
    output = capsys.readouterr().out
    return json.loads(output.splitlines()[0]), output


def test_ten_independent_employee_add_rotate_revoke_cli_and_python_registry(tmp_path, monkeypatch, capsys):
    from fundamentals.security import resolve_principal

    path, initial = prepare(tmp_path)
    tokens = tmp_path / "tokens"
    employees = []
    for index in range(10):
        subject = f"synthetic-employee-{index:02d}"
        assert (
            invoke(
                monkeypatch,
                path,
                "add",
                "--subject",
                subject,
                "--tenant",
                "synthetic-team",
                "--token-dir",
                str(tokens),
            )
            == 0
        )
        outcome, output = first_json(capsys)
        token = Path(outcome["token_file"]).read_text()
        assert token not in output and not outcome["applied_to_running_service"]
        employees.append({"subject": subject, "tenant": "synthetic-team", "old_token": token})
    added, principals, clients = access.load_config(path)
    assert len({employee["old_token"] for employee in employees}) == 10
    assert len({item["token_sha256"] for item in clients}) == 11
    for employee in employees:
        principal = resolve_principal(added["PRINCIPALS_JSON"], employee["subject"])
        assert principal.tenant == employee["tenant"]
        assert "admin:governance" not in principal.permissions
        employee["permissions"] = sorted(principal.permissions)
    for employee in employees:
        assert (
            invoke(monkeypatch, path, "rotate", "--subject", employee["subject"], "--token-dir", str(tokens))
            == 0
        )
        outcome, output = first_json(capsys)
        replacement = Path(outcome["token_file"]).read_text()
        assert replacement not in output and replacement != employee["old_token"]
        assert (tokens / (employee["subject"] + ".txt")).read_text() == employee["old_token"]
        employee["new_token"] = replacement
    rotated, rotated_principals, rotated_clients = access.load_config(path)
    assert rotated_principals == principals
    old_hashes = {hashlib.sha256(employee["old_token"].encode()).hexdigest() for employee in employees}
    assert not old_hashes & {client["token_sha256"] for client in rotated_clients}
    assert len({employee["new_token"] for employee in employees}) == 10
    for employee in employees:
        assert invoke(monkeypatch, path, "revoke", "--subject", employee["subject"]) == 0
        _, output = first_json(capsys)
        assert employee["old_token"] not in output and employee["new_token"] not in output
    revoked, remaining, _ = access.load_config(path)
    assert remaining == json.loads(initial["PRINCIPALS_JSON"])
    for employee in employees:
        with pytest.raises(ValueError):
            resolve_principal(revoked["PRINCIPALS_JSON"], employee["subject"])
    for stage in (added, rotated, revoked):
        assert set(stage) == set(initial)  # Local audit metadata never becomes a deployment setting.
        assert stage["UNCHANGED_NON_AUTH_SETTING"] == initial["UNCHANGED_NON_AUTH_SETTING"]
    _verify_python_rest_stages(tmp_path, added, rotated, revoked, employees)
    events, pending = access.load_audit(path)
    assert len(events) == 60 and pending is None
    serialized_audit = json.dumps(events)
    for employee in employees:
        assert employee["old_token"] not in serialized_audit and employee["new_token"] not in serialized_audit
    assert invoke(monkeypatch, path, "validate") == 0
    assert first_json(capsys)[0]["audit_verified"]
    # Optional isolated bridge consumed by GatewayCredentialLifecycleTest.
    # This file contains only fresh synthetic credentials and is not source.
    if destination := os.getenv("ACCESS_LIFECYCLE_EXPORT"):
        target = Path(destination)
        target.parent.mkdir(parents=True, exist_ok=True)
        access._write_private(
            target,
            json.dumps(
                {
                    "synthetic_only": True,
                    "added": added,
                    "rotated": rotated,
                    "revoked": revoked,
                    "employees": employees,
                    "owner_token": OWNER_TOKEN,
                }
            ),
        )


def _verify_python_rest_stages(tmp_path, added, rotated, revoked, employees):
    from fastapi.testclient import TestClient

    from fundamentals.api import create_app
    from fundamentals.config import Settings
    from fundamentals.security import sign_request
    from fundamentals.storage import Database

    secret = "synthetic-local-lifecycle-service-secret-never-production"
    database = Database(f"sqlite:///{tmp_path / 'lifecycle.db'}")
    try:
        for stage, expected in ((added, 200), (rotated, 200), (revoked, 401)):
            settings = Settings(
                database_url=str(database.engine.url),
                service_secret=secret,
                principal_registry_json=stage["PRINCIPALS_JSON"],
            )
            with TestClient(create_app(settings, database)) as client:
                for employee in employees:
                    now = int(time.time())
                    identity, signature = sign_request(
                        secret,
                        {
                            "sub": employee["subject"],
                            "tenant": employee["tenant"],
                            "permissions": employee["permissions"],
                            "iat": now,
                            "exp": now + 45,
                            "nonce": str(uuid4()),
                        },
                        "GET",
                        "/v1/status",
                        b"",
                    )
                    response = client.get(
                        "/v1/status",
                        headers={"X-Gateway-Identity": identity, "X-Gateway-Signature": signature},
                    )
                    assert response.status_code == expected
    finally:
        database.close()


@pytest.mark.parametrize("failure", ["before_config", "after_config"])
def test_interrupted_rotation_recovers_without_overwriting_any_token(tmp_path, monkeypatch, capsys, failure):
    path, original = prepare(tmp_path)
    tokens = tmp_path / "tokens"
    if failure == "before_config":
        original_method = access.save_config
        monkeypatch.setattr(access, "save_config", lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError()))
    else:
        original_method = access.append_audit

        def fail_finalization(*args, **kwargs):
            if kwargs["phase"] == "committed":
                raise OSError("synthetic finalization failure")
            return original_method(*args, **kwargs)

        monkeypatch.setattr(access, "append_audit", fail_finalization)
    assert (
        invoke(monkeypatch, path, "rotate", "--subject", "synthetic-owner", "--token-dir", str(tokens)) == 1
    )
    capsys.readouterr()
    files = {file: file.read_bytes() for file in tokens.glob("*.txt")}
    assert len(files) == 1 and all(files.values())
    events, pending = access.load_audit(path)
    assert pending and events[-1]["phase"] == "prepared"
    assert invoke(monkeypatch, path, "validate") == 1
    capsys.readouterr()
    monkeypatch.setattr(
        access, "save_config" if failure == "before_config" else "append_audit", original_method
    )
    assert invoke(monkeypatch, path, "recover") == 0
    outcome, _ = first_json(capsys)
    assert outcome["local_outcome"] == ("aborted" if failure == "before_config" else "committed")
    assert outcome["token_file"] == str(next(iter(files)).resolve())
    assert invoke(monkeypatch, path, "validate") == 0
    capsys.readouterr()
    assert (
        invoke(monkeypatch, path, "rotate", "--subject", "synthetic-owner", "--token-dir", str(tokens)) == 0
    )
    for file, body in files.items():
        assert file.read_bytes() == body
    assert len(list(tokens.glob("*.txt"))) == 2


def test_os_lock_rejects_second_process_then_releases_for_retry(tmp_path):
    path, _ = prepare(tmp_path)
    command = [sys.executable, str(Path(access.__file__)), "--config", str(path), "validate"]
    with access.configuration_lock(path):
        blocked = subprocess.run(command, capture_output=True, text=True, timeout=20)
        assert blocked.returncode == 1
    assert subprocess.run(command, capture_output=True, text=True, timeout=20).returncode == 0


def test_compare_and_set_and_external_write_cannot_lose_changes(tmp_path, monkeypatch, capsys):
    path, config = prepare(tmp_path)
    original = path.read_bytes()
    assert (
        invoke(
            monkeypatch, path, "--expected-registry-hash", "0" * 64, "revoke", "--subject", "synthetic-owner"
        )
        == 1
    )
    assert path.read_bytes() == original
    config["UNCHANGED_NON_AUTH_SETTING"] = "concurrent-operator-value"
    path.write_text(json.dumps(config))
    with pytest.raises(ValueError, match="configuration_changed"):
        access.save_config(
            path,
            config,
            json.loads(config["PRINCIPALS_JSON"]),
            json.loads(config["CLIENTS_JSON"]),
            expected_bytes=original,
        )
    assert json.loads(path.read_text())["UNCHANGED_NON_AUTH_SETTING"] == "concurrent-operator-value"


def test_existing_audit_detects_unlogged_registry_change_and_tampering(tmp_path, monkeypatch, capsys):
    path, _ = prepare(tmp_path)
    assert (
        invoke(
            monkeypatch,
            path,
            "rotate",
            "--subject",
            "synthetic-owner",
            "--token-dir",
            str(tmp_path / "tokens"),
        )
        == 0
    )
    capsys.readouterr()
    config = json.loads(path.read_text())
    records = json.loads(config["CLIENTS_JSON"])
    records[0]["token_sha256"] = "f" * 64
    config["CLIENTS_JSON"] = json.dumps(records)
    path.write_text(json.dumps(config))
    assert invoke(monkeypatch, path, "validate") == 1
    events = json.loads(access.audit_path(path).read_text())
    events[0]["subject"] = "someone-else"
    access.audit_path(path).write_text(json.dumps(events))
    with pytest.raises(ValueError, match="local_audit_invalid"):
        access.load_audit(path)


def test_secret_file_is_empty_until_permissions_are_applied_and_never_overwritten(tmp_path, monkeypatch):
    target = tmp_path / "credential.txt"
    inspected = []
    original = access._restrict_empty_file

    def inspect_empty(path):
        assert path.read_bytes() == b""
        inspected.append(True)
        original(path)

    monkeypatch.setattr(access, "_restrict_empty_file", inspect_empty)
    access._write_private(target, "synthetic-value")
    assert inspected == [True]
    with pytest.raises(FileExistsError):
        access._write_private(target, "replacement")
    assert target.read_text() == "synthetic-value"
    if os.name != "nt":
        assert target.stat().st_mode & 0o777 == 0o600


def test_staging_collision_preserves_preexisting_file_and_configuration(tmp_path, monkeypatch):
    path, _ = prepare(tmp_path)
    original = path.read_bytes()
    existing = path.with_name(path.name + ".pending-fixed")
    existing.write_text("preexisting-operator-file")
    monkeypatch.setattr(access, "uuid4", lambda: SimpleNamespace(hex="fixed"))
    with pytest.raises(FileExistsError):
        access._atomic_private_json(path, {"synthetic": "new"})
    assert path.read_bytes() == original
    assert existing.read_text() == "preexisting-operator-file"


def test_permissions_failure_prevents_secret_bytes_being_written(tmp_path, monkeypatch):
    def refused(_path):
        raise OSError("synthetic permission failure")

    monkeypatch.setattr(access, "_restrict_empty_file", refused)
    path = tmp_path / "token.txt"
    with pytest.raises(OSError):
        access._write_private(path, "synthetic-credential-must-not-be-written")
    assert path.read_bytes() == b""


@pytest.mark.parametrize(
    "key,value", [("raw_token", "should-not-be-accepted"), ("roles", ["admin"]), ("tenant", "outside")]
)
def test_client_registry_strict_fields_and_identity_match(tmp_path, key, value):
    path, config = prepare(tmp_path)
    clients = json.loads(config["CLIENTS_JSON"])
    clients[0][key] = value
    config["CLIENTS_JSON"] = json.dumps(clients)
    path.write_text(json.dumps(config))
    with pytest.raises(ValueError):
        access.load_config(path)
