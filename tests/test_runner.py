"""The drill runner's judgement: when a run counts as recovered, and what verdict a measurement gets.

No test here starts the lab. The orchestration is driven with a scenario whose inject and respond
steps only write events, which is all the runner ever sees of a real failure too.
"""

from __future__ import annotations

import dataclasses
import os
import socket
import subprocess
import sys
import time
import types
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from incidentlab import events
from incidentlab.lab import record, runner
from incidentlab.lab.load import Stats
from incidentlab.lab.runner import Measurement, Options, Sampler
from incidentlab.lab.scenarios import BY_ID, NEW_SLOT, Context, DrillError, Scenario
from incidentlab.platform import slo
from incidentlab.platform.stack import Layout, Ports
from incidentlab.store import Store

IGNORES_SIGTERM = (
    "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready', flush=True); time.sleep(30)"
)


def seconds(*healthy: bool, start: float = 100.0) -> list[dict[str, Any]]:
    return [{"ts": start + index + 1, "healthy": ok} for index, ok in enumerate(healthy)]


def is_healthy(sample: Mapping[str, Any]) -> bool:
    return bool(sample["healthy"])


# --- recovered_at -----------------------------------------------------------------------------------


def test_recovery_is_dated_to_the_start_of_the_first_stable_run_of_healthy_seconds() -> None:
    samples = seconds(False, False, *[True] * runner.STABLE_SECONDS)

    assert runner.recovered_at(samples, after=100.0, healthy=is_healthy) == 102.0


def test_a_healthy_spell_that_is_too_short_does_not_count_as_recovered() -> None:
    samples = seconds(*[True] * (runner.STABLE_SECONDS - 1), False, True, True)

    assert runner.recovered_at(samples, after=100.0, healthy=is_healthy) is None


def test_a_relapse_moves_recovery_to_the_run_that_held() -> None:
    samples = seconds(True, True, False, *[True] * runner.STABLE_SECONDS)

    assert runner.recovered_at(samples, after=100.0, healthy=is_healthy) == 103.0


def test_seconds_before_the_mitigation_do_not_count_towards_recovery() -> None:
    samples = seconds(*[True] * (runner.STABLE_SECONDS + 3))

    recovered = runner.recovered_at(samples, after=103.5, healthy=is_healthy)

    assert recovered == 103.5, "recovery cannot be earlier than the mitigation it follows"


def test_no_samples_after_the_mitigation_means_not_recovered_yet() -> None:
    assert runner.recovered_at(seconds(True, True, True), after=200.0, healthy=is_healthy) is None
    assert runner.recovered_at([], after=0.0, healthy=is_healthy) is None


# --- cleared_at -------------------------------------------------------------------------------------


def alert_event(ts: float, name: str, state: str) -> dict[str, Any]:
    return {
        "ts": ts,
        "source": "monitor",
        "kind": "alert",
        "role": "detect",
        "alert": name,
        "state": state,
        "text": name,
    }


def test_an_alert_is_clear_from_its_last_resolved_event() -> None:
    found = [alert_event(10, "MemoryNearLimit", "firing"), alert_event(30, "MemoryNearLimit", "resolved")]

    assert runner.cleared_at(found, "MemoryNearLimit") == 30


def test_an_alert_that_fired_again_after_clearing_is_not_clear() -> None:
    found = [
        alert_event(10, "MemoryNearLimit", "firing"),
        alert_event(30, "MemoryNearLimit", "resolved"),
        alert_event(45, "MemoryNearLimit", "firing"),
    ]

    assert runner.cleared_at(found, "MemoryNearLimit") is None, "a crash clears a memory alert too, for a while"


def test_cleared_at_only_listens_to_the_alert_it_was_asked_about() -> None:
    found = [alert_event(10, "MemoryNearLimit", "firing"), alert_event(30, "QueueStalled", "resolved")]

    assert runner.cleared_at(found, "MemoryNearLimit") is None
    assert runner.cleared_at(found, "QueueStalled") == 30
    assert runner.cleared_at([], "QueueStalled") is None


# --- the fate of accepted orders --------------------------------------------------------------------


def test_accepted_orders_are_counted_by_where_they_ended_up() -> None:
    statuses = {"a": "done", "b": "done", "c": "failed", "d": "queued", "never-told-the-customer": "done"}

    counts = runner.accepted_orders(["a", "b", "c", "d"], statuses)

    assert counts == {"done": 2, "failed": 1, "queued": 1}


def test_an_order_the_customer_holds_a_receipt_for_but_the_database_never_saw_is_missing() -> None:
    counts = runner.accepted_orders(["a", "lost"], {"a": "done"})

    assert counts == {"done": 1, runner.MISSING: 1}
    assert runner.accepted_orders([], {"a": "done"}) == {}


