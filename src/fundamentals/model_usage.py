"""Request-local provider usage observations, never token or invoice estimates.

The collector travels with ContextVars through asyncio.to_thread. It is sealed
when a graph node finishes: a late response from a timed-out thread cannot mutate
another request or silently alter an already checkpointed report. A process crash
before a checkpoint can still lose observations; this is not a billing ledger.
"""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

_MAX_TOKENS = 100_000_000
_FIELDS = ("prompt_tokens", "completion_tokens", "total_tokens")
_CURRENT: ContextVar[UsageCollector | None] = ContextVar("model_usage_collector", default=None)


def validated_usage(envelope: Any) -> tuple[dict[str, int] | None, str]:
    """Only accept provider counters; booleans/coercions/negative totals fail."""
    if not isinstance(envelope, dict) or envelope.get("usage") is None:
        return None, "missing"
    usage = envelope["usage"]
    if not isinstance(usage, dict):
        return None, "invalid"
    if any(type(usage.get(key)) is not int or not 0 <= usage[key] <= _MAX_TOKENS for key in _FIELDS):
        return None, "invalid"
    if usage["prompt_tokens"] + usage["completion_tokens"] != usage["total_tokens"]:
        return None, "invalid"
    return {key: usage[key] for key in _FIELDS}, "reported"


class UsageCollector:
    def __init__(self, revision: int = 0):
        self.revision = revision
        self._lock = threading.Lock()
        self._events: dict[str, dict[str, Any]] = {}
        self._sealed = False

    def start(self, component: str, endpoint: str, model: str) -> str | None:
        with self._lock:
            if self._sealed:
                return None
            identifier = uuid4().hex
            self._events[identifier] = {
                "id": identifier,
                "revision": self.revision,
                "component": component,
                "provider": urlsplit(endpoint).hostname or "configured_gateway",
                "model": model[:160],
                "outcome": "incomplete",
                "usage_status": "missing",
                "tokens": None,
            }
            return identifier

    def update(self, identifier: str | None, **values: Any) -> None:
        with self._lock:
            if not self._sealed and identifier in self._events:
                self._events[identifier].update(values)

    def seal(self) -> list[dict[str, Any]]:
        with self._lock:
            self._sealed = True
            return json.loads(json.dumps(list(self._events.values()), allow_nan=False))


class ModelAttempt:
    """Optional instrumentation. It cannot change adapter response semantics."""

    def __init__(self, component: str, endpoint: str, model: str):
        self.collector = _CURRENT.get()
        self.identifier = None
        self.accepted = False
        if self.collector is not None:
            self.identifier = self.collector.start(component, endpoint, model)

    def observe(self, envelope: Any) -> None:
        if self.collector is not None:
            tokens, status = validated_usage(envelope)
            self.collector.update(self.identifier, tokens=tokens, usage_status=status)

    def close(self) -> None:
        if self.collector is not None:
            self.collector.update(self.identifier, outcome="accepted" if self.accepted else "failed")


@contextmanager
def capture_model_usage(revision: int = 0):
    collector = UsageCollector(revision)
    token = _CURRENT.set(collector)
    try:
        yield collector
    finally:
        collector.seal()
        _CURRENT.reset(token)


def merge_usage_events(existing: list[dict[str, Any]], new: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Idempotent when a persisted node result is replayed; distinct calls add."""
    return list({event["id"]: event for event in [*existing, *new]}.values())


def track_node_usage(node):
    """Checkpoint observations in the same update as the node's business result."""

    @wraps(node)
    async def tracked(state):
        with capture_model_usage(state.get("revision", 0)) as collector:
            output = await node(state)
        return {
            **output,
            "model_usage_events": merge_usage_events(state.get("model_usage_events", []), collector.seal()),
        }

    return tracked


def summarize_usage(events: list[dict[str, Any]]) -> dict[str, Any]:
    unique = merge_usage_events([], events)
    reported = [event for event in unique if event["usage_status"] == "reported"]
    totals = {key: sum(event["tokens"][key] for event in reported) for key in _FIELDS} if reported else None
    by_component: dict[tuple[str, str, str], dict[str, Any]] = {}
    by_revision: dict[int, dict[str, Any]] = {}
    for event in unique:
        key = (event["component"], event["provider"], event["model"])
        component = by_component.setdefault(
            key,
            {
                "component": key[0],
                "provider": key[1],
                "model": key[2],
                "attempt_count": 0,
                "reported_attempt_count": 0,
                **dict.fromkeys(_FIELDS, 0),
            },
        )
        revision = by_revision.setdefault(
            event["revision"],
            {
                "revision": event["revision"],
                "attempt_count": 0,
                "reported_attempt_count": 0,
                **dict.fromkeys(_FIELDS, 0),
            },
        )
        for group in (component, revision):
            group["attempt_count"] += 1
            if event["usage_status"] == "reported":
                group["reported_attempt_count"] += 1
                for field in _FIELDS:
                    group[field] += event["tokens"][field]
    return {
        "schema_version": "1.0",
        "status": "available"
        if unique and len(reported) == len(unique)
        else "partial"
        if reported
        else "unavailable",
        "attempt_count": len(unique),
        "reported_attempt_count": len(reported),
        "missing_usage_attempt_count": len(unique) - len(reported),
        "totals": totals,
        "by_component": list(by_component.values()),
        "by_revision": list(by_revision.values()),
        "cost": {"status": "unavailable", "reason": "未配置有版本的费率及缓存计价，未估算金额。"},
        "limitations": [
            "仅汇总已收到且通过非负整数与总和校验的服务商 token usage；不使用上下文字节预算估算。",
            "partial 的合计仅是已知下限；缺失、无效或超时调用的费用未知，不能当作零。",
            "available 仅表示已记录调用都提供有效用量；进程崩溃或 checkpoint 失败前的调用可能未记录，不等同完整账单。",
            "分组 reported_attempt_count 为零时，token 零值仅代表没有已知计数，不代表实际免费。",
        ],
    }
