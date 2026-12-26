"""The lab's kubelet: keep declared processes running, restart on exit, memory limit and failed liveness.

Children are tiny real processes. Every supervisor made here is shut down by its fixture, so no child
outlives its test.
"""

from __future__ import annotations

import json
import socket
import sys
import types
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import psutil
import pytest

from incidentlab.platform import supervisor
from incidentlab.platform.supervisor import ProcessSpec, Supervisor

EXITS_WITH_3 = (sys.executable, "-c", "raise SystemExit(3)")
LIMIT_MB = 100


class Health:
    """Stands in for the liveness probe: answers what the test tells it to."""

    def __init__(self) -> None:
        self.healthy = True
        self.probed: list[str] = []

    def __call__(self, url: str) -> bool:
        self.probed.append(url)
        return self.healthy


class Memory:
    """Stands in for reading a process's resident memory."""

    def __init__(self) -> None:
        self.megabytes = 10.0

    def __call__(self, _pid: int) -> int:
        return int(self.megabytes * supervisor.MEGABYTE)


@pytest.fixture
def health() -> Health:
    return Health()


@pytest.fixture
def memory() -> Memory:
    return Memory()


@pytest.fixture
def monotonic(monkeypatch: pytest.MonkeyPatch, clock: Any) -> Any:
    """Put the supervisor on a clock the test moves, so grace periods and pauses take no real time."""
    monkeypatch.setattr(supervisor, "time", types.SimpleNamespace(monotonic=clock))
    return clock


@pytest.fixture
def supervise(tmp_path: Path, health: Health, memory: Memory) -> Iterator[Callable[..., Supervisor]]:
    made: list[Supervisor] = []

    def build(*specs: ProcessSpec) -> Supervisor:
        built = Supervisor(specs, tmp_path / "logs", probe=health, memory=memory, tick_seconds=0.01)
        made.append(built)
        return built

    yield build
    for built in made:
        built.shutdown()


@pytest.fixture
def sleeper(sleeper_argv: tuple[str, ...]) -> ProcessSpec:
    return ProcessSpec(
        "sleeper",
        sleeper_argv,
        {"APP_VERSION": "1.0.0"},
        health_url="http://sleeper/healthz",
        memory_limit_mb=LIMIT_MB,
        autostart=False,
    )


def state(sup: Supervisor, name: str = "sleeper") -> dict[str, Any]:
    return sup.status()["processes"][name]


def gone(pid: int) -> bool:
    return not psutil.pid_exists(pid)


# --- what callers may ask for -----------------------------------------------------------------------


def test_start_runs_the_process_and_status_describes_it(
    supervise: Any, sleeper: ProcessSpec, metric: Callable[..., float]
) -> None:
    sup = supervise(sleeper)

    sup.start("sleeper")

    described = state(sup)
    assert described == {
        "running": True,
        "ready": False,
        "pid": described["pid"],
        "restarts": 0,
        "version": "1.0.0",
        "faults": "",
        "memory_mb": 0.0,
        "memory_limit_mb": LIMIT_MB,
    }
    assert psutil.pid_exists(described["pid"])
    assert metric("lab_process_up", process="sleeper") == 1


def test_start_does_not_start_a_second_copy_of_a_running_process(supervise: Any, sleeper: ProcessSpec) -> None:
    sup = supervise(sleeper)
    sup.start("sleeper")
    first = state(sup)["pid"]

    sup.start("sleeper")

    assert state(sup)["pid"] == first


def test_stop_ends_the_process_and_the_control_loop_leaves_it_stopped(
    supervise: Any, sleeper: ProcessSpec, metric: Callable[..., float]
) -> None:
    sup = supervise(sleeper)
    sup.start("sleeper")
    pid = state(sup)["pid"]

    sup.stop("sleeper")
    sup.reconcile("sleeper")

    assert gone(pid)
    assert state(sup)["running"] is False and state(sup)["pid"] is None
    assert metric("lab_process_up", process="sleeper") == 0


