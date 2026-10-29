"""Probe retry contract; all HTTP is in-memory, with no Docker or model calls."""

import importlib.util
import io
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest


@pytest.fixture
def probe(monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "capacity_probe", Path(__file__).with_name("free_capacity_probe.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module.time, "sleep", lambda _: None)
    return module


class Response(io.BytesIO):
    def __init__(self, status, payload):
        super().__init__(json.dumps(payload).encode())
        self.status = status


def http_error(status, payload):
    data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    return HTTPError("http://synthetic.invalid/api/runs", status, "synthetic", {}, io.BytesIO(data))


def test_only_known_unforwarded_admission_refusal_retries_identical_write(probe, monkeypatch):
    calls = []

    def send(request, **kwargs):
        calls.append((request.full_url, request.data, request.get_header("Authorization")))
        if len(calls) == 1:
            raise http_error(503, {"error": "gateway_busy"})
        return Response(202, {"id": "synthetic-canonical"})

    monkeypatch.setattr(probe, "urlopen", send)
    result = probe.request("http://synthetic.invalid", "/api/runs", "synthetic-token", {"x": 1}, 202)
    assert result == {"id": "synthetic-canonical"}
    assert len(calls) == 2 and calls[0] == calls[1]
    metrics = probe.http_metrics()
    assert metrics["requests"] == 1 and metrics["attempts"] == 2
    assert metrics["gateway_busy_rejections"] == metrics["gateway_busy_retries"] == 1
    assert metrics["exhausted_requests"] == 0 and probe.HTTP_FAILURES == []


@pytest.mark.parametrize(
    "status,payload",
    [
        (503, {"error": "python_service_unavailable"}),
        (503, {"detail": "gateway_busy"}),
        (429, {"error": "gateway_busy"}),
        (503, b"not-json"),
    ],
)
def test_other_http_failures_never_replay_a_write(probe, monkeypatch, status, payload):
    calls = []

    def send(request, **kwargs):
        calls.append(request)
        raise http_error(status, payload)

    monkeypatch.setattr(probe, "urlopen", send)
    with pytest.raises(AssertionError, match="UNEXPECTED_HTTP_ERROR"):
        probe.request("http://synthetic.invalid", "/api/runs", body={"x": 1}, expected=202)
    assert len(calls) == 1
    assert probe.http_metrics()["gateway_busy_retries"] == 0


@pytest.mark.parametrize("failure", [TimeoutError(), URLError("synthetic transport uncertainty")])
def test_transport_uncertainty_never_replays_a_write(probe, monkeypatch, failure):
    calls = []

    def send(request, **kwargs):
        calls.append(request)
        raise failure

    monkeypatch.setattr(probe, "urlopen", send)
    with pytest.raises(type(failure)):
        probe.request("http://synthetic.invalid", "/api/runs", body={"x": 1}, expected=202)
    assert len(calls) == 1 and probe.http_metrics()["attempts"] == 1


def test_admission_retries_are_bounded_and_exhaustion_remains_failure(probe, monkeypatch):
    def send(*args, **kwargs):
        raise http_error(503, {"error": "gateway_busy"})

    monkeypatch.setattr(probe, "urlopen", send)
    with pytest.raises(AssertionError, match="GATEWAY_BUSY_RETRY_EXHAUSTED"):
        probe.request("http://synthetic.invalid", "/api/runs", body={}, expected=202)
    metrics = probe.http_metrics()
    assert metrics["attempts"] == metrics["gateway_busy_rejections"] == 13
    assert metrics["gateway_busy_retries"] == 12 and metrics["exhausted_requests"] == 1
    assert metrics["max_attempts_per_request"] == 13
    assert probe.HTTP_FAILURES[0]["attempts"] == 13


def test_expected_isolation_denial_is_preserved_after_admission_retry(probe, monkeypatch):
    replies = iter([(503, {"error": "gateway_busy"}), (404, {"detail": "not_found"})])

    def send(*args, **kwargs):
        status, payload = next(replies)
        raise http_error(status, payload)

    monkeypatch.setattr(probe, "urlopen", send)
    assert probe.request("http://synthetic.invalid", "/api/runs/synthetic-other-owner", expected=404) == {
        "detail": "not_found"
    }
    assert probe.http_metrics()["attempts"] == 2 and probe.HTTP_FAILURES == []


def test_parallel_admission_attempts_are_counted_without_changing_ten_user_goal(probe, monkeypatch):
    calls, lock = {}, threading.Lock()

    def send(request, **kwargs):
        index = json.loads(request.data)["index"]
        with lock:
            calls[index] = calls.get(index, 0) + 1
            attempt = calls[index]
        if attempt == 1:
            raise http_error(503, {"error": "gateway_busy"})
        return Response(202, {"id": str(index)})

    monkeypatch.setattr(probe, "urlopen", send)
    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(
            pool.map(
                lambda index: probe.request(
                    "http://synthetic.invalid", "/api/runs", body={"index": index}, expected=202
                ),
                range(10),
            )
        )
    assert len({result["id"] for result in results}) == 10
    metrics = probe.http_metrics()
    assert metrics["requests"] == metrics["gateway_busy_rejections"] == metrics["gateway_busy_retries"] == 10
    assert metrics["attempts"] == 20 and metrics["max_attempts_per_request"] == 2
