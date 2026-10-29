import asyncio
import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest
from langgraph.types import Command
from sqlalchemy import update

from fundamentals import worker
from fundamentals.config import Settings
from fundamentals.graph import build_graph
from fundamentals.planner import RulePlanner
from fundamentals.retrieval import SourceDocument
from fundamentals.storage import Database, StateConflict, runs
from fundamentals.tools import Principal, ToolContext

PERMISSIONS = frozenset({"research:run", "financials:read", "documents:read"})
EXAMPLES = Path(__file__).parents[1] / "examples"


@pytest.fixture
def deployment(tmp_path):
    registry = [
        {"subject": "analyst", "tenant": "team-a", "permissions": sorted(PERMISSIONS)},
        {"subject": "reviewer", "tenant": "team-a", "permissions": ["research:review"]},
    ]
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'application.db'}",
        checkpoint_path=str(tmp_path / "checkpoints.db"),
        service_secret="test-only-service-secret-not-for-production-123456",
        principal_registry_json=json.dumps(registry),
    )
    settings.validate()
    db = Database(settings.database_url, lease_seconds=5)
    db.setup()
    documents = []
    for raw in json.loads((EXAMPLES / "docs.json").read_text(encoding="utf-8")):
        payload = SourceDocument.model_validate(raw).model_dump(mode="json")
        documents.append(db.save_resource("team-a", "document", payload, actor="analyst"))
    research = {
        "company_id": "DEMO-AI",
        "question": "估值贵不贵，行业景气与现金流风险如何？",
        "as_of": "2026-10-28",
        "dataset": json.loads((EXAMPLES / "financials.json").read_text(encoding="utf-8")),
        "dcf": json.loads((EXAMPLES / "dcf.json").read_text(encoding="utf-8")),
        "documents": documents,
    }
    request = {
        "identity": {"subject": "analyst", "tenant": "team-a", "permissions": sorted(PERMISSIONS)},
        "research": research,
        "execution_policy": settings.execution_policy,
    }
    run = db.create_run("team-a", "analyst", request)
    yield settings, db, run
    db.close()


def reopen(settings, db):
    db.close()
    return Database(settings.database_url, lease_seconds=5)


async def process(settings, db):
    claimed = db.claim_run("test-worker")
    assert claimed is not None
    return await worker.execute_run(settings, db, claimed)


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_kind", ["missing", "v2"])
async def test_legacy_policy_cannot_resume_but_previous_report_remains_readable(deployment, legacy_kind):
    settings, db, run = deployment
    previous = {"report": {"status": "needs_review", "revision": 0, "conclusion": "legacy synthetic report"}}
    claimed = db.claim_run("old-worker")
    assert db.finish_run(run["id"], claimed["lease_token"], "waiting_review", previous)
    legacy = {**run["request"]}
    if legacy_kind == "missing":
        legacy.pop("execution_policy")
    else:
        legacy["execution_policy"] = {
            **settings.execution_policy,
            "workflow_version": "fundamentals-python/2",
        }
    with db.engine.begin() as conn:
        conn.execute(update(runs).where(runs.c.id == run["id"]).values(request=legacy))
    db.queue_review("team-a", run["id"], "reviewer", {"decision": "approve", "expected_revision": 0}, 0)
    with pytest.raises(ValueError, match="execution policy changed"):
        await process(settings, db)
    saved = db.get_run_for("team-a", "analyst", run["id"])
    assert saved["status"] == "failed" and saved["result"] == previous
    assert db.get_run_for("team-a", "reviewer", run["id"]) is None


@pytest.mark.asyncio
async def test_worker_draft_and_approval_resume_from_closed_disk_checkpoints(deployment):
    settings, db, run = deployment
    await worker.setup_checkpoints(settings)
    draft = await process(settings, db)
    assert db.get_run("team-a", run["id"])["status"] == "waiting_review"
    assert draft["report"]["status"] == "needs_review"
    assert draft["report"]["finance"]["status"] == "passed"
    assert Path(settings.checkpoint_path).stat().st_size > 0
    db = reopen(settings, db)
    try:
        db.queue_review(
            "team-a",
            run["id"],
            "reviewer",
            {
                "decision": "approve",
                "expected_revision": 0,
                "feedback": "已复核合成底板",
            },
            expected_revision=0,
        )
        accepted = await process(settings, db)
        assert db.get_run("team-a", run["id"])["status"] == "completed"
        assert accepted["report"]["status"] == "completed"
        assert accepted["report"]["reviewer_feedback"] == "已复核合成底板"
        assert accepted["report"]["request_hash"] == draft["report"]["request_hash"]
        assert accepted["report"]["tool_results"] == draft["report"]["tool_results"]
        assert db.verify_audit("team-a")
    finally:
        db.close()


