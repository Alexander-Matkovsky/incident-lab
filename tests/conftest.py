"""Shared fixtures: a real SQLite store, real certificates, a real write lock, and a few small fakes.

Nothing here starts the lab or binds a fixed port. Sockets, where a test needs one, listen on
127.0.0.1 port 0 and are closed by the fixture that opened them.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import ssl
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from prometheus_client import REGISTRY

from incidentlab import certs, config, events
from incidentlab.lab.load import Stats
from incidentlab.lab.runner import Measurement
from incidentlab.platform import slo, stack
from incidentlab.store import Store

LAB_ENVIRONMENT = (
    "APP_VERSION",
    "DATABASE_URL",
    "DB_TIMEOUT_MS",
    "HOST",
    "JOB_LEASE_SECONDS",
    "JOB_MAX_ATTEMPTS",
    "LAB_BOOT_OVERRIDES",
    "LAB_FAULTS",
    "LAB_PORT_BASE",
    "LAB_SPANS_FILE",
    "LAB_STATE_DIR",
    "OTEL_EXPORTER_OTLP_ENDPOINT",
    "WORKER_POLL_SECONDS",
    "WORKER_STALL_SECONDS",
)
SLEEPER = (sys.executable, "-c", "import time; time.sleep(30)")


class FakeClock:
    """A clock the test moves by hand."""

    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


@pytest.fixture(autouse=True)
def events_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Every test gets its own events file and none of the developer's lab settings."""
    for name in LAB_ENVIRONMENT:
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "events.jsonl"
    monkeypatch.setenv("LAB_EVENTS_FILE", str(path))
    return path


@pytest.fixture
def emitted(events_file: Path) -> Callable[..., list[dict[str, Any]]]:
    """Read back the events written so far, optionally only those of one kind."""

    def read(kind: str | None = None) -> list[dict[str, Any]]:
        found = events.read(events_file)
        return [event for event in found if kind is None or event["kind"] == kind]

    return read


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def metric() -> Callable[..., float]:
    """Current value of one sample in the default registry, 0.0 while the series does not exist yet."""

    def value(name: str, **labels: str) -> float:
        return REGISTRY.get_sample_value(name, labels) or 0.0

    return value


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "lab.db"


@pytest.fixture
def database_url(db_path: Path) -> str:
    return f"sqlite:///{db_path}"


@pytest.fixture
def store(database_url: str) -> Iterator[Store]:
    store = Store(database_url, timeout_ms=50, max_attempts=3)
    store.create_schema()
    yield store
    store.engine.dispose()


@pytest.fixture
def write_lock(db_path: Path) -> Callable[[], contextlib.AbstractContextManager[None]]:
    """Hold SQLite's write lock from a second connection, as a long migration would."""

    @contextlib.contextmanager
    def held() -> Iterator[None]:
        connection = sqlite3.connect(db_path, isolation_level=None, check_same_thread=False)
        connection.execute("BEGIN IMMEDIATE")
        try:
            yield
        finally:
            connection.execute("ROLLBACK")
            connection.close()

    return held


@pytest.fixture
def make_settings(database_url: str, tmp_path: Path) -> Callable[..., config.Settings]:
    def build(service: str = "api", **env: str) -> config.Settings:
        base = {"DATABASE_URL": database_url, "LAB_STATE_DIR": str(tmp_path), "DB_TIMEOUT_MS": "50"}
        return config.load(service, {**base, **env})

    return build


@pytest.fixture
def layout(tmp_path: Path) -> stack.Layout:
    """A lab layout in a temporary directory. The port base is never listened on by these tests."""
    return stack.Layout(tmp_path / "state", stack.Ports(50000))


@pytest.fixture
def prepared_layout(layout: stack.Layout) -> stack.Layout:
    layout.prepare()
    return layout


@pytest.fixture(scope="session")
def real_spec() -> slo.Spec:
    return slo.load(stack.REPO_ROOT / "slo" / "slos.yaml")


@pytest.fixture
def tls_dir(tmp_path: Path) -> Path:
    path = tmp_path / "tls"
    certs.ensure(path, time.time(), valid_for=3600.0)
    return path


class _Quiet(BaseHTTPRequestHandler):
    def log_message(self, *_args: Any) -> None:
        return None

    def reply(self, status: int, body: bytes, content_type: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, _request: Any, _client_address: Any) -> None:
        """A client that hangs up mid-handshake is part of several tests, not something to print."""


Route = Callable[[str, str, bytes], tuple[int, Any]]


