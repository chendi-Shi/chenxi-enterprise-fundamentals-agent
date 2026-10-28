import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location("manage_access", Path(__file__).parents[1] / "scripts/manage_access.py")
access = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(access)


def registry(tmp_path):
    identity = {"subject": "alice", "tenant": "chenxi", "permissions": ["research:read"]}
    config = {
        "PRINCIPALS_JSON": json.dumps([identity]),
        "CLIENTS_JSON": json.dumps([{**identity, "token_sha256": hashlib.sha256(b"a-test-token").hexdigest()}]),
    }
    path = tmp_path / "registry.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


def test_individual_grant_and_revoke_keep_registries_matched(tmp_path, monkeypatch, capsys):
    path = registry(tmp_path)
    tokens = tmp_path / "tokens"
    monkeypatch.setattr("sys.argv", ["manage_access", "--config", str(path), "add", "--subject", "bob", "--tenant", "chenxi", "--token-dir", str(tokens)])
    assert access.main() == 0
    token = (tokens / "bob.txt").read_text()
    assert len(token) >= 32
    assert token not in capsys.readouterr().out
    _, principals, clients = access.load_config(path)
    assert principals[1]["subject"] == "bob"
    assert "experiment:manage" not in principals[1]["permissions"]
    assert clients[1]["token_sha256"] == hashlib.sha256(token.encode()).hexdigest()
    monkeypatch.setattr("sys.argv", ["manage_access", "--config", str(path), "revoke", "--subject", "bob"])
    assert access.main() == 0
    assert len(access.load_config(path)[1]) == 1


def test_ambiguous_client_mapping_refused(tmp_path):
    path = registry(tmp_path)
    config = json.loads(path.read_text())
    client = json.loads(config["CLIENTS_JSON"])[0]
    client["tenant"] = "other-team"
    config["CLIENTS_JSON"] = json.dumps([client])
    path.write_text(json.dumps(config))
    with pytest.raises(ValueError, match="identity_registry_mismatch"):
        access.load_config(path)


def test_never_overwrites_existing_token(tmp_path, monkeypatch):
    path = registry(tmp_path)
    tokens = tmp_path / "tokens"
    tokens.mkdir()
    (tokens / "bob.txt").write_text("already-issued-secret")
    original = path.read_bytes()
    monkeypatch.setattr("sys.argv", ["manage_access", "--config", str(path), "add", "--subject", "bob", "--tenant", "chenxi", "--token-dir", str(tokens)])
    assert access.main() == 1
    assert path.read_bytes() == original
    assert (tokens / "bob.txt").read_text() == "already-issued-secret"


def test_cannot_revoke_last_identity(tmp_path, monkeypatch):
    path = registry(tmp_path)
    original = path.read_bytes()
    monkeypatch.setattr("sys.argv", ["manage_access", "--config", str(path), "revoke", "--subject", "alice"])
    assert access.main() == 1
    assert path.read_bytes() == original