def test_restart_replaces_the_process_with_one_that_carries_the_new_version_and_faults(
    supervise: Any, tmp_path: Path, eventually: Any
) -> None:
    seen = tmp_path / "environment.txt"
    report = "import os, sys, time; open(sys.argv[1], 'a').write(os.environ['APP_VERSION'] + ' ' "
    report += "+ os.environ.get('LAB_FAULTS', '-') + chr(10)); time.sleep(30)"
    sup = supervise(ProcessSpec("api-b", (sys.executable, "-c", report, str(seen)), {"APP_VERSION": "1.0.0"}))
    sup.start("api-b")
    old_pid = state(sup, "api-b")["pid"]
    eventually(lambda: seen.exists() and seen.read_text().count("\n") == 1)

    sup.restart("api-b", {"APP_VERSION": "1.1.0", "LAB_FAULTS": "error-burst"})

    eventually(lambda: seen.read_text().count("\n") == 2)
    described = state(sup, "api-b")
    assert seen.read_text().splitlines() == ["1.0.0 -", "1.1.0 error-burst"]
    assert gone(old_pid) and described["pid"] != old_pid
    assert (described["version"], described["faults"]) == ("1.1.0", "error-burst")


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"PATH": "/tmp"}, "may be overridden"),
        ({"APP_VERSION": "1.1.0", "DATABASE_URL": "sqlite://"}, "may be overridden"),
        ({"LAB_FAULTS": "eror-burst"}, "unknown fault"),
        ({"APP_VERSION": 2}, "must map names to strings"),
        (["APP_VERSION"], "must map names to strings"),
    ],
    ids=["other variable", "one allowed one not", "misspelt fault", "not a string", "not a mapping"],
)
def test_start_refuses_overrides_it_does_not_allow_and_starts_nothing(
    supervise: Any, sleeper: ProcessSpec, overrides: Any, message: str
) -> None:
    sup = supervise(sleeper)

    with pytest.raises(ValueError, match=message):
        sup.start("sleeper", overrides)

    assert state(sup)["running"] is False
    assert state(sup)["version"] == "1.0.0"


def test_restart_with_refused_overrides_raises(supervise: Any, sleeper: ProcessSpec) -> None:
    sup = supervise(sleeper)

    with pytest.raises(ValueError, match="may be overridden"):
        sup.restart("sleeper", {"HOME": "/tmp"})


@pytest.mark.parametrize("action", ["start", "stop", "restart", "reconcile"])
def test_asking_for_a_process_that_was_never_declared_is_a_key_error(
    supervise: Any, sleeper: ProcessSpec, action: str
) -> None:
    sup = supervise(sleeper)

    with pytest.raises(KeyError):
        getattr(sup, action)("no-such-process")


def test_the_output_of_a_process_goes_to_its_own_log_file(supervise: Any, tmp_path: Path, eventually: Any) -> None:
    sup = supervise(ProcessSpec("talker", (sys.executable, "-c", "print('ready to serve')"), {}))

    sup.start("talker")

    log = tmp_path / "logs" / "talker.log"
    eventually(lambda: log.exists() and "ready to serve" in log.read_text())


# --- the control loop -------------------------------------------------------------------------------


def test_reconcile_starts_a_declared_process_and_leaves_one_that_is_not_wanted_alone(
    supervise: Any, sleeper: ProcessSpec, sleeper_argv: tuple[str, ...]
) -> None:
    sup = supervise(ProcessSpec("wanted", sleeper_argv, {}), sleeper)

    sup.reconcile("wanted")
    sup.reconcile("sleeper")

    assert state(sup, "wanted")["running"] is True
    assert state(sup, "sleeper")["running"] is False


