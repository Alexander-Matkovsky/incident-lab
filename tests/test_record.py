"""The run record: every number on the page and in the README must trace back to a file under runs/."""

from __future__ import annotations

import getpass
import json
import socket
import subprocess
from pathlib import Path
from typing import Any

import pytest

from incidentlab.lab import record
from incidentlab.lab.load import Stats
from incidentlab.lab.scenarios import BY_ID, SCENARIOS, Check
from incidentlab.platform import slo
from incidentlab.platform.stack import REPO_ROOT

LOCK = BY_ID["database-lock"]
ENVIRONMENT = {"machine": "macOS 15.0, arm64", "load": "20 requests per second", "time_compression": 60.0}
PASSED = [Check("AvailabilityFastBurn fired", True, "8.0 s", "within 30 s")]


def event(ts: float, **fields: Any) -> dict[str, Any]:
    return {"ts": ts, "source": "monitor", "kind": "alert", "role": "detect", "text": "something happened", **fields}


def built(measured: Any, checks: list[Check] | None = None, **overrides: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "scenario": LOCK,
        "run_id": "20270101T000000Z-database-lock",
        "measured": measured,
        "checks": PASSED if checks is None else checks,
        "threshold": 14.4,
        "environment": ENVIRONMENT,
        "commit": "abc1234",
    }
    return record.build(**{**arguments, **overrides})


def run(
    scenario: str,
    run_id: str,
    passed: bool = True,
    detect: float | None = 8.0,
    recover: float | None = 20.0,
    **more: Any,
) -> dict[str, Any]:
    """A stored record, reduced to what the summaries read."""
    return {
        "schema": record.SCHEMA,
        "run_id": run_id,
        "scenario": scenario,
        "passed": passed,
        "commit": "abc1234",
        "environment": ENVIRONMENT,
        "durations": {"detect_s": detect, "recover_s": recover},
        **more,
    }


def aborted_run(scenario: str, run_id: str) -> dict[str, Any]:
    return record.aborted(BY_ID[scenario], run_id, 1_800_000_000.0, "TimeoutError: not ready", ENVIRONMENT, "abc1234")


# --- building a record ------------------------------------------------------------------------------


def test_marks_are_seconds_since_the_start_and_durations_seconds_since_the_injection(measurement: Any) -> None:
    measured = measurement(injected=60.0, detected=8.25, mitigated=12.5, recovered=20.0, resolved=31.0)

    result = built(measured)

    assert result["marks"] == {
        "injected": 60.0,
        "detected": 68.25,
        "mitigated": 72.5,
        "recovered": 80.0,
        "resolved": 91.0,
    }
    assert result["durations"] == {"detect_s": 8.25, "mitigate_s": 12.5, "recover_s": 20.0, "resolve_s": 31.0}
    assert (result["started_at"], result["duration_s"]) == ("2027-01-15T08:00:00Z", 120.0)


def test_what_never_happened_stays_empty_instead_of_becoming_a_number(measurement: Any) -> None:
    measured = measurement(detected=8.0)

    result = built(measured)

    assert result["marks"]["mitigated"] is None and result["marks"]["recovered"] is None
    assert result["durations"] == {"detect_s": 8.0, "mitigate_s": None, "recover_s": None, "resolve_s": None}


def test_a_record_passes_only_when_every_check_passed(measurement: Any) -> None:
    one_failed = [*PASSED, Check("Service healthy again", False, "never", "within 45 s")]

    assert built(measurement())["passed"] is True
    assert built(measurement(), one_failed)["passed"] is False
    assert built(measurement(), one_failed)["checks"][1] == {
        "name": "Service healthy again",
        "passed": False,
        "observed": "never",
        "limit": "within 45 s",
    }