def test_drained_orders_reads_the_fate_of_each_accepted_order_from_the_lab_database(prepared_layout: Layout) -> None:
    store = Store(prepared_layout.database_url)
    fulfilled = store.create_order("fulfilled", [], now=1.0)
    job = store.claim(1.0, 5.0).job
    assert job is not None
    store.complete(job.id, job.attempts, 100, 2.0)
    store.engine.dispose()

    counts = runner._drained_orders(prepared_layout, [fulfilled, "an-id-the-database-never-saw"], expected_failed=0)

    assert counts == {"done": 1, runner.MISSING: 1}


def test_drained_orders_reports_what_is_still_waiting_when_the_queue_does_not_empty_in_time(
    prepared_layout: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner, "DRAIN_TIMEOUT_SECONDS", 0.0)
    store = Store(prepared_layout.database_url)
    stuck = store.create_order("stuck", [], now=1.0)
    store.engine.dispose()

    counts = runner._drained_orders(prepared_layout, [stuck], expected_failed=0)

    assert counts == {"queued": 1}


# --- small helpers the waits are built from ---------------------------------------------------------


def test_wait_for_returns_what_the_probe_found_as_soon_as_it_finds_it() -> None:
    answers = iter([None, False, "found"])

    assert runner._wait_for(lambda: next(answers), timeout=5.0, poll=0.001) == "found"


def test_wait_for_gives_up_with_none_after_its_timeout_but_always_looks_once() -> None:
    looked: list[int] = []

    found = runner._wait_for(lambda: looked.append(1), timeout=0.0)

    assert found is None
    assert looked == [1]


def test_wait_for_accepts_zero_as_an_answer() -> None:
    assert runner._wait_for(lambda: 0.0, timeout=0.0) == 0.0


def test_first_finds_the_earliest_matching_event() -> None:
    found = [{"kind": "step", "n": 1}, {"kind": "rollback", "n": 2}, {"kind": "rollback", "n": 3}]

    assert runner._first(found, lambda event: event["kind"] == "rollback") == {"kind": "rollback", "n": 2}
    assert runner._first(found, lambda event: event["kind"] == "promoted") is None


def test_metric_picks_the_highest_value_among_the_series_that_match_the_labels() -> None:
    values = [
        {"name": "lab_process_memory_utilisation", "labels": {"process": "api-a"}, "value": 0.4},
        {"name": "lab_process_memory_utilisation", "labels": {"process": "api-b"}, "value": 0.9},
        {"name": "edge_upstream_weight", "labels": {"upstream": "a"}, "value": 80.0},
        {"name": "edge_upstream_weight", "labels": {"upstream": "b"}, "value": 20.0},
    ]

    assert runner._metric(values, "lab_process_memory_utilisation") == 0.9
    assert runner._metric(values, "edge_upstream_weight", upstream="b") == 20.0
    assert runner._metric(values, "edge_upstream_weight", upstream="c") is None
    assert runner._metric(values, "queue_oldest_age_seconds") is None


def test_the_events_of_a_drill_go_to_the_labs_file_and_the_environment_is_put_back(
    tmp_path: Path, events_file: Path
) -> None:
    lab_events = tmp_path / "drill-events.jsonl"

    with runner._EventsFile(lab_events):
        events.emit("lab", "inject", "during the drill", role="inject")
    events.emit("lab", "info", "after the drill")

    assert [event["text"] for event in events.read(lab_events)] == ["during the drill"]
    assert [event["text"] for event in events.read(events_file)] == ["after the drill"]


def test_a_drill_started_without_an_events_file_leaves_none_set_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LAB_EVENTS_FILE")

    with runner._EventsFile(tmp_path / "drill-events.jsonl"):
        assert os.environ["LAB_EVENTS_FILE"] == str(tmp_path / "drill-events.jsonl")

    assert "LAB_EVENTS_FILE" not in os.environ


def test_a_drill_refuses_to_start_on_ports_another_lab_is_using() -> None:
    with socket.socket() as other_lab:
        other_lab.bind(("127.0.0.1", 0))
        other_lab.listen()
        taken = other_lab.getsockname()[1]
        ports = Ports(taken - (Ports(0).supervisor))

        with pytest.raises(DrillError, match=f"port {taken} is in use"):
            runner._require_free_ports(ports)


# --- the sampler ------------------------------------------------------------------------------------


class FakeMonitor:
    def __init__(self, view: Any) -> None:
        self.view = view

    def snapshot(self) -> dict[str, Any]:
        if isinstance(self.view, Exception):
            raise self.view
        return self.view


class FakeLoad:
    def __init__(self, stats: Stats) -> None:
        self.result = stats
        self.asked: list[tuple[float, float]] = []

    def stats(self, start: float, end: float) -> Stats:
        self.asked.append((start, end))
        return self.result


def value(name: str, number: float, **labels: str) -> dict[str, Any]:
    return {"name": name, "labels": labels, "value": number}


