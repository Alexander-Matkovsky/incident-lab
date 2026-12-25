"""A schema migration written the dangerous way. The database-lock drill runs it.

It opens one transaction, takes the write lock and keeps it while it "backfills". Until it ends no
order can be written, and nothing in the application is broken: the cause sits outside the service.

    python -m incidentlab.lab.migration --database-url sqlite:///.lab/lab.db --pid-file .lab/migration.pid

On PostgreSQL the same mistake is `LOCK TABLE ... IN EXCLUSIVE MODE` (or an `ALTER TABLE` that
rewrites the table) inside a long transaction, and the cure is `pg_terminate_backend`.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import signal
import threading
import time
from pathlib import Path

import psutil
from sqlalchemy import create_engine

from incidentlab import events, telemetry

MODULE = "incidentlab.lab.migration"
PID_FILE = "migration.pid"
# A drill that is forgotten must not hold the lock for ever.
DEFAULT_HOLD_SECONDS = 120.0
STOP_TIMEOUT_SECONDS = 5.0


def hold_write_lock(database_url: str, hold_seconds: float, stop: threading.Event) -> float:
    """Take the write lock and keep it until `stop` is set or the time is up. Returns the seconds held."""
    engine = create_engine(database_url, isolation_level="AUTOCOMMIT")
    with engine.connect() as connection:
        if engine.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        else:
            connection.exec_driver_sql("BEGIN")
            # Blocks every writer, lets plain SELECT through: the same effect as SQLite's write lock.
            connection.exec_driver_sql("LOCK TABLE orders, jobs IN EXCLUSIVE MODE")
        started = time.monotonic()
        events.emit("migration", "lock-taken", "Migration took the database write lock", role="symptom")
        try:
            stop.wait(hold_seconds)
        finally:
            connection.exec_driver_sql("ROLLBACK")
    held = time.monotonic() - started
    events.emit(
        "migration",
        "lock-released",
        f"Migration ended after {held:.1f} s. Its transaction was rolled back and the write lock released",
        role="mitigate",
    )
    engine.dispose()
    return held


def running_pid(pid_file: Path) -> int | None:
    """The pid of the migration behind this pid file, or None when it is not running."""
    try:
        pid = int(pid_file.read_text().strip())
        command = " ".join(psutil.Process(pid).cmdline())
    except (OSError, ValueError, psutil.Error):
        return None
    # A pid can be reused by an unrelated process. Only ever report, and later signal, our own.
    return pid if MODULE in command else None


def stop(pid_file: Path, timeout: float = STOP_TIMEOUT_SECONDS) -> int | None:
    """End the migration. Its open transaction is rolled back, which releases the lock."""
    pid = running_pid(pid_file)
    if pid is None:
        return None
    process = psutil.Process(pid)
    process.terminate()
    try:
        process.wait(timeout)
    except psutil.TimeoutExpired:
        process.kill()
        process.wait(timeout)
    return pid


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--database-url", default=os.environ.get("DATABASE_URL", "sqlite:///.lab/lab.db"))
    parser.add_argument("--pid-file", type=Path, required=True)
    parser.add_argument("--hold-seconds", type=float, default=DEFAULT_HOLD_SECONDS)
    args = parser.parse_args(argv)

    telemetry.setup_logging("migration")
    stop_requested = threading.Event()
    for signal_number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signal_number, lambda *_: stop_requested.set())
    args.pid_file.write_text(str(os.getpid()))
    try:
        hold_write_lock(args.database_url, args.hold_seconds, stop_requested)
    finally:
        with contextlib.suppress(FileNotFoundError):
            args.pid_file.unlink()


if __name__ == "__main__":
    main()
