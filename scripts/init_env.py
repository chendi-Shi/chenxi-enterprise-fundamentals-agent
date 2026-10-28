"""Create unique local secrets, never print tokens. Existing files are preserved."""

import hashlib
import json
import secrets
from pathlib import Path

root = Path(__file__).resolve().parents[1]
target = root / ".env"
if target.exists():
    raise SystemExit(".env already exists; preserved")
permissions = [
    "data:read",
    "data:write",
    "research:read",
    "research:run",
    "research:review",
    "audit:read",
    "financials:read",
    "documents:read",
]
token = secrets.token_urlsafe(40)
principal = {"subject": "local-researcher", "tenant": "chenxi-pilot", "permissions": permissions}
client = {**principal, "token_sha256": hashlib.sha256(token.encode()).hexdigest()}
values = {
    "APP_ENV": "development",
    "POSTGRES_PASSWORD": secrets.token_urlsafe(32),
    "SERVICE_SECRET": secrets.token_urlsafe(48),
    "PRINCIPALS_JSON": json.dumps([principal], separators=(",", ":")),
    "CLIENTS_JSON": json.dumps([client], separators=(",", ":")),
    "MODEL_BASE_URL": "",
    "MODEL_API_KEY": "",
    "MODEL_NAME": "",
    "ALLOW_REAL_DATA": "false",
    "GATEWAY_BIND": "127.0.0.1",
}
target.write_text("\n".join(k + "='" + v + "'" for k, v in values.items()) + "\n", encoding="utf-8")
local = root / ".runtime"
local.mkdir(exist_ok=True)
(local / "client-token.txt").write_text(token, encoding="utf-8")
print("Created ignored .env and .runtime/client-token.txt; development/synthetic mode only.")
