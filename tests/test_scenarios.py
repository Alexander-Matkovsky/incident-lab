"""The five failures: that each is described completely, and that its own checks judge a run correctly."""

from __future__ import annotations

import os
import ssl
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.exc import OperationalError

from incidentlab import certs, config, faults
from incidentlab.lab import record, runbook, scenarios
from incidentlab.lab.load import Stats
from incidentlab.lab.scenarios import BY_ID, SCENARIOS, Check, Context, DrillError, Observed, Scenario
from incidentlab.platform import monitor, rollout, slo, stack
from incidentlab.platform.stack import REPO_ROOT, Layout
from incidentlab.store import Store

INJECTED = 1_000.0
QUIET = Stats(requests=100, failed=0, slow=0, p95_ms=12.0)
every_scenario = pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda scenario: scenario.id)


def sample(second: float, **values: Any) -> dict[str, Any]:
    """One second as the sampler records it: healthy unless the test says otherwise."""
    healthy = {
        "ts": INJECTED + second,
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
    return {**healthy, **values}


def observed(
    samples: Sequence[Mapping[str, Any]] = (),
    events: Sequence[Mapping[str, Any]] = (),
    detected: float | None = None,
    impact: Stats = QUIET,
) -> Observed:
    marks = {"injected": INJECTED, "detected": None if detected is None else INJECTED + detected}
    return Observed(events=events, samples=samples, marks=marks, impact=impact)


def restart(second: float, reason: str) -> dict[str, Any]:
    return {"ts": INJECTED + second, "source": "supervisor", "kind": "restart", "reason": reason}


def verdicts(scenario_id: str, seen: Observed) -> dict[str, bool]:
    return {check.name: check.passed for check in BY_ID[scenario_id].extra_checks(seen)}


# --- every scenario is described completely ---------------------------------------------------------


def test_there_are_five_scenarios_and_each_can_be_found_by_its_id() -> None:
    assert len(SCENARIOS) == 5
    assert len(BY_ID) == 5
    assert all(BY_ID[scenario.id] is scenario for scenario in SCENARIOS)


@every_scenario
def test_the_alert_a_scenario_waits_for_is_one_the_lab_can_raise(scenario: Scenario, real_spec: slo.Spec) -> None:
    known = set(monitor.iter_alert_names(real_spec))

    assert scenario.expected_alert in known
    assert set(scenario.also_fires) <= known
    assert scenario.expected_alert not in scenario.also_fires


@every_scenario
def test_a_scenario_protects_an_objective_that_exists(scenario: Scenario, real_spec: slo.Spec) -> None:
    assert scenario.protects in {objective.name for objective in real_spec.slos}


@every_scenario
def test_every_scenario_has_a_runbook_with_steps_a_person_can_follow(scenario: Scenario) -> None:
    runbook_file = REPO_ROOT / scenario.runbook_path

    steps = record.runbook_steps(runbook_file, limit=100)

    assert runbook_file.is_file()
    assert len(steps) >= 3
    assert scenario.expected_alert in runbook_file.read_text(), "the runbook names the alert that leads to it"


@every_scenario
def test_a_scenario_heals_by_itself_or_through_exactly_one_scripted_runbook_step(scenario: Scenario) -> None:
    assert scenario.healing in ("self", "runbook")
    if scenario.healing == "runbook":
        assert scenario.respond is not None and scenario.respond_text
    else:
        assert scenario.respond is None and scenario.respond_text is None


@every_scenario
def test_the_chart_of_a_scenario_shows_a_recorded_series_and_a_threshold_that_exists(
    scenario: Scenario, real_spec: slo.Spec
) -> None:
    threshold = scenarios.threshold_for(real_spec, scenario.focus.threshold_alert)

    assert scenario.focus.series in record.SERIES
    assert scenario.focus.unit in ("percent", "ms", "s", "ratio", "x")
    assert (threshold is None) == (scenario.focus.threshold_alert is None)


@every_scenario
def test_a_scenario_gives_recovery_more_time_than_detection_and_a_full_alert_window_of_baseline(
    scenario: Scenario, real_spec: slo.Spec
) -> None:
    paging_window = real_spec.lab_seconds(real_spec.burn_policies[0].long)

    assert 0 < scenario.detect_budget_s < scenario.recover_budget_s
    assert scenario.baseline_seconds >= paging_window, "a half empty window would make detection look faster"


@every_scenario
def test_the_faults_a_scenario_boots_with_are_ones_the_lab_can_start(scenario: Scenario, layout: Layout) -> None:
    specs = stack.process_specs(layout, scenario.boot_overrides)

    for spec in specs:
        assert config.parse_faults(spec.env.get("LAB_FAULTS", "")) <= config.KNOWN_FAULTS


@every_scenario
def test_a_scenario_says_how_to_run_it(scenario: Scenario) -> None:
    assert scenario.command == f"make drill S={scenario.id}"
    assert scenario.runbook_path == f"docs/runbooks/{scenario.id}.md"


def test_only_the_poisoned_order_is_expected_to_fail() -> None:
    expected = {scenario.id: scenario.expected_failed_orders for scenario in SCENARIOS}

    assert expected == {**dict.fromkeys(BY_ID, 0), "stuck-queue": 1}


# --- thresholds -------------------------------------------------------------------------------------


def test_the_threshold_of_a_burn_alert_is_its_burn_rate(real_spec: slo.Spec) -> None:
    for objective in real_spec.slos:
        for policy in real_spec.burn_policies:
            name = slo.burn_alert_name(objective, policy)

            assert scenarios.threshold_for(real_spec, name) == policy.burn


def test_the_threshold_of_any_other_alert_is_its_value_in_compressed_lab_time(real_spec: slo.Spec) -> None:
    for alert in real_spec.alerts:
        assert scenarios.threshold_for(real_spec, alert.name) == alert.lab_value


def test_a_scenario_without_a_threshold_alert_has_no_threshold(real_spec: slo.Spec) -> None:
    assert scenarios.threshold_for(real_spec, None) is None


def test_asking_for_the_threshold_of_an_alert_that_does_not_exist_is_an_error(real_spec: slo.Spec) -> None:
    with pytest.raises(KeyError, match="NoSuchAlert"):
        scenarios.threshold_for(real_spec, "NoSuchAlert")


# --- bad release ------------------------------------------------------------------------------------


def test_bad_release_passes_when_the_canary_never_got_more_than_its_first_step() -> None:
    first_step = rollout.Plan().steps[0]
    seen = observed([sample(1, canary_weight=first_step), sample(2, canary_weight=None), sample(3)])

    assert verdicts("bad-release", seen) == {"The bad version never got past the first step": True}


def test_bad_release_fails_when_the_bad_version_was_given_more_traffic() -> None:
    first_step = rollout.Plan().steps[0]
    seen = observed([sample(1, canary_weight=first_step), sample(2, canary_weight=first_step + 30)])

    (check,) = BY_ID["bad-release"].extra_checks(seen)

    assert check.passed is False
    assert f"{first_step + 30}%" in check.observed
    assert f"{first_step}%" in check.limit


def test_bad_release_is_mitigated_by_the_rollback_of_the_rollout_and_healthy_once_the_canary_has_no_traffic() -> None:
    scenario = BY_ID["bad-release"]

    assert scenario.mitigated_by({"source": "rollout", "kind": "rollback"})
    assert not scenario.mitigated_by({"source": "rollout", "kind": "step"})
    assert not scenario.mitigated_by({"source": "operator", "kind": "rollback"})
    assert scenario.healthy(sample(1, canary_weight=0), None)
    assert not scenario.healthy(sample(1, canary_weight=20), None)
    assert not scenario.healthy(sample(1, canary_weight=None), None), "an unknown weight is not a healthy one"


# --- database lock ----------------------------------------------------------------------------------


def test_database_lock_passes_when_refused_writes_came_back_quickly() -> None:
    seen = observed([sample(1, p95_ms=80.0), sample(2, p95_ms=None), sample(3, p95_ms=640.0)])

    assert verdicts("database-lock", seen) == {"Requests failed fast instead of hanging": True}


def test_database_lock_fails_when_requests_hung_on_the_lock() -> None:
    seen = observed([sample(1, p95_ms=80.0), sample(2, p95_ms=2000.0)])

    (check,) = BY_ID["database-lock"].extra_checks(seen)

    assert check.passed is False
    assert "2000 ms" in check.observed


def test_database_lock_is_mitigated_when_the_migration_lets_go_of_the_lock() -> None:
    scenario = BY_ID["database-lock"]

    assert scenario.mitigated_by({"source": "migration", "kind": "lock-released"})
    assert not scenario.mitigated_by({"source": "migration", "kind": "lock-taken"})
    assert scenario.healthy(sample(1), None)


# --- stuck queue ------------------------------------------------------------------------------------


def test_stuck_queue_passes_when_the_liveness_probe_restarted_the_hung_worker() -> None:
    seen = observed(events=[restart(8, "liveness")])

    assert verdicts("stuck-queue", seen) == {"The hung worker was restarted by its liveness probe": True}


def test_stuck_queue_fails_when_the_worker_was_restarted_for_another_reason_or_not_at_all() -> None:
    other_reason = observed(events=[restart(8, "memory"), {"ts": INJECTED + 9, "kind": "dead-letter"}])

    assert verdicts("stuck-queue", other_reason) == {"The hung worker was restarted by its liveness probe": False}
    assert verdicts("stuck-queue", observed()) == {"The hung worker was restarted by its liveness probe": False}


def test_stuck_queue_is_mitigated_by_the_dead_letter_and_healthy_once_the_queue_is_young_again() -> None:
    scenario = BY_ID["stuck-queue"]

    assert scenario.mitigated_by({"source": "worker", "kind": "dead-letter"})
    assert not scenario.mitigated_by({"source": "supervisor", "kind": "restart"})
    assert scenario.healthy(sample(1, queue_age_s=1.0), 5.0)
    assert not scenario.healthy(sample(1, queue_age_s=5.0), 5.0)
    assert not scenario.healthy(sample(1, queue_age_s=None), 5.0), "a missed scrape is not a healthy second"
    assert not scenario.healthy(sample(1, queue_age_s=1.0), None)


def test_the_poison_order_is_the_one_the_worker_fault_hangs_on() -> None:
    sent: list[Any] = []

    class AcceptingLoad:
        def order(self, items: list[dict[str, Any]]) -> Any:
            sent.append(items)
            return type("Response", (), {"status_code": 202})()

    BY_ID["stuck-queue"].inject(Context(None, None, AcceptingLoad()))  # type: ignore[arg-type]

    assert [[item["sku"] for item in items] for items in sent] == [[faults.POISON_SKU]]
    assert BY_ID["stuck-queue"].boot_overrides == {"worker": {"LAB_FAULTS": faults.POISON_HANG}}


def test_a_poison_order_that_is_not_accepted_stops_the_drill_instead_of_measuring_nothing() -> None:
    class RefusingLoad:
        def order(self, _items: list[dict[str, Any]]) -> Any:
            return type("Response", (), {"status_code": 503})()

    with pytest.raises(DrillError, match="not accepted: status 503"):
        BY_ID["stuck-queue"].inject(Context(None, None, RefusingLoad()))  # type: ignore[arg-type]


# --- memory leak ------------------------------------------------------------------------------------

WARNED = "The alert came before the first kill"
ONLY_IN_FLIGHT = "Only requests in flight at a kill failed"
KILL = 40.0


def test_memory_leak_passes_when_the_alert_led_the_kill_and_only_the_requests_cut_off_by_it_failed() -> None:
    cut_off = sample(KILL + scenarios.KILL_AFTERMATH_SECONDS, failed=scenarios.MAX_LOST_PER_KILL)
    seen = observed([sample(10), cut_off, sample(60)], [restart(KILL, "memory")], detected=25.0)

    found = {check.name: check for check in BY_ID["memory-leak"].extra_checks(seen)}

    assert {name: check.passed for name, check in found.items()} == {WARNED: True, ONLY_IN_FLIGHT: True}
    assert "15.0 s" in found[WARNED].observed


def test_memory_leak_fails_its_warning_check_when_the_process_was_killed_before_anyone_was_told() -> None:
    seen = observed(events=[restart(KILL, "memory")], detected=KILL + 3)

    found = {check.name: check for check in BY_ID["memory-leak"].extra_checks(seen)}

    assert found[WARNED].passed is False
    assert "no warning" in found[WARNED].observed


@pytest.mark.parametrize(
    ("events", "detected"),
    [([], 25.0), ([restart(KILL, "memory")], None), ([restart(KILL, "liveness")], 25.0)],
    ids=["no kill happened", "the alert never fired", "restarted for another reason"],
)
def test_memory_leak_has_shown_no_warning_without_both_an_alert_and_a_memory_kill(
    events: list[dict[str, Any]], detected: float | None
) -> None:
    assert verdicts("memory-leak", observed(events=events, detected=detected))[WARNED] is False


def test_memory_leak_fails_when_requests_failed_far_from_any_kill() -> None:
    far_from_it = sample(KILL + scenarios.KILL_AFTERMATH_SECONDS + 5, failed=1)
    before_it = sample(KILL - 1, failed=1)
    kill = [restart(KILL, "memory")]

    assert verdicts("memory-leak", observed([far_from_it], kill, detected=25.0))[ONLY_IN_FLIGHT] is False
    assert verdicts("memory-leak", observed([before_it], kill, detected=25.0))[ONLY_IN_FLIGHT] is False


def test_memory_leak_fails_when_a_kill_cost_more_requests_than_could_have_been_in_flight() -> None:
    too_many = sample(KILL + 1, failed=scenarios.MAX_LOST_PER_KILL + 1)
    seen = observed([too_many], [restart(KILL, "memory")], detected=25.0)

    found = {check.name: check for check in BY_ID["memory-leak"].extra_checks(seen)}

    assert found[ONLY_IN_FLIGHT].passed is False
    assert f"{scenarios.MAX_LOST_PER_KILL + 1} failed" in found[ONLY_IN_FLIGHT].observed


def test_memory_leak_allows_each_kill_its_own_few_lost_requests() -> None:
    second_kill = KILL + 30
    lost = [sample(KILL + 1, failed=scenarios.MAX_LOST_PER_KILL), sample(second_kill + 1, failed=1)]
    seen = observed(lost, [restart(KILL, "memory"), restart(second_kill, "memory")], detected=25.0)

    assert verdicts("memory-leak", seen)[ONLY_IN_FLIGHT] is True


def test_memory_leak_operator_waits_for_the_first_kill_so_the_drill_shows_a_restart_is_no_cure() -> None:
    scenario = BY_ID["memory-leak"]

    assert not scenario.respond_ready([{"kind": "alert", "alert": "MemoryNearLimit", "state": "firing"}])
    assert not scenario.respond_ready([restart(KILL, "liveness")])
    assert scenario.respond_ready([restart(KILL, "memory")])


def test_memory_leak_is_healthy_only_on_the_old_version_with_memory_to_spare() -> None:
    scenario = BY_ID["memory-leak"]

    assert scenario.mitigated_by({"source": "rollout", "kind": "rollback"})
    assert scenario.healthy(sample(1, canary_weight=0, memory_ratio=0.4), 0.85)
    assert not scenario.healthy(sample(1, canary_weight=100, memory_ratio=0.4), 0.85)
    assert not scenario.healthy(sample(1, canary_weight=0, memory_ratio=0.9), 0.85)


def test_the_other_scenarios_let_the_operator_act_as_soon_as_the_alert_has_fired() -> None:
    for scenario_id in ("database-lock", "expiring-certificate"):
        assert BY_ID[scenario_id].respond_ready([])


class Recorder:
    """Stands in for `rollout.deploy` and `rollout.rollback`: these tests are about what a scenario asks for."""

    def __init__(self, promoted: bool = True) -> None:
        self.promoted = promoted
        self.calls: list[tuple[Any, ...]] = []

    def deploy(self, client: Any, version: str, state_file: Path, active_faults: str = "") -> rollout.Outcome:
        self.calls.append(("deploy", client, version, state_file, active_faults))
        return rollout.Outcome(self.promoted, version, "all steps passed" if self.promoted else "52% failed")

    def rollback(self, client: Any, state_file: Path) -> rollout.Outcome:
        self.calls.append(("rollback", client, state_file))
        return rollout.Outcome(False, "1.0.0", "rolled back")


@pytest.fixture
def rollouts(monkeypatch: pytest.MonkeyPatch) -> Recorder:
    recorder = Recorder()
    monkeypatch.setattr(rollout, "deploy", recorder.deploy)
    monkeypatch.setattr(rollout, "rollback", recorder.rollback)
    return recorder


def test_the_bad_release_is_deployed_through_the_ordinary_rollout_with_the_error_fault(
    rollouts: Recorder, layout: Layout
) -> None:
    BY_ID["bad-release"].inject(Context(layout, "client", None))  # type: ignore[arg-type]

    assert rollouts.calls == [("deploy", "client", scenarios.BAD_VERSION, layout.rollout_file, faults.ERROR_BURST)]


def test_the_leaking_release_is_deployed_with_the_leak_and_rolled_back_by_the_runbook_step(
    rollouts: Recorder, layout: Layout
) -> None:
    scenario = BY_ID["memory-leak"]
    context = Context(layout, "client", None)  # type: ignore[arg-type]

    scenario.inject(context)
    assert scenario.respond is not None
    scenario.respond(context)

    assert rollouts.calls == [
        ("deploy", "client", scenarios.LEAKY_VERSION, layout.rollout_file, faults.LEAK),
        ("rollback", "client", layout.rollout_file),
    ]


def test_a_leaking_release_that_was_not_promoted_stops_the_drill(rollouts: Recorder, layout: Layout) -> None:
    rollouts.promoted = False

    with pytest.raises(DrillError, match="was not promoted: 52% failed"):
        BY_ID["memory-leak"].inject(Context(layout, "client", None))  # type: ignore[arg-type]


# --- expiring certificate ---------------------------------------------------------------------------

UNTOUCHED = "No customer saw an invalid certificate"


def test_certificate_passes_when_every_handshake_and_every_probe_succeeded_with_validity_left() -> None:
    seen = observed([sample(1, cert_remaining_s=44.0), sample(2, cert_remaining_s=9.0), sample(3)])

    (check,) = BY_ID["expiring-certificate"].extra_checks(seen)

    assert (check.name, check.passed) == (UNTOUCHED, True)
    assert all(part in check.observed for part in ("0 of 100", "0 of 3", "9 s"))


@pytest.mark.parametrize(
    ("samples", "impact"),
    [
        ([sample(1)], Stats(requests=100, failed=1, slow=0, p95_ms=12.0)),
        ([sample(1), sample(2, probe_ok=0.0)], QUIET),
        ([sample(1, cert_remaining_s=-2.0)], QUIET),
        ([sample(1, cert_remaining_s=0.0)], QUIET),
        ([sample(1, probe_ok=None)], QUIET),
        ([sample(1)], Stats(requests=0, failed=0, slow=0, p95_ms=None)),
    ],
    ids=[
        "a customer handshake failed",
        "a probe was refused",
        "the certificate expired",
        "validity reached zero",
        "no probe looked",
        "no customer came",
    ],
)
def test_certificate_fails_without_proof_that_no_customer_saw_an_invalid_certificate(
    samples: list[dict[str, Any]], impact: Stats
) -> None:
    assert verdicts("expiring-certificate", observed(samples, impact=impact)) == {UNTOUCHED: False}


def test_certificate_is_mitigated_by_the_edge_renewing_and_healthy_above_the_alert_threshold() -> None:
    scenario = BY_ID["expiring-certificate"]

    assert scenario.mitigated_by({"source": "edge", "kind": "renewed"})
    assert not scenario.mitigated_by({"source": "edge", "kind": "renewal-failed"})
    assert not scenario.mitigated_by({"source": "operator", "kind": "renewed"})
    assert scenario.healthy(sample(1, cert_remaining_s=3000.0), 25.0)
    assert not scenario.healthy(sample(1, cert_remaining_s=25.0), 25.0)
    assert not scenario.healthy(sample(1, cert_remaining_s=None), 25.0)
    assert not scenario.healthy(sample(1, cert_remaining_s=3000.0), None)


def test_ageing_the_certificate_leaves_one_that_is_almost_used_up_and_a_renewer_locked_out(
    prepared_layout: Layout,
) -> None:
    tls_dir = prepared_layout.tls_dir

    BY_ID["expiring-certificate"].inject(Context(prepared_layout, None, None))  # type: ignore[arg-type]

    now = time.time()
    aged = certs.read(tls_dir / certs.EDGE_PEM)
    assert aged.remaining(now) == pytest.approx(scenarios.AGED_CERT_VALID_SECONDS, abs=2.0)
    assert aged.not_after - aged.not_before == pytest.approx(stack.EDGE_CERT_SECONDS, abs=10.0)
    assert aged.due_for_renewal(now), "the renewer wants to replace it"
    assert not os.access(tls_dir / certs.CA_KEY, os.R_OK), "and cannot"
    with pytest.raises(PermissionError):
        certs.issue(tls_dir, now, stack.EDGE_CERT_SECONDS)
    assert runbook.cert_report(prepared_layout) == {
        "seconds_remaining": pytest.approx(scenarios.AGED_CERT_VALID_SECONDS, abs=2.0),
        "due_for_renewal": True,
        "renewer_can_read_ca_key": False,
    }


def test_the_aged_certificate_is_still_one_a_strict_client_accepts(
    prepared_layout: Layout, serve: Callable[..., int], server_tls: Callable[[Path], ssl.SSLContext]
) -> None:
    BY_ID["expiring-certificate"].inject(Context(prepared_layout, None, None))  # type: ignore[arg-type]
    port = serve(lambda _method, _path, _body: (200, {}), tls=server_tls(prepared_layout.tls_dir))

    probe = monitor.probe_edge("localhost", port, str(prepared_layout.tls_dir / certs.CA_CERT))

    assert probe.success, "the drill is about expiry, not about a certificate that was broken from the start"
    assert probe.cert_seconds_remaining == pytest.approx(scenarios.AGED_CERT_VALID_SECONDS, abs=3.0)


def test_ageing_the_certificate_leaves_no_copy_of_the_ca_key_lying_around(prepared_layout: Layout) -> None:
    BY_ID["expiring-certificate"].inject(Context(prepared_layout, None, None))  # type: ignore[arg-type]

    copies = [path for path in prepared_layout.state_dir.rglob(certs.CA_KEY) if path.parent != prepared_layout.tls_dir]

    assert copies == []


def test_the_certificate_runbook_step_lets_the_renewer_issue_again(prepared_layout: Layout) -> None:
    scenario = BY_ID["expiring-certificate"]
    context = Context(prepared_layout, None, None)  # type: ignore[arg-type]
    scenario.inject(context)

    assert scenario.respond is not None
    scenario.respond(context)

    renewed = certs.issue(prepared_layout.tls_dir, time.time(), stack.EDGE_CERT_SECONDS)
    assert not renewed.due_for_renewal(time.time())


# --- the migration, started and ended the way the drill does it --------------------------------------


def test_the_database_lock_drill_blocks_writes_with_a_real_migration_and_its_runbook_step_ends_it(
    prepared_layout: Layout, emitted: Any, eventually: Any
) -> None:
    scenario = BY_ID["database-lock"]
    context = Context(prepared_layout, None, None)  # type: ignore[arg-type]
    store = Store(prepared_layout.database_url, timeout_ms=50)
    try:
        scenario.inject(context)
        eventually(lambda: emitted("lock-taken"), timeout=15.0)
        with pytest.raises(OperationalError):
            store.create_order("ada", [], now=INJECTED)
        running = runbook.blocking_migration(prepared_layout)

        assert scenario.respond is not None
        scenario.respond(context)

        store.create_order("ada", [], now=INJECTED)
    finally:
        for child in context.children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)
        store.engine.dispose()

    assert [child.pid for child in context.children] == [running], "the runner can end what the scenario started"
    assert any(scenario.mitigated_by(event) for event in emitted())
    assert (prepared_layout.log_dir / "migration.log").exists()


def test_checks_are_plain_values_a_record_can_store() -> None:
    check = Check("Requests failed fast instead of hanging", True, "slowest p95 80 ms", "under 1000 ms")

    assert (check.name, check.passed, check.observed, check.limit) == (
        "Requests failed fast instead of hanging",
        True,
        "slowest p95 80 ms",
        "under 1000 ms",
    )
