"""Driver-enforced PostgreSQL bounds shared by queue and checkpoint sessions.

Server timeouts bound live SQL/locks; libpq bounds connection establishment and
failed TCP peers. These do not claim that cancelling a Python thread kills SQL.
"""

import psycopg
from sqlalchemy.engine import make_url

CONNECT_TIMEOUT_SECONDS = 5
STATEMENT_TIMEOUT_MS = 15_000
LOCK_TIMEOUT_MS = 5_000
IDLE_TRANSACTION_TIMEOUT_MS = 30_000
NETWORK_TIMEOUT_MS = 15_000
POOL_TIMEOUT_SECONDS = 5
OPERATION_TIMEOUT_SECONDS = 20
HEARTBEAT_TIMEOUT_SECONDS = 10
IO_TIMEOUT_SECONDS = 20


class BoundedConnection(psycopg.Connection):
    """Bound established protocol I/O even when the TCP peer still sends ACKs."""

    io_timeout_seconds = None

    def wait(self, gen, interval=0.1, timeout=None):
        limit = self.io_timeout_seconds or IO_TIMEOUT_SECONDS
        timeout = limit if timeout is None else min(timeout, limit)
        try:
            return super().wait(gen, interval=interval, timeout=timeout)
        except psycopg.OperationalError:
            # This executes on the owning thread after wait has unwound. Never
            # call PQfinish from a watchdog racing another thread's libpq call.
            self.close()
            raise


class BoundedAsyncConnection(psycopg.AsyncConnection):
    io_timeout_seconds = None

    async def wait(self, gen, interval=0.1, timeout=None):
        limit = self.io_timeout_seconds or IO_TIMEOUT_SECONDS
        timeout = limit if timeout is None else min(timeout, limit)
        try:
            return await super().wait(gen, interval=interval, timeout=timeout)
        except psycopg.OperationalError:
            await self.close()
            raise


def postgres_connect_args(url: str, *, migration: bool = False) -> dict:
    # Preserve sslmode, search_path and other DSN options, but append our safety
    # settings so a supplied options=-cstatement_timeout=0 cannot disable them.
    existing = make_url(url).query.get("options", "")
    if not isinstance(existing, str):
        raise ValueError("PostgreSQL options must be a single string")
    statement_ms = 120_000 if migration else STATEMENT_TIMEOUT_MS
    options = (
        f"{existing} -c statement_timeout={statement_ms}"
        f" -c lock_timeout={LOCK_TIMEOUT_MS}"
        f" -c idle_in_transaction_session_timeout={IDLE_TRANSACTION_TIMEOUT_MS}"
    ).strip()
    return {
        "connect_timeout": CONNECT_TIMEOUT_SECONDS,
        "options": options,
        "keepalives": 1,
        "keepalives_idle": 5,
        "keepalives_interval": 5,
        "keepalives_count": 2,
        "tcp_user_timeout": NETWORK_TIMEOUT_MS,
    }
