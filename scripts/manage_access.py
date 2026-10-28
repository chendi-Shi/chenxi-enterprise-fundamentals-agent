"""Prepare individual access credentials in an ignored local configuration.

This does not change a running server. Apply BOTH registries and redeploy all
gateway/API/worker processes before registration changes become effective.
For immediate revocation or permission narrowing use the authenticated
admin governance API/dashboard, which persists controls without redeploying.
Secrets are written once to a local token file, never printed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
from pathlib import Path

from fundamentals.security import parse_principal_registry

ROOT = Path(__file__).resolve().parents[1]
BASE = ["data:read", "research:read", "financials:read", "documents:read"]
ROLES = {
    "reader": BASE,
    "researcher": [*BASE, "data:write", "research:run", "research:review"],
    "experiment_manager": [*BASE, "data:write", "research:run", "research:review", "experiment:manage"],
    "governance_admin": [*BASE, "admin:governance"],
}


def load_config(path: Path):
    config = json.loads(path.read_text(encoding="utf-8-sig"))
    principals = json.loads(config["PRINCIPALS_JSON"])
    clients = json.loads(config["CLIENTS_JSON"])
    parse_principal_registry(config["PRINCIPALS_JSON"])
    records = {item["subject"]: item for item in principals}
    if len(clients) != len(records) or len({v["subject"] for v in clients}) != len(clients):
        raise ValueError("identity_registry_mismatch")
    if len({v.get("token_sha256") for v in clients}) != len(clients):
        raise ValueError("ambiguous_token_hashes")
    for client in clients:
        identity = {k: client[k] for k in ("subject", "tenant", "permissions")}
        if identity != records.get(client["subject"]) or not re.fullmatch("[a-f0-9]{64}", client.get("token_sha256", "")):
            raise ValueError("identity_registry_mismatch")
    return config, principals, clients


def save_config(path: Path, config: dict, principals: list, clients: list):
    config = dict(config)
    config["PRINCIPALS_JSON"] = json.dumps(principals, separators=(",", ":"))
    config["CLIENTS_JSON"] = json.dumps(clients, separators=(",", ":"))
    parse_principal_registry(config["PRINCIPALS_JSON"])
    pending = path.with_name(path.name + ".pending")
    with pending.open("x", encoding="utf-8") as target:
        target.write(json.dumps(config, indent=2))
    os.chmod(pending, 0o600)
    os.replace(pending, path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / ".runtime" / "render-config.json")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list")
    add = sub.add_parser("add")
    add.add_argument("--subject", required=True)
    add.add_argument("--tenant", required=True)
    add.add_argument("--role", choices=ROLES, default="researcher")
    add.add_argument("--token-dir", type=Path, default=ROOT / ".runtime" / "access-tokens")
    revoke = sub.add_parser("revoke")
    revoke.add_argument("--subject", required=True)
    args = parser.parse_args()
    try:
        config, principals, clients = load_config(args.config)
        if args.command == "list":
            print(json.dumps({"identities": principals, "applied_to_running_service": False}))
            return 0
        if not re.fullmatch(r"[A-Za-z0-9_.@-]{1,128}", args.subject) or args.subject in {".", ".."}:
            raise ValueError("invalid_subject")
        if args.command == "revoke":
            if not any(p["subject"] == args.subject for p in principals):
                raise ValueError("subject_not_found")
            principals = [p for p in principals if p["subject"] != args.subject]
            clients = [c for c in clients if c["subject"] != args.subject]
            save_config(args.config, config, principals, clients)
            print("Revocation prepared. Apply both registries and redeploy; existing service access is unchanged until then.")
            return 0
        if any(p["subject"] == args.subject for p in principals):
            raise ValueError("subject_already_exists")
        if not re.fullmatch(r"[A-Za-z0-9_.:@-]{1,128}", args.tenant):
            raise ValueError("invalid_tenant")
        identity = {"subject": args.subject, "tenant": args.tenant, "permissions": ROLES[args.role]}
        parse_principal_registry(json.dumps([*principals, identity]))
        token_path = args.token_dir / (args.subject + ".txt")
        args.token_dir.mkdir(parents=True, exist_ok=True)
        token = secrets.token_urlsafe(48)
        with token_path.open("x", encoding="utf-8") as target:
            target.write(token)
        os.chmod(token_path, 0o600)
        save_config(args.config, config, [*principals, identity], [*clients, {**identity, "token_sha256": hashlib.sha256(token.encode()).hexdigest()}])
        print(json.dumps({"token_file": str(token_path.resolve()), "subject": args.subject, "role": args.role, "applied_to_running_service": False}))
        print("Apply both registries and redeploy. Deliver this individual token only to its named owner; do not share a common user identity.")
        return 0
    except (OSError, ValueError, TypeError, KeyError):
        print("Access configuration failed; inspect local paths and registry consistency. No running service was changed.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
