"""The lab's stand-in for Prometheus and Alertmanager.

Every second it scrapes the `/metrics` of each process, probes the edge from outside as a customer
would, evaluates the objectives in slo/slos.yaml and reports alerts as events. It keeps a few
minutes of samples in memory and nothing else.

Two details matter and are easy to get wrong:

- A burn rate is computed from counter increases, and a counter drops to zero when its process
  restarts. `Samples.increase` treats a drop as a restart, not as negative traffic.
- An expired certificate and a dead process produce no server-side errors at all. Only the probe,
  which connects from outside, can see them.
- A burn alert is not judged until the monitor has watched for the whole of its long window. A lab
  starts with no history, and a window that is mostly empty turns a handful of errors into a large
  ratio. Prometheus has the same weakness in the first hours of a new environment; here every drill
  is a new environment, so the monitor waits instead.
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import signal
import ssl
import threading
import time
import urllib.request
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from prometheus_client import CONTENT_TYPE_LATEST, Gauge, generate_latest
from prometheus_client.parser import text_string_to_metric_families

from incidentlab import certs, config, events, telemetry
from incidentlab.platform import slo

log = logging.getLogger("monitor")

BURN = Gauge("slo_burn_rate", "Error budget burn rate per objective and window.", ["slo", "window"])
FIRING = Gauge("alert_firing", "1 while the alert is firing.", ["alertname"])
PROBE_SUCCESS = Gauge("probe_success", "1 when the outside probe of the target succeeded.", ["target"])
PROBE_CERT = Gauge("probe_cert_seconds_remaining", "Validity left on the certificate the target presented.", ["target"])
SCRAPE_UP = Gauge("scrape_up", "1 when the last scrape of the target succeeded.", ["target"])

COUNTER_TYPES = {"counter", "histogram", "summary"}
# A gauge older than this many scrape intervals is treated as missing, not as current.
STALE_AFTER_INTERVALS = 3

SeriesKey = tuple[str, tuple[tuple[str, str], ...]]


def series_key(name: str, labels: Mapping[str, str]) -> SeriesKey:
    return name, tuple(sorted(labels.items()))


class Samples:
    """Recent samples per time series."""

    def __init__(self, retention_seconds: float) -> None:
        self.retention = retention_seconds
        self._points: dict[SeriesKey, deque[tuple[float, float]]] = {}

    def add(self, ts: float, name: str, labels: Mapping[str, str], value: float, born_at: float | None = None) -> None:
        """Store one sample.

        `born_at` is the time of the previous scrape of the same target. When a counter series shows
        up that was not there at that scrape, it started from zero in between, so a zero is recorded
        at `born_at`. Without this the first error of a kind would never be counted.
        """
        key = series_key(name, labels)
        points = self._points.get(key)
        if points is None:
            points = self._points[key] = deque()
            if born_at is not None:
                points.append((born_at, 0.0))
        points.append((ts, value))
        while points and points[0][0] < ts - self.retention:
            points.popleft()

    def increase(self, selector: slo.Selector, window: float, now: float) -> float:
        """How much the matching counters grew during the window, summed over series."""
        start = now - window
        total = 0.0
        for (name, labels), points in self._points.items():
            if not selector.matches(name, dict(labels)):
                continue
            previous: float | None = None
            for ts, value in points:
                if ts >= start and previous is not None:
                    # A counter never goes down, so a lower value means the process restarted from zero.
                    total += value - previous if value >= previous else value
                previous = value
        return total

    def latest(self, selector: slo.Selector, now: float, max_age: float) -> list[tuple[dict[str, str], float]]:
        fresh = []
        for (name, labels), points in self._points.items():
            if selector.matches(name, dict(labels)) and points and now - points[-1][0] <= max_age:
                fresh.append((dict(labels), points[-1][1]))
        return fresh

    def snapshot(self, now: float, max_age: float) -> list[dict[str, Any]]:
        return [
            {"name": name, "labels": dict(labels), "value": points[-1][1]}
            for (name, labels), points in self._points.items()
            if points and now - points[-1][0] <= max_age
        ]


@dataclass
class _AlertState:
    pending_since: float | None = None
    firing_since: float | None = None
    detail: dict[str, Any] = field(default_factory=dict)


class AlertBook:
    """Which alerts are pending or firing. An alert fires once its condition has held for `hold` seconds."""

    def __init__(self) -> None:
        self._states: dict[str, _AlertState] = {}

    def update(self, name: str, condition: bool, now: float, hold: float, detail: dict[str, Any]) -> str | None:
        """Record the latest evaluation. Returns "firing" or "resolved" when the state changed."""
        state = self._states.setdefault(name, _AlertState())
        state.detail = detail
        if not condition:
            was_firing = state.firing_since is not None
            state.pending_since = state.firing_since = None
            return "resolved" if was_firing else None
        if state.pending_since is None:
            state.pending_since = now
        if state.firing_since is None and now - state.pending_since >= hold:
            state.firing_since = now
            return "firing"
        return None

    def firing(self) -> list[dict[str, Any]]:
        return [
            {"alert": name, "since": state.firing_since, **state.detail}
            for name, state in sorted(self._states.items())
            if state.firing_since is not None
        ]


@dataclass(frozen=True)
class ProbeResult:
    success: bool
    cert_seconds_remaining: float | None
    error: str | None = None


def probe_edge(host: str, port: int, ca_path: str, timeout: float = 1.0) -> ProbeResult:
    """Connect to the edge the way a customer's client does: verify the certificate, ask for /healthz."""
    der: bytes | None = None
    error: str | None = None
    success = False
    try:
        connection = http.client.HTTPSConnection(
            host, port, timeout=timeout, context=ssl.create_default_context(cafile=ca_path)
        )
        try:
            connection.connect()
            der = connection.sock.getpeercert(binary_form=True)
            connection.request("GET", "/healthz")
            status = connection.getresponse().status
            success = status == 200
            error = None if success else f"status {status}"
        finally:
            connection.close()
    except (OSError, http.client.HTTPException) as failure:
        error = str(failure) or type(failure).__name__
    if der is None:
        der = _presented_certificate(host, port, timeout)
    remaining = certs.from_der(der).remaining(time.time()) if der else None
    return ProbeResult(success, remaining, error)