VIEW = {
    "values": [
        value("queue_oldest_age_seconds", 3.5),
        value("lab_process_memory_utilisation", 0.42, process="api-a"),
        value("probe_cert_seconds_remaining", 2900.0),
        value("probe_success", 1.0),
        value("edge_upstream_weight", 80.0, upstream="a"),
        value("edge_upstream_weight", 20.0, upstream=NEW_SLOT),
    ],
    "burn": {"availability": {"1h": 3.0, "5m": 21.0}, "latency": {"1h": 0.0, "5m": 0.0}},
    "firing": [],
}
BUSY = Stats(requests=20, failed=5, slow=1, p95_ms=140.0)


def sampler(view: Any, stats: Stats = BUSY, windows: Sequence[str] = ("1h", "5m")) -> Sampler:
    return Sampler(FakeMonitor(view), FakeLoad(stats), "availability", windows)  # type: ignore[arg-type]


def test_a_sample_joins_the_customers_last_second_with_what_the_monitor_knew() -> None:
    taking = sampler(VIEW)

    sample = taking.sample(500.0)

    assert taking.load.asked == [(499.0, 500.0)]  # type: ignore[attr-defined]
    assert sample == {
        "ts": 500.0,
        "requests": 20,
        "failed": 5,
        "rps": 20.0,
        "error_ratio": 0.25,
        "p95_ms": 140.0,
        "queue_age_s": 3.5,
        "memory_ratio": 0.42,
        "cert_remaining_s": 2900.0,
        "probe_ok": 1.0,
        "canary_weight": 20.0,
        "burn_rate": 3.0,
    }


def test_the_burn_rate_of_a_sample_is_the_lower_window_because_the_alert_needs_both() -> None:
    assert sampler(VIEW).sample(500.0)["burn_rate"] == 3.0
    assert sampler(VIEW, windows=("5m",)).sample(500.0)["burn_rate"] == 21.0


def test_a_burn_rate_with_one_window_unknown_is_unknown() -> None:
    assert sampler(VIEW, windows=("1h", "30m")).sample(500.0)["burn_rate"] is None


@pytest.mark.parametrize(
    "failure",
    [RuntimeError("GET /snapshot failed: 500"), ConnectionRefusedError("monitor is down"), ValueError("not json")],
    ids=["monitor error", "monitor down", "unreadable answer"],
)
def test_a_missed_snapshot_is_recorded_as_missing_never_as_zero(failure: Exception) -> None:
    sample = sampler(failure).sample(500.0)

    monitor_side = ("queue_age_s", "memory_ratio", "cert_remaining_s", "probe_ok", "canary_weight", "burn_rate")
    assert {name: sample[name] for name in monitor_side} == dict.fromkeys(monitor_side)
    assert (sample["requests"], sample["failed"], sample["error_ratio"]) == (20, 5, 0.25), "the customer's side stays"


def test_a_second_without_requests_has_no_error_ratio() -> None:
    sample = sampler(VIEW, Stats(requests=0, failed=0, slow=0, p95_ms=None)).sample(500.0)

    assert (sample["rps"], sample["error_ratio"], sample["p95_ms"]) == (0.0, None, None)


def test_the_sampler_takes_one_sample_at_the_end_of_each_second_until_stopped(eventually: Any) -> None:
    taking = sampler(VIEW)
    started_at = time.time() - 0.97

    taking.start(started_at)
    eventually(lambda: taking.samples)
    taking.stop()

    assert taking.samples[0]["ts"] == started_at + 1
    assert len(taking.samples) <= 2


# --- before the injection ---------------------------------------------------------------------------


def steady_context(stats: Stats, firing: Sequence[str] = ()) -> Context:
    view = {"firing": [{"alert": name} for name in firing]}
    return Context(None, FakeMonitor(view), FakeLoad(stats))  # type: ignore[arg-type]


def test_a_healthy_lab_may_be_drilled() -> None:
    runner._require_steady(steady_context(Stats(requests=1200, failed=0, slow=0, p95_ms=10.0)), started_at=0.0)


@pytest.mark.parametrize(
    ("stats", "firing", "says"),
    [
        (Stats(0, 0, 0, None), (), "0 requests"),
        (Stats(1200, 3, 0, 10.0), (), "3 failed"),
        (Stats(1200, 0, 0, 10.0), ("QueueStalled",), r"alerts firing: \['QueueStalled'\]"),
    ],
    ids=["no traffic", "failed requests", "an alert already firing"],
)
def test_nothing_is_injected_into_a_lab_that_is_not_healthy_to_begin_with(
    stats: Stats, firing: tuple[str, ...], says: str
) -> None:
    with pytest.raises(DrillError, match=f"not healthy before the drill.*{says}"):
        runner._require_steady(steady_context(stats, firing), started_at=0.0)


# --- one drill, with a failure made of events -------------------------------------------------------


