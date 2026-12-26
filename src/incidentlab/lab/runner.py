"""Run one drill from a clean start and write down what happened.

    fresh lab -> steady traffic -> wait until it is boring -> break it -> wait for the alert
              -> runbook step, where one is needed -> wait until it is healthy again -> record

Every time in a record comes from an event another process wrote, or from a request the load
generator timed. Nothing is estimated or filled in. Where a runbook step is needed the drill runs it
the moment its condition holds, so those recovery times leave out how long a person takes to react.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

from incidentlab import certs, events
from incidentlab.lab import record
from incidentlab.lab.load import Load, Stats
from incidentlab.lab.scenarios import NEW_SLOT, Check, Context, DrillError, Observed, Scenario, threshold_for
from incidentlab.platform import slo
from incidentlab.platform.stack import REPO_ROOT, LabClient, Layout, Ports
from incidentlab.store import Store

log = logging.getLogger("drill")

STABLE_SECONDS = 5  # healthy seconds in a row before the drill calls it recovered
READY_TIMEOUT_SECONDS = 60.0
WAIT_CAP_SECONDS = 180.0  # no single wait may hang a drill for longer than this
RESOLVE_TIMEOUT_SECONDS = 60.0
COOLDOWN_SECONDS = 3.0
DRAIN_TIMEOUT_SECONDS = 20.0
STOP_TIMEOUT_SECONDS = 25.0
BOOT_PROCESSES = ("edge", "api-a", "worker", "monitor")

T = TypeVar("T")


@dataclass(frozen=True)
class Options:
    port_base: int = 47300
    rps: float = 20.0
    state_root: Path = REPO_ROOT / ".lab" / "drills"
    runs_dir: Path = REPO_ROOT / "runs"
    keep_state: bool = False


@dataclass(frozen=True)
class Measurement:
    started_at: float
    ended_at: float
    marks: dict[str, float | None]
    samples: list[dict[str, Any]]
    events: list[dict[str, Any]]
    impact: Stats
    impact_window_s: float
    orders: dict[str, int]  # every order the customer was told was accepted, by where it ended up


def _metric(values: Sequence[dict[str, Any]], name: str, **labels: str) -> float | None:
    found = [
        value["value"]
        for value in values
        if value["name"] == name and all(value["labels"].get(key) == wanted for key, wanted in labels.items())
    ]
    return max(found) if found else None


class Sampler:
    """Once a second: what the customer saw in that second, and what the monitor knew at the end of it."""

    def __init__(self, client: LabClient, load: Load, objective: str, windows: Sequence[str]) -> None:
        self.client = client
        self.load = load
        self.objective = objective
        self.windows = tuple(windows)
        self.samples: list[dict[str, Any]] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self, started_at: float) -> None:
        self._thread = threading.Thread(target=self._run, args=(started_at,), name="sampler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _run(self, started_at: float) -> None:
        second = 1
        while not self._stop.wait(max(0.0, started_at + second - time.time())):
            self.samples.append(self.sample(started_at + second))
            second += 1

    def sample(self, now: float) -> dict[str, Any]:
        stats = self.load.stats(now - 1.0, now)
        try:
            view = self.client.snapshot()
        except (OSError, RuntimeError, ValueError):
            view = {}  # a missed scrape is recorded as missing, never as zero
        values = view.get("values", [])
        burns = [view.get("burn", {}).get(self.objective, {}).get(window) for window in self.windows]
        return {
            "ts": now,
            "requests": stats.requests,
            "failed": stats.failed,
            "rps": float(stats.requests),
            "error_ratio": stats.error_ratio,
            "p95_ms": stats.p95_ms,
            "queue_age_s": _metric(values, "queue_oldest_age_seconds"),
            "memory_ratio": _metric(values, "lab_process_memory_utilisation"),
            "cert_remaining_s": _metric(values, "probe_cert_seconds_remaining"),
            "probe_ok": _metric(values, "probe_success"),
            "canary_weight": _metric(values, "edge_upstream_weight", upstream=NEW_SLOT),
            # The alert needs both windows above the threshold, so the lower one decides.
            "burn_rate": min(burns) if burns and all(burn is not None for burn in burns) else None,
        }


def _wait_for[T](probe: Callable[[], T | None], timeout: float, poll: float = 0.2) -> T | None:
    deadline = time.monotonic() + timeout
    while True:
        found = probe()
        if found is not None and found is not False:
            return found
        if time.monotonic() >= deadline:
            return None
        time.sleep(poll)


def _first(items: Sequence[dict[str, Any]], wanted: Callable[[dict[str, Any]], bool]) -> dict[str, Any] | None:
    return next((item for item in items if wanted(item)), None)


def recovered_at(
    samples: Sequence[dict[str, Any]], after: float, healthy: Callable[[dict[str, Any]], bool]
) -> float | None:
    """The start of the first run of STABLE_SECONDS healthy seconds that ended after `after`."""
    later = [sample for sample in samples if sample["ts"] > after]
    for index in range(len(later) - STABLE_SECONDS + 1):
        if all(healthy(sample) for sample in later[index : index + STABLE_SECONDS]):
            return max(after, later[index]["ts"] - 1.0)
    return None


def _require_free_ports(ports: Ports) -> None:
    wanted = [ports.supervisor, ports.monitor, ports.worker, ports.edge_admin, ports.edge, ports.api("a")]
    for port in [*wanted, ports.api("b")]:
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind(("127.0.0.1", port))
            except OSError as error:
                raise DrillError(f"port {port} is in use. Is another lab running on base {ports.base}?") from error


def _start_lab(layout: Layout, scenario: Scenario) -> subprocess.Popen[bytes]:
    env = {
        **os.environ,
        "LAB_STATE_DIR": str(layout.state_dir),
        "LAB_PORT_BASE": str(layout.ports.base),
        "LAB_BOOT_OVERRIDES": json.dumps({name: dict(extra) for name, extra in scenario.boot_overrides.items()}),
    }
    with open(layout.state_dir / "supervisor.log", "ab") as output:
        # Its own session: the lab and everything it starts can be stopped as one group.
        return subprocess.Popen(
            [sys.executable, "-m", "incidentlab.cli", "up"],
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )


def _stop_lab(lab: subprocess.Popen[bytes]) -> None:
    if lab.poll() is None:
        lab.terminate()
        try:
            lab.wait(STOP_TIMEOUT_SECONDS)
            return
        except subprocess.TimeoutExpired:
            log.warning("the lab did not stop in time and was killed")
    # The supervisor is gone or stuck: whatever it started is still in its process group.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(lab.pid, signal.SIGKILL)
    lab.wait()


def _stop_children(context: Context) -> None:
    for child in context.children:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


def _require_steady(context: Context, started_at: float) -> None:
    stats = context.load.stats(started_at, time.time())
    firing = [alert["alert"] for alert in context.client.snapshot()["firing"]]
    if stats.requests == 0 or stats.failed or firing:
        raise DrillError(
            "the lab was not healthy before the drill, so nothing was injected: "
            f"{stats.requests} requests, {stats.failed} failed, alerts firing: {firing or 'none'}"
        )


MISSING = "missing"  # the customer holds a 202 for it and the database has no such order


def accepted_orders(accepted: Sequence[str], statuses: Mapping[str, str]) -> dict[str, int]:
    """Where each accepted order ended up. Counted by id, so an order that was never stored shows as missing."""
    counts: dict[str, int] = {}
    for order_id in accepted:
        status = statuses.get(order_id, MISSING)
        counts[status] = counts.get(status, 0) + 1
    return counts


def _drained_orders(layout: Layout, accepted: Sequence[str], expected_failed: int) -> dict[str, int]:
    """The fate of every accepted order once the queue has had time to empty. Call after the load has stopped."""
    with Store(layout.database_url) as store:

        def settled() -> dict[str, int] | None:
            counts = accepted_orders(accepted, store.order_statuses())
            return counts if counts.get("queued", 0) == 0 and counts.get("failed", 0) >= expected_failed else None

        return _wait_for(settled, DRAIN_TIMEOUT_SECONDS, poll=0.5) or accepted_orders(accepted, store.order_statuses())


def _drill(scenario: Scenario, context: Context, sampler: Sampler, spec: slo.Spec) -> dict[str, float | None]:
    """Inject, wait for detection, respond, wait for recovery. Returns the marks in epoch seconds."""
    marks: dict[str, float | None] = dict.fromkeys(("injected", "detected", "mitigated", "recovered", "resolved"))
    injected = events.emit("lab", "inject", scenario.inject_text, role="inject")["ts"]
    marks["injected"] = injected
    scenario.inject(context)

    def since() -> list[dict[str, Any]]:
        return events.read(context.layout.events_file, injected)

    def alert(state: str) -> Callable[[dict[str, Any]], bool]:
        return lambda event: event.get("alert") == scenario.expected_alert and event.get("state") == state

    fired = _wait_for(lambda: _first(since(), alert("firing")), scenario.detect_budget_s * 2 + 30)
    if fired is None:
        return marks
    marks["detected"] = fired["ts"]

    if scenario.respond is not None and _wait_for(lambda: scenario.respond_ready(since()), WAIT_CAP_SECONDS):
        events.emit("operator", "runbook", scenario.respond_text or "Runbook step", role="operator")
        scenario.respond(context)
    mitigation = _wait_for(lambda: _first(since(), scenario.mitigated_by), WAIT_CAP_SECONDS)
    if mitigation is None:
        return marks
    marks["mitigated"] = mitigation["ts"]

    threshold = threshold_for(spec, scenario.focus.threshold_alert)

    def healthy(sample: dict[str, Any]) -> bool:
        return sample["requests"] > 0 and sample["failed"] == 0 and scenario.healthy(sample, threshold)

    marks["recovered"] = _wait_for(
        lambda: recovered_at(sampler.samples, mitigation["ts"], healthy), WAIT_CAP_SECONDS, poll=0.5
    )
    if any(known.name == scenario.expected_alert for known in spec.notifications):
        return marks  # a one-off notification has nothing to resolve
    marks["resolved"] = _wait_for(lambda: cleared_at(since(), scenario.expected_alert), RESOLVE_TIMEOUT_SECONDS)
    return marks


def cleared_at(found: Sequence[dict[str, Any]], name: str) -> float | None:
    """When the alert last cleared, or None while its latest word is still "firing".

    The first "resolved" is not enough: a crash clears a memory alert too, and the alert fires
    again as soon as the restarted process has leaked its way back up.
    """
    states = [event for event in found if event.get("alert") == name and event.get("state")]
    return states[-1]["ts"] if states and states[-1]["state"] == "resolved" else None


def _measure(scenario: Scenario, layout: Layout, spec: slo.Spec, options: Options) -> Measurement:
    client = LabClient(layout.ports)
    client.wait_ready(BOOT_PROCESSES, READY_TIMEOUT_SECONDS)
    load = Load(layout.edge_url, str(layout.tls_dir / certs.CA_CERT), rps=options.rps)
    context = Context(layout, client, load)
    fast = spec.burn_policies[0]
    sampler = Sampler(LabClient(layout.ports, timeout=1.0), load, scenario.protects, (fast.long, fast.short))
    load.start()
    started_at = time.time()
    sampler.start(started_at)
    try:
        time.sleep(scenario.baseline_seconds)
        _require_steady(context, started_at)
        marks = _drill(scenario, context, sampler, spec)
        time.sleep(COOLDOWN_SECONDS)
        sampler.stop()
        load.stop()  # no new orders from here on, so every accepted one can be followed to its end
        orders = _drained_orders(layout, load.accepted(), scenario.expected_failed_orders)
    finally:
        sampler.stop()
        load.stop()
        _stop_children(context)
    ended_at = time.time()
    injected = marks["injected"] or started_at
    until = marks["recovered"] or ended_at
    return Measurement(
        started_at=started_at,
        ended_at=ended_at,
        marks=marks,
        samples=sampler.samples,
        events=events.read(layout.events_file, started_at),
        impact=load.stats(injected, until),
        impact_window_s=until - injected,
        orders=orders,
    )


def _seconds(value: float | None) -> str:
    return "never" if value is None else f"{value:.1f} s"


def checks(scenario: Scenario, measured: Measurement, spec: slo.Spec) -> list[Check]:
    """The automatic verdict: did the system notice and recover the way the scenario says it must?"""
    marks = measured.marks
    injected = marks["injected"] or measured.started_at

    def after_injection(name: str) -> float | None:
        return None if marks[name] is None else marks[name] - injected

    detect, recover = after_injection("detected"), after_injection("recovered")
    since = [event for event in measured.events if event["ts"] >= injected]
    operator_steps = sum(1 for event in since if event.get("role") == "operator")
    counts = measured.orders
    waiting, failed, missing = counts.get("queued", 0), counts.get("failed", 0), counts.get(MISSING, 0)
    others = sorted({event["alert"] for event in since if event.get("state") == "firing"} - {scenario.expected_alert})
    surprising = [name for name in others if name not in scenario.also_fires]
    found = [
        Check(
            f"{scenario.expected_alert} fired",
            detect is not None and detect <= scenario.detect_budget_s,
            _seconds(detect),
            f"within {scenario.detect_budget_s:.0f} s",
        ),
        Check(
            "Service healthy again",
            recover is not None and recover <= scenario.recover_budget_s,
            _seconds(recover),
            f"within {scenario.recover_budget_s:.0f} s",
        ),
        Check(
            "Recovered without a person" if scenario.healing == "self" else "The runbook step fixed it",
            recover is not None and operator_steps == (0 if scenario.healing == "self" else 1),
            f"{operator_steps} runbook step" + ("" if operator_steps == 1 else "s"),
            "0 runbook steps" if scenario.healing == "self" else "1 runbook step",
        ),
        Check(
            "No accepted order was lost",
            sum(counts.values()) > 0 and missing == 0 and waiting == 0 and failed == scenario.expected_failed_orders,
            f"{sum(counts.values())} accepted, {counts.get('done', 0)} fulfilled, {failed} dead-lettered, "
            f"{waiting} still waiting, {missing} missing",
            f"{scenario.expected_failed_orders} dead-lettered, 0 still waiting, 0 missing",
        ),
        Check(
            "No alert fired that the scenario does not explain",
            not surprising,
            ("also fired: " + ", ".join(others)) if others else "no other alert",
            ("at most " + ", ".join(scenario.also_fires)) if scenario.also_fires else "no other alert",
        ),
    ]
    if not any(known.name == scenario.expected_alert for known in spec.notifications):
        # Judged on the whole run: the alert's last word must be "resolved", cooldown included.
        quiet = cleared_at(since, scenario.expected_alert)
        found.append(
            Check(
                "The alert cleared by itself and stayed clear",
                marks["resolved"] is not None and quiet is not None,
                "fired again before the run ended"
                if marks["resolved"] is not None and quiet is None
                else _seconds(after_injection("resolved")),
                "clear when the run ends",
            )
        )
    observed = Observed(since, [s for s in measured.samples if s["ts"] >= injected], marks, measured.impact)
    return [*found, *scenario.extra_checks(observed)]


@dataclass
class _EventsFile:
    """Point this process's events at the lab's file for the length of a drill, then put things back."""

    path: Path
    _previous: str | None = field(default=None, init=False)

    def __enter__(self) -> None:
        self._previous = os.environ.get("LAB_EVENTS_FILE")
        os.environ["LAB_EVENTS_FILE"] = str(self.path)

    def __exit__(self, *_exc: object) -> None:
        if self._previous is None:
            os.environ.pop("LAB_EVENTS_FILE", None)
        else:
            os.environ["LAB_EVENTS_FILE"] = self._previous


def run(scenario: Scenario, options: Options | None = None) -> tuple[dict[str, Any], Path]:
    """Run one drill. Returns the run record and where it was written."""
    options = options or Options()
    run_id = f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{scenario.id}"
    layout = Layout((options.state_root / run_id).resolve(), Ports(options.port_base))
    spec = slo.load(layout.slo_file)
    _require_free_ports(layout.ports)
    code = record.commit(REPO_ROOT)  # read before the lab starts: a commit made during the drill is not what ran
    layout.state_dir.mkdir(parents=True)  # fails if it exists: a drill never reuses or removes older state
    started_at = time.time()
    lab = _start_lab(layout, scenario)
    try:
        with _EventsFile(layout.events_file):
            measured = _measure(scenario, layout, spec, options)
    except Exception as error:
        # Not a result, but it happened: leave a record so the count of runs stays honest.
        reason = f"{type(error).__name__}: {error}"
        record.write(
            record.aborted(scenario, run_id, started_at, reason, record.environment(spec, options.rps), code),
            options.runs_dir,
        )
        raise
    finally:
        _stop_lab(lab)
    result = record.build(
        scenario=scenario,
        run_id=run_id,
        measured=measured,
        checks=checks(scenario, measured, spec),
        threshold=threshold_for(spec, scenario.focus.threshold_alert),
        environment=record.environment(spec, options.rps),
        commit=code,
    )
    path = record.write(result, options.runs_dir)
    if result["passed"] and not options.keep_state:
        shutil.rmtree(layout.state_dir)  # created above by this run; a failed run keeps its logs
    return result, path