def test_every_series_has_one_value_per_sampled_second(measurement: Any, second_at: Any, run_start: float) -> None:
    samples = [
        second_at(run_start + 1.0004, error_ratio=0.123456, p95_ms=None),
        second_at(run_start + 2.0002, burn_rate=14.40049, queue_age_s=None),
    ]

    series = built(measurement(samples=samples))["series"]

    assert set(series) == {"t", *record.SERIES}
    assert series["t"] == [1, 2]
    assert {name: len(values) for name, values in series.items()} == dict.fromkeys(series, 2)
    assert series["error_ratio"] == [0.123, 0.0]
    assert series["burn_rate"] == [0.0, 14.4]
    assert series["p95_ms"] == [None, 12.0], "a second without a value stays a gap"
    assert series["queue_age_s"] == [0.0, None]


def test_events_keep_only_the_published_fields_with_their_time_since_the_start(
    measurement: Any, run_start: float
) -> None:
    alert = event(run_start + 68.254, alert="AvailabilityFastBurn", state="firing", severity="page", pid=4242)

    (published,) = built(measurement(events=[alert]))["events"]

    assert published == {
        "t": 68.25,
        "source": "monitor",
        "kind": "alert",
        "role": "detect",
        "text": "something happened",
        "alert": "AvailabilityFastBurn",
        "state": "firing",
        "severity": "page",
    }


def test_a_published_event_does_not_name_the_user_of_the_machine(measurement: Any, run_start: float) -> None:
    home = str(Path.home())
    failure = event(run_start + 70, source="edge", text=f"Cannot read {home}/lab/tls/ca.key")

    (published,) = built(measurement(events=[failure]))["events"]

    assert published["text"] == "Cannot read ~/lab/tls/ca.key"
    assert home not in json.dumps(built(measurement(events=[failure])))


def test_the_customers_view_and_the_fate_of_every_accepted_order_are_in_the_record(
    measurement: Any,
) -> None:
    measured = measurement(
        recovered=20.0,
        impact=Stats(requests=400, failed=37, slow=2, p95_ms=80.0),
        orders={"failed": 1, "done": 212},
    )

    result = built(measured)

    assert result["impact"] == {"requests": 400, "failed": 37, "slow": 2, "window_s": 20.0}
    assert list(result["orders"].items()) == [("done", 212), ("failed", 1)]


def test_other_alerts_are_those_that_fired_after_the_injection_besides_the_expected_one(
    measurement: Any, run_start: float
) -> None:
    events = [
        event(run_start + 30, alert="LatencySlowBurn", state="firing"),
        event(run_start + 65, alert="QueueStalled", state="firing"),
        event(run_start + 68, alert=LOCK.expected_alert, state="firing"),
        event(run_start + 80, alert="QueueStalled", state="resolved"),
        event(run_start + 90, alert="CertExpiringSoon", state="resolved"),
        event(run_start + 95, source="operator", kind="runbook", role="operator"),
    ]

    result = built(measurement(injected=60.0, events=events))

    assert result["other_alerts"] == ["QueueStalled"]


def test_a_record_says_what_it_is_a_record_of(measurement: Any) -> None:
    result = built(measurement())

    assert (result["schema"], result["scenario"], result["run_id"]) == (
        record.SCHEMA,
        "database-lock",
        "20270101T000000Z-database-lock",
    )
    assert (result["commit"], result["environment"]) == ("abc1234", ENVIRONMENT)
    assert result["focus"] == {
        "series": LOCK.focus.series,
        "label": LOCK.focus.label,
        "unit": LOCK.focus.unit,
        "threshold": 14.4,
    }
    assert json.loads(json.dumps(result)) == result, "a record is plain JSON"


def test_an_aborted_drill_leaves_a_record_that_did_not_pass_and_says_why() -> None:
    reason = f"TimeoutError: not ready after 60 s, see {Path.home()}/lab/supervisor.log"

    result = record.aborted(LOCK, "20270101T000000Z-database-lock", 1_800_000_000.0, reason, ENVIRONMENT, "abc1234")

    assert result == {
        "schema": record.SCHEMA,
        "run_id": "20270101T000000Z-database-lock",
        "scenario": "database-lock",
        "started_at": "2027-01-15T08:00:00Z",
        "passed": False,
        "aborted": "TimeoutError: not ready after 60 s, see ~/lab/supervisor.log",
        "commit": "abc1234",
        "environment": ENVIRONMENT,
    }


