"""The five failures.

Each scenario says how the failure is caused, which alert has to fire, what counts as healthy again,
and how long detection and recovery may take. `runner.py` does the rest the same way for all of them.

Two of the five heal without a person (`healing="self"`). The other three need one runbook step,
which the drill runs through the same functions a person would use (`runbook.py`, `rollout.py`).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from incidentlab import certs, faults
from incidentlab.lab import migration, runbook
from incidentlab.lab.load import Load, Stats
from incidentlab.platform import rollout, slo, stack
from incidentlab.platform.stack import LabClient, Layout

Event = Mapping[str, Any]
Sample = Mapping[str, Any]

NEW_SLOT = stack.SLOTS[1]  # every drill starts with slot a live, so a new version always lands in b
BAD_VERSION = "1.1.0"
LEAKY_VERSION = "1.2.0"
AGED_CERT_VALID_SECONDS = 45.0
MIGRATION_START_TIMEOUT_SECONDS = 5.0


class DrillError(RuntimeError):
    """The drill could not be carried out, which is different from the system failing it."""


@dataclass(frozen=True)
class Check:
    name: str
    passed: bool
    observed: str
    limit: str


@dataclass(frozen=True)
class Focus:
    """The one signal that tells this failure's story, and the alert whose threshold belongs on its chart."""

    series: str
    label: str
    unit: str  # percent, ms, s, ratio or x
    threshold_alert: str | None = None


@dataclass(frozen=True)
class Context:
    layout: Layout
    client: LabClient
    load: Load
    # Processes a scenario started itself. The runner ends them when the drill is over, whatever happened.
    children: list[subprocess.Popen[bytes]] = field(default_factory=list)


@dataclass(frozen=True)
class Observed:
    """What a finished drill saw, for the checks that are specific to one scenario."""

    events: Sequence[Event]  # from the injection on
    samples: Sequence[Sample]  # one per second, from the injection on
    marks: Mapping[str, float | None]  # epoch seconds
    impact: Stats  # the customer's requests between injection and recovery


def _no_extra_checks(_observed: Observed) -> list[Check]:
    return []


def _alert_fired(_events: Sequence[Event]) -> bool:
    return True


@dataclass(frozen=True)
class Scenario:
    id: str
    title: str
    what_breaks: str
    mechanism: str
    healing: str  # "self" or "runbook"
    expected_alert: str
    protects: str
    focus: Focus
    inject_text: str
    inject: Callable[[Context], None]
    mitigated_by: Callable[[Event], bool]
    healthy: Callable[[Sample, float | None], bool]
    detect_budget_s: float
    recover_budget_s: float
    # One full long window of the paging alert (1 h, which is 60 s in the lab) of boring traffic first.
    # A shorter baseline would leave that window half empty and make detection look faster than it is.
    baseline_seconds: float = 60.0
    boot_overrides: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    respond_text: str | None = None
    respond: Callable[[Context], None] | None = None
    # The scripted operator acts as soon as the alert has fired and this holds.
    respond_ready: Callable[[Sequence[Event]], bool] = _alert_fired
    expected_failed_orders: int = 0
    # Alerts that are known to fire alongside the expected one, and why is in the runbook. Any
    # other alert in a drill fails it: an alert nobody can explain is a finding.
    also_fires: tuple[str, ...] = ()
    extra_checks: Callable[[Observed], list[Check]] = _no_extra_checks

    @property
    def runbook_path(self) -> str:
        return f"docs/runbooks/{self.id}.md"

    @property
    def command(self) -> str:
        return f"make drill S={self.id}"


def threshold_for(spec: slo.Spec, alert_name: str | None) -> float | None:
    """The lab threshold of an alert: the burn rate for a burn alert, the compressed value for the others."""
    if alert_name is None:
        return None
    for objective in spec.slos:
        for policy in spec.burn_policies:
            if slo.burn_alert_name(objective, policy) == alert_name:
                return policy.burn
    for alert in spec.alerts:
        if alert.name == alert_name:
            return alert.lab_value
    raise KeyError(alert_name)


# --- bad release ----------------------------------------------------------------------------------


def _deploy_bad_release(context: Context) -> None:
    rollout.deploy(context.client, BAD_VERSION, context.layout.rollout_file, faults.ERROR_BURST)


def _rolled_back(event: Event) -> bool:
    return event.get("source") == "rollout" and event.get("kind") == "rollback"


