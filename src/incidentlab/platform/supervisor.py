"""The lab's stand-in for the kubelet: keep the declared processes running.

For every process it owns, once a second:

    exited on its own            -> start it again
    over its memory limit        -> kill it, start it again   (what the kernel OOM killer and kubelet do)
    liveness probe failed 3x     -> kill it, start it again

Every restart is an event with its reason, because "what restarted, when and why" is the first thing
anyone asks during an incident. A small HTTP API on localhost lets the rollout start and stop the two
API slots.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import psutil
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, generate_latest

from incidentlab import config, events, telemetry

log = logging.getLogger("supervisor")

UP = Gauge("lab_process_up", "1 while the process is running.", ["process"])
RESTARTS = Counter("lab_process_restarts_total", "Restarts by reason.", ["process", "reason"])
MEMORY = Gauge("lab_process_memory_bytes", "Resident memory of the process.", ["process"])
UTILISATION = Gauge("lab_process_memory_utilisation", "Resident memory as a share of the limit.", ["process"])

FAILURE_THRESHOLD = 3
PROBE_TIMEOUT_SECONDS = 1.0
STARTUP_GRACE_SECONDS = 20.0
STOP_GRACE_SECONDS = 5.0
CRASH_LOOP_PAUSE_SECONDS = 1.0
# A caller may change only these when it starts a process: which version runs and which bugs it carries.
OVERRIDABLE = frozenset({"APP_VERSION", "LAB_FAULTS"})
MEGABYTE = 1024 * 1024


@dataclass(frozen=True)
class ProcessSpec:
    name: str
    argv: tuple[str, ...]
    env: Mapping[str, str]
    health_url: str | None = None
    memory_limit_mb: int | None = None
    autostart: bool = True


class _Managed:
    def __init__(self, spec: ProcessSpec) -> None:
        self.spec = spec
        self.lock = threading.RLock()
        self.wanted = spec.autostart
        self.overrides: dict[str, str] = {}
        self.process: subprocess.Popen[bytes] | None = None
        self.started_at = 0.0
        self.not_before = 0.0
        self.ready = False
        self.failures = 0
        self.restarts = 0
        self.memory_bytes = 0


def http_ok(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=PROBE_TIMEOUT_SECONDS) as response:
            return response.status == 200
    except OSError:
        return False


def resident_bytes(pid: int) -> int:
    try:
        return psutil.Process(pid).memory_info().rss
    except psutil.Error:
        return 0


class Supervisor:
    def __init__(
        self,
        specs: Sequence[ProcessSpec],
        log_dir: Path,
        probe: Callable[[str], bool] = http_ok,
        memory: Callable[[int], int] = resident_bytes,
        tick_seconds: float = 1.0,
    ) -> None:
        self._managed = {spec.name: _Managed(spec) for spec in specs}
        self.log_dir = log_dir
        self.probe = probe
        self.memory = memory
        self.tick_seconds = tick_seconds
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    # --- what callers may ask for ---------------------------------------------------------------

    def start(self, name: str, overrides: Mapping[str, str] | None = None) -> None:
        managed = self._get(name)
        with managed.lock:
            if overrides is not None:
                managed.overrides = _checked(overrides)
            managed.wanted = True
            if managed.process is None:
                self._spawn(managed)

    def stop(self, name: str) -> None:
        managed = self._get(name)
        with managed.lock:
            managed.wanted = False
            self._terminate(managed)

    def restart(self, name: str, overrides: Mapping[str, str] | None = None) -> None:
        managed = self._get(name)
        with managed.lock:
            self._terminate(managed)
            if overrides is not None:
                managed.overrides = _checked(overrides)
            managed.wanted = True
            self._spawn(managed)

    def status(self) -> dict[str, Any]:
        processes = {}
        for name, managed in self._managed.items():
            with managed.lock:
                running = managed.process is not None and managed.process.poll() is None
                env = {**managed.spec.env, **managed.overrides}
                processes[name] = {
                    "running": running,
                    "ready": running and managed.ready,
                    "pid": managed.process.pid if running and managed.process else None,
                    "restarts": managed.restarts,
                    "version": env.get("APP_VERSION"),
                    "faults": env.get("LAB_FAULTS", ""),
                    "memory_mb": round(managed.memory_bytes / MEGABYTE, 1) if running else 0.0,
                    "memory_limit_mb": managed.spec.memory_limit_mb,
                }
        return {"processes": processes}

    # --- the control loop -----------------------------------------------------------------------

    def reconcile(self, name: str) -> None:
        """One pass for one process: compare what is wanted with what is, and act on the difference."""
        managed = self._get(name)
        with managed.lock:
            if not managed.wanted:
                self._terminate(managed)
                return
            if managed.process is None:
                if time.monotonic() >= managed.not_before:
                    self._spawn(managed)
                return
            code = managed.process.poll()
            if code is not None:
                self._replace(managed, "exit", f"{name} exited with code {code}. Restarted", kill=False)
                return
            limit = managed.spec.memory_limit_mb
            managed.memory_bytes = self.memory(managed.process.pid)
            MEMORY.labels(name).set(managed.memory_bytes)
            if limit:
                UTILISATION.labels(name).set(managed.memory_bytes / (limit * MEGABYTE))
                if managed.memory_bytes > limit * MEGABYTE:
                    used = managed.memory_bytes / MEGABYTE
                    self._replace(
                        managed,
                        "memory",
                        f"{name} reached {used:.0f} MB, over its {limit} MB limit. Killed and restarted",
                    )
                    return
            if managed.spec.health_url:
                self._check_liveness(managed)

    def _check_liveness(self, managed: _Managed) -> None:
        name = managed.spec.name
        if self.probe(managed.spec.health_url or ""):
            if not managed.ready:
                log.info("%s is ready", name)
            managed.ready = True
            managed.failures = 0
            return
        # Before the first success a process is still starting, and gets a grace period instead of strikes.
        if not managed.ready and time.monotonic() - managed.started_at < STARTUP_GRACE_SECONDS:
            return
        managed.failures += 1
        if managed.failures >= FAILURE_THRESHOLD:
            self._replace(
                managed, "liveness", f"{name} failed its liveness probe {managed.failures} times. Killed and restarted"
            )

    def _replace(self, managed: _Managed, reason: str, text: str, kill: bool = True) -> None:
        process = managed.process
        if kill and process is not None:
            # A process that is hung or over its limit is not asked politely.
            process.kill()
            process.wait()
        lived = time.monotonic() - managed.started_at
        managed.process = None
        managed.restarts += 1
        UP.labels(managed.spec.name).set(0)
        RESTARTS.labels(managed.spec.name, reason).inc()
        events.emit("supervisor", "restart", text, role="mitigate", process=managed.spec.name, reason=reason)
        if lived < 2 * CRASH_LOOP_PAUSE_SECONDS:
            # It died almost at once: wait a moment before the next try instead of spinning.
            managed.not_before = time.monotonic() + CRASH_LOOP_PAUSE_SECONDS
            return
        self._spawn(managed)

    def _spawn(self, managed: _Managed) -> None:
        name = managed.spec.name
        self.log_dir.mkdir(parents=True, exist_ok=True)
        with open(self.log_dir / f"{name}.log", "ab") as output:
            managed.process = subprocess.Popen(
                managed.spec.argv,
                env={**os.environ, **managed.spec.env, **managed.overrides},
                stdout=output,
                stderr=subprocess.STDOUT,
            )
        managed.started_at = time.monotonic()
        managed.ready = False
        managed.failures = 0
        managed.memory_bytes = 0
        UP.labels(name).set(1)
        log.info("started %s (pid %s)", name, managed.process.pid)

    def _terminate(self, managed: _Managed) -> None:
        process = managed.process
        if process is None:
            return
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(STOP_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        managed.process = None
        managed.ready = False
        UP.labels(managed.spec.name).set(0)
        MEMORY.labels(managed.spec.name).set(0)
        if managed.spec.memory_limit_mb:
            UTILISATION.labels(managed.spec.name).set(0)
        log.info("stopped %s", managed.spec.name)

    def _get(self, name: str) -> _Managed:
        if name not in self._managed:
            raise KeyError(name)
        return self._managed[name]

    def _watch(self, name: str) -> None:
        while not self._stop.is_set():
            try:
                self.reconcile(name)
            except Exception:
                log.exception("reconcile of %s failed", name)
            self._stop.wait(self.tick_seconds)

    def run(self) -> None:
        """Start a watcher per process. Returns at once; call `shutdown` to stop everything."""
        for name in self._managed:
            thread = threading.Thread(target=self._watch, args=(name,), name=f"watch-{name}", daemon=True)
            thread.start()
            self._threads.append(thread)

    def shutdown(self) -> None:
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=PROBE_TIMEOUT_SECONDS + self.tick_seconds + 1)
        for name in reversed(list(self._managed)):
            self.stop(name)


def _checked(overrides: Mapping[str, str]) -> dict[str, str]:
    if not isinstance(overrides, Mapping) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in overrides.items()
    ):
        raise ValueError("env must map names to strings")
    refused = set(overrides) - OVERRIDABLE
    if refused:
        raise ValueError(f"only {sorted(OVERRIDABLE)} may be overridden, not {sorted(refused)}")
    config.parse_faults(overrides.get("LAB_FAULTS", ""))
    return dict(overrides)


def http_server(supervisor: Supervisor, host: str, port: int) -> ThreadingHTTPServer:
    """Control API. Bound to localhost: whoever can reach it can start and stop the lab's processes."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/healthz":
                self._json(200, {"status": "ok"})
            elif self.path == "/status":
                self._json(200, supervisor.status())
            elif self.path == "/metrics":
                self._reply(200, CONTENT_TYPE_LATEST, generate_latest())
            else:
                self._json(404, {"detail": "not found"})

        def do_POST(self) -> None:
            parts = self.path.strip("/").split("/")
            if len(parts) != 3 or parts[0] != "processes" or parts[2] not in {"start", "stop", "restart"}:
                self._json(404, {"detail": "not found"})
                return
            name, action = parts[1], parts[2]
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                overrides = body.get("env") if isinstance(body, dict) else None
                if action == "stop":
                    supervisor.stop(name)
                elif action == "start":
                    supervisor.start(name, overrides)
                else:
                    supervisor.restart(name, overrides)
            except KeyError:
                self._json(404, {"detail": f"no process named {name}"})
            except ValueError as error:
                self._json(400, {"detail": str(error)})
            else:
                self._json(200, supervisor.status()["processes"][name])

        def _json(self, status: int, payload: dict[str, Any]) -> None:
            self._reply(status, "application/json", json.dumps(payload).encode())

        def _reply(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: Any) -> None:
            return None

    server = ThreadingHTTPServer((host, port), Handler)
    threading.Thread(target=server.serve_forever, name="http", daemon=True).start()
    return server


def main() -> None:
    # Imported here: the stack definition imports this module for ProcessSpec.
    from incidentlab.platform import stack

    telemetry.setup_logging("supervisor")
    layout = stack.Layout.from_env(os.environ)
    layout.prepare()
    # Children inherit the environment, so they all append to the same events file.
    os.environ["LAB_EVENTS_FILE"] = str(layout.events_file)
    overrides = json.loads(os.environ.get("LAB_BOOT_OVERRIDES", "{}"))
    supervisor = Supervisor(stack.process_specs(layout, overrides), layout.log_dir)
    server = http_server(supervisor, "127.0.0.1", layout.ports.supervisor)
    stop = threading.Event()
    for signal_number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signal_number, lambda *_: stop.set())
    supervisor.run()
    log.info("lab is starting on port base %s, state in %s", layout.ports.base, layout.state_dir)
    stop.wait()
    log.info("stopping")
    supervisor.shutdown()
    server.shutdown()
    sys.exit(0)