def _presented_certificate(host: str, port: int, timeout: float) -> bytes | None:
    """Read the certificate without trusting it, to report how long it has left even when it is invalid."""
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    try:
        connection = http.client.HTTPSConnection(host, port, timeout=timeout, context=context)
        try:
            connection.connect()
            return connection.sock.getpeercert(binary_form=True)
        finally:
            connection.close()
    except OSError:
        return None


def fetch(url: str, timeout: float = 0.8) -> str:
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return response.read().decode()


class Monitor:
    def __init__(
        self,
        spec: slo.Spec,
        targets: Mapping[str, str],
        probe: Callable[[], ProbeResult] | None = None,
        scrape: Callable[[str], str] = fetch,
        clock: Callable[[], float] = time.time,
        interval: float = 1.0,
    ) -> None:
        self.spec = spec
        self.targets = dict(targets)
        self.probe = probe
        self.scrape = scrape
        self.clock = clock
        self.interval = interval
        longest = max(spec.lab_seconds(policy.long) for policy in spec.burn_policies)
        self.samples = Samples(retention_seconds=longest + 10 * interval)
        self.alerts = AlertBook()
        self._burn: dict[str, dict[str, float | None]] = {}
        self._started = clock()
        self._last_scrape: dict[str, float] = {}
        self._lock = threading.Lock()

    def tick(self) -> list[dict[str, Any]]:
        """One round: scrape, probe, evaluate. Returns the alert events it emitted."""
        now = self.clock()
        with self._lock:
            for target, url in self.targets.items():
                self._scrape_target(target, url, now)
            if self.probe is not None:
                self._record_probe(self.probe(), now)
            return self._evaluate(now)

    def _scrape_target(self, target: str, url: str, now: float) -> None:
        try:
            families = list(text_string_to_metric_families(self.scrape(url)))
        except Exception:
            # A stopped process is a normal state here (the idle API slot), not an error worth a log line.
            SCRAPE_UP.labels(target).set(0)
            self.samples.add(now, "scrape_up", {"target": target}, 0.0)
            return
        SCRAPE_UP.labels(target).set(1)
        self.samples.add(now, "scrape_up", {"target": target}, 1.0)
        born_at = self._last_scrape.get(target)
        for family in families:
            cumulative = family.type in COUNTER_TYPES
            for sample in family.samples:
                if sample.name.endswith("_created"):
                    continue
                # Like Prometheus's `instance` label: two API slots export the same series names.
                labels = {**sample.labels, "target": target}
                self.samples.add(now, sample.name, labels, sample.value, born_at if cumulative else None)
        self._last_scrape[target] = now

    def _record_probe(self, result: ProbeResult, now: float) -> None:
        labels = {"target": "edge"}
        PROBE_SUCCESS.labels("edge").set(1 if result.success else 0)
        self.samples.add(now, "probe_success", labels, 1.0 if result.success else 0.0)
        if result.cert_seconds_remaining is not None:
            PROBE_CERT.labels("edge").set(result.cert_seconds_remaining)
            self.samples.add(now, "probe_cert_seconds_remaining", labels, result.cert_seconds_remaining)

    def _evaluate(self, now: float) -> list[dict[str, Any]]:
        emitted = []
        for objective in self.spec.slos:
            for policy in self.spec.burn_policies:
                burns = []
                for window in (policy.long, policy.short):
                    seconds = self.spec.lab_seconds(window)
                    ratio = slo.error_ratio(
                        objective, lambda selector, s=seconds: self.samples.increase(selector, s, now)
                    )
                    burn = None if ratio is None else slo.burn_rate(ratio, objective)
                    BURN.labels(objective.name, window).set(burn or 0.0)
                    self._burn.setdefault(objective.name, {})[window] = burn
                    burns.append(burn)
                # Both windows must agree: the long one says it matters, the short one says it is still happening.
                watched_whole_window = now - self._started >= self.spec.lab_seconds(policy.long)
                condition = watched_whole_window and all(burn is not None and burn > policy.burn for burn in burns)
                detail = {
                    "severity": policy.severity,
                    "protects": objective.name,
                    "runbook": objective.runbook,
                    "summary": f"{objective.name} is burning its error budget {burns[0] or 0:.0f} times too fast",
                }
                emitted += self._transition(slo.burn_alert_name(objective, policy), condition, now, 0.0, detail)
        max_age = STALE_AFTER_INTERVALS * self.interval
        for alert in self.spec.alerts:
            values = [value for _labels, value in self.samples.latest(alert.selector, now, max_age)]
            detail = {
                "severity": alert.severity,
                "protects": alert.protects,
                "runbook": alert.runbook,
                "summary": alert.summary,
            }
            condition = any(alert.breached(value, lab=True) for value in values)
            emitted += self._transition(alert.name, condition, now, self.spec.lab_seconds(alert.hold), detail)
        return emitted

    def _transition(
        self, name: str, condition: bool, now: float, hold: float, detail: dict[str, Any]
    ) -> list[dict[str, Any]]:
        change = self.alerts.update(name, condition, now, hold, detail)
        if change is None:
            return []
        FIRING.labels(name).set(1 if change == "firing" else 0)
        text = f"{name}: {detail['summary']}" if change == "firing" else f"{name} resolved"
        role = "detect" if change == "firing" else "recover"
        return [events.emit("monitor", "alert", text, role=role, alert=name, state=change, **detail)]

    def view(self) -> dict[str, Any]:
        """Everything the lab runner needs in one call: the latest sample of each series and the firing alerts."""
        now = self.clock()
        with self._lock:
            return {
                "ts": now,
                "values": self.samples.snapshot(now, STALE_AFTER_INTERVALS * self.interval),
                "burn": {name: dict(windows) for name, windows in self._burn.items()},
                "firing": self.alerts.firing(),
            }

    def run_forever(self, stop: threading.Event) -> None:
        while not stop.is_set():
            started = time.monotonic()
            try:
                self.tick()
            except Exception:
                log.exception("evaluation round failed")
            stop.wait(max(0.0, self.interval - (time.monotonic() - started)))


