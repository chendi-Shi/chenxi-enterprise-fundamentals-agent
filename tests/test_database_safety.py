"""Real driver failure boundaries; opt-in SQL uses only an explicit local test DB."""

import asyncio
import json
import os
import selectors
import socket
import struct
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.schema import CreateSchema, DropSchema

from fundamentals import db_safety
from fundamentals.config import Settings
from fundamentals.retrieval import SourceDocument
from fundamentals.storage import Database, StateConflict, normalize_database_url
from fundamentals.worker import checkpointer, execute_run, setup_checkpoints


def run_async(operation):
    factory = (
        (lambda: asyncio.SelectorEventLoop(selectors.SelectSelector())) if sys.platform == "win32" else None
    )
    return asyncio.run(operation, loop_factory=factory)


@contextmanager
def blackhole():
    """Accept TCP locally but never send a PostgreSQL handshake."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    listener.settimeout(0.1)
    stop = threading.Event()
    accepted = threading.Event()
    connections = []

    def serve():
        while not stop.is_set():
            try:
                connection, _ = listener.accept()
            except TimeoutError:
                continue
            connections.append(connection)
            accepted.set()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    port = listener.getsockname()[1]
    try:
        yield f"postgresql+psycopg://synthetic:synthetic@127.0.0.1:{port}/synthetic?sslmode=disable", accepted
    finally:
        stop.set()
        thread.join(timeout=1)
        listener.close()
        for connection in connections:
            connection.close()


@contextmanager
def stalled_protocol_peer():
    """Complete trust authentication, then ACK/read TCP without answering SQL."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    listener.settimeout(0.1)
    stop, queried = threading.Event(), threading.Event()

    def frame(kind, payload):
        return kind + struct.pack("!I", len(payload) + 4) + payload

    def serve():
        connection = None
        try:
            while not stop.is_set():
                try:
                    connection, _ = listener.accept()
                    break
                except TimeoutError:
                    pass
            if connection is None:
                return
            connection.settimeout(1)

            def read_exact(size):
                value = b""
                while len(value) < size:
                    part = connection.recv(size - len(value))
                    if not part:
                        raise EOFError
                    value += part
                return value

            length = struct.unpack("!I", read_exact(4))[0]
            read_exact(length - 4)
            response = frame(b"R", struct.pack("!I", 0))
            for key, value in (
                (b"server_version", b"17.0"),
                (b"client_encoding", b"UTF8"),
                (b"server_encoding", b"UTF8"),
                (b"standard_conforming_strings", b"on"),
            ):
                response += frame(b"S", key + b"\0" + value + b"\0")
            response += frame(b"K", struct.pack("!II", 123, 456)) + frame(b"Z", b"I")
            connection.sendall(response)
            connection.settimeout(0.1)
            while not stop.is_set():
                try:
                    data = connection.recv(4096)
                    if not data:
                        break
                    queried.set()
                except TimeoutError:
                    pass
        except (EOFError, OSError):
            pass
        finally:
            if connection is not None:
                connection.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    port = listener.getsockname()[1]
    try:
        yield (
            (f"postgresql+psycopg://synthetic@127.0.0.1:{port}/synthetic?sslmode=disable&gssencmode=disable"),
            queried,
        )
    finally:
        stop.set()
        thread.join(timeout=2)
        listener.close()


@pytest.mark.parametrize("kind", ["sync", "async"])
def test_driver_protocol_read_deadline_even_when_peer_keeps_acknowledging_tcp(monkeypatch, kind):
    monkeypatch.setattr(db_safety, "IO_TIMEOUT_SECONDS", 0.15)
    with stalled_protocol_peer() as (url, queried):
        started = time.monotonic()
        if kind == "sync":
            database = Database(url)
            try:
                assert database.healthy() is False
            finally:
                database.close()
        else:

            async def check():
                with pytest.raises(Exception) as error:
                    async with checkpointer(Settings(database_url=url), "synthetic-stalled-protocol"):
                        pytest.fail("Unanswered SQL unexpectedly completed")
                assert type(error.value).__name__ == "_WaitTimeout"

            run_async(check())
        assert queried.is_set()
        assert 0.1 <= time.monotonic() - started < 2