# --- where the numbers come from --------------------------------------------------------------------


def test_the_environment_describes_the_machine_without_naming_it_or_its_user(real_spec: slo.Spec) -> None:
    described = record.environment(real_spec, rps=20.0)

    text = json.dumps(described)
    assert set(described) == {"runtime", "machine", "python", "time_compression", "load", "load_average", "note"}
    assert described["time_compression"] == real_spec.time_compression
    assert described["load"] == "20 requests per second"
    assert described["load_average"] >= 0
    assert socket.gethostname() not in text
    assert f"/{getpass.getuser()}" not in text and str(Path.home()) not in text


def git(root: Path, *args: str) -> str:
    identity = ("-c", "user.name=Test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false")
    return subprocess.run(["git", *identity, *args], cwd=root, capture_output=True, text=True, check=True).stdout


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    """A small git repository shaped like this one: code, a README and recorded runs."""
    root = tmp_path / "repository"
    (root / "src").mkdir(parents=True)
    (root / "runs").mkdir()
    (root / "src" / "service.py").write_text("VERSION = 1\n")
    (root / "README.md").write_text("# Lab\n")
    git(root, "init", "--quiet")
    git(root, "add", ".")
    git(root, "commit", "--quiet", "-m", "first")
    return root


def test_commit_is_the_short_hash_of_a_clean_checkout(repository: Path) -> None:
    assert record.commit(repository) == git(repository, "rev-parse", "--short", "HEAD").strip()


def test_new_records_and_documents_do_not_make_the_code_dirty(repository: Path) -> None:
    clean = record.commit(repository)
    (repository / "runs" / "20270101T000000Z-bad-release.json").write_text("{}\n")
    (repository / "README.md").write_text("# Lab\n\nResults changed.\n")

    assert record.commit(repository) == clean


@pytest.mark.parametrize(
    ("path", "content"),
    [("src/service.py", "VERSION = 2\n"), ("src/new_module.py", "NEW = True\n"), ("pyproject.toml", "[project]\n")],
    ids=["changed code", "code git has never seen", "changed dependencies"],
)
def test_a_change_to_what_decides_behaviour_marks_the_commit_dirty(repository: Path, path: str, content: str) -> None:
    clean = record.commit(repository)
    (repository / path).write_text(content)

    assert record.commit(repository) == f"{clean}-dirty"


def test_commit_is_unknown_outside_a_repository(tmp_path: Path) -> None:
    assert record.commit(tmp_path) == "unknown"


# --- storing and summarising ------------------------------------------------------------------------


def test_a_record_is_written_under_its_scenario_and_read_back_unchanged(tmp_path: Path, measurement: Any) -> None:
    result = built(measurement(detected=8.0, recovered=20.0))

    path = record.write(result, tmp_path / "runs")

    assert path == tmp_path / "runs" / "database-lock" / "20270101T000000Z-database-lock.json"
    assert record.load_all(tmp_path / "runs") == {"database-lock": [result]}


def test_load_all_groups_records_by_scenario_oldest_first(tmp_path: Path) -> None:
    for scenario, run_id in [
        ("bad-release", "20270103-b"),
        ("stuck-queue", "20270102-s"),
        ("bad-release", "20270101-b"),
    ]:
        record.write(run(scenario, run_id), tmp_path)

    loaded = record.load_all(tmp_path)

    assert {name: [r["run_id"] for r in records] for name, records in loaded.items()} == {
        "bad-release": ["20270101-b", "20270103-b"],
        "stuck-queue": ["20270102-s"],
    }
    assert record.load_all(tmp_path / "nothing-here") == {}


