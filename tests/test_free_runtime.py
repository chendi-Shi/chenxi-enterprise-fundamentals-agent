import os
import signal
import sys

import pytest

from fundamentals.free_runtime import Child, Health, Supervisor, children


def test_fixed_children_bind_python_to_loopback_and_force_inline_worker():
    python, java = children({"PORT": "10000", "PYTHON_URL": "https://unrelated.invalid", "INLINE_WORKER": "false",
                             "MODEL_API_KEY": "test-placeholder", "JAVA_TOOL_OPTIONS": "unsafe-test-options"})
    assert python.environment["INLINE_WORKER"] == "true"
    assert python.command[python.command.index("--host") + 1] == "127.0.0.1"
    assert python.command[python.command.index("--workers") + 1] == "1"
    assert java.environment["PYTHON_URL"] == "http://127.0.0.1:8000"
    assert java.environment["SERVER_PORT"] == "10000"
    assert "MODEL_API_KEY" not in java.environment and "JAVA_TOOL_OPTIONS" not in java.environment
    assert "-XX:+ExitOnOutOfMemoryError" in java.command


@pytest.mark.parametrize("port", ["", "8000", "0", "65536", "bad", "１００００"])
def test_invalid_public_port_fails_before_launching_children(port):
    with pytest.raises(ValueError):
        children({"PORT": port})


def test_even_successful_child_exit_stops_peer_and_returns_failure():
    specs = (Child("peer", (sys.executable, "-c", "import time; time.sleep(30)"), dict(os.environ)),
             Child("exits", (sys.executable, "-c", "raise SystemExit(0)"), dict(os.environ)))
    supervisor = Supervisor(specs, shutdown_timeout=2, poll_interval=0.01)
    assert supervisor.run() == 1
    assert len(supervisor.processes) == 2
    assert all(process.poll() is not None for _, process in supervisor.processes)


def test_api_unhealthy_during_startup_does_not_open_java_port():
    specs = (Child("python", (sys.executable, "-c", "import time; time.sleep(30)"), dict(os.environ), "http://loopback/health"),
             Child("java", (sys.executable, "-c", "raise SystemExit(0)"), dict(os.environ)))
    supervisor = Supervisor(specs, health_probe=lambda _: Health.FAILED, shutdown_timeout=2)
    assert supervisor.run() == 1
    assert len(supervisor.processes) == 1
    assert supervisor.processes[0][1].poll() is not None


def test_runtime_unhealthy_worker_stops_both_living_processes():
    statuses = iter([Health.READY, Health.FAILED])
    sleeper = (sys.executable, "-c", "import time; time.sleep(30)")
    supervisor = Supervisor((Child("python", sleeper, dict(os.environ), "http://loopback/health"),
                             Child("java", sleeper, dict(os.environ))),
                            health_probe=lambda _: next(statuses), health_interval=0, poll_interval=0.01, shutdown_timeout=2)
    assert supervisor.run() == 1
    assert all(process.poll() is not None for _, process in supervisor.processes)


def test_transient_health_connection_failures_have_bounded_retries():
    statuses = iter([Health.READY, Health.RETRY, Health.RETRY, Health.RETRY])
    sleeper = (sys.executable, "-c", "import time; time.sleep(30)")
    supervisor = Supervisor((Child("python", sleeper, dict(os.environ), "http://loopback/health"),),
                            health_probe=lambda _: next(statuses), health_interval=0, poll_interval=0.01, shutdown_timeout=2)
    assert supervisor.run() == 1
    assert supervisor.processes[0][1].poll() is not None


def test_sigterm_request_shuts_down_spawned_child_and_has_nonzero_exit():
    sleeper = (sys.executable, "-c", "import time; time.sleep(30)")
    supervisor = Supervisor((Child("python", sleeper, dict(os.environ), "http://loopback/health"),), shutdown_timeout=2)

    def signal_on_probe(_):
        supervisor._signal(signal.SIGTERM, None)
        return Health.RETRY

    supervisor.health_probe = signal_on_probe
    assert supervisor.run() == 128 + signal.SIGTERM
    assert supervisor.processes[0][1].poll() is not None
