"""Platform events: one JSON line each, readable while other processes are still writing."""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path

import pytest

from incidentlab import events


def test_emit_appends_one_json_line_per_event(events_file: Path) -> None:
    events.emit("rollout", "rollback", "Rolled back", role="mitigate", version="1.0.0")
    events.emit("monitor", "alert", "QueueStalled", role="detect", alert="QueueStalled", state="firing")

    lines = events_file.read_text().splitlines()

    assert len(lines) == 2
    first = json.loads(lines[0])
    assert first["source"] == "rollout"
    assert (first["kind"], first["role"], first["text"], first["version"]) == (
        "rollback",
        "mitigate",
        "Rolled back",
        "1.0.0",
    )
    assert json.loads(lines[1])["state"] == "firing"


def test_emit_stamps_the_event_with_the_current_time(events_file: Path) -> None:
    before = time.time()

    event = events.emit("lab", "inject", "Broke it", role="inject")

    assert before - 0.001 <= event["ts"] <= time.time() + 0.001
    assert events.read(events_file) == [event]


def test_emit_defaults_to_the_info_role() -> None:
    assert events.emit("lab", "note", "Just saying")["role"] == "info"


def test_emit_refuses_a_role_the_timeline_does_not_know(events_file: Path) -> None:
    with pytest.raises(ValueError, match="unknown event role 'panic'"):
        events.emit("lab", "note", "text", role="panic")

    assert not events_file.exists(), "a refused event must not reach the file"


def test_emit_without_an_events_file_only_logs(
    monkeypatch: pytest.MonkeyPatch, events_file: Path, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv("LAB_EVENTS_FILE")

    with caplog.at_level(logging.INFO, logger="events"):
        event = events.emit("lab", "note", "Only logged")

    assert not events_file.exists()
    assert caplog.records[-1].getMessage() == "Only logged"
    assert caplog.records[-1].event == event


def test_read_returns_events_in_time_order_whatever_order_they_were_written_in(tmp_path: Path) -> None:
    path = tmp_path / "shuffled.jsonl"
    path.write_text('{"ts": 30.0, "kind": "c"}\n{"ts": 10.0, "kind": "a"}\n{"ts": 20.0, "kind": "b"}\n')

    kinds = [event["kind"] for event in events.read(path)]

    assert kinds == ["a", "b", "c"]


def test_read_leaves_out_events_from_before_since(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    path.write_text('{"ts": 10.0, "kind": "old"}\n{"ts": 20.0, "kind": "at"}\n{"ts": 30.0, "kind": "after"}\n')

    kinds = [event["kind"] for event in events.read(path, since=20.0)]

    assert kinds == ["at", "after"]


def test_read_skips_a_half_written_last_line(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    path.write_text('{"ts": 10.0, "kind": "complete"}\n{"ts": 11.0, "kind": "half-wr')

    found = events.read(path)

    assert [event["kind"] for event in found] == ["complete"]


def test_read_of_a_file_that_does_not_exist_yet_is_empty(tmp_path: Path) -> None:
    assert events.read(tmp_path / "not-there.jsonl") == []