def http_server(monitor: Monitor, host: str, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/healthz":
                self._reply(200, "application/json", b'{"status":"ok"}')
            elif self.path == "/snapshot":
                self._reply(200, "application/json", json.dumps(monitor.view()).encode())
            elif self.path == "/metrics":
                self._reply(200, CONTENT_TYPE_LATEST, generate_latest())
            else:
                self._reply(404, "text/plain", b"not found")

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


def _probe_from(env: Mapping[str, str]) -> Callable[[], ProbeResult] | None:
    target = env.get("MONITOR_PROBE")
    if not target:
        return None
    host, _, port = target.partition(":")
    ca_path = env["MONITOR_CA"]
    return lambda: probe_edge(host, int(port), ca_path)


def main(env: Mapping[str, str] | None = None, stop: threading.Event | None = None) -> None:
    env = os.environ if env is None else env
    telemetry.setup_logging("monitor")
    spec = slo.load(env.get("SLO_FILE", "slo/slos.yaml"))
    targets = config.parse_pairs(env.get("MONITOR_TARGETS", ""))
    interval = float(env.get("MONITOR_INTERVAL", "1"))
    monitor = Monitor(spec, targets, _probe_from(env), interval=interval)
    server = http_server(monitor, env.get("HOST", "127.0.0.1"), config.port("MONITOR_PORT", 9102, env))
    stop = stop or threading.Event()
    if threading.current_thread() is threading.main_thread():
        for signal_number in (signal.SIGTERM, signal.SIGINT):
            signal.signal(signal_number, lambda *_: stop.set())
    log.info("watching %s", ", ".join(targets) or "nothing")
    monitor.run_forever(stop)
    server.shutdown()


def iter_alert_names(spec: slo.Spec) -> Iterable[str]:
    """Every alert the lab can raise, for documentation and tests."""
    for objective in spec.slos:
        for policy in spec.burn_policies:
            yield slo.burn_alert_name(objective, policy)
    yield from (alert.name for alert in spec.alerts)
    yield from (notification.name for notification in spec.notifications)


if __name__ == "__main__":
    main()