class Stage:
    """A scenario reduced to the events a real failure would leave, and the samples that follow it."""

    def __init__(self, events_file: Path, base: Scenario) -> None:
        self.context = Context(types.SimpleNamespace(events_file=events_file), None, None)  # type: ignore[arg-type]
        self.sampler = types.SimpleNamespace(samples=[])
        self.steps: list[str] = []
        self.alert = base.expected_alert
        self.fires = True
        self.mitigates = True
        self.clears = True
        respond = self._respond if base.respond is not None else None
        self.scenario = dataclasses.replace(
            base,
            inject=self._inject,
            respond=respond,
            respond_ready=lambda _events: True,
            mitigated_by=lambda event: event.get("kind") == "fixed",
            healthy=lambda _sample, _threshold: True,
        )
        self._self_healing = respond is None

    def _inject(self, _context: Context) -> None:
        self.steps.append("inject")
        if self.fires:
            events.emit("monitor", "alert", "it fired", role="detect", alert=self.alert, state="firing")
        if self._self_healing:
            self._heal()

    def _respond(self, _context: Context) -> None:
        self.steps.append("respond")
        self._heal()

    def _heal(self) -> None:
        if not self.mitigates:
            return
        fixed = events.emit("lab", "fixed", "the cause is gone", role="mitigate")["ts"]
        if self.clears:
            events.emit("monitor", "alert", "it cleared", role="detect", alert=self.alert, state="resolved")
        self.sampler.samples = [
            {"ts": fixed + second, "requests": 20, "failed": 0} for second in range(1, runner.STABLE_SECONDS + 2)
        ]

    def drill(self, spec: slo.Spec) -> dict[str, float | None]:
        return runner._drill(self.scenario, self.context, self.sampler, spec)  # type: ignore[arg-type]


@pytest.fixture
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """Whatever has not happened by the first look is not going to: these stages write their events at once."""
    monkeypatch.setattr(runner, "WAIT_CAP_SECONDS", 0.0)
    monkeypatch.setattr(runner, "RESOLVE_TIMEOUT_SECONDS", 0.0)


@pytest.fixture
def stage(events_file: Path, no_waiting: None) -> Callable[[str], Stage]:
    def build(scenario_id: str) -> Stage:
        base = dataclasses.replace(BY_ID[scenario_id], detect_budget_s=-15.0)  # makes the detection wait zero
        return Stage(events_file, base)

    return build


def test_a_runbook_drill_injects_waits_for_the_alert_and_then_plays_the_operator_once(
    stage: Any, real_spec: slo.Spec, emitted: Any
) -> None:
    on_stage = stage("database-lock")

    marks = on_stage.drill(real_spec)

    assert on_stage.steps == ["inject", "respond"]
    assert [event["role"] for event in emitted()] == ["inject", "detect", "operator", "mitigate", "detect"]
    (operator,) = emitted("runbook")
    assert (operator["source"], operator["text"]) == ("operator", BY_ID["database-lock"].respond_text)
    assert all(marks[name] is not None for name in ("injected", "detected", "mitigated", "recovered", "resolved"))
    assert marks["injected"] <= marks["detected"] <= marks["mitigated"] <= marks["recovered"]


def test_every_mark_of_a_drill_is_the_time_of_an_event_another_process_wrote(
    stage: Any, real_spec: slo.Spec, emitted: Any
) -> None:
    on_stage = stage("database-lock")

    marks = on_stage.drill(real_spec)

    alerts = emitted("alert")
    assert marks["injected"] == emitted("inject")[0]["ts"]
    assert marks["detected"] == alerts[0]["ts"]
    assert marks["mitigated"] == emitted("fixed")[0]["ts"]
    assert marks["resolved"] == alerts[1]["ts"]


def test_a_self_healing_drill_never_plays_the_operator(stage: Any, real_spec: slo.Spec, emitted: Any) -> None:
    on_stage = stage("stuck-queue")

    marks = on_stage.drill(real_spec)

    assert on_stage.steps == ["inject"]
    assert emitted("runbook") == []
    assert marks["recovered"] is not None and marks["resolved"] is not None


def test_a_drill_whose_alert_never_fires_stops_there_and_takes_no_runbook_step(stage: Any, real_spec: slo.Spec) -> None:
    on_stage = stage("database-lock")
    on_stage.fires = False

    marks = on_stage.drill(real_spec)

    assert on_stage.steps == ["inject"], "an operator who was never paged does nothing"
    assert marks["injected"] is not None
    assert [marks[name] for name in ("detected", "mitigated", "recovered", "resolved")] == [None] * 4


def test_a_drill_whose_runbook_step_does_not_help_has_no_recovery_to_report(stage: Any, real_spec: slo.Spec) -> None:
    on_stage = stage("database-lock")
    on_stage.mitigates = False

    marks = on_stage.drill(real_spec)

    assert on_stage.steps == ["inject", "respond"]
    assert marks["detected"] is not None
    assert [marks[name] for name in ("mitigated", "recovered", "resolved")] == [None] * 3


def test_an_alert_that_is_still_firing_when_the_drill_gives_up_is_not_resolved(stage: Any, real_spec: slo.Spec) -> None:
    on_stage = stage("database-lock")
    on_stage.clears = False

    marks = on_stage.drill(real_spec)

    assert marks["recovered"] is not None
    assert marks["resolved"] is None