def test_reconcile_restarts_a_process_that_exited_and_says_why(
    supervise: Any, monotonic: Any, emitted: Any, eventually: Any, metric: Callable[..., float]
) -> None:
    sup = supervise(ProcessSpec("crasher", EXITS_WITH_3, {}))
    restarts_before = metric("lab_process_restarts_total", process="crasher", reason="exit")
    sup.start("crasher")
    eventually(lambda: not state(sup, "crasher")["running"])
    monotonic.advance(60.0)

    sup.reconcile("crasher")

    (event,) = emitted("restart")
    assert (event["source"], event["role"], event["process"], event["reason"]) == (
        "supervisor",
        "mitigate",
        "crasher",
        "exit",
    )
    assert "code 3" in event["text"]
    assert state(sup, "crasher")["restarts"] == 1
    assert state(sup, "crasher")["pid"] is not None, "a new process was started"
    assert metric("lab_process_restarts_total", process="crasher", reason="exit") - restarts_before == 1


def test_a_process_that_dies_right_after_starting_is_not_respawned_in_a_tight_loop(
    supervise: Any, monotonic: Any, emitted: Any, eventually: Any
) -> None:
    sup = supervise(ProcessSpec("crasher", EXITS_WITH_3, {}))
    sup.start("crasher")
    eventually(lambda: not state(sup, "crasher")["running"])

    sup.reconcile("crasher")
    sup.reconcile("crasher")
    during_pause = state(sup, "crasher")["pid"]
    monotonic.advance(supervisor.CRASH_LOOP_PAUSE_SECONDS)
    sup.reconcile("crasher")

    assert during_pause is None
    assert state(sup, "crasher")["pid"] is not None
    assert len(emitted("restart")) == 1


def test_a_process_over_its_memory_limit_is_killed_and_restarted(
    supervise: Any, sleeper: ProcessSpec, monotonic: Any, memory: Memory, emitted: Any, metric: Callable[..., float]
) -> None:
    sup = supervise(sleeper)
    sup.start("sleeper")
    leaking_pid = state(sup)["pid"]
    monotonic.advance(60.0)
    memory.megabytes = LIMIT_MB + 1
    restarts_before = metric("lab_process_restarts_total", process="sleeper", reason="memory")

    sup.reconcile("sleeper")

    (event,) = emitted("restart")
    assert event["reason"] == "memory"
    assert f"{LIMIT_MB + 1} MB" in event["text"] and f"{LIMIT_MB} MB limit" in event["text"]
    assert gone(leaking_pid)
    assert state(sup)["running"] is True and state(sup)["pid"] != leaking_pid
    assert metric("lab_process_restarts_total", process="sleeper", reason="memory") - restarts_before == 1


def test_memory_under_the_limit_is_reported_as_a_share_of_it_and_nothing_is_restarted(
    supervise: Any, sleeper: ProcessSpec, memory: Memory, emitted: Any, metric: Callable[..., float]
) -> None:
    sup = supervise(sleeper)
    sup.start("sleeper")
    memory.megabytes = LIMIT_MB * 0.85

    sup.reconcile("sleeper")

    assert metric("lab_process_memory_utilisation", process="sleeper") == pytest.approx(0.85)
    assert state(sup)["memory_mb"] == pytest.approx(LIMIT_MB * 0.85)
    assert emitted("restart") == []


def test_memory_exactly_at_the_limit_is_still_allowed(
    supervise: Any, sleeper: ProcessSpec, memory: Memory, emitted: Any
) -> None:
    sup = supervise(sleeper)
    sup.start("sleeper")
    memory.megabytes = LIMIT_MB

    sup.reconcile("sleeper")

    assert emitted("restart") == []


def test_a_process_becomes_ready_with_its_first_successful_probe(
    supervise: Any, sleeper: ProcessSpec, health: Health
) -> None:
    sup = supervise(sleeper)
    sup.start("sleeper")
    before = state(sup)["ready"]

    sup.reconcile("sleeper")

    assert (before, state(sup)["ready"]) == (False, True)
    assert health.probed == ["http://sleeper/healthz"]


