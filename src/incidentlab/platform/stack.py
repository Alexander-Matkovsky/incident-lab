"""What the lab runs on a laptop, and a client to talk to it.

This file is to the lab runtime what compose.yaml is to Docker: the list of processes, their
settings and their limits. Durations here are the compressed ones (a 60 second lease becomes 4).
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from prometheus_client.parser import text_string_to_metric_families

from incidentlab import certs, config
from incidentlab.platform.supervisor import ProcessSpec
from incidentlab.store import Store

SLOTS = ("a", "b")
INITIAL_VERSION = "1.0.0"
# Measured: an API process serving the lab's steady load holds 84 to 86 MB. The limit leaves room for
# normal work, not for a leak.
API_MEMORY_LIMIT_MB = 256
REPO_ROOT = Path(__file__).resolve().parents[3]


def slot_process(slot: str) -> str:
    return f"api-{slot}"


@dataclass(frozen=True)
class Ports:
    base: int = 47100

    @property
    def supervisor(self) -> int:
        return self.base + 30

    @property
    def monitor(self) -> int:
        return self.base + 20

    @property
    def worker(self) -> int:
        return self.base + 11

    @property
    def page(self) -> int:
        return self.base + 40

    @property
    def edge_admin(self) -> int:
        return self.base + 80

    @property
    def edge(self) -> int:
        return self.base + 443

    def api(self, slot: str) -> int:
        return self.base + 1 + SLOTS.index(slot)


@dataclass(frozen=True)
class Layout:
    """Where one lab instance keeps its state and which ports it uses."""

    state_dir: Path
    ports: Ports
    slo_file: Path = REPO_ROOT / "slo" / "slos.yaml"

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Layout:
        state_dir = Path(env.get("LAB_STATE_DIR", ".lab")).resolve()
        return cls(state_dir, Ports(int(env.get("LAB_PORT_BASE", "47100"))))

    @property
    def events_file(self) -> Path:
        return self.state_dir / "events.jsonl"

    @property
    def spans_file(self) -> Path:
        return self.state_dir / "spans.jsonl"

    @property
    def tls_dir(self) -> Path:
        return self.state_dir / "tls"

    @property
    def log_dir(self) -> Path:
        return self.state_dir / "logs"

    @property
    def database_url(self) -> str:
        return f"sqlite:///{self.state_dir / 'lab.db'}"

    @property
    def rollout_file(self) -> Path:
        return self.state_dir / "rollout.json"

    @property
    def edge_url(self) -> str:
        return f"https://localhost:{self.ports.edge}"

    def prepare(self) -> None:
        """Do what must exist before any process starts: directories, schema, certificates."""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        with Store(self.database_url) as store:
            store.create_schema()
        certs.ensure(self.tls_dir, time.time(), EDGE_CERT_SECONDS)
        self.events_file.touch()
        # A new session starts with slot a live and no release history. What the last session
        # promoted or how it split traffic says nothing about processes that are started afresh.
        for leftover in (self.rollout_file, self.tls_dir / config.EDGE_WEIGHTS_FILE):
            leftover.unlink(missing_ok=True)


EDGE_CERT_SECONDS = 3600.0


def process_specs(
    layout: Layout, overrides: Mapping[str, Mapping[str, str]] | None = None, python: str = sys.executable
) -> tuple[ProcessSpec, ...]:
    """The processes of the lab. `overrides` adds environment variables per process (a drill's starting state)."""
    ports = layout.ports
    local = "http://127.0.0.1"
    common = {
        "HOST": "127.0.0.1",
        "PYTHONUNBUFFERED": "1",
        "PROMETHEUS_DISABLE_CREATED_SERIES": "true",
        "LAB_STATE_DIR": str(layout.state_dir),
        "LAB_EVENTS_FILE": str(layout.events_file),
        "LAB_SPANS_FILE": str(layout.spans_file),
        "DATABASE_URL": layout.database_url,
        "DB_TIMEOUT_MS": "300",
        "APP_VERSION": INITIAL_VERSION,
        "JOB_LEASE_SECONDS": "4",
        "JOB_MAX_ATTEMPTS": "3",
        "WORKER_STALL_SECONDS": "2",
        "WORKER_POLL_SECONDS": "0.1",
    }
    targets = {
        "edge": f"{local}:{ports.edge_admin}/metrics",
        "worker": f"{local}:{ports.worker}/metrics",
        "supervisor": f"{local}:{ports.supervisor}/metrics",
        **{slot_process(slot): f"{local}:{ports.api(slot)}/metrics" for slot in SLOTS},
    }
    specs = [
        ProcessSpec(
            name="edge",
            argv=(python, "-m", "incidentlab.edge"),
            env={
                **common,
                "EDGE_PORT": str(ports.edge),
                "EDGE_ADMIN_PORT": str(ports.edge_admin),
                "EDGE_UPSTREAMS": ",".join(f"{slot}={local}:{ports.api(slot)}" for slot in SLOTS),
                "EDGE_WEIGHTS": "a=100,b=0",
                "EDGE_TLS_DIR": str(layout.tls_dir),
                "EDGE_CERT_SECONDS": str(int(EDGE_CERT_SECONDS)),
                "EDGE_RENEW_CHECK_SECONDS": "1",
            },
            health_url=f"{local}:{ports.edge_admin}/healthz",
        ),
        *(
            ProcessSpec(
                name=slot_process(slot),
                argv=(python, "-m", "incidentlab.api"),
                env={**common, "PORT": str(ports.api(slot))},
                health_url=f"{local}:{ports.api(slot)}/healthz",
                memory_limit_mb=API_MEMORY_LIMIT_MB,
                autostart=slot == SLOTS[0],
            )
            for slot in SLOTS
        ),
        ProcessSpec(
            name="worker",
            argv=(python, "-m", "incidentlab.worker"),
            env={**common, "METRICS_PORT": str(ports.worker)},
            health_url=f"{local}:{ports.worker}/healthz",
        ),
        ProcessSpec(
            name="monitor",
            argv=(python, "-m", "incidentlab.platform.monitor"),
            env={
                **common,
                "MONITOR_PORT": str(ports.monitor),
                "MONITOR_TARGETS": ",".join(f"{name}={url}" for name, url in targets.items()),
                "MONITOR_PROBE": f"localhost:{ports.edge}",
                "MONITOR_CA": str(layout.tls_dir / certs.CA_CERT),
                "MONITOR_INTERVAL": "1",
                "SLO_FILE": str(layout.slo_file),
            },
            health_url=f"{local}:{ports.monitor}/healthz",
        ),
    ]
    extra = overrides or {}
    unknown = set(extra) - {spec.name for spec in specs}
    if unknown:
        raise ValueError(f"overrides for unknown process(es): {', '.join(sorted(unknown))}")
    return tuple(
        ProcessSpec(
            spec.name,
            spec.argv,
            {**spec.env, **extra.get(spec.name, {})},
            spec.health_url,
            spec.memory_limit_mb,
            spec.autostart,
        )
        for spec in specs
    )


@dataclass(frozen=True)
class Counts:
    requests: float
    errors: float


class LabClient:
    """Talks to a running lab over its local HTTP ports: supervisor, edge admin and monitor."""

    def __init__(self, ports: Ports, timeout: float = 8.0) -> None:
        self.ports = ports
        self.timeout = timeout

    def _call(self, port: int, path: str, method: str = "GET", payload: Any = None) -> Any:
        data = None if payload is None else json.dumps(payload).encode()
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}", data=data, method=method, headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = response.read().decode()
        except urllib.error.HTTPError as error:
            raise RuntimeError(f"{method} {path} failed: {error.code} {error.read().decode()}") from error
        return json.loads(body) if body.startswith(("{", "[")) else body

    def status(self) -> dict[str, Any]:
        return self._call(self.ports.supervisor, "/status")["processes"]

    def process(self, name: str, action: str, env: Mapping[str, str] | None = None) -> dict[str, Any]:
        payload = {} if env is None else {"env": dict(env)}
        return self._call(self.ports.supervisor, f"/processes/{name}/{action}", "POST", payload)

    def weights(self) -> dict[str, int]:
        return self._call(self.ports.edge_admin, "/weights")["weights"]

    def set_weights(self, weights: Mapping[str, int]) -> None:
        self._call(self.ports.edge_admin, "/weights", "PUT", dict(weights))

    def snapshot(self) -> dict[str, Any]:
        return self._call(self.ports.monitor, "/snapshot")

    def edge_counts(self, upstream: str) -> Counts:
        """Requests and server errors the edge has seen for one upstream since it started."""
        text = self._call(self.ports.edge_admin, "/metrics")
        requests = errors = 0.0
        for family in text_string_to_metric_families(text):
            for sample in family.samples:
                if sample.name == "edge_requests_total" and sample.labels.get("upstream") == upstream:
                    requests += sample.value
                    if sample.labels.get("code_class") == "5xx":
                        errors += sample.value
        return Counts(requests, errors)

    def wait_ready(self, names: Sequence[str], timeout: float) -> None:
        deadline = time.monotonic() + timeout
        waiting = list(names)
        while True:
            try:
                status = self.status()
                waiting = [name for name in names if not status[name]["ready"]]
            except (OSError, RuntimeError):
                pass
            if not waiting:
                return
            if time.monotonic() >= deadline:
                raise TimeoutError(f"not ready after {timeout:.0f} s: {', '.join(waiting)}")
            time.sleep(0.25)