def test_history_counts_every_run_and_takes_its_times_from_the_passed_ones_only() -> None:
    records = [
        run("bad-release", "1", detect=6.0, recover=10.0),
        run("bad-release", "2", detect=8.0, recover=14.0),
        run("bad-release", "3", detect=9.5, recover=31.0),
        run("bad-release", "4", passed=False, detect=55.0, recover=None),
        aborted_run("bad-release", "5"),
    ]

    summary = record.history(records)

    assert summary == {
        "runs": 5,
        "passed": 3,
        "aborted": 1,
        "detect_s": {"median": 8.0, "min": 6.0, "max": 9.5},
        "recover_s": {"median": 14.0, "min": 10.0, "max": 31.0},
    }


def test_history_of_no_passed_run_has_counts_and_no_times() -> None:
    assert record.history([]) == {"runs": 0, "passed": 0, "aborted": 0, "detect_s": None, "recover_s": None}
    assert record.history([run("bad-release", "1", passed=False)])["detect_s"] is None


def test_runbook_steps_quotes_the_first_numbered_steps_of_the_runbook(tmp_path: Path) -> None:
    runbook = tmp_path / "runbook.md"
    runbook.write_text(
        "# Database lock\n\nSome prose.\n\n1. Look at the alert.\n2.   Find the blocker.  \n- not a step\n"
        "3. End it.\n4. Watch it recover.\n5. Write it up.\n10. And a tenth.\n"
    )

    assert record.runbook_steps(runbook) == ["Look at the alert.", "Find the blocker.", "End it.", "Watch it recover."]
    assert len(record.runbook_steps(runbook)) == record.RUNBOOK_STEPS_SHOWN
    assert record.runbook_steps(runbook, limit=2) == ["Look at the alert.", "Find the blocker."]
    assert record.runbook_steps(runbook, limit=100)[-1] == "And a tenth."
    assert record.runbook_steps(tmp_path / "missing.md") == []


