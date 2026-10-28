"""Idempotent schema initialization, serialized with API/worker startup in PostgreSQL.

This creates missing application tables and runs the checkpoint library's
migrations; application table alterations still require a versioned migration.
"""

import asyncio

from .config import Settings
from .storage import Database
from .worker import setup_checkpoints

if __name__ == "__main__":
    settings = Settings.from_env()
    db = Database(settings.database_url)
    try:
        db.setup()
        asyncio.run(setup_checkpoints(settings))
    finally:
        db.close()