def test_a_ready_process_that_fails_its_liveness_probe_three_times_is_killed_and_restarted(
    supervise: Any, sleeper: ProcessSpec, monotonic: Any, health: Health, emitted: Any
) -> None:
    sup = supervise(sleeper)
    sup.start("sleeper")
    sup.reconcile("sleeper")
    hung_pid = state(sup)["pid"]
    monotonic.advance(60.0)
    health.healthy = False

    for _ in range(supervisor.FAILURE_THRESHOLD - 1):
        sup.reconcile("sleeper")
    pid_before_last_strike = state(sup)["pid"]
    sup.reconcile("sleeper")

    (event,) = emitted("restart")
    assert pid_before_last_strike == hung_pid, "two failures are not enough"
    assert event["reason"] == "liveness"
    assert gone(hung_pid)
    assert state(sup)["running"] is True and state(sup)["ready"] is False


def test_one_successful_probe_wipes_the_earlier_failures(
    supervise: Any, sleeper: ProcessSpec, health: Health, emitted: Any
) -> None:
    sup = supervise(sleeper)
    sup.start("sleeper")
    sup.reconcile("sleeper")

    for healthy in (False, False, True, False, False):
        health.healthy = healthy
        sup.reconcile("sleeper")

    assert emitted("restart") == []


def test_a_process_that_is_still_starting_gets_a_grace_period_instead_of_strikes(
    supervise: Any, sleeper: ProcessSpec, monotonic: Any, health: Health, emitted: Any
) -> None:
    sup = supervise(sleeper)
    health.healthy = False
    sup.start("sleeper")

    for _ in range(supervisor.FAILURE_THRESHOLD * 3):
        sup.reconcile("sleeper")
    restarts_in_grace = len(emitted("restart"))
    monotonic.advance(supervisor.STARTUP_GRACE_SECONDS)
    for _ in range(supervisor.FAILURE_THRESHOLD):
        sup.reconcile("sleeper")

    assert restarts_in_grace == 0
    assert [event["reason"] for event in emitted("restart")] == ["liveness"], "but it does not get for ever"


def test_run_keeps_a_declared_process_running_after_it_was_killed_from_outside(
    supervise: Any, sleeper_argv: tuple[str, ...], monkeypatch: pytest.MonkeyPatch, emitted: Any, eventually: Any
) -> None:
    monkeypatch.setattr(supervisor, "CRASH_LOOP_PAUSE_SECONDS", 0.01)
    sup = supervise(ProcessSpec("kept", sleeper_argv, {}))
    sup.run()
    first = eventually(lambda: state(sup, "kept")["pid"])

    psutil.Process(first).kill()

    second = eventually(lambda: state(sup, "kept")["pid"] not in (None, first) and state(sup, "kept")["pid"])
    assert psutil.pid_exists(second)
    assert [event["reason"] for event in emitted("restart")] == ["exit"]


def test_shutdown_leaves_no_child_behind(supervise: Any, sleeper: ProcessSpec, sleeper_argv: tuple[str, ...]) -> None:
    sup = supervise(ProcessSpec("one", sleeper_argv, {}), sleeper)
    sup.run()
    sup.start("one")
    sup.start("sleeper")
    pids = [state(sup, "one")["pid"], state(sup)["pid"]]

    sup.shutdown()

    assert all(gone(pid) for pid in pids)
    assert not any(entry["running"] for entry in sup.status()["processes"].values())


# --- the default probe and memory reading -----------------------------------------------------------


def test_http_ok_is_true_only_for_a_200(serve: Callable[..., int]) -> None:
    healthy = serve(lambda _method, _path, _body: (200, {"status": "ok"}))
    stalled = serve(lambda _method, _path, _body: (503, {"status": "stalled"}))

    assert supervisor.http_ok(f"http://127.0.0.1:{healthy}/healthz") is True
    assert supervisor.http_ok(f"http://127.0.0.1:{stalled}/healthz") is False


