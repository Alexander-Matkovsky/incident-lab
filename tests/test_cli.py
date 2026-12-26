"""The `lab` command, called the way a person calls it: arguments in, exit code and text out."""

from __future__ import annotations

import json
import os
import socket
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from incidentlab import certs, cli
from incidentlab.lab import record, runner
from incidentlab.lab.scenarios import BY_ID, SCENARIOS, Check, DrillError, Scenario
from incidentlab.platform import rollout, slo
from incidentlab.platform.stack import Counts, LabClient, Layout, Ports
from incidentlab.store import Store


def lab(*argv: str) -> Any:
    """Run one `lab` command in this process. Returns what it exited with."""
    with pytest.raises(SystemExit) as exit_info:
        cli.main(argv)
    return exit_info.value.code


@pytest.fixture
def state_dir(prepared_layout: Layout, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A prepared lab state directory that the command finds through LAB_STATE_DIR, like a real one."""
    monkeypatch.setenv("LAB_STATE_DIR", str(prepared_layout.state_dir))
    return prepared_layout.state_dir


# --- the command line -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["up"],
        ["migrate"],
        ["status"],
        ["load", "--rps", "5", "--seconds", "10"],
        ["deploy", "--version", "1.1.0", "--faults", "error-burst"],
        ["rollback"],
        ["scenarios"],
        ["drill", "bad-release", "--port-base", "48300", "--keep"],
        ["drills", "--rps", "10"],
        ["publish"],
        ["page", "--port", "48999"],
        ["rules", "--check"],
        ["migration", "status"],
        ["migration", "stop"],
        ["queue"],
        ["cert"],
        ["cert", "restore-access"],
    ],
    ids=" ".join,
)
def test_every_documented_command_is_understood(argv: list[str]) -> None:
    args = cli._parser().parse_args(argv)

    assert args.command == argv[0]
    assert callable(args.handler)


@pytest.mark.parametrize(
    "argv",
    [[], ["explode"], ["deploy"], ["drill", "no-such-scenario"], ["migration", "restart"], ["cert", "delete"]],
    ids=[
        "no command",
        "unknown command",
        "deploy without a version",
        "unknown drill",
        "unknown action",
        "unknown cert action",
    ],
)
def test_a_command_the_lab_does_not_know_is_refused_with_a_usage_error(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert lab(*argv) == 2
    assert "usage: lab" in capsys.readouterr().err


def test_every_scenario_can_be_drilled_by_name() -> None:
    for scenario_id in BY_ID:
        assert cli._parser().parse_args(["drill", scenario_id]).name == scenario_id


def test_scenarios_lists_the_five_failures_with_their_alert_and_how_they_heal(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = lab("scenarios")

    out = capsys.readouterr().out
    assert code == 0
    for scenario in SCENARIOS:
        (line,) = [line for line in out.splitlines() if line.startswith(scenario.id)]
        assert scenario.expected_alert in line
        assert ("heals by itself" if scenario.healing == "self" else "needs one runbook step") in line
        assert scenario.what_breaks in out


# --- talking to a running lab -----------------------------------------------------------------------


def test_a_command_that_needs_a_running_lab_says_so_in_one_line_when_there_is_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with socket.socket() as placeholder:
        placeholder.bind(("127.0.0.1", 0))
        closed_port = placeholder.getsockname()[1]
    monkeypatch.setenv("LAB_PORT_BASE", str(closed_port - Ports(0).supervisor))

    said = lab("status")

    assert isinstance(said, str), "a message, not a traceback and not a zero"
    assert said.startswith("The lab does not answer (")
    assert "make up" in said and "\n" not in said


STATUS = {
    "edge": {
        "running": True,
        "ready": True,
        "version": "1.0.0",
        "restarts": 0,
        "faults": "",
        "memory_mb": 0.0,
        "memory_limit_mb": None,
    },
    "api-a": {
        "running": True,
        "ready": False,
        "version": "1.2.0",
        "restarts": 3,
        "faults": "leak",
        "memory_mb": 141.6,
        "memory_limit_mb": 160,
    },
    "api-b": {
        "running": False,
        "ready": False,
        "version": "1.0.0",
        "restarts": 0,
        "faults": "",
        "memory_mb": 0.0,
        "memory_limit_mb": 160,
    },
}


@pytest.fixture
def running_lab(serve: Callable[..., int], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The three local APIs of a lab on one test server, answering with a state the test can change."""
    state: dict[str, Any] = {"firing": [{"alert": "MemoryNearLimit", "severity": "page"}]}

    def route(_method: str, path: str, _body: bytes) -> tuple[int, Any]:
        if path == "/status":
            return 200, {"processes": STATUS}
        if path == "/weights":
            return 200, {"weights": {"a": 100, "b": 0}}
        return 200, {"firing": state["firing"]}

    port = serve(route)
    everything_on_one_port = type("OnePort", (), {"supervisor": port, "edge_admin": port, "monitor": port})()
    monkeypatch.setattr(cli, "_client", lambda: LabClient(everything_on_one_port, timeout=2.0))
    return state


def test_status_shows_each_process_the_traffic_split_and_what_is_firing(
    running_lab: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    code = lab("status")

    lines = capsys.readouterr().out.splitlines()
    by_name = {line.split()[0]: " ".join(line.split()) for line in lines}
    assert code == 0
    assert by_name["edge"] == "edge ready version 1.0.0 restarts 0"
    assert by_name["api-a"] == "api-a running version 1.2.0 restarts 3 142/160 MB faults: leak"
    assert by_name["api-b"].startswith("api-b stopped version 1.0.0")
    assert by_name["traffic"] == "traffic a 100%, b 0%"
    assert by_name["alerts"] == "alerts MemoryNearLimit (page)"


def test_status_says_so_when_no_alert_is_firing(
    running_lab: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    running_lab["firing"] = []

    lab("status")

    assert capsys.readouterr().out.splitlines()[-1].split(maxsplit=1) == ["alerts", "none firing"]


class FakeLab:
    """What a rollout needs from a lab, for the paths of `deploy` and `rollback` that never wait."""

    def __init__(self) -> None:
        self.becomes_ready = False
        self.split = {"a": 100, "b": 0}
        self.done: list[tuple[Any, ...]] = []

    def status(self) -> dict[str, Any]:
        return {"api-a": {"version": "1.0.0", "faults": ""}, "api-b": {"version": "0.9.0", "faults": ""}}

    def process(self, name: str, action: str, env: Mapping[str, str] | None = None) -> dict[str, Any]:
        self.done.append((action, name, dict(env) if env else None))
        return {}

    def weights(self) -> dict[str, int]:
        return dict(self.split)

    def set_weights(self, weights: Mapping[str, int]) -> None:
        self.split = dict(weights)

    def edge_counts(self, _upstream: str) -> Counts:
        return Counts(0, 0)

    def wait_ready(self, names: Sequence[str], timeout: float) -> None:
        if not self.becomes_ready:
            raise TimeoutError(f"not ready after {timeout:.0f} s: {', '.join(names)}")


@pytest.fixture
def fake_lab(state_dir: Path, monkeypatch: pytest.MonkeyPatch) -> FakeLab:
    made = FakeLab()
    monkeypatch.setattr(cli, "_client", lambda: made)
    return made


def test_deploy_of_a_version_that_never_becomes_ready_exits_1_and_names_the_version_that_is_live(
    fake_lab: FakeLab, capsys: pytest.CaptureFixture[str], emitted: Any
) -> None:
    code = lab("deploy", "--version", "1.1.0", "--faults", "error-burst")

    assert code == 1
    assert capsys.readouterr().out == "Rolled back: the new version never became ready. Live version: 1.0.0\n"
    assert fake_lab.done[0] == ("restart", "api-b", {"APP_VERSION": "1.1.0", "LAB_FAULTS": "error-burst"})
    assert fake_lab.split == {"a": 100, "b": 0}
    assert [event["kind"] for event in emitted() if event["source"] == "rollout"] == ["deploy", "alert", "rollback"]


def test_deploy_on_top_of_an_unfinished_rollout_exits_2_with_what_to_do_and_changes_nothing(
    fake_lab: FakeLab, state_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    unfinished = rollout.State(live=rollout.Release("a", "1.0.0"), canary=rollout.Release("b", "1.1.0"))
    rollout.save_state(unfinished, state_dir / "rollout.json")

    code = lab("deploy", "--version", "1.2.0")

    assert code == 2
    assert "Run `lab rollback` to clear it" in capsys.readouterr().out
    assert fake_lab.done == []


def test_rollback_clears_an_unfinished_rollout_and_exits_0(
    fake_lab: FakeLab, state_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_lab.split = {"a": 80, "b": 20}
    unfinished = rollout.State(live=rollout.Release("a", "1.0.0"), canary=rollout.Release("b", "1.1.0"))
    rollout.save_state(unfinished, state_dir / "rollout.json")

    code = lab("rollback")

    assert code == 0
    assert capsys.readouterr().out == "Live version: 1.0.0 (removed the canary 1.1.0)\n"
    assert fake_lab.split == {"a": 100, "b": 0}
    assert fake_lab.done == [("stop", "api-b", None)]


def test_rollback_with_nothing_to_go_back_to_exits_2_and_says_why(
    fake_lab: FakeLab, capsys: pytest.CaptureFixture[str]
) -> None:
    code = lab("rollback")

    assert code == 2
    assert "nothing to roll back to" in capsys.readouterr().out
    assert fake_lab.done == []


def test_a_command_run_beside_a_lab_writes_its_events_into_that_labs_timeline(
    fake_lab: FakeLab, state_dir: Path, monkeypatch: pytest.MonkeyPatch, events_file: Path
) -> None:
    monkeypatch.delenv("LAB_EVENTS_FILE")

    lab("deploy", "--version", "1.1.0")

    lab_timeline = (state_dir / "events.jsonl").read_text().splitlines()
    assert [json.loads(line)["kind"] for line in lab_timeline] == ["deploy", "alert", "rollback"]
    assert not events_file.exists() or events_file.read_text() == ""
    monkeypatch.delenv("LAB_EVENTS_FILE")  # the command set it for its own process; do not leak it into other tests


# --- drills -----------------------------------------------------------------------------------------


@pytest.fixture
def drills(monkeypatch: pytest.MonkeyPatch, measurement: Any, tmp_path: Path) -> dict[str, Any]:
    """`runner.run` replaced by one that hands back a record at once. What it was asked for is kept."""
    stage: dict[str, Any] = {"asked": [], "failing": set(), "refusing": set()}

    def run(scenario: Scenario, options: runner.Options) -> tuple[dict[str, Any], Path]:
        stage["asked"].append((scenario.id, options))
        if scenario.id in stage["refusing"]:
            raise DrillError("port 48330 is in use. Is another lab running on base 48300?")
        went_well = scenario.id not in stage["failing"]
        checks = [
            Check(f"{scenario.expected_alert} fired", True, "8.0 s", "within 30 s"),
            Check("Service healthy again", went_well, "20.0 s" if went_well else "never", "within 45 s"),
        ]
        measured = measurement(detected=8.0, recovered=20.0 if went_well else None)
        result = record.build(scenario, f"run-{scenario.id}", measured, checks, None, {}, "abc1234")
        return result, tmp_path / "runs" / scenario.id / f"run-{scenario.id}.json"

    monkeypatch.setattr(runner, "run", run)
    return stage


def test_drill_passes_its_options_on_and_exits_0_when_the_run_passed(
    drills: dict[str, Any], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = lab("drill", "database-lock", "--port-base", "48300", "--rps", "5", "--runs-dir", str(tmp_path), "--keep")

    out = capsys.readouterr().out
    assert code == 0
    assert drills["asked"] == [
        ("database-lock", runner.Options(port_base=48300, rps=5.0, runs_dir=tmp_path, keep_state=True))
    ]
    assert "  pass  AvailabilityFastBurn fired: 8.0 s (limit: within 30 s)" in out
    assert "detected after 8.0 s, healthy after 20.0 s, 0 of 400 requests failed" in out
    assert out.splitlines()[-1].startswith("  PASSED  record: ") and out.rstrip().endswith("run-database-lock.json")


def test_drill_exits_1_and_shows_the_failed_check_when_the_run_failed(
    drills: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    drills["failing"].add("database-lock")

    code = lab("drill", "database-lock")

    out = capsys.readouterr().out
    assert code == 1
    assert "  FAIL  Service healthy again: never (limit: within 45 s)" in out
    assert "  FAILED  record: " in out


def test_drill_exits_2_when_the_drill_could_not_be_carried_out_at_all(
    drills: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    drills["refusing"].add("database-lock")

    code = lab("drill", "database-lock")

    assert code == 2
    assert "Drill not carried out: port 48330 is in use" in capsys.readouterr().out


def test_drills_runs_all_five_in_order_and_exits_0_when_all_passed(
    drills: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    code = lab("drills")

    assert code == 0
    assert [scenario_id for scenario_id, _options in drills["asked"]] == [scenario.id for scenario in SCENARIOS]
    assert capsys.readouterr().out.splitlines()[-1] == "5 of 5 drills passed"


def test_drills_still_runs_the_rest_after_one_failed_and_exits_1(
    drills: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    drills["failing"].add(SCENARIOS[1].id)

    code = lab("drills")

    assert code == 1
    assert len(drills["asked"]) == 5
    assert capsys.readouterr().out.splitlines()[-1] == "4 of 5 drills passed"


def test_drills_stops_with_exit_2_when_a_drill_cannot_be_carried_out(
    drills: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    drills["refusing"].add(SCENARIOS[2].id)

    code = lab("drills")

    assert code == 2
    assert len(drills["asked"]) == 3
    assert "drills passed" not in capsys.readouterr().out


# --- publishing -------------------------------------------------------------------------------------


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A stand-in for the repository root, so nothing here writes into the real site/, deploy/ or README."""
    root = tmp_path / "workspace"
    root.mkdir()
    monkeypatch.setattr(cli, "REPO_ROOT", root)
    monkeypatch.setattr(cli, "SITE_DIR", root / "site")
    monkeypatch.setattr(cli, "README", root / "README.md")
    return root


def recorded_run(measurement: Any, scenario_id: str = "bad-release") -> dict[str, Any]:
    checks = [Check("CanaryAnalysisFailed fired", True, "8.0 s", "within 20 s")]
    environment = {"machine": "macOS 15.0, arm64", "load": "20 requests per second", "time_compression": 60.0}
    measured = measurement(detected=8.0, recovered=12.5)
    return record.build(
        BY_ID[scenario_id], f"20270101T000000Z-{scenario_id}", measured, checks, None, environment, "abc1234"
    )


def test_publish_bundles_the_recorded_runs_for_the_page_and_updates_the_readme_table(
    workspace: Path, measurement: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    stored = recorded_run(measurement)
    record.write(stored, workspace / "runs")
    (workspace / "README.md").write_text(f"# Lab\n{record.RESULTS_START}\nstale\n{record.RESULTS_END}\nEnd.\n")

    code = lab("publish", "--runs-dir", str(workspace / "runs"))

    out = capsys.readouterr().out.splitlines()
    page_data = json.loads((workspace / "site" / "data" / "runs.json").read_text())
    readme = (workspace / "README.md").read_text()
    assert code == 0
    assert out == [
        "1 of 5 scenarios have a recorded run",
        "Wrote site/data/runs.json, site/data/runs.js",
        "Updated the results table in README.md",
    ]
    assert next(entry for entry in page_data["scenarios"] if entry["id"] == "bad-release")["run"] == stored
    assert "| 8.0 s | 12.5 s | by itself | 1 of 1 |" in readme
    assert "stale" not in readme and readme.endswith("End.\n")


def test_publish_without_a_readme_to_update_still_writes_the_page_data(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = lab("publish", "--runs-dir", str(workspace / "runs"))

    out = capsys.readouterr().out
    assert code == 0
    assert "0 of 5 scenarios have a recorded run" in out
    assert "README" not in out
    assert (workspace / "site" / "data" / "runs.js").exists()
    assert not (workspace / "README.md").exists()


# --- generated rules --------------------------------------------------------------------------------


def test_rules_check_fails_until_the_rule_files_are_generated_and_again_once_one_is_edited_by_hand(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    before = lab("rules", "--check")
    listed = capsys.readouterr().out
    written = lab("rules")
    wrote = capsys.readouterr().out
    after = lab("rules", "--check")
    (workspace / slo.PLAIN_RULES).write_text((workspace / slo.PLAIN_RULES).read_text() + "# tuned by hand\n")
    edited = lab("rules", "--check")
    complaint = capsys.readouterr().out

    assert (before, written, after, edited) == (1, 0, 0, 1)
    assert listed.splitlines() == [
        f"out of date: {path} (run `lab rules`)" for path in (slo.PLAIN_RULES, slo.K8S_RULES)
    ]
    assert wrote.splitlines() == [f"wrote {slo.PLAIN_RULES}", f"wrote {slo.K8S_RULES}"]
    assert complaint.splitlines() == [f"out of date: {slo.PLAIN_RULES} (run `lab rules`)"]
    assert (workspace / slo.K8S_RULES).is_file()


# --- what the runbooks ask for ----------------------------------------------------------------------


def test_migration_status_and_stop_say_so_when_no_migration_is_running(
    state_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    status = lab("migration", "status")
    stop = lab("migration", "stop")

    assert (status, stop) == (0, 1)
    assert capsys.readouterr().out.splitlines() == ["No migration is running", "no migration is running"]


def test_queue_prints_the_backlog_as_json(
    state_dir: Path, prepared_layout: Layout, capsys: pytest.CaptureFixture[str]
) -> None:
    store = Store(prepared_layout.database_url)
    store.create_order("waiting", [], now=1.0)
    store.engine.dispose()

    code = lab("queue")

    report = json.loads(capsys.readouterr().out)
    assert code == 0
    assert report["depth"] == {"queued": 1, "running": 0, "dead": 0}
    assert report["oldest_waiting_seconds"] > 0
    assert report["dead_letters"] == []


def test_cert_reports_the_certificate_without_changing_anything(
    state_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    os.chmod(state_dir / "tls" / certs.CA_KEY, 0)

    code = lab("cert")

    report = json.loads(capsys.readouterr().out)
    assert code == 0
    assert report["renewer_can_read_ca_key"] is False
    assert report["due_for_renewal"] is False and report["seconds_remaining"] > 0
    assert not os.access(state_dir / "tls" / certs.CA_KEY, os.R_OK)


def test_cert_restore_access_gives_the_renewer_its_key_back_and_shows_the_result(
    state_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    os.chmod(state_dir / "tls" / certs.CA_KEY, 0)

    code = lab("cert", "restore-access")

    said, _, report = capsys.readouterr().out.partition("\n")
    assert code == 0
    assert said == "The renewer can read the CA key again. It retries within a second"
    assert json.loads(report)["renewer_can_read_ca_key"] is True


def test_migrate_creates_the_schema_in_the_database_the_service_would_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    database = tmp_path / "fresh" / "orders.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{database}")

    code = lab("migrate")

    store = Store(f"sqlite:///{database}")
    order_id = store.create_order("ada", [], now=1.0)
    store.engine.dispose()
    assert code == 0
    assert order_id
    assert f"Schema is in place in sqlite:///{database}" in capsys.readouterr().out


def test_migrate_without_a_database_url_uses_the_labs_own_database_and_can_run_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fresh = tmp_path / "not-there-yet"
    monkeypatch.setenv("LAB_STATE_DIR", str(fresh))
    first = lab("migrate")
    store = Store(Layout.from_env(os.environ).database_url)
    order_id = store.create_order("ada", [], now=1.0)

    second = lab("migrate")

    assert (first, second) == (0, 0)
    assert store.get_order(order_id) is not None, "running it again keeps the data"
    store.engine.dispose()


def test_migrate_does_not_print_the_database_password(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    created: list[str] = []

    class RecordingStore:
        def __init__(self, url: str) -> None:
            created.append(url)

        def __enter__(self) -> RecordingStore:
            return self

        def __exit__(self, *_exc: object) -> None:
            created.append("closed")

        def create_schema(self) -> None:
            created.append("schema")

    monkeypatch.setattr(cli, "Store", RecordingStore)
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://orders:s3cret-for-test@db.internal:5432/orders")

    code = lab("migrate")

    out = capsys.readouterr().out
    assert code == 0
    assert created == ["postgresql+psycopg://orders:s3cret-for-test@db.internal:5432/orders", "schema", "closed"]
    assert "s3cret-for-test" not in out
    assert "db.internal" in out