def test_postgres_options_preserve_scope_and_override_disabled_safety():
    args = db_safety.postgres_connect_args(
        "postgresql+psycopg://synthetic@localhost/synthetic"
        "?options=-csearch_path%3Dsynthetic%20-cstatement_timeout%3D0"
    )
    assert args["options"].startswith("-csearch_path=synthetic -cstatement_timeout=0 ")
    assert args["options"].endswith("-c idle_in_transaction_session_timeout=30000")
    assert "-c statement_timeout=15000" in args["options"]
    assert args["connect_timeout"] == 5 and args["tcp_user_timeout"] == 15000


def test_sync_driver_times_out_accepted_but_unresponsive_handshake(monkeypatch):
    monkeypatch.setattr(db_safety, "CONNECT_TIMEOUT_SECONDS", 2)
    with blackhole() as (url, accepted):
        database = Database(url)
        started = time.monotonic()
        try:
            assert database.healthy() is False
            assert accepted.is_set()
            assert 1 <= time.monotonic() - started < 6
        finally:
            database.close()


def test_checkpoint_driver_times_out_accepted_but_unresponsive_handshake(monkeypatch):
    async def check():
        monkeypatch.setattr(db_safety, "CONNECT_TIMEOUT_SECONDS", 2)
        with blackhole() as (url, accepted):
            started = time.monotonic()
            # No wait_for: the real psycopg connect_timeout must terminate this.
            with pytest.raises(Exception) as error:
                async with checkpointer(Settings(database_url=url), "synthetic-handshake"):
                    pytest.fail("Handshake unexpectedly completed")
            assert type(error.value).__name__ in {"OperationalError", "ConnectionTimeout"}
            assert accepted.is_set()
            assert 1 <= time.monotonic() - started < 6

    run_async(check())


@pytest.fixture
def local_postgres(monkeypatch):
    raw = os.getenv("TEST_POSTGRES_URL")
    if not raw:
        pytest.skip("TEST_POSTGRES_URL not supplied")
    url = make_url(normalize_database_url(raw))
    if url.host not in {"127.0.0.1", "localhost", "::1"}:
        pytest.fail("Safety probe requires an explicitly local disposable PostgreSQL")
    admin = create_engine(url, connect_args={"connect_timeout": 5})
    schema = "reliability_probe_" + uuid4().hex
    with admin.begin() as connection:
        connection.execute(CreateSchema(schema))
    scoped = url.update_query_dict({"options": f"-csearch_path={schema}"})
    monkeypatch.setattr(db_safety, "STATEMENT_TIMEOUT_MS", 250)
    monkeypatch.setattr(db_safety, "LOCK_TIMEOUT_MS", 100)
    database = Database(scoped.render_as_string(hide_password=False))
    try:
        database.setup()
        yield database, scoped.render_as_string(hide_password=False)
    finally:
        database.close()
        with admin.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True))
        admin.dispose()


def test_postgres_server_cancels_long_statement_and_pool_recovers(local_postgres):
    database, _ = local_postgres
    started = time.monotonic()
    with pytest.raises(OperationalError) as error:
        with database.engine.begin() as connection:
            connection.execute(text("SELECT pg_sleep(2)"))
    assert error.value.orig.sqlstate == "57014"
    assert time.monotonic() - started < 1.5
    with database.engine.begin() as connection:
        assert connection.execute(text("SELECT 1")).scalar_one() == 1


def test_postgres_lock_wait_is_bounded_without_killing_holder(local_postgres):
    database, _ = local_postgres
    with database.engine.begin() as holder:
        holder.execute(text("SELECT pg_advisory_xact_lock(926846223)"))
        started = time.monotonic()
        with pytest.raises(OperationalError) as error:
            with database.engine.begin() as contender:
                contender.execute(text("SELECT pg_advisory_xact_lock(926846223)"))
        assert error.value.orig.sqlstate == "55P03"
        assert time.monotonic() - started < 1.5
        assert holder.execute(text("SELECT 1")).scalar_one() == 1


def test_postgres_checkpoint_timeout_releases_session_fence(local_postgres):
    async def check():
        _, url = local_postgres
        settings = Settings(database_url=url)
        with pytest.raises(Exception) as error:
            async with checkpointer(settings, "synthetic-timeout-lock") as saver:
                await saver.conn.execute("SELECT pg_sleep(2)")
        assert error.value.sqlstate == "57014"
        async with checkpointer(settings, "synthetic-timeout-lock") as saver:
            assert (await (await saver.conn.execute("SELECT 1 AS value")).fetchone())["value"] == 1

    run_async(check())