def _canary_gone(sample: Sample, _threshold: float | None) -> bool:
    return sample["canary_weight"] == 0


def _bad_release_checks(observed: Observed) -> list[Check]:
    first_step = rollout.Plan().steps[0]
    shares = [sample["canary_weight"] for sample in observed.samples if sample["canary_weight"] is not None]
    largest = max(shares, default=0)
    return [
        Check(
            "The bad version never got past the first step",
            largest <= first_step,
            f"at most {largest:.0f}% of traffic",
            f"{first_step}% of traffic",
        )
    ]


# --- database lock --------------------------------------------------------------------------------


def _start_blocking_migration(context: Context) -> None:
    layout = context.layout
    pid_file = layout.state_dir / migration.PID_FILE
    layout.log_dir.mkdir(parents=True, exist_ok=True)
    with open(layout.log_dir / "migration.log", "ab") as output:
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                migration.MODULE,
                "--database-url",
                layout.database_url,
                "--pid-file",
                str(pid_file),
            ],
            stdout=output,
            stderr=subprocess.STDOUT,
        )
    context.children.append(process)
    deadline = time.monotonic() + MIGRATION_START_TIMEOUT_SECONDS
    while migration.running_pid(pid_file) is None:
        if time.monotonic() > deadline or process.poll() is not None:
            raise DrillError("the blocking migration did not start")
        time.sleep(0.05)


def _end_blocking_migration(context: Context) -> None:
    runbook.end_blocking_migration(context.layout)


def _lock_released(event: Event) -> bool:
    return event.get("kind") == "lock-released"


def _requests_succeed(_sample: Sample, _threshold: float | None) -> bool:
    return True  # the runner already requires a second without a failed request


def _database_lock_checks(observed: Observed) -> list[Check]:
    limit_ms = 1000.0
    slowest = max((sample["p95_ms"] for sample in observed.samples if sample["p95_ms"] is not None), default=0.0)
    return [
        Check(
            "Requests failed fast instead of hanging",
            slowest < limit_ms,
            f"slowest p95 in any second {slowest:.0f} ms",
            f"under {limit_ms:.0f} ms",
        )
    ]


# --- stuck queue ----------------------------------------------------------------------------------


def _send_poison_order(context: Context) -> None:
    response = context.load.order([{"sku": faults.POISON_SKU, "quantity": 1, "unit_price_cents": 100}])
    if response.status_code != 202:
        raise DrillError(f"the poison order was not accepted: status {response.status_code}")


def _dead_lettered(event: Event) -> bool:
    return event.get("kind") == "dead-letter"


def _below_threshold(series: str) -> Callable[[Sample, float | None], bool]:
    def healthy(sample: Sample, threshold: float | None) -> bool:
        return sample[series] is not None and threshold is not None and sample[series] < threshold

    return healthy


def _stuck_queue_checks(observed: Observed) -> list[Check]:
    restarts = [
        event for event in observed.events if event.get("kind") == "restart" and event.get("reason") == "liveness"
    ]
    return [
        Check(
            "The hung worker was restarted by its liveness probe",
            len(restarts) >= 1,
            f"{len(restarts)} restarts",
            "at least 1",
        )
    ]


# --- memory leak ----------------------------------------------------------------------------------


def _deploy_leaking_release(context: Context) -> None:
    outcome = rollout.deploy(context.client, LEAKY_VERSION, context.layout.rollout_file, faults.LEAK)
    if not outcome.promoted:
        raise DrillError(f"the leaking release was not promoted: {outcome.reason}")


def _roll_back(context: Context) -> None:
    rollout.rollback(context.client, context.layout.rollout_file)


# A one second sample that ends up to this long after a kill can still hold the requests it cut off.
KILL_AFTERMATH_SECONDS = 2.5
# What one kill may cost. At 20 requests a second, each answered in a few milliseconds, only a
# handful can be inside the process at the instant it dies.
MAX_LOST_PER_KILL = 5


def _killed_for_memory(event: Event) -> bool:
    return event.get("kind") == "restart" and event.get("reason") == "memory"


def _seen_a_memory_kill(events: Sequence[Event]) -> bool:
    # Waiting for the first kill shows that a restart alone does not cure a leak.
    return any(_killed_for_memory(event) for event in events)


def _old_version_with_room(sample: Sample, threshold: float | None) -> bool:
    return _canary_gone(sample, threshold) and _below_threshold("memory_ratio")(sample, threshold)


