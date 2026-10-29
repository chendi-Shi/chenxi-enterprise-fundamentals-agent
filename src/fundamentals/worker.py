"""Durable queue consumer; same PostgreSQL session owns graph lock and checkpoints."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

from langgraph.types import Command

from .assessor import GatewayAssessor, RuleAssessor
from .config import Settings
from .db_safety import (
    HEARTBEAT_TIMEOUT_SECONDS,
    OPERATION_TIMEOUT_SECONDS,
    BoundedAsyncConnection,
    postgres_connect_args,
)
from .governance import model_attempt_scope
from .graph import build_graph
from .planner import GatewayPlanner, RulePlanner
from .security import resolve_principal, runtime_principal
from .storage import (
    SCHEMA_LOCK_KEY,
    SCHEMA_LOCK_TIMEOUT_MS,
    Database,
    StateConflict,
    checkpoint_scope,
    postgres_connection_string,
)
from .tools import Principal, ToolContext

log = logging.getLogger("fundamentals.worker")
TASK_CANCEL_GRACE_SECONDS = 5
RUN_CANCEL_GRACE_SECONDS = 10


class WorkerUnhealthy(RuntimeError):
    """An uncertain execution must stop the consumer, not admit more work."""


def _consume_task_exception(task):
    if not task.cancelled():
        task.exception()


async def _cancel_tasks(tasks, *, grace=TASK_CANCEL_GRACE_SECONDS):
    pending = {task for task in tasks if not task.done()}
    for task in pending:
        task.cancel()
    if pending:
        _, pending = await asyncio.wait(pending, timeout=grace)
    for task in tasks:
        if task in pending:
            task.add_done_callback(_consume_task_exception)
        elif not task.cancelled():
            task.exception()
    if pending:
        # Do not block health reporting on a coroutine which ignores cancellation.
        # The supervisor must terminate this unhealthy process and its threads.
        raise WorkerUnhealthy("Execution cancellation did not finish within its deadline")


async def _db_call(function, *args, timeout=OPERATION_TIMEOUT_SECONDS, **kwargs):
    task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if not done:
            # Thread cancellation only stops awaiting. Driver/server deadlines
            # remain in force; fail the worker rather than accumulate threads.
            raise WorkerUnhealthy("Database operation exceeded its safety deadline")
        return task.result()
    finally:
        if not task.done():
            task.cancel()
        task.add_done_callback(_consume_task_exception)


def checkpoint_thread_id(run: dict) -> str:
    return "research:v2:" + checkpoint_scope(run["tenant"], run["actor"], run["id"])


@asynccontextmanager
async def checkpointer(settings: Settings, run_id: str):
    if settings.database_url.startswith("postgresql"):
        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
        from psycopg.rows import dict_row

        dsn = postgres_connection_string(settings.database_url)
        conn = await BoundedAsyncConnection.connect(
            dsn,
            autocommit=True,
            prepare_threshold=0,
            row_factory=dict_row,
            **postgres_connect_args(settings.database_url),
        )
        try:
            key = int.from_bytes(hashlib.sha256(run_id.encode()).digest()[:8], "big", signed=True)
            cursor = await conn.execute("SELECT pg_try_advisory_lock(%s) AS locked", (key,))
            if not (await cursor.fetchone())["locked"]:
                raise StateConflict("Another process owns this graph")
            yield AsyncPostgresSaver(conn)
        finally:
            # This dedicated session is never pooled. Closing libpq releases its
            # run lock without another network round trip on a failed peer.
            await conn.close()
    else:
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

        Path(settings.checkpoint_path).parent.mkdir(parents=True, exist_ok=True)
        async with AsyncSqliteSaver.from_conn_string(settings.checkpoint_path) as saver:
            yield saver


async def setup_checkpoints(settings: Settings):
    if settings.database_url.startswith("postgresql"):
        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
        from psycopg.rows import dict_row

        # Saver migrations include CREATE INDEX CONCURRENTLY, so they require
        # autocommit and a session lock instead of a surrounding transaction.
        conn = await BoundedAsyncConnection.connect(
            postgres_connection_string(settings.database_url),
            autocommit=True,
            prepare_threshold=0,
            row_factory=dict_row,
            **postgres_connect_args(settings.database_url, migration=True),
        )
        conn.io_timeout_seconds = 130
        try:
            deadline = asyncio.get_running_loop().time() + SCHEMA_LOCK_TIMEOUT_MS / 1000
            while True:
                cursor = await conn.execute("SELECT pg_try_advisory_lock(%s) AS locked", (SCHEMA_LOCK_KEY,))
                if (await cursor.fetchone())["locked"]:
                    break
                if asyncio.get_running_loop().time() >= deadline:
                    raise TimeoutError("Schema initialization lock wait exceeded 120 seconds")
                # No open transaction while waiting: concurrent index creation
                # must not wait for an initializer which is waiting for us.
                await asyncio.sleep(0.1)
            await AsyncPostgresSaver(conn).setup()
        finally:
            await conn.close()
    else:
        async with checkpointer(settings, "schema-migration") as saver:
            await saver.setup()


async def _invoke_with_lease(graph, graph_input, config, lease_lost: asyncio.Event):
    """Stop the graph promptly when ownership cannot be renewed.

    Cancelling awaits cannot undo an already-started external request or thread.
    Checkpoint writes still use the session holding the PostgreSQL run lock.
    """
    operation = asyncio.create_task(graph.ainvoke(graph_input, config, durability="sync"))
    loss = asyncio.create_task(lease_lost.wait())
    try:
        finished, _ = await asyncio.wait({operation, loss}, timeout=240, return_when=asyncio.FIRST_COMPLETED)
        if loss in finished or lease_lost.is_set():
            raise StateConflict("Execution lease lost")
        if operation not in finished:
            raise TimeoutError("Graph execution deadline exceeded")
        return await operation
    finally:
        await _cancel_tasks((operation, loss))


async def _execute_run_body(settings, db, run, lease_lost, planner, assessor, deadline):
    token = run["lease_token"]
    if run["request"].get("execution_policy") != settings.execution_policy:
        raise ValueError("Model execution policy changed; submit a new scoped research request")
    submitted = run["request"]["identity"]
    current = resolve_principal(settings.principal_registry_json, submitted["subject"])
    current = await _db_call(runtime_principal, current, db)
    await _db_call(db.assert_execution_allowed, run["tenant"], run["actor"], submitted["permissions"])
    if (
        current.tenant != run["tenant"]
        or submitted["tenant"] != run["tenant"]
        or submitted["subject"] != run["actor"]
    ):
        raise ValueError("Identity scope changed")
    permissions = set(current.permissions) & set(submitted["permissions"])
    if "research:run" not in permissions:
        raise PermissionError("Research execution permission revoked or was not delegated")
    # Reviewer authority is independently re-checked after a pause/restart.
    if run.get("resume_payload"):
        reviewer = resolve_principal(settings.principal_registry_json, run["reviewer"])
        reviewer = await _db_call(runtime_principal, reviewer, db)
        if reviewer.tenant != run["tenant"] or "research:review" not in reviewer.permissions:
            raise ValueError("Reviewer authority revoked")
        permissions.add("research:review")
    principal = Principal(subject=current.subject, tenant=current.tenant, permissions=frozenset(permissions))

    async def audit(event):
        if lease_lost.is_set():
            raise StateConflict("Execution lease lost")
        await _db_call(db.assert_execution_allowed, run["tenant"], current.subject, submitted["permissions"])
        await _db_call(db.audit, run["tenant"], current.subject, "tool.event", run["id"], event)

    context = ToolContext(
        tenant=run["tenant"],
        request_id=run["id"],
        resources={"request": run["request"]["research"]},
        audit=audit,
    )
    if planner is None:
        planner = (
            GatewayPlanner(settings.model_base_url, settings.model_api_key, settings.model_name, timeout=15)
            if settings.model_configured
            else RulePlanner()
        )
    if assessor is None:
        assessor = (
            GatewayAssessor(settings.model_base_url, settings.model_api_key, settings.model_name, timeout=20)
            if settings.model_configured
            else RuleAssessor()
        )
    async with checkpointer(settings, run["id"]) as saver:
        graph = build_graph(saver, principal=principal, context=context, planner=planner, assessor=assessor)
        config = {"configurable": {"thread_id": checkpoint_thread_id(run)}, "recursion_limit": 70}
        snapshot = await asyncio.wait_for(graph.aget_state(config), timeout=30)
        if lease_lost.is_set():
            raise StateConflict("Execution lease lost")
        pending = any(getattr(task, "interrupts", ()) for task in snapshot.tasks)
        envelope = run.get("resume_payload") or {}
        review = envelope.get("review", envelope)
        expected = envelope.get("expected_revision", review.get("expected_revision"))
        if pending and review and snapshot.values.get("revision", 0) == expected:
            graph_input = Command(resume=review)
        elif snapshot.values:
            graph_input = None
        else:
            graph_input = {}
        with model_attempt_scope(
            db,
            run["tenant"],
            current.subject,
            submitted["permissions"],
            run_id=run["id"],
            lease_token=token,
            deadline=deadline,
        ):
            await _invoke_with_lease(graph, graph_input, config, lease_lost)
        saved = await asyncio.wait_for(graph.aget_state(config), timeout=30)
        state = saved.values
        waiting = any(getattr(task, "interrupts", ()) for task in saved.tasks)
        status = "waiting_review" if waiting else state.get("outcome", "completed")
        if status not in {"waiting_review", "completed", "rejected", "blocked"}:
            status = "blocked"
        result = {
            "report": state.get("report", {}),
            "revision": state.get("revision", 0),
            "trace": state.get("trace", []),
        }
        if lease_lost.is_set() or not await _db_call(db.finish_run, run["id"], token, status, result):
            raise StateConflict("Execution lease lost")
        return result


async def execute_run(settings: Settings, db: Database, run: dict, planner=None, assessor=None):
    """Bound preparation, graph, persistence and session cleanup as one execution."""
    token = run["lease_token"]
    lease_lost = asyncio.Event()
    deadline = time.time() + settings.run_timeout_seconds

    async def heartbeat():
        first = True
        while True:
            # First renewal shortens the initially claimed lease to the absolute
            # deadline. The body independently checks authority before any work.
            if time.time() >= deadline:
                raise TimeoutError("Research execution absolute deadline exceeded")
            async with asyncio.timeout(HEARTBEAT_TIMEOUT_SECONDS):
                if not first:
                    await _db_call(
                        db.assert_execution_allowed,
                        run["tenant"],
                        run["actor"],
                        run["request"].get("identity", {}).get("permissions"),
                        timeout=HEARTBEAT_TIMEOUT_SECONDS,
                    )
                    if run.get("resume_payload") and run.get("reviewer"):
                        permissions = await _db_call(
                            db.effective_permissions,
                            run["tenant"],
                            run["reviewer"],
                            {"research:review"},
                            timeout=HEARTBEAT_TIMEOUT_SECONDS,
                        )
                        if "research:review" not in permissions:
                            raise PermissionError("Reviewer authority revoked")
                renewed = await _db_call(
                    db.renew_lease,
                    run["id"],
                    token,
                    deadline=deadline,
                    timeout=HEARTBEAT_TIMEOUT_SECONDS,
                )
            if not renewed:
                raise StateConflict("Execution lease lost")
            first = False
            await asyncio.sleep(min(2, max(1, db.lease_seconds // 3)))

    beat = asyncio.create_task(heartbeat())
    operation = asyncio.create_task(
        _execute_run_body(settings, db, run, lease_lost, planner, assessor, deadline)
    )
    try:
        done, _ = await asyncio.wait(
            {beat, operation}, timeout=settings.run_timeout_seconds, return_when=asyncio.FIRST_COMPLETED
        )
        if operation in done:
            # A successful fenced commit can race the final heartbeat, whose
            # UPDATE then correctly finds no running lease.
            return operation.result()
        if beat in done:
            lease_lost.set()
            try:
                beat.result()
            except (WorkerUnhealthy, TimeoutError) as exc:
                # A heartbeat timed out while a SQL thread may still be running.
                raise WorkerUnhealthy("Lease renewal exceeded its safety deadline") from exc
            except Exception as exc:
                raise StateConflict("Execution lease lost") from exc
        if operation not in done:
            lease_lost.set()
            raise TimeoutError("Research execution absolute deadline exceeded")
    except Exception as exc:
        lease_lost.set()
        await _cancel_tasks((operation, beat), grace=RUN_CANCEL_GRACE_SECONDS)
        if not isinstance(exc, WorkerUnhealthy):
            # No blind re-execution and no refund. A failed write may leave an
            # expired lease for fenced recovery; never wait forever to record it.
            try:
                await _db_call(
                    db.finish_run,
                    run["id"],
                    token,
                    "failed",
                    run.get("result"),
                    f"执行未完成：{type(exc).__name__}。已保存检查点，可修复后恢复。",
                )
            except WorkerUnhealthy:
                raise
            except Exception as persistence_error:
                log.warning(
                    "failure_persistence_failed id=%s category=%s",
                    run["id"],
                    type(persistence_error).__name__,
                )
        log.error("run_failed id=%s category=%s", run["id"], type(exc).__name__)
        raise
    finally:
        lease_lost.set()
        await _cancel_tasks((operation, beat), grace=RUN_CANCEL_GRACE_SECONDS)


async def run_worker(
    settings: Settings,
    *,
    database: Database | None = None,
    ready: asyncio.Event | None = None,
    wakeup: asyncio.Event | None = None,
    idle_seconds: float = 1,
):
    """Consume the durable queue; borrowed API databases remain API-owned.

    Inline preview uses an event plus a thirty-minute recovery scan so an empty
    queue does not continuously wake a scale-to-zero PostgreSQL database.
    """
    if idle_seconds <= 0:
        raise ValueError("Worker idle interval must be positive")
    if type(settings.worker_concurrency) is not int or not 1 <= settings.worker_concurrency <= 2:
        raise ValueError("WORKER_CONCURRENCY must be 1 or 2")
    db = database or Database(settings.database_url)
    consumers = []
    try:
        if database is None:
            await _db_call(db.setup, timeout=SCHEMA_LOCK_TIMEOUT_MS / 1000 + 30)
        await setup_checkpoints(settings)
        if ready is not None:
            ready.set()

        async def consume():
            while True:
                # Clear before scan so concurrent submissions cannot be lost.
                if wakeup is not None:
                    wakeup.clear()
                run = await _db_call(db.claim_run, "python-inline-worker" if wakeup else "python-worker")
                if run is None:
                    if wakeup is None:
                        await asyncio.sleep(idle_seconds)
                    else:
                        try:
                            await asyncio.wait_for(wakeup.wait(), timeout=idle_seconds)
                        except TimeoutError:
                            pass
                    continue
                try:
                    await execute_run(settings, db, run)
                except WorkerUnhealthy:
                    raise
                except Exception:
                    # Task failures are durable; consumer/setup failures escape.
                    pass
                finally:
                    if wakeup is not None:
                        wakeup.set()  # A released slot may admit queued work.

        consumers = [asyncio.create_task(consume()) for _ in range(settings.worker_concurrency)]
        await asyncio.gather(*consumers)
    finally:
        if ready is not None:
            ready.clear()
        try:
            await _cancel_tasks(consumers, grace=RUN_CANCEL_GRACE_SECONDS)
        finally:
            if database is None:
                db.close()


async def main(settings: Settings | None = None):
    settings = settings or Settings.from_env()
    if settings.inline_worker:
        raise ValueError("INLINE_WORKER=true belongs to the API; do not start a separate worker")
    await run_worker(settings)


def run_cli():
    """An unhealthy standalone process must not wait indefinitely for threads."""
    import os
    import threading

    async def supervised():
        try:
            await main()
        except WorkerUnhealthy:
            # asyncio.run waits for its executor at shutdown. A cancelled
            # to_thread operation can outlive the coroutine; allow cleanup,
            # then let the service manager restart the whole failed process.
            watchdog = threading.Timer(RUN_CANCEL_GRACE_SECONDS, lambda: os._exit(70))
            watchdog.daemon = True
            watchdog.start()
            raise

    asyncio.run(supervised())


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run_cli()