def test_http_ok_is_false_when_nothing_listens() -> None:
    with socket.socket() as placeholder:
        placeholder.bind(("127.0.0.1", 0))
        closed_port = placeholder.getsockname()[1]

    assert supervisor.http_ok(f"http://127.0.0.1:{closed_port}/healthz") is False


def test_resident_bytes_reads_real_memory_and_is_zero_for_a_process_that_is_gone(
    supervise: Any, sleeper: ProcessSpec
) -> None:
    sup = supervise(sleeper)
    sup.start("sleeper")
    pid = state(sup)["pid"]

    while_running = supervisor.resident_bytes(pid)
    sup.stop("sleeper")

    assert while_running > 0
    assert supervisor.resident_bytes(pid) == 0


# --- the control API --------------------------------------------------------------------------------


@pytest.fixture
def api(
    supervise: Any, sleeper: ProcessSpec, close_later: Any
) -> Iterator[tuple[Supervisor, Callable[..., tuple[int, Any]]]]:
    sup = supervise(sleeper)
    server = supervisor.http_server(sup, "127.0.0.1", 0)
    base = f"http://127.0.0.1:{server.server_address[1]}"

    def call(path: str, payload: Any = None, method: str | None = None, raw: bytes | None = None) -> tuple[int, Any]:
        data = raw if raw is not None else None if payload is None else json.dumps(payload).encode()
        request = urllib.request.Request(base + path, data=data, method=method or ("POST" if data else "GET"))
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                body = response.read().decode()
                status = response.status
        except urllib.error.HTTPError as error:
            body, status = error.read().decode(), error.code
        return status, json.loads(body) if body.startswith("{") else body

    yield sup, call
    close_later(server)


def test_the_control_api_reports_health_status_and_metrics(api: Any) -> None:
    sup, call = api

    assert call("/healthz") == (200, {"status": "ok"})
    assert call("/status") == (200, sup.status())
    status, metrics = call("/metrics")
    assert status == 200 and "lab_process_up" in metrics


def test_the_control_api_starts_restarts_and_stops_a_process(api: Any) -> None:
    _sup, call = api

    started_status, started = call("/processes/sleeper/start", {"env": {"APP_VERSION": "1.1.0"}})
    restarted_status, restarted = call("/processes/sleeper/restart", {"env": {"APP_VERSION": "1.2.0"}})
    stopped_status, stopped = call("/processes/sleeper/stop", method="POST")

    assert (started_status, started["running"], started["version"]) == (200, True, "1.1.0")
    assert (restarted_status, restarted["version"]) == (200, "1.2.0")
    assert restarted["pid"] != started["pid"] and gone(started["pid"])
    assert (stopped_status, stopped["running"]) == (200, False)
    assert gone(restarted["pid"])


def test_the_control_api_answers_400_for_an_override_it_refuses(api: Any) -> None:
    sup, call = api

    status, body = call("/processes/sleeper/start", {"env": {"LAB_FAULTS": "everything"}})

    assert status == 400
    assert "unknown fault" in body["detail"]
    assert state(sup)["running"] is False


def test_the_control_api_answers_400_for_a_body_that_is_not_json(api: Any) -> None:
    _sup, call = api

    status, _body = call("/processes/sleeper/start", raw=b"{not json")

    assert status == 400


@pytest.mark.parametrize(
    "path",
    ["/processes/no-such-process/start", "/processes/sleeper/destroy", "/processes/sleeper", "/elsewhere/a/start"],
    ids=["unknown process", "unknown action", "no action", "unknown path"],
)
def test_the_control_api_answers_404_for_what_it_does_not_know(api: Any, path: str) -> None:
    _sup, call = api

    status, body = call(path, method="POST")

    assert status == 404
    assert body["detail"]


def test_the_control_api_answers_404_for_an_unknown_page(api: Any) -> None:
    _sup, call = api

    assert call("/nothing-here")[0] == 404