def test_a_one_off_notification_has_nothing_to_resolve(stage: Any, real_spec: slo.Spec) -> None:
    on_stage = stage("bad-release")
    on_stage.clears = False

    marks = on_stage.drill(real_spec)

    assert BY_ID["bad-release"].expected_alert in {known.name for known in real_spec.notifications}
    assert marks["recovered"] is not None
    assert marks["resolved"] is None


def test_a_second_with_failed_requests_or_none_at_all_is_not_a_healthy_one(stage: Any, real_spec: slo.Spec) -> None:
    on_stage = stage("database-lock")
    heal = on_stage._heal

    def heal_but_keep_failing() -> None:
        heal()
        on_stage.sampler.samples[2]["failed"] = 1
        on_stage.sampler.samples[4]["requests"] = 0

    on_stage._heal = heal_but_keep_failing  # type: ignore[method-assign]

    marks = on_stage.drill(real_spec)

    assert marks["mitigated"] is not None
    assert marks["recovered"] is None


# --- the verdict ------------------------------------------------------------------------------------

RESOLVED_CHECK = "The alert cleared by itself and stayed clear"
ORDERS_CHECK = "No accepted order was lost"
ALERTS_CHECK = "No alert fired that the scenario does not explain"


@pytest.fixture
def passing(measurement: Any, run_start: float, second_at: Any, real_spec: slo.Spec) -> Callable[..., Measurement]:
    """A measurement of the given scenario going exactly as it should. Tests then spoil one thing."""

    def build(scenario_id: str, extra_events: Sequence[Mapping[str, Any]] = (), **changes: Any) -> Measurement:
        scenario = BY_ID[scenario_id]
        injected_at = run_start + 60.0
        detect, recover = scenario.detect_budget_s / 2, scenario.recover_budget_s / 2
        notification = scenario.expected_alert in {known.name for known in real_spec.notifications}
        happened: list[dict[str, Any]] = [
            {"ts": injected_at, "source": "lab", "kind": "inject", "role": "inject", "text": scenario.inject_text},
            alert_event(injected_at + detect, scenario.expected_alert, "firing"),
        ]
        if scenario.healing == "runbook":
            happened.append(
                {"ts": injected_at + detect + 1, "source": "operator", "kind": "runbook", "role": "operator"}
            )
        if scenario_id == "stuck-queue":
            happened.append({"ts": injected_at + 9, "source": "supervisor", "kind": "restart", "reason": "liveness"})
        if scenario_id == "memory-leak":
            happened.append(
                {"ts": injected_at + detect + 0.5, "source": "supervisor", "kind": "restart", "reason": "memory"}
            )
        if not notification:
            happened.append(alert_event(injected_at + recover + 5, scenario.expected_alert, "resolved"))
        orders = {
            "done": 50,
            **({"failed": scenario.expected_failed_orders} if scenario.expected_failed_orders else {}),
        }
        defaults: dict[str, Any] = {
            "injected": 60.0,
            "detected": detect,
            "mitigated": detect + 2,
            "recovered": recover,
            "resolved": None if notification else recover + 5,
            "events": [*happened, *extra_events],
            "orders": orders,
        }
        return measurement(**{**defaults, **changes})

    return build


def verdict(scenario_id: str, measured: Measurement, spec: slo.Spec) -> dict[str, Any]:
    return {check.name: check for check in runner.checks(BY_ID[scenario_id], measured, spec)}


@pytest.mark.parametrize("scenario_id", list(BY_ID))
def test_a_run_that_went_as_the_scenario_says_passes_every_check(
    scenario_id: str, passing: Any, real_spec: slo.Spec
) -> None:
    found = runner.checks(BY_ID[scenario_id], passing(scenario_id), real_spec)

    assert [check.name for check in found if not check.passed] == []
    assert len(found) >= 6


def test_the_verdict_of_a_self_healing_run_names_what_it_judged(passing: Any, real_spec: slo.Spec) -> None:
    found = verdict("stuck-queue", passing("stuck-queue"), real_spec)

    assert list(found)[:6] == [
        "QueueStalled fired",
        "Service healthy again",
        "Recovered without a person",
        ORDERS_CHECK,
        ALERTS_CHECK,
        RESOLVED_CHECK,
    ]
    assert found["QueueStalled fired"].observed == f"{BY_ID['stuck-queue'].detect_budget_s / 2:.1f} s"
    assert found["QueueStalled fired"].limit == f"within {BY_ID['stuck-queue'].detect_budget_s:.0f} s"


def test_a_notification_alert_is_not_asked_to_clear(passing: Any, real_spec: slo.Spec) -> None:
    found = verdict("bad-release", passing("bad-release"), real_spec)

    assert RESOLVED_CHECK not in found
    assert "CanaryAnalysisFailed fired" in found


def test_an_alert_that_fired_later_than_its_budget_fails_the_run(passing: Any, real_spec: slo.Spec) -> None:
    budget = BY_ID["database-lock"].detect_budget_s
    on_time = verdict("database-lock", passing("database-lock", detected=budget), real_spec)
    too_late = verdict("database-lock", passing("database-lock", detected=budget + 0.1), real_spec)

    assert on_time["AvailabilityFastBurn fired"].passed is True
    assert too_late["AvailabilityFastBurn fired"].passed is False