@pytest.fixture
def serve() -> Iterator[Callable[..., int]]:
    """Start a tiny HTTP (or HTTPS) server on 127.0.0.1 port 0. Returns the port it got.

    `route(method, path, body)` returns a status and a body: a str is sent as text, anything else as JSON.
    """
    servers: list[_QuietServer] = []

    def start(route: Route, tls: ssl.SSLContext | None = None) -> int:
        class Handler(_Quiet):
            def _handle(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                status, body = route(self.command, self.path, self.rfile.read(length))
                if isinstance(body, str):
                    self.reply(status, body.encode(), "text/plain")
                else:
                    self.reply(status, json.dumps(body).encode())

            do_GET = do_POST = do_PUT = _handle

        server = _QuietServer(("127.0.0.1", 0), Handler)
        if tls is not None:
            server.socket = tls.wrap_socket(server.socket, server_side=True)
        servers.append(server)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        return server.server_address[1]

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.fixture
def close_later() -> Callable[[Any], None]:
    """Shut down a server the code under test started, without waiting out its half second poll interval."""

    def close(server: Any) -> None:
        def shut_down() -> None:
            server.shutdown()
            server.server_close()

        threading.Thread(target=shut_down, daemon=True).start()

    return close


@pytest.fixture
def server_tls() -> Callable[[Path], ssl.SSLContext]:
    """The TLS context the edge would serve with: key and certificate from `edge.pem`."""

    def build(tls_dir: Path) -> ssl.SSLContext:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(tls_dir / certs.EDGE_PEM))
        return context

    return build


def healthz_only(_method: str, path: str, _body: bytes) -> tuple[int, Any]:
    return (200, {"status": "ok"}) if path == "/healthz" else (404, {"detail": "not found"})


@pytest.fixture
def healthz_route() -> Route:
    return healthz_only


@pytest.fixture
def sleeper_argv() -> tuple[str, ...]:
    """A child process that does nothing for long enough to be supervised, stopped or killed."""
    return SLEEPER


def wait_until(condition: Callable[[], Any], timeout: float = 5.0, poll: float = 0.01) -> Any:
    """Poll instead of sleeping a fixed time: returns as soon as the condition holds."""
    deadline = time.monotonic() + timeout
    while True:
        found = condition()
        if found:
            return found
        if time.monotonic() >= deadline:
            raise AssertionError(f"condition did not hold within {timeout} s")
        time.sleep(poll)


@pytest.fixture
def eventually() -> Callable[..., Any]:
    return wait_until


ORDER_ITEMS: tuple[Mapping[str, Any], ...] = ({"sku": "WIDGET", "quantity": 2, "unit_price_cents": 1250},)


@pytest.fixture
def order_items() -> list[dict[str, Any]]:
    return [dict(item) for item in ORDER_ITEMS]


RUN_START = 1_800_000_000.0  # a fixed moment, so records built in tests are the same every time


def healthy_second(ts: float, **values: Any) -> dict[str, Any]:
    """One sample as the drill's sampler records it: a quiet second unless the test says otherwise."""
    quiet = {
        "ts": ts,
        "requests": 20,
        "failed": 0,
        "rps": 20.0,
        "error_ratio": 0.0,
        "p95_ms": 12.0,
        "queue_age_s": 0.0,
        "memory_ratio": 0.3,
        "cert_remaining_s": 3000.0,
        "probe_ok": 1.0,
        "canary_weight": 0.0,
        "burn_rate": 0.0,
    }
    return {**quiet, **values}


@pytest.fixture
def run_start() -> float:
    return RUN_START


@pytest.fixture
def second_at() -> Callable[..., dict[str, Any]]:
    return healthy_second


@pytest.fixture
def measurement() -> Callable[..., Measurement]:
    """Build what a finished drill measured. Marks are given in seconds after the injection."""

    def build(
        *,
        injected: float = 60.0,
        detected: float | None = None,
        mitigated: float | None = None,
        recovered: float | None = None,
        resolved: float | None = None,
        events: Sequence[Mapping[str, Any]] = (),
        samples: Sequence[Mapping[str, Any]] | None = None,
        orders: Mapping[str, int] | None = None,
        impact: Stats | None = None,
        seconds: int = 120,
    ) -> Measurement:
        injected_at = RUN_START + injected
        after = {"detected": detected, "mitigated": mitigated, "recovered": recovered, "resolved": resolved}
        marks: dict[str, float | None] = {"injected": injected_at}
        marks.update({name: None if value is None else injected_at + value for name, value in after.items()})
        if samples is None:
            samples = [healthy_second(RUN_START + second) for second in range(1, seconds + 1)]
        until = marks["recovered"] or RUN_START + seconds
        return Measurement(
            started_at=RUN_START,
            ended_at=RUN_START + seconds,
            marks=marks,
            samples=[dict(sample) for sample in samples],
            events=sorted((dict(event) for event in events), key=lambda event: event["ts"]),
            impact=impact or Stats(requests=400, failed=0, slow=0, p95_ms=12.0),
            impact_window_s=until - injected_at,
            orders=dict(orders if orders is not None else {"done": 50}),
        )

    return build