def test_postgres_absolute_lease_deadline_fences_late_writer_and_allows_recovery(local_postgres):
    database, _ = local_postgres
    run = database.create_run("synthetic-tenant", "synthetic-owner", {"research": {"question": "test"}})
    claimed = database.claim_run("worker-before-deadline")
    deadline = time.time() + 0.15
    assert database.renew_lease(run["id"], claimed["lease_token"], deadline=deadline)
    assert database.get_run(run["tenant"], run["id"])["lease_expires_at"] <= deadline
    time.sleep(0.2)
    assert not database.renew_lease(run["id"], claimed["lease_token"], deadline=deadline)
    assert not database.finish_run(run["id"], claimed["lease_token"], "completed", {"late": True})
    recovered = database.claim_run("worker-after-deadline")
    assert recovered["id"] == run["id"] and recovered["lease_token"] != claimed["lease_token"]


def test_postgres_result_expiring_during_audit_rolls_back_report_and_events(local_postgres, monkeypatch):
    database, _ = local_postgres
    run = database.create_run("synthetic-tenant", "synthetic-owner", {"research": {"question": "test"}})
    claimed = database.claim_run("synthetic-worker")
    assert database.renew_lease(run["id"], claimed["lease_token"], deadline=time.time() + 0.15)
    original = database._audit

    def slow_finish_audit(*args, **kwargs):
        result = original(*args, **kwargs)
        if args[3] == "run.finished":
            time.sleep(0.2)
        return result

    monkeypatch.setattr(database, "_audit", slow_finish_audit)
    with pytest.raises(StateConflict, match="expired before result commit"):
        database.finish_run(run["id"], claimed["lease_token"], "completed", {"late": True})
    saved = database.get_run(run["tenant"], run["id"])
    assert saved["status"] == "running" and saved["result"] is None
    assert not any(event["action"] == "run.finished" for event in database.list_audit(run["tenant"]))
    assert database.verify_audit(run["tenant"])


def test_postgres_checkpoint_closes_then_resumes_review_with_bounded_connections(local_postgres, monkeypatch):
    database, url = local_postgres
    monkeypatch.setattr(db_safety, "STATEMENT_TIMEOUT_MS", 5_000)
    permissions = ["research:run", "research:review", "financials:read", "documents:read"]
    identity = {"subject": "synthetic-owner", "tenant": "synthetic-tenant", "permissions": permissions}
    settings = Settings(
        database_url=url,
        service_secret="synthetic-runtime-secret-1234567890",
        principal_registry_json=json.dumps([identity]),
    )
    examples = Path(__file__).parents[1] / "examples"
    documents = [
        database.save_resource(
            identity["tenant"],
            "document",
            SourceDocument.model_validate(raw).model_dump(mode="json"),
            actor=identity["subject"],
        )
        for raw in json.loads((examples / "docs.json").read_text(encoding="utf-8"))
    ]
    request = {
        "identity": identity,
        "execution_policy": settings.execution_policy,
        "research": {
            "company_id": "DEMO-AI",
            "question": "合成现金流风险验证",
            "as_of": "2026-10-28",
            "dataset": json.loads((examples / "financials.json").read_text(encoding="utf-8")),
            "dcf": json.loads((examples / "dcf.json").read_text(encoding="utf-8")),
            "documents": documents,
        },
    }
    run = database.create_run(identity["tenant"], identity["subject"], request)

    async def check():
        await setup_checkpoints(settings)
        await execute_run(settings, database, database.claim_run("first-connection"))
        paused = database.get_run(run["tenant"], run["id"])
        assert paused["status"] == "waiting_review"
        revision = paused["result"]["report"]["revision"]
        database.queue_review(
            run["tenant"],
            run["id"],
            identity["subject"],
            {"decision": "approve", "expected_revision": revision},
            revision,
            owner=identity["subject"],
        )
        await execute_run(settings, database, database.claim_run("new-connection"))
        assert database.get_run(run["tenant"], run["id"])["status"] == "completed"
        assert database.verify_audit(run["tenant"])

    run_async(check())