def test_an_alert_that_never_fired_is_reported_as_never(passing: Any, real_spec: slo.Spec) -> None:
    found = verdict("database-lock", passing("database-lock", detected=None), real_spec)

    assert (found["AvailabilityFastBurn fired"].passed, found["AvailabilityFastBurn fired"].observed) == (
        False,
        "never",
    )


def test_a_recovery_slower_than_its_budget_or_missing_fails_the_run(passing: Any, real_spec: slo.Spec) -> None:
    budget = BY_ID["database-lock"].recover_budget_s
    slow = verdict("database-lock", passing("database-lock", recovered=budget + 1), real_spec)
    never = verdict("database-lock", passing("database-lock", recovered=None), real_spec)

    assert slow["Service healthy again"].passed is False
    assert (never["Service healthy again"].passed, never["Service healthy again"].observed) == (False, "never")
    assert never["The runbook step fixed it"].passed is False, "a step that did not lead to recovery fixed nothing"


def test_a_self_healing_scenario_fails_when_a_person_had_to_step_in(
    passing: Any, run_start: float, real_spec: slo.Spec
) -> None:
    helped = {"ts": run_start + 70, "source": "operator", "kind": "runbook", "role": "operator"}

    found = verdict("stuck-queue", passing("stuck-queue", extra_events=[helped]), real_spec)

    assert found["Recovered without a person"].passed is False
    assert found["Recovered without a person"].observed == "1 runbook step"
    assert found["Recovered without a person"].limit == "0 runbook steps"


def test_a_runbook_scenario_needs_exactly_one_runbook_step(passing: Any, run_start: float, real_spec: slo.Spec) -> None:
    second_step = {"ts": run_start + 75, "source": "operator", "kind": "runbook", "role": "operator"}
    no_step = [event for event in passing("database-lock").events if event.get("role") != "operator"]

    two = verdict("database-lock", passing("database-lock", extra_events=[second_step]), real_spec)
    none = verdict("database-lock", passing("database-lock", events=no_step), real_spec)

    assert (two["The runbook step fixed it"].passed, two["The runbook step fixed it"].observed) == (
        False,
        "2 runbook steps",
    )
    assert (none["The runbook step fixed it"].passed, none["The runbook step fixed it"].observed) == (
        False,
        "0 runbook steps",
    )


def test_a_runbook_step_taken_before_the_injection_does_not_count(
    passing: Any, run_start: float, real_spec: slo.Spec
) -> None:
    earlier = {"ts": run_start + 10, "source": "operator", "kind": "runbook", "role": "operator"}

    found = verdict("database-lock", passing("database-lock", extra_events=[earlier]), real_spec)

    assert found["The runbook step fixed it"].passed is True


@pytest.mark.parametrize(
    ("orders", "says"),
    [
        ({"done": 49, "queued": 1}, ("50 accepted", "49 fulfilled", "0 dead-lettered", "1 still waiting", "0 missing")),
        ({"done": 49, "failed": 1}, ("50 accepted", "49 fulfilled", "1 dead-lettered", "0 still waiting", "0 missing")),
        (
            {"done": 49, runner.MISSING: 1},
            ("50 accepted", "49 fulfilled", "0 dead-lettered", "0 still waiting", "1 missing"),
        ),
        ({}, ("0 accepted", "0 fulfilled")),
    ],
    ids=["one still waiting", "one dead-lettered", "one never stored", "no order was accepted at all"],
)
def test_an_accepted_order_that_did_not_end_up_fulfilled_fails_the_run(
    orders: dict[str, int], says: tuple[str, ...], passing: Any, real_spec: slo.Spec
) -> None:
    found = verdict("database-lock", passing("database-lock", orders=orders), real_spec)

    assert found[ORDERS_CHECK].passed is False
    assert [part for part in says if part not in found[ORDERS_CHECK].observed] == []


def test_the_stuck_queue_expects_exactly_its_poisoned_order_to_be_dead_lettered(
    passing: Any, real_spec: slo.Spec
) -> None:
    none_dead = verdict("stuck-queue", passing("stuck-queue", orders={"done": 50}), real_spec)
    two_dead = verdict("stuck-queue", passing("stuck-queue", orders={"done": 50, "failed": 2}), real_spec)

    assert verdict("stuck-queue", passing("stuck-queue"), real_spec)[ORDERS_CHECK].passed is True
    assert none_dead[ORDERS_CHECK].passed is False
    assert two_dead[ORDERS_CHECK].passed is False


def test_an_alert_the_scenario_does_not_explain_fails_the_run(
    passing: Any, run_start: float, real_spec: slo.Spec
) -> None:
    surprise = alert_event(run_start + 70, "CertExpiringSoon", "firing")

    found = verdict("database-lock", passing("database-lock", extra_events=[surprise]), real_spec)

    assert found[ALERTS_CHECK].passed is False
    assert "CertExpiringSoon" in found[ALERTS_CHECK].observed


