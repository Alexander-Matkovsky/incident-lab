"""What the runbooks tell a person to do, as functions.

The `lab` command calls these when a person follows a runbook, and a drill calls the same functions
when it plays the operator. So a drill that passes has exercised the runbook, not a shortcut.
"""

from __future__ import annotations

import os
import time
from typing import Any

from incidentlab import certs
from incidentlab.lab import migration
from incidentlab.platform.stack import Layout
from incidentlab.store import Store

OWNER_READ_WRITE = 0o600


def blocking_migration(layout: Layout) -> int | None:
    """The pid of a migration that holds the write lock, if there is one."""
    return migration.running_pid(layout.state_dir / migration.PID_FILE)


def end_blocking_migration(layout: Layout) -> int:
    """End the migration that holds the write lock. Its transaction rolls back; no data is changed."""
    pid = migration.stop(layout.state_dir / migration.PID_FILE)
    if pid is None:
        raise LookupError("no migration is running")
    return pid


def cert_report(layout: Layout, now: float | None = None) -> dict[str, Any]:
    """What the edge certificate looks like on disk, and whether the renewer can do its job."""
    now = time.time() if now is None else now
    info = certs.read(layout.tls_dir / certs.EDGE_PEM)
    return {
        "seconds_remaining": round(info.remaining(now), 1),
        "due_for_renewal": info.due_for_renewal(now),
        "renewer_can_read_ca_key": os.access(layout.tls_dir / certs.CA_KEY, os.R_OK),
    }


def restore_ca_access(layout: Layout) -> None:
    """Give the renewer back its access to the CA key. It retries on its own within a second."""
    os.chmod(layout.tls_dir / certs.CA_KEY, OWNER_READ_WRITE)


def queue_report(layout: Layout, now: float | None = None) -> dict[str, Any]:
    with Store(layout.database_url) as store:
        stats = store.queue_stats(time.time() if now is None else now)
        return {
            "depth": stats.depth,
            "oldest_waiting_seconds": round(stats.oldest_waiting_seconds, 1),
            "dead_letters": store.dead_letters(),
        }
