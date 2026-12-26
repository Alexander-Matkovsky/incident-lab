"""Progressive rollout with automatic rollback: the lab's stand-in for Argo Rollouts.

A new version starts next to the current one and receives a small share of real traffic. After each
step the rollout looks at how the new version's requests went, measured at the edge. If too many
failed, or too few arrived to tell, all traffic goes back to the old version and the new one is
stopped. Nobody has to be awake for that.

There are two API slots, `a` and `b`. One is live; a deploy starts the other, shifts traffic to it
step by step, and on success stops the old one, so the slots swap roles on every release.

The rollout writes down what it has promoted and what it is in the middle of (`rollout.json`).
`rollback` reads that file and never guesses from traffic weights: a stopped slot still remembers
the last version it ran, and that may be the release that was just rejected.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Protocol

from incidentlab import events
from incidentlab.platform.stack import SLOTS, Counts, slot_process


@dataclass(frozen=True)
class Plan:
    steps: tuple[int, ...] = (20, 50)  # share of traffic on the new version before each analysis
    interval_seconds: float = 5.0
    max_error_ratio: float = 0.05
    min_requests: int = 10
    ready_timeout_seconds: float = 40.0
    drain_seconds: float = 1.0


@dataclass(frozen=True)
class Verdict:
    passed: bool
    reason: str
    requests: int
    error_ratio: float | None


@dataclass(frozen=True)
class Outcome:
    promoted: bool
    version: str
    reason: str


@dataclass(frozen=True)
class Release:
    """One version in one slot, with everything needed to start it again exactly as it was."""

    slot: str
    version: str
    faults: str = ""

    @property
    def env(self) -> dict[str, str]:
        return {"APP_VERSION": self.version, "LAB_FAULTS": self.faults}


@dataclass(frozen=True)
class State:
    live: Release  # promoted, takes all traffic outside a rollout
    previous: Release | None = None  # what `live` replaced: the only thing a rollback may return to
    canary: Release | None = None  # a rollout that has started and has not finished


class RolloutError(RuntimeError):
    """The request cannot be carried out safely. Nothing was changed."""


class Lab(Protocol):
    def status(self) -> dict[str, Any]: ...
    def process(self, name: str, action: str, env: Mapping[str, str] | None = None) -> dict[str, Any]: ...
    def weights(self) -> dict[str, int]: ...
    def set_weights(self, weights: Mapping[str, int]) -> None: ...
    def edge_counts(self, upstream: str) -> Counts: ...
    def wait_ready(self, names: Sequence[str], timeout: float) -> None: ...


def analyse(before: Counts, after: Counts, plan: Plan) -> Verdict:
    """Judge one step from the requests the new version handled during it."""
    requests = int(after.requests - before.requests)
    if requests < plan.min_requests:
        # No evidence is not good evidence: a canary nobody talked to has proved nothing.
        return Verdict(False, f"only {requests} requests reached the new version, too few to judge", requests, None)
    ratio = (after.errors - before.errors) / requests
    if ratio > plan.max_error_ratio:
        return Verdict(False, f"{ratio:.0%} of its {requests} requests failed", requests, ratio)
    return Verdict(True, f"{ratio:.0%} of its {requests} requests failed", requests, ratio)


def live_slot(weights: Mapping[str, int]) -> str:
    return max(SLOTS, key=lambda slot: weights.get(slot, 0))


def other_slot(slot: str) -> str:
    return SLOTS[1 - SLOTS.index(slot)]


def load_state(lab: Lab, state_file: Path) -> State:
    """What the rollout wrote down, or for a lab that has never deployed: the slot that has the traffic."""
    try:
        raw = json.loads(state_file.read_text())
    except FileNotFoundError:
        slot = live_slot(lab.weights())
        running = lab.status()[slot_process(slot)]
        return State(live=Release(slot, running["version"], running.get("faults", "")))
    return State(**{name: Release(**value) if value else None for name, value in raw.items()})


def save_state(state: State, state_file: Path) -> None:
    scratch = state_file.with_suffix(".tmp")
    scratch.write_text(json.dumps(asdict(state), indent=2) + "\n")
    scratch.replace(state_file)  # atomic: a crash leaves the old state or the new one, never half


def deploy(
    lab: Lab,
    version: str,
    state_file: Path,
    faults: str = "",
    plan: Plan | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> Outcome:
    plan = plan or Plan()
    state = load_state(lab, state_file)
    if state.canary is not None:
        raise RolloutError(
            f"a rollout of {state.canary.version} did not finish. Run `lab rollback` to clear it, then deploy again"
        )
    old = state.live
    new = Release(other_slot(old.slot), version, faults)
    save_state(replace(state, canary=new), state_file)
    events.emit("rollout", "deploy", f"Deploying {version} next to {old.version}", version=version)
    try:
        lab.process(slot_process(new.slot), "restart", new.env)
        try:
            lab.wait_ready([slot_process(new.slot)], plan.ready_timeout_seconds)
        except TimeoutError:
            return _abort(lab, state, new, state_file, "the new version never became ready")

        for share in plan.steps:
            lab.set_weights({old.slot: 100 - share, new.slot: share})
            events.emit("rollout", "step", f"{version} receives {share}% of traffic", share=share)
            before = lab.edge_counts(new.slot)
            sleep(plan.interval_seconds)
            verdict = analyse(before, lab.edge_counts(new.slot), plan)
            if verdict.error_ratio is None:
                # Quiet moment: look once more over a window twice as long before giving up.
                sleep(plan.interval_seconds)
                verdict = analyse(before, lab.edge_counts(new.slot), plan)
            if not verdict.passed:
                return _abort(lab, state, new, state_file, verdict.reason)
            events.emit("rollout", "analysis", f"Step at {share}% passed: {verdict.reason}", share=share)

        lab.set_weights({old.slot: 0, new.slot: 100})
        sleep(plan.drain_seconds)  # let requests already inside the old version finish
        lab.process(slot_process(old.slot), "stop")
    except Exception as error:
        # The rollout itself broke (a lost connection, a crash of the tooling). The canary must not
        # keep its share of traffic because of that.
        _abort(lab, state, new, state_file, f"the rollout stopped with an error: {error}")
        raise
    save_state(State(live=new, previous=old), state_file)
    events.emit("rollout", "promoted", f"{version} promoted. It now receives all traffic", version=version)
    return Outcome(True, version, "all steps passed")


def _abort(lab: Lab, state: State, new: Release, state_file: Path, reason: str) -> Outcome:
    old = state.live
    events.emit(
        "rollout",
        "alert",
        f"CanaryAnalysisFailed: {new.version} failed its analysis, {reason}",
        role="detect",
        alert="CanaryAnalysisFailed",
        state="firing",
        severity="ticket",
        protects="availability",
    )
    lab.set_weights({old.slot: 100, new.slot: 0})
    lab.process(slot_process(new.slot), "stop")
    save_state(replace(state, canary=None), state_file)
    events.emit(
        "rollout",
        "rollback",
        f"Rolled back automatically. All traffic is on {old.version} again",
        role="mitigate",
        version=old.version,
    )
    return Outcome(False, old.version, reason)


def rollback(
    lab: Lab, state_file: Path, plan: Plan | None = None, sleep: Callable[[float], None] = time.sleep
) -> Outcome:
    """The way out, without analysis. Only ever moves traffic to a version that was promoted before.

    During an unfinished rollout it removes the canary. Otherwise it returns to the version the
    live one replaced. With neither, it refuses: there is no known good version to go to.
    """
    plan = plan or Plan()
    state = load_state(lab, state_file)
    if state.canary is not None:
        lab.set_weights({state.live.slot: 100, state.canary.slot: 0})
        lab.process(slot_process(state.canary.slot), "stop")
        save_state(replace(state, canary=None), state_file)
        text = f"Stopped the unfinished rollout of {state.canary.version}. All traffic is on {state.live.version}"
        events.emit("rollout", "rollback", text, role="mitigate", version=state.live.version)
        return Outcome(False, state.live.version, f"removed the canary {state.canary.version}")
    if state.previous is None:
        raise RolloutError(f"nothing to roll back to: {state.live.version} is the only version this lab has promoted")
    bad, good = state.live, state.previous
    # Started with the version and settings it was promoted with, not with whatever the slot ran last.
    lab.process(slot_process(good.slot), "restart", good.env)
    lab.wait_ready([slot_process(good.slot)], plan.ready_timeout_seconds)
    lab.set_weights({bad.slot: 0, good.slot: 100})
    sleep(plan.drain_seconds)
    lab.process(slot_process(bad.slot), "stop")
    save_state(State(live=good), state_file)
    events.emit(
        "rollout",
        "rollback",
        f"Rolled back from {bad.version} to {good.version}",
        role="mitigate",
        version=good.version,
    )
    return Outcome(False, good.version, f"rolled back from {bad.version}")