def test_an_alert_the_scenario_says_fires_alongside_is_reported_and_allowed(
    passing: Any, run_start: float, real_spec: slo.Spec
) -> None:
    scenario = BY_ID["database-lock"]
    known = [alert_event(run_start + 66, name, "firing") for name in scenario.also_fires]

    found = verdict("database-lock", passing("database-lock", extra_events=known), real_spec)

    assert scenario.also_fires, "this scenario is expected to name the alerts that fire alongside"
    assert found[ALERTS_CHECK].passed is True
    assert all(name in found[ALERTS_CHECK].observed for name in scenario.also_fires), "it is still reported"
    assert all(name in found[ALERTS_CHECK].limit for name in scenario.also_fires)


def test_an_alert_from_before_the_injection_is_not_held_against_the_run(
    passing: Any, run_start: float, real_spec: slo.Spec
) -> None:
    old_news = alert_event(run_start + 5, "CertExpiringSoon", "firing")

    found = verdict("database-lock", passing("database-lock", extra_events=[old_news]), real_spec)

    assert found[ALERTS_CHECK].passed is True
    assert "CertExpiringSoon" not in found[ALERTS_CHECK].observed


def test_an_alert_that_never_cleared_fails_the_run(passing: Any, real_spec: slo.Spec) -> None:
    still_firing = [event for event in passing("database-lock").events if event.get("state") != "resolved"]

    found = verdict("database-lock", passing("database-lock", events=still_firing, resolved=None), real_spec)

    assert (found[RESOLVED_CHECK].passed, found[RESOLVED_CHECK].observed) == (False, "never")


def test_an_alert_that_fired_again_during_the_cooldown_fails_the_run(
    passing: Any, run_start: float, real_spec: slo.Spec
) -> None:
    measured = passing("memory-leak")
    cleared = measured.marks["resolved"]
    relapse = alert_event(cleared + 2, BY_ID["memory-leak"].expected_alert, "firing")

    found = verdict("memory-leak", passing("memory-leak", extra_events=[relapse]), real_spec)

    assert verdict("memory-leak", measured, real_spec)[RESOLVED_CHECK].passed is True
    assert found[RESOLVED_CHECK].passed is False
    assert "fired again" in found[RESOLVED_CHECK].observed


def test_the_scenarios_own_checks_judge_only_what_happened_after_the_injection(
    passing: Any, second_at: Any, run_start: float, real_spec: slo.Spec
) -> None:
    hung_before = second_at(run_start + 30, p95_ms=5000.0)
    fast_after = [second_at(run_start + second) for second in range(61, 121)]

    before_only = verdict("database-lock", passing("database-lock", samples=[hung_before, *fast_after]), real_spec)
    after_too = verdict(
        "database-lock",
        passing("database-lock", samples=[*fast_after, second_at(run_start + 121, p95_ms=5000.0)]),
        real_spec,
    )

    assert before_only["Requests failed fast instead of hanging"].passed is True
    assert after_too["Requests failed fast instead of hanging"].passed is False


def test_a_verdict_can_be_stored_as_the_checks_of_a_record(passing: Any, real_spec: slo.Spec) -> None:
    scenario = BY_ID["database-lock"]
    measured = passing("database-lock", recovered=None)

    result = record.build(
        scenario, "run-1", measured, runner.checks(scenario, measured, real_spec), None, {}, "abc1234"
    )

    assert result["passed"] is False
    assert {check["name"] for check in result["checks"] if not check["passed"]} >= {"Service healthy again"}


# --- cleaning up after a drill ----------------------------------------------------------------------


@pytest.fixture
def child() -> Iterator[Callable[..., subprocess.Popen[bytes]]]:
    started: list[subprocess.Popen[bytes]] = []

    def start(code: str = "import time; time.sleep(30)", **options: Any) -> subprocess.Popen[bytes]:
        process = subprocess.Popen([sys.executable, "-c", code], **options)
        started.append(process)
        return process

    yield start
    for process in started:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)


def test_what_a_scenario_started_is_ended_when_the_drill_is_over(child: Any) -> None:
    still_running, already_gone = child(), child("pass")
    already_gone.wait(timeout=5)
    context = Context(None, None, None, children=[still_running, already_gone])  # type: ignore[arg-type]

    runner._stop_children(context)

    assert still_running.poll() is not None
    assert already_gone.returncode == 0


def test_stopping_the_lab_ends_its_supervisor_process(child: Any) -> None:
    lab = child(start_new_session=True)

    runner._stop_lab(lab)

    assert lab.poll() is not None


def test_a_lab_that_does_not_stop_when_asked_is_killed_with_everything_it_started(
    child: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner, "STOP_TIMEOUT_SECONDS", 0.2)
    lab = child(IGNORES_SIGTERM, start_new_session=True, stdout=subprocess.PIPE)
    assert lab.stdout is not None and lab.stdout.readline().strip() == b"ready"

    runner._stop_lab(lab)

    assert lab.returncode is not None and lab.returncode < 0, "ended by a signal it could not ignore"
    lab.stdout.close()


