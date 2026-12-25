"""Platform events: what happened to the system, one JSON object per line.

Logs say what a process did. Events say what happened to the system: a restart, a rollback, an alert.
An incident timeline is nothing more than the events between injection and recovery, in order.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

ROLES = ("inject", "symptom", "detect", "mitigate", "operator", "recover", "info")

log = logging.getLogger("events")


def emit(source: str, kind: str, text: str, role: str = "info", **fields: Any) -> dict[str, Any]:
    """Record one event. Always logged; also appended to LAB_EVENTS_FILE when that is set."""
    if role not in ROLES:
        raise ValueError(f"unknown event role {role!r}")
    event = {"ts": round(time.time(), 3), "source": source, "kind": kind, "role": role, "text": text, **fields}
    log.info(text, extra={"event": event})
    path = os.environ.get("LAB_EVENTS_FILE")
    if path:
        line = json.dumps(event, separators=(",", ":")) + "\n"
        # One write on an O_APPEND descriptor: lines from different processes never interleave.
        descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(descriptor, line.encode())
        finally:
            os.close(descriptor)
    return event


def read(path: str | Path, since: float = 0.0) -> list[dict[str, Any]]:
    """Return the events at or after `since` in time order. A half-written last line is skipped."""
    try:
        lines = Path(path).read_text().splitlines()
    except FileNotFoundError:
        return []
    events = []
    for line in lines:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("ts", 0.0) >= since:
            events.append(event)
    return sorted(events, key=lambda event: event["ts"])
