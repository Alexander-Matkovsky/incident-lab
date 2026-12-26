"""Progressive rollout: promote on evidence, roll back on errors or on silence, without a person."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from incidentlab.platform import rollout
from incidentlab.platform.stack import Counts

PLAN = rollout.Plan()
FIRST_STEP = PLAN.steps[0]


class FakeLab:
    """A lab with two API slots and an edge, reduced to what a rollout can see and do.

    Time passes only through `pass_time`, which is handed to the rollout as its `sleep`: each second
    sends `rps` requests, split by the current weights, and each slot fails its own share of them.
    """

    def __init__(self, rps: float = 20.0, becomes_ready: bool = True) -> None:
        self.rps = rps
        self.becomes_ready = becomes_ready
        self.split = {"a": 100, "b": 0}
        self.processes: dict[str, dict[str, Any]] = {
            "api-a": {"version": "1.0.0", "faults": "", "running": True, "ready": True},
            "api-b": {"version": "0.9.0", "faults": "", "running": False, "ready": False},
        }
        self.error_share = {"a": 0.0, "b": 0.0}
        self.seen = {"a": Counts(0, 0), "b": Counts(0, 0)}
        self.log: list[tuple[Any, ...]] = []
        self.splits: list[dict[str, int]] = []
        self.slept = 0.0
        self.edge_admin_down = False

    def status(self) -> dict[str, Any]:
        return self.processes

    def process(self, name: str, action: str, env: Mapping[str, str] | None = None) -> dict[str, Any]:
        self.log.append((action, name, dict(env) if env is not None else None))
        entry = self.processes[name]
        entry["running"] = entry["ready"] = action != "stop"
        if env:
            entry["version"], entry["faults"] = env["APP_VERSION"], env.get("LAB_FAULTS", "")
        return entry

    def weights(self) -> dict[str, int]:
        return dict(self.split)

    def set_weights(self, weights: Mapping[str, int]) -> None:
        self.split = dict(weights)
        self.splits.append(dict(weights))
        self.log.append(("weights", dict(weights)))

    def edge_counts(self, upstream: str) -> Counts:
        if self.edge_admin_down:
            raise ConnectionError("edge admin port does not answer")
        return self.seen[upstream]

    def wait_ready(self, names: Sequence[str], timeout: float) -> None:
        self.log.append(("wait_ready", tuple(names)))
        if not self.becomes_ready:
            raise TimeoutError(f"not ready after {timeout:.0f} s: {', '.join(names)}")

    def pass_time(self, seconds: float) -> None:
        self.slept += seconds
        for slot, weight in self.split.items():
            requests = self.rps * seconds * weight / 100
            before = self.seen[slot]
            self.seen[slot] = Counts(before.requests + requests, before.errors + requests * self.error_share[slot])


@pytest.fixture
def state_file(tmp_path: Path) -> Path:
    return tmp_path / "rollout.json"


def saved(state_file: Path) -> dict[str, Any]:
    return json.loads(state_file.read_text())


def kinds(events: list[dict[str, Any]]) -> list[str]:
    return [event["kind"] for event in events if event["source"] == "rollout"]


# --- analysis ---------------------------------------------------------------------------------------


def test_analysis_passes_a_step_with_enough_requests_and_few_errors() -> None:
    verdict = rollout.analyse(Counts(1000, 10), Counts(1100, 12), PLAN)

    assert verdict.passed is True
    assert (verdict.requests, verdict.error_ratio) == (100, pytest.approx(0.02))


def test_analysis_judges_only_the_requests_of_this_step_not_the_history_before_it() -> None:
    old_errors_do_not_count = rollout.analyse(Counts(1000, 900), Counts(1100, 900), PLAN)

    assert old_errors_do_not_count.passed is True
    assert old_errors_do_not_count.error_ratio == 0


def test_analysis_fails_a_step_with_too_many_errors_and_says_how_many() -> None:
    verdict = rollout.analyse(Counts(0, 0), Counts(100, 52), PLAN)

    assert verdict.passed is False
    assert verdict.reason == "52% of its 100 requests failed"


def test_analysis_allows_errors_up_to_the_limit_and_not_beyond() -> None:
    at_limit = rollout.analyse(Counts(0, 0), Counts(1000, 1000 * PLAN.max_error_ratio), PLAN)
    just_over = rollout.analyse(Counts(0, 0), Counts(1000, 1000 * PLAN.max_error_ratio + 1), PLAN)

    assert (at_limit.passed, just_over.passed) == (True, False)


def test_analysis_fails_a_step_nobody_talked_to_because_no_evidence_is_not_good_evidence() -> None:
    verdict = rollout.analyse(Counts(50, 0), Counts(50 + PLAN.min_requests - 1, 0), PLAN)

    assert verdict.passed is False
    assert verdict.error_ratio is None
    assert "too few to judge" in verdict.reason


def test_the_live_slot_is_the_one_with_most_traffic_and_the_other_slot_is_its_partner() -> None:
    assert rollout.live_slot({"a": 100, "b": 0}) == "a"
    assert rollout.live_slot({"a": 20, "b": 80}) == "b"
    assert rollout.live_slot({}) == "a"
    assert (rollout.other_slot("a"), rollout.other_slot("b")) == ("b", "a")


# --- deploy -----------------------------------------------------------------------------------------


def test_a_clean_release_is_promoted_step_by_step_and_the_old_version_is_stopped(
    state_file: Path, emitted: Any
) -> None:
    lab = FakeLab()

    outcome = rollout.deploy(lab, "1.1.0", state_file, sleep=lab.pass_time)

    assert outcome == rollout.Outcome(True, "1.1.0", "all steps passed")
    assert lab.splits == [*({"a": 100 - share, "b": share} for share in PLAN.steps), {"a": 0, "b": 100}]
    assert lab.log[0] == ("restart", "api-b", {"APP_VERSION": "1.1.0", "LAB_FAULTS": ""})
    assert lab.log[-1] == ("stop", "api-a", None)
    assert lab.processes["api-b"]["running"] is True
    assert kinds(emitted()) == ["deploy", *(["step", "analysis"] * len(PLAN.steps)), "promoted"]


def test_a_promotion_is_written_down_with_what_it_replaced(state_file: Path) -> None:
    lab = FakeLab()

    rollout.deploy(lab, "1.1.0", state_file, "leak", sleep=lab.pass_time)

    assert saved(state_file) == {
        "live": {"slot": "b", "version": "1.1.0", "faults": "leak"},
        "previous": {"slot": "a", "version": "1.0.0", "faults": ""},
        "canary": None,
    }
    assert [path.name for path in state_file.parent.glob("rollout*")] == ["rollout.json"], "no scratch file is left"


def test_the_new_version_gets_no_traffic_before_it_is_ready(state_file: Path) -> None:
    lab = FakeLab()

    rollout.deploy(lab, "1.1.0", state_file, sleep=lab.pass_time)

    actions = [entry[0] for entry in lab.log]
    assert actions.index("restart") < actions.index("wait_ready") < actions.index("weights")


def test_old_requests_get_time_to_finish_before_the_old_version_is_stopped(state_file: Path) -> None:
    lab = FakeLab()

    rollout.deploy(lab, "1.1.0", state_file, sleep=lab.pass_time)

    assert lab.slept == pytest.approx(len(PLAN.steps) * PLAN.interval_seconds + PLAN.drain_seconds)
    assert lab.log[-2:] == [("weights", {"a": 0, "b": 100}), ("stop", "api-a", None)]


def test_a_release_that_fails_its_writes_is_rolled_back_at_the_first_step(state_file: Path, emitted: Any) -> None:
    lab = FakeLab()
    lab.error_share["b"] = 0.5

    outcome = rollout.deploy(lab, "1.1.0", state_file, "error-burst", sleep=lab.pass_time)

    assert outcome.promoted is False
    assert outcome.version == "1.0.0", "the outcome names the version that is live now"
    assert outcome.reason.startswith("50% of its")
    assert max(split["b"] for split in lab.splits) == FIRST_STEP, "the bad version never got past the first step"
    assert lab.split == {"a": 100, "b": 0}
    assert lab.log[-1] == ("stop", "api-b", None)
    assert lab.processes["api-a"]["running"] is True
    assert kinds(emitted()) == ["deploy", "step", "alert", "rollback"]


def test_a_rejected_release_leaves_no_trace_in_the_release_history(state_file: Path) -> None:
    lab = FakeLab()
    lab.error_share["b"] = 0.5

    rollout.deploy(lab, "1.1.0", state_file, "error-burst", sleep=lab.pass_time)

    assert saved(state_file) == {
        "live": {"slot": "a", "version": "1.0.0", "faults": ""},
        "previous": None,
        "canary": None,
    }


def test_a_rollback_after_an_automatic_abort_is_refused_instead_of_sending_traffic_to_the_rejected_version(
    state_file: Path,
) -> None:
    lab = FakeLab()
    lab.error_share["b"] = 0.5
    rollout.deploy(lab, "1.1.0", state_file, "error-burst", sleep=lab.pass_time)
    lab.log.clear()

    with pytest.raises(rollout.RolloutError, match="nothing to roll back to"):
        rollout.rollback(lab, state_file, sleep=lab.pass_time)

    assert lab.log == []
    assert lab.split == {"a": 100, "b": 0}
    assert lab.processes["api-b"]["running"] is False


def test_a_failed_canary_raises_the_alert_before_it_reports_the_rollback(state_file: Path, emitted: Any) -> None:
    lab = FakeLab()
    lab.error_share["b"] = 0.5

    rollout.deploy(lab, "1.1.0", state_file, "error-burst", sleep=lab.pass_time)

    alert, rollback = emitted("alert")[0], emitted("rollback")[0]
    assert (alert["alert"], alert["state"], alert["role"]) == ("CanaryAnalysisFailed", "firing", "detect")
    assert (alert["severity"], alert["protects"]) == ("ticket", "availability")
    assert "1.1.0" in alert["text"] and "50%" in alert["text"]
    assert (rollback["role"], rollback["version"]) == ("mitigate", "1.0.0")
    assert alert["ts"] <= rollback["ts"]


def test_a_release_that_only_breaks_under_more_traffic_is_rolled_back_at_a_later_step(state_file: Path) -> None:
    lab = FakeLab()

    def break_at_the_second_step(seconds: float) -> None:
        if lab.split["b"] > FIRST_STEP:
            lab.error_share["b"] = 0.3
        lab.pass_time(seconds)

    outcome = rollout.deploy(lab, "1.1.0", state_file, sleep=break_at_the_second_step)

    assert outcome.promoted is False
    assert [split["b"] for split in lab.splits] == [PLAN.steps[0], PLAN.steps[1], 0]


def test_a_release_that_never_becomes_ready_is_aborted_without_ever_getting_traffic(
    state_file: Path, emitted: Any
) -> None:
    lab = FakeLab(becomes_ready=False)

    outcome = rollout.deploy(lab, "1.1.0", state_file, sleep=lab.pass_time)

    assert outcome == rollout.Outcome(False, "1.0.0", "the new version never became ready")
    assert lab.splits == [{"a": 100, "b": 0}]
    assert lab.slept == 0
    assert lab.log[-1] == ("stop", "api-b", None)
    assert [event["alert"] for event in emitted("alert")] == ["CanaryAnalysisFailed"]
    assert kinds(emitted()) == ["deploy", "alert", "rollback"]


def test_a_quiet_moment_gets_a_second_look_over_a_longer_window(state_file: Path) -> None:
    needed_per_second = PLAN.min_requests / PLAN.interval_seconds / (FIRST_STEP / 100)
    lab = FakeLab(rps=needed_per_second * 0.6)

    outcome = rollout.deploy(lab, "1.1.0", state_file, plan=rollout.Plan(steps=(FIRST_STEP,)), sleep=lab.pass_time)

    assert outcome.promoted is True
    assert lab.slept == pytest.approx(2 * PLAN.interval_seconds + PLAN.drain_seconds)


def test_a_canary_that_stays_without_traffic_is_rolled_back_rather_than_promoted_blind(state_file: Path) -> None:
    lab = FakeLab(rps=0.1)

    outcome = rollout.deploy(lab, "1.1.0", state_file, sleep=lab.pass_time)

    assert outcome.promoted is False
    assert "too few to judge" in outcome.reason
    assert lab.split == {"a": 100, "b": 0}


def test_the_slots_swap_roles_so_the_next_release_lands_in_the_free_one(state_file: Path) -> None:
    lab = FakeLab()
    rollout.deploy(lab, "1.1.0", state_file, sleep=lab.pass_time)

    outcome = rollout.deploy(lab, "1.2.0", state_file, sleep=lab.pass_time)

    assert outcome.promoted is True
    assert lab.split == {"b": 0, "a": 100}
    assert (lab.processes["api-a"]["version"], lab.processes["api-a"]["running"]) == ("1.2.0", True)
    assert lab.processes["api-b"]["running"] is False
    assert saved(state_file)["previous"] == {"slot": "b", "version": "1.1.0", "faults": ""}


def test_while_a_rollout_is_under_way_its_canary_is_on_record(state_file: Path) -> None:
    lab = FakeLab()
    on_record: list[Any] = []

    def look_at_the_record(seconds: float) -> None:
        on_record.append(saved(state_file)["canary"])
        lab.pass_time(seconds)

    rollout.deploy(lab, "1.1.0", state_file, sleep=look_at_the_record)

    assert on_record[0] == {"slot": "b", "version": "1.1.0", "faults": ""}
    assert saved(state_file)["canary"] is None


def test_a_rollout_whose_tooling_breaks_takes_the_canary_out_of_traffic_and_reraises(
    state_file: Path, emitted: Any
) -> None:
    lab = FakeLab()

    def lose_the_edge_mid_step(seconds: float) -> None:
        lab.pass_time(seconds)
        lab.edge_admin_down = True

    with pytest.raises(ConnectionError):
        rollout.deploy(lab, "1.1.0", state_file, sleep=lose_the_edge_mid_step)

    assert lab.split == {"a": 100, "b": 0}
    assert lab.processes["api-b"]["running"] is False
    assert saved(state_file)["canary"] is None
    assert "the rollout stopped with an error" in emitted("alert")[0]["text"]


def test_deploy_refuses_to_start_on_top_of_an_unfinished_rollout(state_file: Path) -> None:
    lab = FakeLab()
    unfinished = rollout.State(live=rollout.Release("a", "1.0.0"), canary=rollout.Release("b", "1.1.0", "error-burst"))
    rollout.save_state(unfinished, state_file)

    with pytest.raises(rollout.RolloutError, match=r"rollout of 1\.1\.0 did not finish"):
        rollout.deploy(lab, "1.2.0", state_file, sleep=lab.pass_time)

    assert lab.log == [], "nothing was changed"
    assert rollout.load_state(lab, state_file) == unfinished


def test_a_lab_that_never_deployed_takes_its_live_release_from_the_running_slot(state_file: Path) -> None:
    lab = FakeLab()
    lab.processes["api-a"]["faults"] = "leak"

    state = rollout.load_state(lab, state_file)

    assert state == rollout.State(live=rollout.Release("a", "1.0.0", "leak"))
    assert state.live.env == {"APP_VERSION": "1.0.0", "LAB_FAULTS": "leak"}


# --- rollback ---------------------------------------------------------------------------------------


def test_rollback_brings_the_previous_version_back_before_it_takes_traffic_off_the_bad_one(
    state_file: Path, emitted: Any
) -> None:
    lab = FakeLab()
    rollout.deploy(lab, "1.2.0", state_file, "leak", sleep=lab.pass_time)
    lab.log.clear()

    outcome = rollout.rollback(lab, state_file, sleep=lab.pass_time)

    assert outcome == rollout.Outcome(False, "1.0.0", "rolled back from 1.2.0")
    assert lab.log == [
        ("restart", "api-a", {"APP_VERSION": "1.0.0", "LAB_FAULTS": ""}),
        ("wait_ready", ("api-a",)),
        ("weights", {"b": 0, "a": 100}),
        ("stop", "api-b", None),
    ]
    (event,) = emitted("rollback")
    assert (event["role"], event["version"], event["text"]) == ("mitigate", "1.0.0", "Rolled back from 1.2.0 to 1.0.0")


def test_rollback_returns_to_the_promoted_version_not_to_a_rejected_one_the_slot_ran_last(state_file: Path) -> None:
    lab = FakeLab()
    rollout.deploy(lab, "1.1.0", state_file, sleep=lab.pass_time)
    lab.error_share["a"] = 0.5
    rollout.deploy(lab, "1.2.0-rejected", state_file, "error-burst", sleep=lab.pass_time)
    slot_remembers = lab.processes["api-a"]["version"]

    outcome = rollout.rollback(lab, state_file, sleep=lab.pass_time)

    assert slot_remembers == "1.2.0-rejected"
    assert outcome.version == "1.0.0"
    assert (lab.processes["api-a"]["version"], lab.processes["api-a"]["faults"]) == ("1.0.0", "")
    assert lab.split == {"b": 0, "a": 100}


def test_rollback_during_an_unfinished_rollout_removes_the_canary(state_file: Path, emitted: Any) -> None:
    lab = FakeLab()
    lab.split = {"a": 80, "b": 20}
    lab.processes["api-b"].update(version="1.1.0", running=True)
    rollout.save_state(
        rollout.State(live=rollout.Release("a", "1.0.0"), canary=rollout.Release("b", "1.1.0")), state_file
    )

    outcome = rollout.rollback(lab, state_file, sleep=lab.pass_time)

    assert outcome == rollout.Outcome(False, "1.0.0", "removed the canary 1.1.0")
    assert lab.log == [("weights", {"a": 100, "b": 0}), ("stop", "api-b", None)]
    assert saved(state_file)["canary"] is None
    assert emitted("rollback")[0]["version"] == "1.0.0"
    rollout.deploy(lab, "1.1.1", state_file, sleep=lab.pass_time)  # and the way is clear for the next deploy


def test_rollback_refuses_when_there_is_no_promoted_version_to_go_back_to(state_file: Path) -> None:
    lab = FakeLab()

    with pytest.raises(rollout.RolloutError, match="nothing to roll back to"):
        rollout.rollback(lab, state_file, sleep=lab.pass_time)

    assert lab.log == []
    assert lab.split == {"a": 100, "b": 0}


def test_a_second_rollback_in_a_row_is_refused_instead_of_flipping_back_to_the_bad_version(state_file: Path) -> None:
    lab = FakeLab()
    rollout.deploy(lab, "1.2.0", state_file, "leak", sleep=lab.pass_time)
    rollout.rollback(lab, state_file, sleep=lab.pass_time)

    with pytest.raises(rollout.RolloutError):
        rollout.rollback(lab, state_file, sleep=lab.pass_time)

    assert lab.split == {"b": 0, "a": 100}


def test_rollback_does_not_touch_traffic_when_the_previous_version_will_not_start(state_file: Path) -> None:
    lab = FakeLab()
    rollout.deploy(lab, "1.2.0", state_file, sleep=lab.pass_time)
    history = saved(state_file)
    lab.becomes_ready = False

    with pytest.raises(TimeoutError):
        rollout.rollback(lab, state_file, sleep=lab.pass_time)

    assert lab.split == {"a": 0, "b": 100}, "a broken way out must not make things worse"
    assert lab.processes["api-b"]["running"] is True
    assert saved(state_file) == history, "and it can be tried again"