def test_stopping_a_lab_that_already_exited_is_harmless(child: Any) -> None:
    lab = child("pass", start_new_session=True)
    lab.wait(timeout=5)

    runner._stop_lab(lab)

    assert lab.returncode == 0


# --- run: what is left behind -----------------------------------------------------------------------


@pytest.fixture
def staged_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, child: Any
) -> Callable[..., tuple[Options, list[subprocess.Popen[bytes]]]]:
    """`run` with the lab replaced by an idle process and the measurement by one the test supplies."""

    def stage_it(measure: Callable[..., Measurement], **options: Any) -> tuple[Options, list[subprocess.Popen[bytes]]]:
        labs: list[subprocess.Popen[bytes]] = []

        def start_lab(_layout: Layout, _scenario: Scenario) -> subprocess.Popen[bytes]:
            labs.append(child(start_new_session=True))
            return labs[-1]

        monkeypatch.setattr(runner, "_require_free_ports", lambda _ports: None)
        monkeypatch.setattr(runner, "_start_lab", start_lab)
        monkeypatch.setattr(runner, "_measure", measure)
        return Options(port_base=50000, runs_dir=tmp_path / "runs", state_root=tmp_path / "state", **options), labs

    return stage_it


def test_a_passed_run_writes_its_record_stops_the_lab_and_removes_its_state(
    staged_run: Any, passing: Any, tmp_path: Path
) -> None:
    options, labs = staged_run(lambda *_args: passing("database-lock"))

    result, path = runner.run(BY_ID["database-lock"], options)

    assert result["passed"] is True
    assert path.parent == tmp_path / "runs" / "database-lock"
    assert record.load_all(tmp_path / "runs") == {"database-lock": [result]}
    assert result["run_id"].endswith("-database-lock") and path.stem == result["run_id"]
    assert labs[0].poll() is not None
    assert list((tmp_path / "state").iterdir()) == []


def test_a_failed_run_keeps_its_state_so_its_logs_can_be_read(staged_run: Any, passing: Any, tmp_path: Path) -> None:
    options, labs = staged_run(lambda *_args: passing("database-lock", recovered=None))

    result, _path = runner.run(BY_ID["database-lock"], options)

    assert result["passed"] is False
    assert [path.name for path in (tmp_path / "state").iterdir()] == [result["run_id"]]
    assert labs[0].poll() is not None


def test_a_passed_run_keeps_its_state_when_asked_to(staged_run: Any, passing: Any, tmp_path: Path) -> None:
    options, _labs = staged_run(lambda *_args: passing("database-lock"), keep_state=True)

    result, _path = runner.run(BY_ID["database-lock"], options)

    assert [path.name for path in (tmp_path / "state").iterdir()] == [result["run_id"]]


def test_a_drill_that_falls_over_still_leaves_a_record_and_stops_the_lab(staged_run: Any, tmp_path: Path) -> None:
    def falls_over(*_args: Any) -> Measurement:
        raise TimeoutError("not ready after 60 s: api-a")

    options, labs = staged_run(falls_over)

    with pytest.raises(TimeoutError):
        runner.run(BY_ID["database-lock"], options)

    (left_behind,) = record.load_all(tmp_path / "runs")["database-lock"]
    assert left_behind["passed"] is False
    assert left_behind["aborted"] == "TimeoutError: not ready after 60 s: api-a"
    assert labs[0].poll() is not None
    assert record.history([left_behind]) == {"runs": 1, "passed": 0, "aborted": 1, "detect_s": None, "recover_s": None}


def test_the_events_of_this_process_go_to_the_labs_file_only_while_the_drill_runs(
    staged_run: Any, passing: Any, events_file: Path
) -> None:
    seen: list[str] = []

    def measure(_scenario: Scenario, layout: Layout, *_rest: Any) -> Measurement:
        seen.append(os.environ["LAB_EVENTS_FILE"])
        assert layout.events_file.parent == layout.state_dir
        return passing("database-lock")

    options, _labs = staged_run(measure, keep_state=True)

    runner.run(BY_ID["database-lock"], options)

    assert seen[0].endswith("-database-lock/events.jsonl")
    assert os.environ["LAB_EVENTS_FILE"] == str(events_file)


def test_a_drill_on_ports_in_use_starts_nothing_and_writes_nothing(tmp_path: Path) -> None:
    with socket.socket() as other_lab:
        other_lab.bind(("127.0.0.1", 0))
        other_lab.listen()
        base = other_lab.getsockname()[1] - Ports(0).supervisor
        options = Options(port_base=base, runs_dir=tmp_path / "runs", state_root=tmp_path / "state")

        with pytest.raises(DrillError, match="is in use"):
            runner.run(BY_ID["bad-release"], options)

    assert not (tmp_path / "runs").exists()
    assert not (tmp_path / "state").exists()
