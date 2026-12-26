"""Logs that lead to traces, and traces that cross the queue."""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExportResult

from incidentlab import telemetry


def record(message: str, **extra: Any) -> logging.LogRecord:
    made = logging.LogRecord("api", logging.WARNING, __file__, 1, message, None, None)
    for key, value in extra.items():
        setattr(made, key, value)
    return made


@pytest.fixture
def tracer() -> trace.Tracer:
    return TracerProvider().get_tracer("test")


def test_a_log_line_is_json_with_the_service_level_and_message() -> None:
    line = telemetry.JsonFormatter("api").format(record("database error"))

    payload = json.loads(line)

    assert (payload["service"], payload["level"], payload["logger"]) == ("api", "warning", "api")
    assert payload["msg"] == "database error"
    assert payload["ts"].endswith("Z")
    assert "trace_id" not in payload, "outside a request there is no trace to point at"


def test_a_log_line_written_inside_a_span_carries_its_trace_and_span_id(tracer: trace.Tracer) -> None:
    with tracer.start_as_current_span("POST /orders") as span:
        line = telemetry.JsonFormatter("api").format(record("inside"))

    payload = json.loads(line)
    context = span.get_span_context()

    assert payload["trace_id"] == format(context.trace_id, "032x")
    assert payload["span_id"] == format(context.span_id, "016x")


def test_a_log_line_carries_the_event_and_the_traceback_when_there_are_any() -> None:
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        failed = record("job failed", event={"kind": "restart"})
        failed.exc_info = sys.exc_info()

    payload = json.loads(telemetry.JsonFormatter("worker").format(failed))

    assert payload["event"] == {"kind": "restart"}
    assert "RuntimeError: boom" in payload["error"]


@pytest.fixture
def root_logger() -> Iterator[logging.Logger]:
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield root
    root.handlers[:] = handlers
    root.setLevel(level)


def test_setup_logging_sends_json_lines_to_stdout(root_logger: logging.Logger, capsys: pytest.CaptureFixture) -> None:
    telemetry.setup_logging("edge")

    logging.getLogger("edge").info("weights set to %s", {"a": 100})

    printed = json.loads(capsys.readouterr().out.strip())
    assert (printed["service"], printed["msg"]) == ("edge", "weights set to {'a': 100}")
    assert len(root_logger.handlers) == 1


def test_the_traceparent_stored_with_a_job_continues_the_same_trace(tracer: trace.Tracer) -> None:
    with tracer.start_as_current_span("POST /orders") as request_span:
        stored = telemetry.current_traceparent()

    with tracer.start_as_current_span("job.process", context=telemetry.context_from(stored)) as job_span:
        pass

    assert stored is not None
    assert job_span.get_span_context().trace_id == request_span.get_span_context().trace_id
    assert job_span.parent is not None
    assert job_span.parent.span_id == request_span.get_span_context().span_id


def test_there_is_no_traceparent_outside_a_span() -> None:
    assert telemetry.current_traceparent() is None


@pytest.mark.parametrize("stored", [None, "", "not-a-traceparent"])
def test_a_job_without_a_usable_traceparent_starts_a_new_trace(tracer: trace.Tracer, stored: str | None) -> None:
    with tracer.start_as_current_span("job.process", context=telemetry.context_from(stored)) as span:
        pass

    assert span.parent is None


def test_the_span_exporter_appends_one_json_line_per_finished_span(tmp_path: Path) -> None:
    spans_file = tmp_path / "spans.jsonl"
    provider = TracerProvider(resource=Resource.create({"service.name": "api"}))
    provider.add_span_processor(SimpleSpanProcessor(telemetry.JsonlSpanExporter(str(spans_file))))
    tracer = provider.get_tracer("api")

    with tracer.start_as_current_span("POST /orders") as parent:
        parent.set_attribute("http.status_code", 202)
        with tracer.start_as_current_span("store.create_order"):
            pass

    child, request = (json.loads(line) for line in spans_file.read_text().splitlines())
    assert (child["name"], request["name"]) == ("store.create_order", "POST /orders")
    assert child["trace_id"] == request["trace_id"]
    assert child["parent_id"] == request["span_id"]
    assert request["parent_id"] is None
    assert request["service"] == "api"
    assert request["attributes"] == {"http.status_code": 202}
    assert request["status"] == "UNSET"
    assert request["duration_ms"] >= child["duration_ms"] >= 0


def test_the_span_exporter_reports_failure_instead_of_raising_when_it_cannot_write(tmp_path: Path) -> None:
    exporter = telemetry.JsonlSpanExporter(str(tmp_path / "no-such-directory" / "spans.jsonl"))

    assert exporter.export([]) is SpanExportResult.FAILURE
    assert exporter.force_flush() is True
    assert exporter.shutdown() is None


def test_a_tracer_built_with_a_spans_file_writes_its_spans_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, eventually: Callable[..., Any]
) -> None:
    spans_file = tmp_path / "spans.jsonl"
    monkeypatch.setenv("LAB_SPANS_FILE", str(spans_file))
    tracer = telemetry.tracer("worker", "1.2.3")

    with tracer.start_as_current_span("job.process"):
        pass

    # Spans are exported in batches about once a second.
    eventually(lambda: spans_file.exists() and spans_file.read_text().endswith("\n"), timeout=10, poll=0.05)
    (span,) = (json.loads(line) for line in spans_file.read_text().splitlines())
    assert (span["service"], span["name"]) == ("worker", "job.process")


def test_a_tracer_built_without_exporters_still_hands_out_valid_spans() -> None:
    tracer = telemetry.tracer("api", "1.0.0")

    with tracer.start_as_current_span("GET /healthz") as span:
        assert span.get_span_context().is_valid