def _memory_leak_checks(observed: Observed) -> list[Check]:
    detected = observed.marks.get("detected")
    kills = [event["ts"] for event in observed.events if _killed_for_memory(event)]
    warned = detected is not None and bool(kills) and detected < kills[0]
    lead = f"{kills[0] - detected:.1f} s before the first kill" if warned else "no warning before the first kill"
    # A kill costs the requests the process was answering at that moment: the edge cannot send a
    # write a second time without knowing whether the first one was stored. Any other failed request
    # would mean something else broke.
    lost = [sample for sample in observed.samples if sample["failed"]]
    stray = sum(
        sample["failed"]
        for sample in lost
        if not any(0 <= sample["ts"] - kill <= KILL_AFTERMATH_SECONDS for kill in kills)
    )
    total = sum(sample["failed"] for sample in lost)
    allowed = MAX_LOST_PER_KILL * len(kills)
    return [
        Check("The alert came before the first kill", warned, lead, "before"),
        Check(
            "Only requests in flight at a kill failed",
            stray == 0 and total <= allowed,
            f"{total} failed over {len(kills)} kill{'' if len(kills) == 1 else 's'}, {stray} of them away from a kill",
            f"at most {MAX_LOST_PER_KILL} per kill, 0 away from a kill",
        ),
    ]


# --- expiring certificate -------------------------------------------------------------------------


def _age_certificate(context: Context) -> None:
    """Swap in a certificate that is almost used up and take away what the renewer needs to replace it."""
    tls_dir = context.layout.tls_dir
    scratch = context.layout.state_dir / "aged-certificate"
    scratch.mkdir()
    for name in (certs.CA_KEY, certs.CA_CERT):
        shutil.copy(tls_dir / name, scratch / name)
    # Order matters: with access still in place the renewer would replace the aged certificate within a second.
    os.chmod(tls_dir / certs.CA_KEY, 0)
    used = stack.EDGE_CERT_SECONDS - AGED_CERT_VALID_SECONDS
    certs.issue(scratch, time.time(), AGED_CERT_VALID_SECONDS, already_used=used)
    os.replace(scratch / certs.EDGE_PEM, tls_dir / certs.EDGE_PEM)
    (scratch / certs.CA_KEY).unlink()


def _restore_ca_access(context: Context) -> None:
    runbook.restore_ca_access(context.layout)


def _renewed(event: Event) -> bool:
    return event.get("source") == "edge" and event.get("kind") == "renewed"


def _above_threshold(series: str) -> Callable[[Sample, float | None], bool]:
    def healthy(sample: Sample, threshold: float | None) -> bool:
        return sample[series] is not None and threshold is not None and sample[series] > threshold

    return healthy


def _certificate_checks(observed: Observed) -> list[Check]:
    remaining = [s["cert_remaining_s"] for s in observed.samples if s["cert_remaining_s"] is not None]
    lowest = min(remaining, default=0.0)
    # Two views of the same thing. The load generator opens a new connection for every request, so
    # each one is a fresh TLS handshake against whatever certificate the edge serves at that moment.
    # The monitor's probe does the same once a second from outside.
    probes = [s["probe_ok"] for s in observed.samples if s.get("probe_ok") is not None]
    refused = sum(1 for ok in probes if ok < 1)
    untouched = observed.impact.requests > 0 and observed.impact.failed == 0 and bool(probes) and refused == 0
    return [
        Check(
            "No customer saw an invalid certificate",
            untouched and lowest > 0,
            f"{observed.impact.failed} of {observed.impact.requests} handshakes failed, "
            f"{refused} of {len(probes)} probes failed, lowest validity {lowest:.0f} s",
            "0 failed handshakes, 0 failed probes, validity above 0 s",
        )
    ]


