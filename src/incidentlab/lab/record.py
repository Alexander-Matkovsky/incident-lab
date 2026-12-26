"""The run record a drill leaves behind, and the bundle the incident page reads.

A record is written once and never edited. The page shows the latest record of each scenario and a
summary over all of them, so a number on the page can always be traced to a file under runs/.
"""

from __future__ import annotations

import datetime
import json
import os
import platform
import re
import statistics
import subprocess
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from incidentlab.platform import slo

if TYPE_CHECKING:
    from incidentlab.lab.runner import Measurement
    from incidentlab.lab.scenarios import Check, Scenario

SCHEMA = 1
SERIES = (
    "error_ratio",
    "p95_ms",
    "rps",
    "queue_age_s",
    "memory_ratio",
    "cert_remaining_s",
    "canary_weight",
    "burn_rate",
)
EVENT_FIELDS = ("source", "kind", "role", "text", "alert", "state", "severity")
RUNBOOK_STEPS_SHOWN = 4
_NUMBERED = re.compile(r"^\d+\.\s+(.*\S)\s*$")


def _iso(timestamp: float) -> str:
    return datetime.datetime.fromtimestamp(timestamp, datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _rounded(value: float | None, digits: int = 3) -> float | None:
    return None if value is None else round(value, digits)


def _public(value: Any) -> Any:
    """Records are published. A path under the home directory would name the machine's user."""
    return value.replace(str(Path.home()), "~") if isinstance(value, str) else value


def environment(spec: slo.Spec, rps: float) -> dict[str, Any]:
    """Where the numbers come from. No host name and no user name: neither says anything about the result."""
    mac = platform.mac_ver()[0]
    system = f"macOS {mac}" if mac else f"{platform.system()} {platform.release()}"
    return {
        "runtime": "local processes on one machine",
        "machine": f"{system}, {platform.machine()}",
        "python": platform.python_version(),
        "time_compression": spec.time_compression,
        "load": f"{rps:g} requests per second",
        # Other work on the machine stretches timings, so the record says how busy it was.
        "load_average": round(os.getloadavg()[0], 1),
        "note": f"Alert windows are compressed {spec.time_compression:g} to 1, so one hour of burn takes one minute.",
    }


CODE_PATHS = ("src", "slo", "pyproject.toml", "uv.lock")


def commit(root: Path) -> str:
    """Short hash of the code that ran, marked when what decides its behaviour differed from that commit.

    Records, the published page and documents change after every drill and do not count.
    """

    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout.strip()

    try:
        changed = git("status", "--porcelain", "--", *CODE_PATHS)
        return git("rev-parse", "--short", "HEAD") + ("-dirty" if changed else "")
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def build(
    scenario: Scenario,
    run_id: str,
    measured: Measurement,
    checks: Sequence[Check],
    threshold: float | None,
    environment: dict[str, Any],
    commit: str,
) -> dict[str, Any]:
    start = measured.started_at
    marks = {name: _rounded(None if ts is None else ts - start, 2) for name, ts in measured.marks.items()}
    injected = marks["injected"]

    def since_injection(name: str) -> float | None:
        return None if marks[name] is None or injected is None else round(marks[name] - injected, 2)

    samples = measured.samples
    injected_at = measured.marks["injected"] or start
    other_alerts = sorted(
        {e["alert"] for e in measured.events if e["ts"] >= injected_at and e.get("state") == "firing"}
        - {scenario.expected_alert}
    )
    return {
        "schema": SCHEMA,
        "run_id": run_id,
        "scenario": scenario.id,
        "started_at": _iso(start),
        "duration_s": round(measured.ended_at - start, 1),
        "passed": all(check.passed for check in checks),
        "commit": commit,
        "environment": environment,
        "marks": marks,
        "durations": {
            "detect_s": since_injection("detected"),
            "mitigate_s": since_injection("mitigated"),
            "recover_s": since_injection("recovered"),
            "resolve_s": since_injection("resolved"),
        },
        "impact": {
            "requests": measured.impact.requests,
            "failed": measured.impact.failed,
            "slow": measured.impact.slow,
            "window_s": round(measured.impact_window_s, 1),
        },
        "orders": dict(sorted(measured.orders.items())),
        "other_alerts": other_alerts,
        "events": [
            {"t": round(event["ts"] - start, 2), **{key: _public(event[key]) for key in EVENT_FIELDS if key in event}}
            for event in measured.events
        ],
        "series": {
            "t": [round(sample["ts"] - start) for sample in samples],
            **{name: [_rounded(sample[name]) for sample in samples] for name in SERIES},
        },
        "focus": {
            "series": scenario.focus.series,
            "label": scenario.focus.label,
            "unit": scenario.focus.unit,
            "threshold": threshold,
        },
        "checks": [asdict(check) for check in checks],
    }


def aborted(
    scenario: Scenario, run_id: str, started_at: float, reason: str, environment: dict[str, Any], commit: str
) -> dict[str, Any]:
    """The record of a drill that could not be carried out to the end.

    It has nothing to show, but it happened. Without a record, "3 of 3 passed" could hide a
    fourth attempt that fell over.
    """
    return {
        "schema": SCHEMA,
        "run_id": run_id,
        "scenario": scenario.id,
        "started_at": _iso(started_at),
        "passed": False,
        "aborted": _public(reason),
        "commit": commit,
        "environment": environment,
    }


def write(record: dict[str, Any], runs_dir: Path) -> Path:
    path = runs_dir / record["scenario"] / f"{record['run_id']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, indent=1) + "\n")
    return path


def load_all(runs_dir: Path) -> dict[str, list[dict[str, Any]]]:
    """Every record under runs/, by scenario, oldest first."""
    by_scenario: dict[str, list[dict[str, Any]]] = {}
    for path in sorted(runs_dir.glob("*/*.json")):
        record = json.loads(path.read_text())
        by_scenario.setdefault(record["scenario"], []).append(record)
    return {name: sorted(records, key=lambda r: r["run_id"]) for name, records in by_scenario.items()}


def _spread(values: Sequence[float]) -> dict[str, float] | None:
    if not values:
        return None
    return {"median": round(statistics.median(values), 2), "min": round(min(values), 2), "max": round(max(values), 2)}


def history(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Summary over every recorded run of a scenario.

    Failed and aborted runs count as runs. Their times do not enter the spread.
    """

    def times(name: str) -> list[float]:
        return [r["durations"][name] for r in records if r["passed"] and r["durations"][name] is not None]

    return {
        "runs": len(records),
        "passed": sum(1 for r in records if r["passed"]),
        "aborted": sum(1 for r in records if r.get("aborted")),
        "detect_s": _spread(times("detect_s")),
        "recover_s": _spread(times("recover_s")),
    }


def runbook_steps(path: Path, limit: int = RUNBOOK_STEPS_SHOWN) -> list[str]:
    """The first numbered steps of a runbook, so the page quotes the runbook instead of a copy of it."""
    try:
        lines = path.read_text().splitlines()
    except FileNotFoundError:
        return []
    steps = [match.group(1) for line in lines if (match := _NUMBERED.match(line))]
    return steps[:limit]


def describe(scenario: Scenario, root: Path) -> dict[str, Any]:
    return {
        "id": scenario.id,
        "title": scenario.title,
        "what_breaks": scenario.what_breaks,
        "mechanism": scenario.mechanism,
        "healing": scenario.healing,
        "expected_alert": scenario.expected_alert,
        "protects": scenario.protects,
        "runbook_path": scenario.runbook_path,
        "runbook_first_steps": runbook_steps(root / scenario.runbook_path),
        "command": scenario.command,
    }


def bundle(runs_dir: Path, scenarios: Sequence[Scenario], spec: slo.Spec, root: Path, now: float) -> dict[str, Any]:
    """Everything the incident page shows: per scenario its latest run and the summary of all its runs."""
    recorded = load_all(runs_dir)
    entries = []
    latest: dict[str, Any] | None = None
    for scenario in scenarios:
        records = recorded.get(scenario.id, [])
        # An aborted drill has no timeline to draw. It still counts in the history beside the run.
        complete = [r for r in records if not r.get("aborted")]
        run = complete[-1] if complete else None
        if run and (latest is None or run["run_id"] > latest["run_id"]):
            latest = run
        entries.append({**describe(scenario, root), "history": history(records), "run": run})
    return {
        "schema": SCHEMA,
        "generated_at": _iso(now),
        # Every commit a shown run came from. One hash when the drills ran together, as they should.
        "commit": ", ".join(sorted({entry["run"]["commit"] for entry in entries if entry["run"]})) or commit(root),
        "environment": latest["environment"] if latest else None,
        "slos": [
            {"name": objective.name, "objective": objective.objective, "description": objective.description}
            for objective in spec.slos
        ],
        "scenarios": entries,
    }


def publish(document: dict[str, Any], site_dir: Path) -> list[Path]:
    """Write the bundle as JSON and as a script, so the page also opens straight from the file system."""
    data_dir = site_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    text = json.dumps(document, separators=(",", ":"))
    targets = {data_dir / "runs.json": text + "\n", data_dir / "runs.js": f"window.INCIDENT_LAB = {text};\n"}
    for path, content in targets.items():
        path.write_text(content)
    return list(targets)


# --- The README's results table -------------------------------------------------------------------

RESULTS_START = "<!-- results:start (written by `lab publish` from runs/, do not edit) -->"
RESULTS_END = "<!-- results:end -->"
_HEALED = {"self": "by itself", "runbook": "after one runbook step"}


def _seconds(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1f} s"


def _range(spread: dict[str, Any] | None) -> str:
    return "n/a" if not spread else f"{spread['min']:.1f} to {spread['max']:.1f} s"


def results_table(document: dict[str, Any]) -> str:
    """The recorded runs as a Markdown table. Numbers reach the README only through this function."""
    rows = [
        "| Failure | Alert that fired | Noticed | Recovered | Healed | Runs passed | Range over passed runs |",
        "|---|---|---|---|---|---|---|",
    ]
    for entry in document["scenarios"]:
        run, past = entry["run"], entry["history"]
        if run is None:
            rows.append(f"| {entry['title']} | `{entry['expected_alert']}` | not recorded yet | | | 0 of 0 | |")
            continue
        times = run["durations"]
        spread = f"noticed {_range(past['detect_s'])}, recovered {_range(past['recover_s'])}"
        rows.append(
            f"| [{entry['title']}]({entry['runbook_path']}) | `{entry['expected_alert']}` "
            f"| {_seconds(times['detect_s'])} | {_seconds(times['recover_s'])} "
            f"| {_HEALED[entry['healing']]} | {past['passed']} of {past['runs']} | {spread} |"
        )
    environment = document["environment"]
    if environment:
        rows += [
            "",
            f"Latest run of each drill, commit `{document['commit']}`, {environment['machine']}, "
            f"{environment['load']}. Lab time is compressed {environment['time_compression']:g} to 1: "
            "these numbers show that the loop closes, not how fast production would be.",
        ]
    return "\n".join(rows)


def write_results(document: dict[str, Any], readme: Path) -> bool:
    """Replace the marked block of the README. False when the file or its markers are missing."""
    try:
        text = readme.read_text()
    except FileNotFoundError:
        return False
    head, start, rest = text.partition(RESULTS_START)
    _, end, tail = rest.partition(RESULTS_END)
    if not start or not end:
        return False
    readme.write_text(f"{head}{start}\n{results_table(document)}\n{end}{tail}")
    return True