@pytest.mark.asyncio
async def test_worker_revision_recomputes_dcf_after_restart_and_rejects_stale_review(deployment):
    settings, db, run = deployment
    await worker.setup_checkpoints(settings)
    draft = await process(settings, db)
    before = draft["report"]["finance"]["valuation"]["value_per_share"]
    dcf = {**run["request"]["research"]["dcf"], "discount_rate": "0.12"}
    db.queue_review(
        "team-a",
        run["id"],
        "reviewer",
        {
            "decision": "revise",
            "expected_revision": 0,
            "feedback": "提高折现率并检查现金流",
            "dcf": dcf,
        },
        expected_revision=0,
    )
    db = reopen(settings, db)
    try:
        revised = await process(settings, db)
        assert revised["report"]["revision"] == 1
        assert revised["report"]["finance"]["valuation"]["value_per_share"] != before
        assert db.get_run("team-a", run["id"])["status"] == "waiting_review"
        with pytest.raises(StateConflict):
            db.queue_review(
                "team-a",
                run["id"],
                "reviewer",
                {"decision": "approve", "expected_revision": 0},
                expected_revision=0,
            )
        db.queue_review(
            "team-a",
            run["id"],
            "reviewer",
            {"decision": "approve", "expected_revision": 1},
            expected_revision=1,
        )
        db = reopen(settings, db)
        accepted = await process(settings, db)
        assert accepted["report"]["revision"] == 1 and accepted["report"]["status"] == "completed"
        assert db.verify_audit("team-a")
    finally:
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("delegated", [True, False])
async def test_live_or_original_execution_permission_missing_prevents_queued_work(
    deployment, monkeypatch, delegated
):
    settings, db, run = deployment
    await worker.setup_checkpoints(settings)
    claimed = db.claim_run("test-worker")
    if delegated:
        registry = json.loads(settings.principal_registry_json)
        registry[0]["permissions"].remove("research:run")
        settings = replace(settings, principal_registry_json=json.dumps(registry))
    else:
        claimed["request"]["identity"]["permissions"].remove("research:run")

    def should_not_build(*_args, **_kwargs):
        pytest.fail("Revoked authority reached graph construction")

    monkeypatch.setattr(worker, "build_graph", should_not_build)
    with pytest.raises(PermissionError, match="execution permission"):
        await worker.execute_run(settings, db, claimed)
    assert db.get_run("team-a", run["id"])["status"] == "failed"
    assert not any(event["action"] == "tool.event" for event in db.list_audit("team-a"))
    with sqlite3.connect(settings.checkpoint_path) as connection:
        assert (
            connection.execute(
                "SELECT count(*) FROM checkpoints WHERE thread_id=?", (worker.checkpoint_thread_id(run),)
            ).fetchone()[0]
            == 0
        )


