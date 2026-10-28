"""Small PID 1 supervisor for the explicitly bounded free pilot.

The Python process owns both ASGI and its inline worker. Java owns the public
port. No shell interprets configuration, and neither child's death is hidden.
Data access is enforced by Settings and the per-upload API policy, not inferred
from this process topology. Real data remains disabled by default.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, build_opener

log = logging.getLogger("fundamentals.free_runtime")
KILL_SIGNAL = getattr(signal, "SIGKILL", 9)


class Health(Enum):
    READY = "ready"
    RETRY = "retry"
    FAILED = "failed"


def probe(url: str) -> Health:
    """Read only the loopback health endpoint, with no environment HTTP proxy."""
    try:
        with build_opener(ProxyHandler({})).open(url, timeout=2) as response:
            if response.status != 200:
                return Health.FAILED
            data = response.read(4097)
            if len(data) > 4096:
                return Health.FAILED
            return Health.READY if json.loads(data).get("status") == "ok" else Health.FAILED
    except HTTPError:
        # A live API reporting an unhealthy worker must never leave Java green.
        return Health.FAILED
    except (URLError, TimeoutError, ConnectionError, OSError):
        return Health.RETRY
    except (ValueError, AttributeError):
        return Health.FAILED


@dataclass(frozen=True)
class Child:
    name: str
    command: tuple[str, ...]
    environment: dict[str, str]
    health_url: str | None = None


def children(environment: dict[str, str] | None = None) -> tuple[Child, Child]:
    env = dict(os.environ if environment is None else environment)
    port = env.get("PORT", "10000")
    if not port.isascii() or not port.isdecimal() or not 1 <= int(port) <= 65535 or int(port) == 8000:
        raise ValueError("PORT must be an integer between 1 and 65535, distinct from internal port 8000")
    python_env = {**env, "INLINE_WORKER": "true", "PYTHONUNBUFFERED": "1"}
    java_env = {**env, "PORT": port, "SERVER_PORT": port, "PYTHON_URL": "http://127.0.0.1:8000"}
    # Fixed JVM limits apply to the shared 512 MB container. Do not accidentally
    # print environment-supplied JVM options or give Java the model credential.
    for key in (
        "JAVA_TOOL_OPTIONS",
        "JDK_JAVA_OPTIONS",
        "_JAVA_OPTIONS",
        "MODEL_API_KEY",
        "OPENAI_API_KEY",
        "DEEPSEEK_API_KEY",
    ):
        java_env.pop(key, None)
    java = (
        "/opt/java/openjdk/bin/java",
        "-Xms24m",
        "-Xmx128m",
        "-Xss256k",
        "-XX:MaxMetaspaceSize=96m",
        "-XX:ReservedCodeCacheSize=32m",
        "-XX:MaxDirectMemorySize=16m",
        "-XX:+UseSerialGC",
        "-XX:ActiveProcessorCount=1",
        "-XX:+ExitOnOutOfMemoryError",
        "-Djava.awt.headless=true",
        "-jar",
        "/app/gateway.jar",
        "--server.tomcat.threads.max=8",
        "--server.tomcat.threads.min-spare=1",
        "--server.tomcat.max-connections=64",
    )
    return (
        Child(
            "python",
            (
                sys.executable,
                "-m",
                "uvicorn",
                "fundamentals.api:create_app",
                "--factory",
                "--host",
                "127.0.0.1",
                "--port",
                "8000",
                "--workers",
                "1",
                "--no-access-log",
            ),
            python_env,
            "http://127.0.0.1:8000/health",
        ),
        Child("java", java, java_env),
    )


class Supervisor:
    def __init__(
        self,
        specs: tuple[Child, ...],
        *,
        startup_timeout: float = 180,
        shutdown_timeout: float = 20,
        health_interval: float = 5,
        poll_interval: float = 0.2,
        health_probe: Callable[[str], Health] = probe,
    ) -> None:
        self.specs = specs
        self.startup_timeout = startup_timeout
        self.shutdown_timeout = shutdown_timeout
        self.health_interval = health_interval
        self.poll_interval = poll_interval
        self.health_probe = health_probe
        self.processes: list[tuple[Child, subprocess.Popen]] = []
        self.stop_signal: int | None = None

    def _signal(self, signum: int, _frame: object) -> None:
        self.stop_signal = signum

    def _exited(self) -> bool:
        for spec, process in self.processes:
            code = process.poll()
            if code is not None:
                log.error("child_exited component=%s code=%s", spec.name, code)
                return True
        return False

    def _wait_ready(self, spec: Child) -> bool:
        deadline = time.monotonic() + self.startup_timeout
        while not self.stop_signal and not self._exited():
            health = self.health_probe(spec.health_url)
            if health is Health.READY:
                return True
            if health is Health.FAILED or time.monotonic() >= deadline:
                log.error("child_startup_unhealthy component=%s", spec.name)
                return False
            time.sleep(self.poll_interval)
        return False

    def _terminate(self, process: subprocess.Popen, signum: int) -> None:
        try:
            if os.name == "posix":
                # Each child starts a separate group. Also stop descendants if
                # the immediate child died before the supervisor observed it.
                os.killpg(process.pid, signum)
            elif process.poll() is None:
                process.kill() if signum == KILL_SIGNAL else process.terminate()
        except ProcessLookupError:
            pass

    def _shutdown(self) -> None:
        for _, process in reversed(self.processes):
            self._terminate(process, signal.SIGTERM)
        deadline = time.monotonic() + self.shutdown_timeout
        for _, process in reversed(self.processes):
            try:
                process.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                pass
        for _, process in reversed(self.processes):
            if process.poll() is None:
                self._terminate(process, KILL_SIGNAL)
        for _, process in reversed(self.processes):
            process.wait()

    def run(self) -> int:
        handlers = {signum: signal.getsignal(signum) for signum in (signal.SIGTERM, signal.SIGINT)}
        for signum in handlers:
            signal.signal(signum, self._signal)
        try:
            for spec in self.specs:
                if self.stop_signal:
                    return 128 + self.stop_signal
                process = subprocess.Popen(
                    spec.command, env=spec.environment, start_new_session=os.name == "posix"
                )
                self.processes.append((spec, process))
                if spec.health_url and not self._wait_ready(spec):
                    return 128 + self.stop_signal if self.stop_signal else 1
            failures = {spec.name: 0 for spec in self.specs}
            next_probe = time.monotonic() + self.health_interval
            while not self.stop_signal:
                if self._exited():
                    return 1
                if time.monotonic() >= next_probe:
                    for spec, _ in self.processes:
                        if not spec.health_url:
                            continue
                        health = self.health_probe(spec.health_url)
                        failures[spec.name] = 0 if health is Health.READY else failures[spec.name] + 1
                        if health is Health.FAILED or failures[spec.name] >= 3:
                            log.error("child_unhealthy component=%s", spec.name)
                            return 1
                    next_probe = time.monotonic() + self.health_interval
                time.sleep(self.poll_interval)
            return 128 + self.stop_signal
        except (OSError, ValueError):
            log.error("child_launch_failed")
            return 1
        finally:
            self._shutdown()
            for signum, previous in handlers.items():
                signal.signal(signum, previous)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        return Supervisor(children()).run()
    except ValueError:
        log.error("invalid_free_runtime_configuration")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
