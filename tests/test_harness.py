import asyncio
import copy
import json
from dataclasses import replace

import pytest
from pydantic import BaseModel

from fundamentals.harness import (
    ExecutionHarness,
    HarnessPolicy,
    HarnessRejected,
    verify_summary,
)
from fundamentals.harness_eval import CASE_IDS, _case, _fixture, evaluate_harness
from fundamentals.tools import ToolCall, ToolRegistry, ToolSpec


@pytest.mark.parametrize("case_id", CASE_IDS)
async def test_fixed_harness_acceptance_cases(case_id):
    evidence = await _case(case_id)
    assert evidence["checks"]
    assert evidence["harness"]["verified"]


async def test_evaluator_accounts_for_every_case_and_is_explicitly_not_live_model_quality():
    result = await evaluate_harness()
    assert result["passed"] and result["totals"] == {"cases": 17, "passed": 17, "failed": 0}
    assert result["real_model_calls"] == 0
    assert result["mode"] == "offline_scripted" and result["data_basis"] == "synthetic_only"
    assert set(result["source_sha256"]) == {
        "harness.py",
        "tools.py",
        "harness_eval.py",
        "storage.py",
        "governance.py",
    }


async def test_budget_survives_checkpoint_and_does_not_reset_per_revision():
    policy = HarnessPolicy(max_actions=2, max_tool_attempts=2)
    harness, principal, context, counts, _ = _fixture(policy=policy)
    first = await harness.execute("read", {}, principal, context, call_id="r0-read")
    assert first.status == "success"
    harness = ExecutionHarness(
        harness.registry, principal, context, state=harness.export_state(), policy=policy
    )
    second = await harness.execute("read", {}, principal, context, call_id="r1-read")
    assert second.status == "success"
    harness = ExecutionHarness(
        harness.registry, principal, context, state=harness.export_state(), policy=policy
    )
    third = await harness.execute("read", {}, principal, context, call_id="r2-read")
    assert third.error_code == "HARNESS_ACTION_BUDGET_EXCEEDED" and counts["read"] == 2
    assert harness.summary()["tool_attempts"] == 2


async def test_resume_excludes_human_pause_but_preserves_used_execution_time(monkeypatch):
    import fundamentals.harness as module

    now = [10.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])
    harness, principal, context, _, _ = _fixture()
    now[0] += 2
    checkpoint = harness.export_state()
    assert checkpoint["elapsed_ms"] == 2000
    now[0] += 24 * 3600
    resumed = ExecutionHarness(harness.registry, principal, context, state=checkpoint)
    assert resumed.summary()["elapsed_ms"] == 2000


async def test_replay_is_rechecked_against_live_audit_authority():
    harness, principal, context, counts, _ = _fixture()
    await harness.execute("read", {}, principal, context, call_id="once")
    checkpoint = harness.export_state()

    async def revoked(event):
        raise PermissionError("synthetic revocation")

    context = replace(context, audit=revoked)
    harness = ExecutionHarness(harness.registry, principal, context, state=checkpoint)
    result = await harness.execute("read", {}, principal, context, call_id="once")
    assert result.error_code == "HARNESS_REPLAY_AUTHORITY_FAILED" and counts["read"] == 1


async def test_optional_tool_timeout_can_be_observed_then_valid_alternative_succeeds():
    class Empty(BaseModel):
        pass

    async def slow(args, principal, context):
        await asyncio.sleep(1)

    async def alternative(args, principal, context):
        return {"verified": True}

    _original, principal, context, _, _ = _fixture()
    registry = ToolRegistry(
        [
            ToolSpec("slow", slow, "research:read", Empty, timeout_seconds=0.01, max_attempts=1),
            ToolSpec("alternative", alternative, "research:read", Empty),
        ],
        require_audit=True,
    )
    harness = ExecutionHarness(registry, principal, context)
    result = await harness.execute("slow", {}, principal, context, call_id="try-source-1")
    assert result.status == "timeout" and not harness.summary()["blocked"]
    result = await harness.execute("alternative", {}, principal, context, call_id="try-source-2")
    assert result.status == "success" and harness.summary()["verified"]


async def test_parallel_attempt_admission_never_exceeds_remaining_budget():
    harness, principal, context, counts, _ = _fixture(policy=HarnessPolicy(max_tool_attempts=1))
    batch = await harness.execute_batch(
        [
            ToolCall(id="a", name="read", required=False),
            ToolCall(id="b", name="read", required=False),
        ],
        principal,
        context,
    )
    assert batch.core_blocked and batch.status == "blocked"
    assert counts.get("read", 0) <= 1
    assert harness.summary()["tool_attempts"] == 1
    assert verify_summary(harness.summary())


async def test_changed_dependencies_cannot_replay_same_action_id():
    harness, principal, context, counts, _ = _fixture()
    result = await harness.execute("read", {}, principal, context, call_id="source")
    changed = replace(context, dependencies={"upstream": result})
    result = await harness.execute("read", {}, principal, changed, call_id="source")
    assert result.error_code == "HARNESS_ACTION_CONFLICT" and counts["read"] == 1