@pytest.mark.asyncio
async def test_reviewer_revocation_cannot_approve_after_pause(deployment):
    settings, db, run = deployment
    await worker.setup_checkpoints(settings)
    draft = await process(settings, db)
    db.queue_review(
        "team-a", run["id"], "reviewer", {"decision": "approve", "expected_revision": 0}, expected_revision=0
    )
    registry = json.loads(settings.principal_registry_json)
    registry[1]["permissions"] = []
    revoked = replace(settings, principal_registry_json=json.dumps(registry))
    claimed = db.claim_run("test-worker")
    with pytest.raises(ValueError, match="Reviewer authority revoked"):
        await worker.execute_run(revoked, db, claimed)
    failed = db.get_run("team-a", run["id"])
    assert failed["status"] == "failed" and failed["result"] == draft


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "decision,expected_status,expected_revision",
    [("revise", "waiting_review", 1), ("approve", "completed", 0)],
)
async def test_checkpoint_ahead_of_task_row_does_not_replay_stale_review(
    deployment, decision, expected_status, expected_revision
):
    settings, db, run = deployment
    await worker.setup_checkpoints(settings)
    await process(settings, db)
    review = {"decision": decision, "expected_revision": 0, "feedback": "这条反馈只能消费一次"}
    db.queue_review("team-a", run["id"], "reviewer", review, expected_revision=0)
    manual = db.claim_run("interrupted-worker")
    principal = Principal("analyst", "team-a", PERMISSIONS | {"research:review"})
    context = ToolContext("team-a", run["id"], resources={"request": run["request"]["research"]})
    async with worker.checkpointer(settings, run["id"]) as saver:
        graph = build_graph(saver, principal=principal, context=context, planner=RulePlanner())
        config = {"configurable": {"thread_id": worker.checkpoint_thread_id(run)}, "recursion_limit": 70}
        result = await graph.ainvoke(Command(resume=review), config, durability="sync")
        assert result["revision"] == expected_revision
    # The graph checkpoint committed, but the old request died before updating
    # the task row. Its prior revision-bound review envelope is still present.
    with db.engine.begin() as connection:
        connection.execute(update(runs).where(runs.c.id == run["id"]).values(lease_expires_at=0))
    db = reopen(settings, db)
    try:
        recovered = await process(settings, db)
        stored = db.get_run("team-a", run["id"])
        assert stored["status"] == expected_status
        assert recovered["report"]["revision"] == expected_revision
        assert len([item for item in recovered["trace"] if item["step"] == "human_review"]) == (
            1 if decision == "revise" else 0
        )
        assert not db.finish_run(run["id"], manual["lease_token"], "completed", {"forged": True})
    finally:
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["exception", "rejected"])
async def test_heartbeat_failure_cancels_active_graph_and_prevents_later_tools(
    deployment, monkeypatch, caplog, failure
):
    settings, db, run = deployment
    await worker.setup_checkpoints(settings)
    started, cancelled = asyncio.Event(), asyncio.Event()

    class SlowPlanner:
        mode = "failure-injection"

        async def choose(self, **_kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

    original_renewal = db.renew_lease

    def failed_renewal(*args, **kwargs):
        if not started.is_set():
            return original_renewal(*args, **kwargs)
        if failure == "exception":
            raise OSError("do-not-log-connection-password")
        return False

    monkeypatch.setattr(db, "renew_lease", failed_renewal)
    claimed = db.claim_run("test-worker")
    with pytest.raises(StateConflict, match="Execution lease lost"):
        await asyncio.wait_for(worker.execute_run(settings, db, claimed, planner=SlowPlanner()), timeout=5)
    assert started.is_set() and cancelled.is_set()
    assert db.get_run("team-a", run["id"])["status"] == "failed"
    assert "do-not-log-connection-password" not in caplog.text
    tool_events = [event["payload"] for event in db.list_audit("team-a") if event["action"] == "tool.event"]
    assert not any(event["tool"] in {"retrieve_documents", "assess_evidence"} for event in tool_events)


@pytest.mark.asyncio
async def test_preparation_stall_has_absolute_deadline_and_cannot_renew_forever(deployment, monkeypatch):
    import time
    from contextlib import asynccontextmanager

    settings, db, run = deployment
    entered, closed = asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def stalled_checkpointer(*args):
        entered.set()
        try:
            await asyncio.Event().wait()
            yield None
        finally:
            closed.set()

    monkeypatch.setattr(worker, "checkpointer", stalled_checkpointer)
    claimed = db.claim_run("synthetic-stall-worker")
    started = time.time()
    # Accelerate only the injected lifecycle deadline, without weakening the
    # production Settings validation (minimum 30 seconds).
    with pytest.raises(TimeoutError, match="absolute deadline"):
        await asyncio.wait_for(
            worker.execute_run(replace(settings, run_timeout_seconds=0.2), db, claimed), timeout=2
        )
    assert entered.is_set() and closed.is_set()
    saved = db.get_run("team-a", run["id"])
    assert saved["lease_expires_at"] <= started + 0.3
    assert not db.finish_run(run["id"], claimed["lease_token"], "completed", {"late": True})
    recovered = db.claim_run("recovery-worker")
    assert recovered and recovered["lease_token"] != claimed["lease_token"]


@pytest.mark.asyncio
async def test_timed_out_heartbeat_makes_worker_unhealthy_and_does_not_claim_again(deployment, monkeypatch):
    import threading
    from unittest.mock import AsyncMock

    settings, db, run = deployment
    release = threading.Event()
    started = threading.Event()
    original = db.renew_lease

    def stalled_renewal(*args, **kwargs):
        started.set()
        release.wait(3)
        return original(*args, **kwargs)

    monkeypatch.setattr(db, "renew_lease", stalled_renewal)
    monkeypatch.setattr(worker, "HEARTBEAT_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(worker, "setup_checkpoints", AsyncMock())
    ready = asyncio.Event()
    try:
        with pytest.raises(worker.WorkerUnhealthy, match="Lease renewal"):
            await asyncio.wait_for(worker.run_worker(settings, database=db, ready=ready), timeout=2)
        assert started.is_set()
        assert not ready.is_set()
    finally:
        release.set()
        # Await a thread-pool barrier before closing this fixture's database.
        await asyncio.to_thread(lambda: None)


@pytest.mark.asyncio
async def test_uncooperative_graph_cancellation_is_bounded_and_explicitly_unhealthy(monkeypatch):
    release = asyncio.Event()
    cancelled = asyncio.Event()

    class StubbornGraph:
        async def ainvoke(self, *args, **kwargs):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()

    # Exercise the cancellation helper directly so the test never waits for
    # the graph's production 240-second deadline.
    task = asyncio.create_task(StubbornGraph().ainvoke())
    await asyncio.sleep(0)
    try:
        with pytest.raises(worker.WorkerUnhealthy, match="cancellation"):
            await worker._cancel_tasks((task,), grace=0.03)
        assert cancelled.is_set() and not task.done()
    finally:
        release.set()
        await task


def test_unhealthy_standalone_cli_exits_even_if_executor_thread_is_stuck():
    import subprocess
    import sys

    script = """
import asyncio,threading
from fundamentals import worker
worker.RUN_CANCEL_GRACE_SECONDS=0.2
started=threading.Event()
def stuck():
    started.set()
    threading.Event().wait()
async def broken_main():
    asyncio.create_task(asyncio.to_thread(stuck))
    while not started.is_set():
        await asyncio.sleep(0.001)
    raise worker.WorkerUnhealthy('synthetic SQL thread stall')
worker.main=broken_main
worker.run_cli()
"""
    child = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        output, _ = child.communicate(timeout=10)
        assert child.returncode == 70
        assert output == b""
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=2)
