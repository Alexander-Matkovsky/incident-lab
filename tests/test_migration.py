"""The migration that blocks writes, and the runbook steps a person (or a drill) takes."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import psutil
import pytest
from sqlalchemy.exc import OperationalError

from incidentlab import certs
from incidentlab.lab import migration, runbook
from incidentlab.platform.stack import Layout
from incidentlab.store import Store

T0 = 1_000.0


@pytest.fixture
def hold(database_url: str) -> Iterator[Callable[..., tuple[threading.Thread, threading.Event, list[float]]]]:
    """Run `hold_write_lock` in a thread, the way the migration process does, and always let it go."""
    stops: list[threading.Event] = []
    threads: list[threading.Thread] = []

    def start(hold_seconds: float = 30.0) -> tuple[threading.Thread, threading.Event, list[float]]:
        stop = threading.Event()
        held: list[float] = []
        thread = threading.Thread(
            target=lambda: held.append(migration.hold_write_lock(database_url, hold_seconds, stop)), daemon=True
        )
        stops.append(stop)
        threads.append(thread)
        thread.start()
        return thread, stop, held

    yield start
    for stop in stops:
        stop.set()
    for thread in threads:
        thread.join(timeout=5)


@pytest.fixture
def lab_store(prepared_layout: Layout) -> Iterator[Store]:
    made = Store(prepared_layout.database_url, timeout_ms=50)
    yield made
    made.engine.dispose()


@pytest.fixture
def migration_process(prepared_layout: Layout) -> Iterator[Callable[[], subprocess.Popen[bytes]]]:
    """The real migration as its own process against the lab database. Killed afterwards whatever happens."""
    started: list[subprocess.Popen[bytes]] = []

    def start() -> subprocess.Popen[bytes]:
        pid_file = prepared_layout.state_dir / migration.PID_FILE
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                migration.MODULE,
                "--database-url",
                prepared_layout.database_url,
                "--pid-file",
                str(pid_file),
                "--hold-seconds",
                "20",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        started.append(process)
        return process

    yield start
    for process in started:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)


def blocked(store: Store) -> bool:
    try:
        store.create_order("ada", [], now=T0)
    except OperationalError:
        return True
    return False


# --- holding the lock -------------------------------------------------------------------------------


def test_while_the_migration_holds_the_lock_no_order_can_be_written_but_reads_still_work(
    hold: Any, store: Store, emitted: Any, eventually: Any
) -> None:
    order_id = store.create_order("before", [], now=T0)

    hold()
    eventually(lambda: emitted("lock-taken"))

    assert blocked(store)
    assert store.get_order(order_id) is not None
    assert store.ping() is None


def test_ending_the_migration_rolls_back_and_writes_work_again(
    hold: Any, store: Store, emitted: Any, eventually: Any
) -> None:
    thread, stop, held = hold()
    eventually(lambda: emitted("lock-taken"))
    assert blocked(store)

    stop.set()
    thread.join(timeout=5)

    assert not blocked(store)
    assert 0 < held[0] < 5
    taken, released = emitted("lock-taken")[0], emitted("lock-released")[0]
    assert (taken["source"], taken["role"]) == ("migration", "symptom")
    assert (released["source"], released["role"]) == ("migration", "mitigate")
    assert "rolled back" in released["text"]


def test_a_forgotten_migration_lets_go_of_the_lock_by_itself_when_its_time_is_up(hold: Any, store: Store) -> None:
    thread, _stop, held = hold(hold_seconds=0.05)

    thread.join(timeout=5)

    assert not thread.is_alive()
    assert held[0] == pytest.approx(0.05, abs=0.2)
    assert not blocked(store)


# --- finding and ending the process -----------------------------------------------------------------


def test_running_pid_is_none_without_a_pid_file(tmp_path: Path) -> None:
    assert migration.running_pid(tmp_path / migration.PID_FILE) is None


def test_running_pid_is_none_for_a_pid_file_that_does_not_hold_a_number(tmp_path: Path) -> None:
    pid_file = tmp_path / migration.PID_FILE
    pid_file.write_text("not a pid\n")

    assert migration.running_pid(pid_file) is None


def test_running_pid_is_none_when_the_process_is_gone(tmp_path: Path, sleeper_argv: tuple[str, ...]) -> None:
    finished = subprocess.Popen(sleeper_argv)
    finished.kill()
    finished.wait(timeout=5)
    pid_file = tmp_path / migration.PID_FILE
    pid_file.write_text(str(finished.pid))

    assert migration.running_pid(pid_file) is None


def test_a_pid_that_now_belongs_to_another_program_is_neither_reported_nor_stopped(
    tmp_path: Path, sleeper_argv: tuple[str, ...]
) -> None:
    bystander = subprocess.Popen(sleeper_argv)
    pid_file = tmp_path / migration.PID_FILE
    pid_file.write_text(str(bystander.pid))
    try:
        reported = migration.running_pid(pid_file)
        stopped = migration.stop(pid_file)
        still_running = bystander.poll() is None
    finally:
        bystander.kill()
        bystander.wait(timeout=5)

    assert reported is None
    assert stopped is None
    assert still_running, "a reused pid must never get our signal"


def test_a_migration_that_ignores_the_polite_request_is_killed(tmp_path: Path) -> None:
    ignores_sigterm = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready', flush=True)"
    # The module name as an argument makes this stand-in look like the migration to `running_pid`.
    stubborn = subprocess.Popen(
        [sys.executable, "-c", ignores_sigterm + "; time.sleep(30)", migration.MODULE], stdout=subprocess.PIPE
    )
    pid_file = tmp_path / migration.PID_FILE
    pid_file.write_text(str(stubborn.pid))
    try:
        assert stubborn.stdout is not None and stubborn.stdout.readline().strip() == b"ready"

        asked_at = time.monotonic()
        stopped = migration.stop(pid_file, timeout=0.2)
        took = time.monotonic() - asked_at
        gone = not psutil.pid_exists(stubborn.pid)
    finally:
        stubborn.kill()
        stubborn.wait(timeout=5)
        if stubborn.stdout is not None:
            stubborn.stdout.close()

    assert stopped == stubborn.pid
    assert took >= 0.2, "it was given its time to end on request first"
    assert gone
    assert migration.running_pid(pid_file) is None


def test_the_runbook_step_ends_the_real_migration_and_orders_flow_again(
    migration_process: Any, prepared_layout: Layout, lab_store: Store, emitted: Any, eventually: Any
) -> None:
    process = migration_process()
    eventually(lambda: emitted("lock-taken"), timeout=15.0)
    found = runbook.blocking_migration(prepared_layout)
    blocked_while_running = blocked(lab_store)

    ended = runbook.end_blocking_migration(prepared_layout)

    assert found == process.pid == ended
    assert blocked_while_running
    assert process.wait(timeout=5) is not None, "the process is gone"
    assert not blocked(lab_store)
    assert emitted("lock-released"), "it rolled back on its way out instead of dying with the lock"
    assert not (prepared_layout.state_dir / migration.PID_FILE).exists()
    assert runbook.blocking_migration(prepared_layout) is None


def test_ending_a_migration_when_none_runs_says_so(prepared_layout: Layout) -> None:
    assert runbook.blocking_migration(prepared_layout) is None

    with pytest.raises(LookupError, match="no migration is running"):
        runbook.end_blocking_migration(prepared_layout)


# --- the other runbook steps ------------------------------------------------------------------------


def test_cert_report_of_a_fresh_lab_shows_a_valid_certificate_the_renewer_can_renew(prepared_layout: Layout) -> None:
    info = certs.read(prepared_layout.tls_dir / certs.EDGE_PEM)

    report = runbook.cert_report(prepared_layout, now=info.not_before + 10)

    assert report == {
        "seconds_remaining": round(info.not_after - info.not_before - 10, 1),
        "due_for_renewal": False,
        "renewer_can_read_ca_key": True,
    }


def test_cert_report_shows_a_certificate_that_is_due_and_a_renewer_locked_out_of_its_key(
    prepared_layout: Layout,
) -> None:
    info = certs.read(prepared_layout.tls_dir / certs.EDGE_PEM)
    os.chmod(prepared_layout.tls_dir / certs.CA_KEY, 0)

    report = runbook.cert_report(prepared_layout, now=info.not_after - 30)

    assert report == {"seconds_remaining": 30.0, "due_for_renewal": True, "renewer_can_read_ca_key": False}


def test_cert_report_measures_against_the_present_when_no_time_is_given(prepared_layout: Layout) -> None:
    info = certs.read(prepared_layout.tls_dir / certs.EDGE_PEM)

    report = runbook.cert_report(prepared_layout)

    assert report["seconds_remaining"] == pytest.approx(info.remaining(time.time()), abs=2.0)


def test_restore_ca_access_makes_the_key_readable_by_its_owner_only(prepared_layout: Layout) -> None:
    ca_key = prepared_layout.tls_dir / certs.CA_KEY
    os.chmod(ca_key, 0)

    runbook.restore_ca_access(prepared_layout)

    assert stat.S_IMODE(ca_key.stat().st_mode) == 0o600
    assert runbook.cert_report(prepared_layout)["renewer_can_read_ca_key"] is True
    certs.issue(prepared_layout.tls_dir, time.time(), valid_for=60.0)  # and renewal works again


def test_queue_report_shows_the_backlog_its_age_and_what_was_given_up_on(prepared_layout: Layout) -> None:
    store = Store(prepared_layout.database_url, max_attempts=1)
    poisoned = store.create_order("poisoned", [], now=T0)
    job = store.claim(T0, lease_seconds=5).job
    assert job is not None
    store.retry(job.id, job.attempts, "handler hung", T0 + 1, delay_seconds=0)
    store.create_order("waiting", [], now=T0 + 10)
    store.create_order("waiting-too", [], now=T0 + 20)
    store.engine.dispose()

    report = runbook.queue_report(prepared_layout, now=T0 + 25.04)

    assert report["depth"] == {"queued": 2, "running": 0, "dead": 1}
    assert report["oldest_waiting_seconds"] == 15.0
    assert [(entry["order_id"], entry["last_error"]) for entry in report["dead_letters"]] == [
        (poisoned, "handler hung")
    ]


def test_queue_report_of_an_idle_lab_is_empty(prepared_layout: Layout) -> None:
    report = runbook.queue_report(prepared_layout)

    assert report == {
        "depth": {"queued": 0, "running": 0, "dead": 0},
        "oldest_waiting_seconds": 0.0,
        "dead_letters": [],
    }