SCENARIOS: tuple[Scenario, ...] = (
    Scenario(
        id="bad-release",
        title="Bad release",
        what_breaks="A new version fails half of the orders it is asked to write.",
        mechanism=f"Version {BAD_VERSION} is rolled out as a canary with a bug switched on (LAB_FAULTS=error-burst).",
        healing="self",
        expected_alert="CanaryAnalysisFailed",
        protects="availability",
        focus=Focus("error_ratio", "Failed requests, as the customer saw them", "percent"),
        inject_text=f"Started the rollout of {BAD_VERSION}, a release that fails half of its writes",
        inject=_deploy_bad_release,
        mitigated_by=_rolled_back,
        healthy=_canary_gone,
        detect_budget_s=20,
        recover_budget_s=30,
        extra_checks=_bad_release_checks,
    ),
    Scenario(
        id="database-lock",
        title="Database lock",
        what_breaks="Orders cannot be written. Reads still work.",
        mechanism="A migration takes the database write lock in one long transaction and keeps it.",
        healing="runbook",
        expected_alert="AvailabilityFastBurn",
        protects="availability",
        focus=Focus(
            "burn_rate", "Error budget burn rate, the lower of the two alert windows", "x", "AvailabilityFastBurn"
        ),
        inject_text="Started a migration that takes the database write lock and keeps it",
        inject=_start_blocking_migration,
        mitigated_by=_lock_released,
        healthy=_requests_succeed,
        detect_budget_s=30,
        recover_budget_s=45,
        respond_text="Runbook step: found the migration that holds the lock and ended it",
        respond=_end_blocking_migration,
        # The worker cannot claim jobs while the lock is held, so the queue alert fires too, and first.
        also_fires=("QueueStalled",),
        extra_checks=_database_lock_checks,
    ),
    Scenario(
        id="stuck-queue",
        title="Stuck queue",
        what_breaks="Accepted orders stop being fulfilled. The API keeps answering.",
        mechanism="One order makes the worker hang (LAB_FAULTS=poison-hang), and it sits at the head of the queue.",
        healing="self",
        expected_alert="QueueStalled",
        protects="freshness",
        focus=Focus("queue_age_s", "Age of the oldest waiting job", "s", "QueueStalled"),
        inject_text="Sent one order that makes the worker hang",
        inject=_send_poison_order,
        mitigated_by=_dead_lettered,
        healthy=_below_threshold("queue_age_s"),
        detect_budget_s=20,
        recover_budget_s=60,
        boot_overrides={"worker": {"LAB_FAULTS": faults.POISON_HANG}},
        expected_failed_orders=1,
        # Jobs behind the poison one wait longer than 2 s, which is exactly what the freshness objective counts.
        also_fires=("FreshnessFastBurn",),
        extra_checks=_stuck_queue_checks,
    ),
    Scenario(
        id="memory-leak",
        title="Memory leak",
        what_breaks="The API's memory grows with every order until the process is killed.",
        mechanism=f"Version {LEAKY_VERSION} keeps a copy of every order (LAB_FAULTS=leak). "
        "Its canary passes, because a leak is not an error.",
        healing="runbook",
        expected_alert="MemoryNearLimit",
        protects="availability",
        focus=Focus("memory_ratio", "Memory used, as a share of the limit", "ratio", "MemoryNearLimit"),
        inject_text=f"Started the rollout of {LEAKY_VERSION}, a release that leaks memory",
        inject=_deploy_leaking_release,
        mitigated_by=_rolled_back,
        healthy=_old_version_with_room,
        detect_budget_s=90,
        recover_budget_s=150,
        # The lab runs one API process. When it is killed nothing answers until it is back, and on
        # a busy machine that can outlast the two seconds the outage alert waits.
        also_fires=("ServiceUnreachable",),
        respond_text="Runbook step: rolled back to the previous version",
        respond=_roll_back,
        respond_ready=_seen_a_memory_kill,
        extra_checks=_memory_leak_checks,
    ),
    Scenario(
        id="expiring-certificate",
        title="Expiring certificate",
        what_breaks="The edge certificate is about to expire and renewal fails without anyone noticing.",
        mechanism=f"The certificate is swapped for one with {AGED_CERT_VALID_SECONDS:.0f} seconds left, "
        "and the renewer loses access to the CA key. The alert threshold is 25 seconds, so the time to "
        "notice is set by those two numbers. The drill shows the order of events, not a speed.",
        healing="runbook",
        expected_alert="CertExpiringSoon",
        protects="availability",
        focus=Focus("cert_remaining_s", "Validity left on the certificate", "s", "CertExpiringSoon"),
        inject_text=f"The renewer lost access to the CA key. The certificate has {AGED_CERT_VALID_SECONDS:.0f} s left",
        inject=_age_certificate,
        mitigated_by=_renewed,
        healthy=_above_threshold("cert_remaining_s"),
        detect_budget_s=45,
        recover_budget_s=60,
        respond_text="Runbook step: gave the renewer back its access to the CA key",
        respond=_restore_ca_access,
        extra_checks=_certificate_checks,
    ),
)

BY_ID = {scenario.id: scenario for scenario in SCENARIOS}