# --- the bundle the page reads ----------------------------------------------------------------------


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A stand-in for the repository root: runs/ with some history, and one runbook."""
    runbooks = tmp_path / "docs" / "runbooks"
    runbooks.mkdir(parents=True)
    (runbooks / "bad-release.md").write_text("1. Read the alert.\n2. Check the rollback.\n")
    runs = tmp_path / "runs"
    record.write(run("bad-release", "20270101T000000Z-bad-release", detect=6.0, recover=10.0), runs)
    record.write(run("bad-release", "20270102T000000Z-bad-release", detect=8.0, recover=12.0, commit="def5678"), runs)
    record.write(aborted_run("bad-release", "20270103T000000Z-bad-release"), runs)
    record.write(run("stuck-queue", "20270102T120000Z-stuck-queue", passed=False, detect=None), runs)
    return tmp_path


@pytest.fixture
def document(root: Path, real_spec: slo.Spec) -> dict[str, Any]:
    return record.bundle(root / "runs", SCENARIOS, real_spec, root, now=1_800_000_000.0)


def entry(document: dict[str, Any], scenario: str) -> dict[str, Any]:
    return next(item for item in document["scenarios"] if item["id"] == scenario)


def test_the_bundle_lists_every_scenario_in_order_whether_or_not_it_has_run(document: dict[str, Any]) -> None:
    assert [item["id"] for item in document["scenarios"]] == [scenario.id for scenario in SCENARIOS]
    assert entry(document, "memory-leak")["run"] is None
    assert entry(document, "memory-leak")["history"]["runs"] == 0


def test_the_bundle_shows_the_latest_complete_run_and_counts_the_aborted_one_beside_it(
    document: dict[str, Any],
) -> None:
    shown = entry(document, "bad-release")

    assert shown["run"]["run_id"] == "20270102T000000Z-bad-release", "an aborted drill has no timeline to draw"
    assert (shown["history"]["runs"], shown["history"]["passed"], shown["history"]["aborted"]) == (3, 2, 1)
    assert shown["history"]["detect_s"] == {"median": 7.0, "min": 6.0, "max": 8.0}


def test_the_bundle_shows_a_failed_run_too(document: dict[str, Any]) -> None:
    shown = entry(document, "stuck-queue")

    assert shown["run"]["passed"] is False
    assert (shown["history"]["runs"], shown["history"]["passed"]) == (1, 0)


def test_the_bundle_names_every_commit_a_shown_run_came_from(document: dict[str, Any]) -> None:
    assert document["commit"] == "abc1234, def5678"


def test_a_bundle_without_any_run_falls_back_to_the_current_commit_and_has_no_environment(
    tmp_path: Path, real_spec: slo.Spec
) -> None:
    empty = record.bundle(tmp_path / "runs", SCENARIOS, real_spec, tmp_path, now=1_800_000_000.0)

    assert empty["commit"] == "unknown"
    assert empty["environment"] is None
    assert all(item["run"] is None for item in empty["scenarios"])


def test_the_bundle_describes_each_scenario_and_quotes_its_runbook(document: dict[str, Any]) -> None:
    shown = entry(document, "bad-release")
    scenario = BY_ID["bad-release"]

    assert shown["runbook_first_steps"] == ["Read the alert.", "Check the rollback."]
    assert entry(document, "stuck-queue")["runbook_first_steps"] == [], "a missing runbook is not invented"
    assert (shown["title"], shown["healing"], shown["expected_alert"], shown["protects"]) == (
        scenario.title,
        scenario.healing,
        scenario.expected_alert,
        scenario.protects,
    )
    assert (shown["runbook_path"], shown["command"]) == (scenario.runbook_path, scenario.command)
    assert (shown["what_breaks"], shown["mechanism"]) == (scenario.what_breaks, scenario.mechanism)


def test_the_bundle_carries_the_objectives_and_when_it_was_generated(
    document: dict[str, Any], real_spec: slo.Spec
) -> None:
    assert (document["schema"], document["generated_at"]) == (record.SCHEMA, "2027-01-15T08:00:00Z")
    assert document["environment"] == ENVIRONMENT
    assert [objective["name"] for objective in document["slos"]] == [objective.name for objective in real_spec.slos]
    assert all(set(objective) == {"name", "objective", "description"} for objective in document["slos"])


def test_publish_writes_the_same_bundle_as_json_and_as_a_script_the_page_can_load_from_disk(
    document: dict[str, Any], tmp_path: Path
) -> None:
    site = tmp_path / "site"

    written = record.publish(document, site)

    script = (site / "data" / "runs.js").read_text()
    assert written == [site / "data" / "runs.json", site / "data" / "runs.js"]
    assert json.loads((site / "data" / "runs.json").read_text()) == document
    assert script.startswith("window.INCIDENT_LAB = ") and script.endswith(";\n")
    assert json.loads(script.removeprefix("window.INCIDENT_LAB = ").removesuffix(";\n")) == document


# --- the README's results table ---------------------------------------------------------------------


def row(table: str, title: str) -> str:
    return next(line for line in table.splitlines() if title in line)


def test_the_results_table_has_one_row_per_scenario_under_a_header(document: dict[str, Any]) -> None:
    lines = record.results_table(document).splitlines()

    assert lines[0].startswith("| Failure | Alert that fired | Noticed | Recovered | Healed |")
    assert lines[1] == "|---|---|---|---|---|---|---|"
    assert len([line for line in lines[2:] if line.startswith("|")]) == len(SCENARIOS)


def test_a_recorded_scenario_shows_its_latest_times_its_pass_count_and_the_range_over_passed_runs(
    document: dict[str, Any],
) -> None:
    table = record.results_table(document)

    assert row(table, "Bad release") == (
        "| [Bad release](docs/runbooks/bad-release.md) | `CanaryAnalysisFailed` | 8.0 s | 12.0 s "
        "| by itself | 2 of 3 | noticed 6.0 to 8.0 s, recovered 10.0 to 12.0 s |"
    )


def test_a_run_that_never_noticed_says_so_instead_of_showing_a_number(document: dict[str, Any]) -> None:
    table = record.results_table(document)

    assert "| n/a | 20.0 s | by itself | 0 of 1 | noticed n/a, recovered n/a |" in row(table, "Stuck queue")


def test_a_scenario_without_a_recorded_run_says_not_recorded_yet(document: dict[str, Any]) -> None:
    table = record.results_table(document)

    assert row(table, "Memory leak") == "| Memory leak | `MemoryNearLimit` | not recorded yet | | | 0 of 0 | |"


def test_a_runbook_scenario_is_shown_as_healed_after_one_runbook_step(root: Path, real_spec: slo.Spec) -> None:
    record.write(run("database-lock", "20270104T000000Z-database-lock"), root / "runs")
    document = record.bundle(root / "runs", SCENARIOS, real_spec, root, now=1_800_000_000.0)

    assert "| after one runbook step | 1 of 1 |" in row(record.results_table(document), "Database lock")


def test_the_results_table_ends_by_saying_where_the_numbers_come_from(document: dict[str, Any]) -> None:
    note = record.results_table(document).splitlines()[-1]

    assert "commit `abc1234, def5678`" in note
    assert "macOS 15.0, arm64" in note and "20 requests per second" in note
    assert "compressed 60 to 1" in note


def test_the_results_table_of_an_empty_lab_has_no_note_about_runs(tmp_path: Path, real_spec: slo.Spec) -> None:
    empty = record.bundle(tmp_path / "runs", SCENARIOS, real_spec, tmp_path, now=1_800_000_000.0)

    lines = record.results_table(empty).splitlines()

    assert len(lines) == 2 + len(SCENARIOS)
    assert all("not recorded yet" in line for line in lines[2:])


def test_write_results_replaces_only_the_marked_block_of_the_readme(document: dict[str, Any], tmp_path: Path) -> None:
    readme = tmp_path / "README.md"
    readme.write_text(f"# Lab\n\nIntro.\n\n{record.RESULTS_START}\nold numbers\n{record.RESULTS_END}\n\n## After\n")

    changed = record.write_results(document, readme)

    text = readme.read_text()
    assert changed is True
    assert text.startswith(f"# Lab\n\nIntro.\n\n{record.RESULTS_START}\n| Failure |")
    assert text.endswith(f"{record.RESULTS_END}\n\n## After\n")
    assert "old numbers" not in text
    assert record.results_table(document) in text


def test_writing_the_results_twice_changes_nothing_the_second_time(document: dict[str, Any], tmp_path: Path) -> None:
    readme = tmp_path / "README.md"
    readme.write_text(f"before\n{record.RESULTS_START}\n{record.RESULTS_END}\nafter\n")
    record.write_results(document, readme)
    once = readme.read_text()

    record.write_results(document, readme)

    assert readme.read_text() == once


@pytest.mark.parametrize(
    "content",
    [
        None,
        "# Lab\n\nNo markers here.\n",
        f"# Lab\n{record.RESULTS_START}\nno end marker\n",
        f"# Lab\n{record.RESULTS_END}\n",
    ],
    ids=["no README", "no markers", "no end marker", "no start marker"],
)
def test_write_results_leaves_a_readme_without_its_markers_alone(
    document: dict[str, Any], tmp_path: Path, content: str | None
) -> None:
    readme = tmp_path / "README.md"
    if content is not None:
        readme.write_text(content)

    changed = record.write_results(document, readme)

    assert changed is False
    assert (readme.read_text() if readme.exists() else None) == content


def test_the_real_readme_has_the_markers_the_results_are_written_between() -> None:
    text = (REPO_ROOT / "README.md").read_text()

    assert text.count(record.RESULTS_START) == 1
    assert text.count(record.RESULTS_END) == 1
    assert text.index(record.RESULTS_START) < text.index(record.RESULTS_END)
