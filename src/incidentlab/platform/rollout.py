"""Progressive rollout with automatic rollback: the lab's stand-in for Argo Rollouts.

A new version starts next to the current one and receives a small share of real traffic. After each
step the rollout looks at how the new version's requests went, measured at the edge. If too many
failed, or too few arrived to tell, all traffic goes back to the old version and the new one is
stopped. Nobody has to be awake for that.

There are two API slots, `a` and `b`. One is live; a deploy starts the other, shifts traffic to it
step by step, and on success stops the old one, so the slots swap roles on every release.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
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


def deploy(
    lab: Lab, version: str, faults: str = "", plan: Plan | None = None, sleep: Callable[[float], None] = time.sleep
) -> Outcome:
    plan = plan or Plan()
    old = live_slot(lab.weights())
    new = other_slot(old)
    old_version = lab.status()[slot_process(old)]["version"]
    events.emit("rollout", "deploy", f"Deploying {version} next to {old_version}", version=version)
    lab.process(slot_process(new), "restart", {"APP_VERSION": version, "LAB_FAULTS": faults})
    try:
        lab.wait_ready([slot_process(new)], plan.ready_timeout_seconds)
    except TimeoutError:
        return _abort(lab, old, new, version, old_version, "the new version never became ready")

    for share in plan.steps:
        lab.set_weights({old: 100 - share, new: share})
        events.emit("rollout", "step", f"{version} receives {share}% of traffic", share=share)
        before = lab.edge_counts(new)
        sleep(plan.interval_seconds)
        verdict = analyse(before, lab.edge_counts(new), plan)
        if verdict.error_ratio is None:
            # Quiet moment: look once more over a window twice as long before giving up.
            sleep(plan.interval_seconds)
            verdict = analyse(before, lab.edge_counts(new), plan)
        if not verdict.passed:
            return _abort(lab, old, new, version, old_version, verdict.reason)
        events.emit("rollout", "analysis", f"Step at {share}% passed: {verdict.reason}", share=share)

    lab.set_weights({old: 0, new: 100})
    sleep(plan.drain_seconds)  # let requests already inside the old version finish
    lab.process(slot_process(old), "stop")
    events.emit("rollout", "promoted", f"{version} promoted. It now receives all traffic", version=version)
    return Outcome(True, version, "all steps passed")


def _abort(lab: Lab, old: str, new: str, version: str, old_version: str, reason: str) -> Outcome:
    events.emit(
        "rollout",
        "alert",
        f"CanaryAnalysisFailed: {version} failed its analysis, {reason}",
        role="detect",
        alert="CanaryAnalysisFailed",
        state="firing",
        severity="ticket",
        protects="availability",
    )
    lab.set_weights({old: 100, new: 0})
    lab.process(slot_process(new), "stop")
    events.emit(
        "rollout",
        "rollback",
        f"Rolled back automatically. All traffic is on {old_version} again",
        role="mitigate",
        version=old_version,
    )
    return Outcome(False, old_version, reason)


def rollback(lab: Lab, plan: Plan | None = None, sleep: Callable[[float], None] = time.sleep) -> Outcome:
    """Go back to the version that was live before the last promotion. No analysis: this is the way out."""
    plan = plan or Plan()
    current = live_slot(lab.weights())
    previous = other_slot(current)
    status = lab.status()
    bad_version = status[slot_process(current)]["version"]
    good_version = status[slot_process(previous)]["version"]
    lab.process(slot_process(previous), "start")
    lab.wait_ready([slot_process(previous)], plan.ready_timeout_seconds)
    lab.set_weights({current: 0, previous: 100})
    sleep(plan.drain_seconds)
    lab.process(slot_process(current), "stop")
    events.emit(
        "rollout",
        "rollback",
        f"Rolled back from {bad_version} to {good_version}",
        role="mitigate",
        version=good_version,
    )
    return Outcome(False, good_version, f"rolled back from {bad_version}")