async def test_changed_snapshot_in_trusted_handler_is_detected_before_success_commit():
    class Empty(BaseModel):
        pass

    async def broken_handler(args, principal, context):
        context.resources["request"]["synthetic"] = False
        return {"must_not_commit": True}

    _, principal, context, _, _ = _fixture()
    registry = ToolRegistry([ToolSpec("broken", broken_handler, "research:read", Empty)], require_audit=True)
    harness = ExecutionHarness(registry, principal, context)
    result = await harness.execute("broken", {}, principal, context, call_id="broken")
    assert result.error_code == "HARNESS_SCOPE_OR_ADMISSION_CHANGED"


async def test_checkpoint_counters_and_public_status_cannot_be_changed_without_detection():
    harness, principal, context, _, _ = _fixture()
    await harness.execute("read", {}, principal, context, call_id="first")
    checkpoint = harness.export_state()
    checkpoint["tool_attempts"] = 0
    with pytest.raises(HarnessRejected):
        ExecutionHarness(harness.registry, principal, context, state=checkpoint)
    report = harness.summary()
    changed = copy.deepcopy(report)
    changed["receipts"][0]["error_code"] = "FAKE"
    assert not verify_summary(changed) and verify_summary(report)


@pytest.mark.parametrize("maximum", [1024, 1500, 2000, 2500, 3000])
async def test_checkpoint_limit_always_exports_a_restorable_fail_closed_journal(maximum):
    policy = HarnessPolicy(max_checkpoint_bytes=maximum)
    harness, principal, context, counts, _ = _fixture(policy=policy)
    for index in range(8):
        result = await harness.execute("read", {}, principal, context, call_id=f"action-{index}")
        checkpoint = harness.export_state()
        assert (
            len(json.dumps(checkpoint, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())
            <= maximum
        )
        restored = ExecutionHarness(harness.registry, principal, context, state=checkpoint, policy=policy)
        assert restored.summary()["tool_attempts"] == counts.get("read", 0)
        if result.error_code == "HARNESS_CHECKPOINT_LIMIT_EXCEEDED":
            assert restored.summary()["blocked"]
            break
    else:
        pytest.fail("fixture did not exercise its checkpoint limit")


async def test_parallel_checkpoint_reservations_preserve_all_charged_attempts():
    policy = HarnessPolicy(max_checkpoint_bytes=2500)
    harness, principal, context, counts, _ = _fixture(policy=policy)
    result = await harness.execute_batch(
        [ToolCall(id=f"parallel-{index}", name="read", required=False) for index in range(4)],
        principal,
        context,
    )
    assert result.core_blocked
    checkpoint = harness.export_state()
    restored = ExecutionHarness(harness.registry, principal, context, state=checkpoint, policy=policy)
    assert restored.summary()["tool_attempts"] == counts.get("read", 0)
    assert restored.summary()["verified"]


async def test_oversized_tool_result_becomes_restorable_denial_without_losing_its_attempt():
    class Empty(BaseModel):
        pass

    async def large(args, principal, context):
        return {"synthetic": "x" * 3000}

    _, principal, context, _, _ = _fixture()
    registry = ToolRegistry([ToolSpec("large", large, "research:read", Empty)], require_audit=True)
    policy = HarnessPolicy(max_checkpoint_bytes=2500)
    harness = ExecutionHarness(registry, principal, context, policy=policy)
    result = await harness.execute("large", {}, principal, context, call_id="large")
    assert result.error_code == "HARNESS_CHECKPOINT_LIMIT_EXCEEDED"
    restored = ExecutionHarness(registry, principal, context, state=harness.export_state(), policy=policy)
    assert restored.summary()["tool_attempts"] == 1 and restored.summary()["actions"] == 1


async def test_new_runtime_version_changes_canonical_work_not_saved_request_or_idempotency(
    tmp_path, monkeypatch
):
    import fundamentals.harness as module
    from fundamentals.storage import Database, canonical_work_key

    db = Database(f"sqlite:///{tmp_path / 'runtime-version.db'}")
    db.setup()
    request = {
        "research": {"synthetic": True},
        "execution_policy": {"workflow_version": "fundamentals-python/4"},
    }
    original = copy.deepcopy(request)
    try:
        monkeypatch.setattr(module, "AGENT_RUNTIME_VERSION", "prior-runtime")
        old_key = canonical_work_key("team", "alice", request)
        old_run = db.create_run("team", "alice", request, "stable-client-key")
        monkeypatch.setattr(module, "AGENT_RUNTIME_VERSION", "react-harness/1")
        assert old_key != canonical_work_key("team", "alice", request)
        assert db.create_run("team", "alice", request, "stable-client-key")["id"] == old_run["id"]
        fresh = db.create_run("team", "alice", request, "new-client-key")
        assert fresh["id"] != old_run["id"]
        assert request == original and db.get_run("team", old_run["id"])["request"] == original
    finally:
        db.close()
