import hashlib
import io
import json

import pytest

from fundamentals.backup import (
    BackupError,
    DockerPgTools,
    assert_empty_target,
    connection_environment,
    create_key,
    decrypt_verified,
    encrypt_stream,
    load_key,
    sign_manifest,
    verify_manifest,
)


def encrypted(tmp_path, data=b"synthetic database contents\x00" * 100000):
    key = b"x" * 32
    target = tmp_path / "backup.enc"
    with target.open("wb") as stream:
        result = encrypt_stream(io.BytesIO(data), stream, key)
    manifest = {"format_version": 1, **result, "encrypted_bytes": target.stat().st_size,
                "sha256": hashlib.sha256(target.read_bytes()).hexdigest()}
    return target, manifest, key, data


def test_streaming_round_trip_and_fresh_keys(tmp_path):
    target, manifest, key, data = encrypted(tmp_path)
    output = io.BytesIO()
    decrypt_verified(target, manifest, key, output)
    assert output.getvalue() == data
    second = io.BytesIO()
    other = encrypt_stream(io.BytesIO(data), second, key)
    assert other["salt"] != manifest["salt"]
    assert second.getvalue() != target.read_bytes()


@pytest.mark.parametrize("change", ["flip", "truncate", "append"])
def test_ciphertext_changes_are_rejected(tmp_path, change):
    target, manifest, key, _ = encrypted(tmp_path)
    data = bytearray(target.read_bytes())
    if change == "flip":
        data[100] ^= 1
    elif change == "truncate":
        del data[-20:]
    else:
        data.extend(b"unexpected")
    target.write_bytes(data)
    with pytest.raises(BackupError, match="CHECKSUM"):
        decrypt_verified(target, manifest, key, io.BytesIO())


def test_aead_still_rejects_after_unkeyed_checksum_replaced(tmp_path):
    target, manifest, key, _ = encrypted(tmp_path)
    data = bytearray(target.read_bytes())
    data[-1] ^= 1
    target.write_bytes(data)
    manifest["sha256"] = hashlib.sha256(data).hexdigest()
    with pytest.raises(BackupError, match="AUTHENTICATION"):
        decrypt_verified(target, manifest, key, io.BytesIO())


def test_manifest_is_authenticated_and_wrong_key_fails(tmp_path):
    _, manifest, key, _ = encrypted(tmp_path)
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(sign_manifest(manifest, key)), encoding="utf-8")
    assert verify_manifest(path, key) == manifest
    with pytest.raises(BackupError, match="AUTHENTICATION"):
        verify_manifest(path, b"z" * 32)
    envelope = json.loads(path.read_text())
    envelope["manifest"]["plaintext_bytes"] += 1
    path.write_text(json.dumps(envelope))
    with pytest.raises(BackupError, match="AUTHENTICATION"):
        verify_manifest(path, key)


def test_key_creation_never_overwrites_and_invalid_key_rejected(tmp_path):
    path = tmp_path / "key"
    create_key(path)
    first = load_key(path)
    assert len(first) == 32
    with pytest.raises(FileExistsError):
        create_key(path)
    assert load_key(path) == first
    path.write_bytes(b"not a raw 32 byte key")
    with pytest.raises(BackupError, match="KEY_FILE"):
        load_key(path)


def test_size_limit_refuses_unbounded_dump(tmp_path):
    with pytest.raises(BackupError, match="SIZE_LIMIT"):
        encrypt_stream(io.BytesIO(b"too much"), io.BytesIO(), b"x" * 32, max_bytes=2)


def test_connection_env_preserves_encoded_password_and_tls(monkeypatch):
    monkeypatch.setenv("PGHOST", "unintended-production-host")
    env = connection_environment(
        "postgresql+psycopg://operator:p%40ss%25word@localhost:5432/source?sslmode=require"
    )
    assert env["PGPASSWORD"] == "p@ss%word"
    assert env["PGHOST"] == "localhost" and env["PGSSLMODE"] == "require"
    assert "p%40" not in repr(["pg_dump", "--format=custom"])
    with pytest.raises(BackupError):
        connection_environment("sqlite:///private.db")


def test_docker_wsl_transport_never_places_credentials_in_arguments(monkeypatch):
    captured = {}

    def popen(command, **kwargs):
        captured.update(command=command, **kwargs)
        return object()

    monkeypatch.setattr("fundamentals.backup.subprocess.Popen", popen)
    env = connection_environment("postgresql://operator:fake-only-sensitive-password@example.invalid/app")
    DockerPgTools("postgres:17-alpine", "Ubuntu-24.04").spawn(["pg_dump", "--format=custom"], env)
    assert "fake-only-sensitive-password" not in " ".join(captured["command"])
    assert "example.invalid" not in " ".join(captured["command"])
    assert captured["env"]["PGPASSWORD"] == "fake-only-sensitive-password"
    assert "PGPASSWORD/u" in captured["env"]["WSLENV"]
    assert captured["shell"] is False
    with pytest.raises(BackupError, match="OFFICIAL"):
        DockerPgTools("untrusted/client:latest")


class Target:
    def __init__(self, name, objects=0, sessions=0):
        self.values = iter([(name,), (objects,), (sessions,)])

    def execute(self, _):
        value = next(self.values)

        class Result:
            def fetchone(self):
                return value
        return Result()


def manifest_for(source="production"):
    return {"database_name": source, "source_endpoint_fingerprint": "0" * 64}


@pytest.mark.parametrize("name,confirmation,source", [
    ("production", "production", "production"),
    ("chenxi_restore_12345678", "different", "source"),
    ("chenxi_restore_12345678", "chenxi_restore_12345678", "chenxi_restore_12345678"),
    ("restore", "restore", "source"),
])
def test_production_and_unconfirmed_targets_rejected(name, confirmation, source):
    with pytest.raises(BackupError, match="ISOLATED"):
        assert_empty_target(Target(name), confirmation, manifest_for(source),
                            "postgresql://localhost/" + name, b"x" * 32)


def test_nonempty_or_active_target_rejected():
    name = "chenxi_restore_12345678"
    for objects, sessions, expected in [(1, 0, "NOT_EMPTY"), (0, 1, "OTHER_SESSIONS")]:
        with pytest.raises(BackupError, match=expected):
            assert_empty_target(Target(name, objects, sessions), name, manifest_for(),
                                "postgresql://localhost/" + name, b"x" * 32)
    assert_empty_target(Target(name), name, manifest_for(), "postgresql://localhost/" + name, b"x" * 32)
