"""The worker. Claims a job, fulfils the order, marks it done. One job at a time."""

from __future__ import annotations

import json
import logging
import random
import signal
import threading
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from opentelemetry.trace import StatusCode, Tracer
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from sqlalchemy.exc import SQLAlchemyError

from incidentlab import config, events, faults, telemetry
from incidentlab.store import Store

log = logging.getLogger("worker")

JOBS = Counter("jobs_processed_total", "Jobs that left the worker, by outcome.", ["outcome"])
WAIT = Histogram(
    "job_wait_seconds",
    "Time between an order being accepted and a worker starting on it.",
    buckets=(0.1, 0.25, 0.5, 1, 2, 5, 10, 30, 60),
)
DURATION = Histogram("job_duration_seconds", "Time a worker spent on one job.")
DB_ERRORS = Counter("worker_db_errors_total", "Database calls from the worker that failed.")

MAX_BACKOFF_SECONDS = 30.0


def fulfil(items: Sequence[Mapping[str, Any]], active_faults: Collection[str]) -> int:
    """Return the order total in cents. The short sleep stands in for the payment and stock calls."""
    faults.maybe_hang(active_faults, items)
    time.sleep(random.uniform(0.005, 0.015))
    return sum(item["quantity"] * item["unit_price_cents"] for item in items)


def backoff_seconds(attempts: int) -> float:
    return min(MAX_BACKOFF_SECONDS, 0.5 * 2 ** max(0, attempts - 1))


class Worker:
    def __init__(
        self,
        settings: config.Settings,
        store: Store,
        tracer: Tracer,
        clock: Callable[[], float] = time.time,
        handler: Callable[[Sequence[Mapping[str, Any]], Collection[str]], int] = fulfil,
    ) -> None:
        self.settings = settings
        self.store = store
        self.tracer = tracer
        self.clock = clock
        self.handler = handler
        self._last_progress = time.monotonic()

    def stalled(self) -> bool:
        """True when the loop has not come round for too long: the liveness signal."""
        return time.monotonic() - self._last_progress > self.settings.stall_seconds

    def run_once(self) -> bool:
        """Handle at most one job. Returns False when there was nothing to do."""
        self._last_progress = time.monotonic()
        now = self.clock()
        try:
            claim = self.store.claim(now, self.settings.lease_seconds)
        except SQLAlchemyError as error:
            DB_ERRORS.inc()
            log.warning("could not claim a job: %s", str(error).splitlines()[0])
            return False
        for job_id in claim.dead_lettered:
            JOBS.labels("dead").inc()
            events.emit(
                "worker",
                "dead-letter",
                f"Job {job_id} dead-lettered after {self.settings.max_attempts} attempts",
                role="mitigate",
                job_id=job_id,
            )
        job = claim.job
        if job is None:
            return False
        WAIT.observe(max(0.0, now - job.enqueued_at))
        started = time.perf_counter()
        parent = telemetry.context_from(job.traceparent)
        with self.tracer.start_as_current_span("job.process", context=parent) as span:
            span.set_attribute("job.id", job.id)
            span.set_attribute("job.attempt", job.attempts)
            try:
                total = self.handler(job.items, self.settings.faults)
                if self.store.complete(job.id, job.attempts, total, self.clock()):
                    JOBS.labels("done").inc()
                else:
                    # Slower than the lease: another worker has the job now and its result will count.
                    JOBS.labels("superseded").inc()
                    log.warning("job %s finished after its lease ran out, result dropped", job.id)
            except SQLAlchemyError as error:
                # The lease will run out and the job will be claimed again. Nothing is lost.
                DB_ERRORS.inc()
                span.set_status(StatusCode.ERROR)
                log.warning("could not record job %s: %s", job.id, str(error).splitlines()[0])
            except Exception as error:
                span.set_status(StatusCode.ERROR)
                log.exception("job %s failed", job.id)
                self._give_back(job.id, job.attempts, error)
        DURATION.observe(time.perf_counter() - started)
        return True

    def _give_back(self, job_id: int, attempts: int, error: Exception) -> None:
        try:
            status = self.store.retry(job_id, attempts, repr(error)[:200], self.clock(), backoff_seconds(attempts))
        except SQLAlchemyError:
            DB_ERRORS.inc()
            return
        JOBS.labels({"dead": "dead", "unknown": "superseded"}.get(status, "retried")).inc()

    def run_forever(self, stop: threading.Event) -> None:
        while not stop.is_set():
            if not self.run_once():
                stop.wait(self.settings.poll_seconds)


def health_server(worker: Worker, host: str, port: int) -> ThreadingHTTPServer:
    """Serve /healthz and /metrics from a side thread, so they answer even while a job hangs."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/healthz":
                stalled = worker.stalled()
                body = json.dumps({"status": "stalled" if stalled else "ok"}).encode()
                self._reply(503 if stalled else 200, "application/json", body)
            elif self.path == "/metrics":
                self._reply(200, CONTENT_TYPE_LATEST, generate_latest())
            else:
                self._reply(404, "text/plain", b"not found")

        def _reply(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: Any) -> None:
            return None

    server = ThreadingHTTPServer((host, port), Handler)
    threading.Thread(target=server.serve_forever, name="health", daemon=True).start()
    return server


def main() -> None:
    settings = config.load("worker")
    telemetry.setup_logging("worker")
    store = Store(settings.database_url, settings.db_timeout_ms, settings.max_attempts)
    worker = Worker(settings, store, telemetry.tracer("worker", settings.version))
    server = health_server(worker, settings.host, config.port("METRICS_PORT", 9100))
    stop = threading.Event()
    for signal_number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signal_number, lambda *_: stop.set())
    log.info("starting version %s with faults %s", settings.version, sorted(settings.faults) or "none")
    worker.run_forever(stop)
    server.shutdown()
    log.info("stopped")


if __name__ == "__main__":
    main()
