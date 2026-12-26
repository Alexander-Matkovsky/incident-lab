"""The worker loop: one job at a time, give back what fails, never lose an order."""

from __future__ import annotations

import contextlib
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from typing import Any

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from incidentlab import worker as worker_module
from incidentlab.store import Store
from incidentlab.worker import Worker, backoff_seconds, fulfil, health_server

Items = Sequence[Mapping[str, Any]]


def always_fails(_items: Items, _faults: Collection[str]) -> int:
    raise RuntimeError("payment provider said no")


@pytest.fixture
def tracer() -> trace.Tracer:
    return TracerProvider().get_tracer("test")


@pytest.fixture
def make_worker(store: Store, make_settings: Callable[..., Any], tracer: trace.Tracer, clock: Any) -> Any:
    def build(handler: Any = fulfil, **env: str) -> Worker:
        return Worker(make_settings("worker", **env), store, tracer, clock=clock, handler=handler)

    return build


def get(url: str) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=2) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()


def test_fulfil_returns_the_order_total_in_cents() -> None:
    items = [
        {"sku": "WIDGET", "quantity": 2, "unit_price_cents": 1250},
        {"sku": "GADGET", "quantity": 1, "unit_price_cents": 999},
    ]

    assert fulfil(items, active_faults=()) == 3499


def test_backoff_doubles_with_every_attempt_up_to_a_ceiling() -> None:
    delays = [backoff_seconds(attempt) for attempt in (1, 2, 3, 4)]

    assert delays == [0.5, 1.0, 2.0, 4.0]
    assert backoff_seconds(50) == worker_module.MAX_BACKOFF_SECONDS


def test_run_once_fulfils_the_order_and_marks_it_done(
    make_worker: Any, store: Store, clock: Any, order_items: list[dict[str, Any]], metric: Callable[..., float]
) -> None:
    order_id = store.create_order("ada", order_items, now=clock())
    done_before = metric("jobs_processed_total", outcome="done")
    waits_before = metric("job_wait_seconds_count")

    worked = make_worker().run_once()

    order = store.get_order(order_id)
    assert worked is True
    assert order is not None
    assert (order["status"], order["total_cents"]) == ("done", 2500)
    assert metric("jobs_processed_total", outcome="done") - done_before == 1
    assert metric("job_wait_seconds_count") - waits_before == 1


def test_run_once_reports_an_empty_queue(make_worker: Any) -> None:
    assert make_worker().run_once() is False


def test_a_slow_pickup_lands_in_the_wait_histogram_above_the_freshness_objective(
    make_worker: Any, store: Store, clock: Any, metric: Callable[..., float]
) -> None:
    store.create_order("ada", [], now=clock())
    clock.advance(3.0)
    within_two_before = metric("job_wait_seconds_bucket", le="2.0")
    within_five_before = metric("job_wait_seconds_bucket", le="5.0")

    make_worker().run_once()

    assert metric("job_wait_seconds_bucket", le="2.0") == within_two_before
    assert metric("job_wait_seconds_bucket", le="5.0") - within_five_before == 1


def test_a_failing_handler_gives_the_job_back_to_be_retried_later(
    make_worker: Any, store: Store, clock: Any, metric: Callable[..., float]
) -> None:
    order_id = store.create_order("ada", [], now=clock())
    retried_before = metric("jobs_processed_total", outcome="retried")
    worker = make_worker(always_fails)

    worked = worker.run_once()

    order = store.get_order(order_id)
    assert worked is True
    assert order is not None and order["status"] == "queued"
    assert metric("jobs_processed_total", outcome="retried") - retried_before == 1
    assert worker.run_once() is False, "the job backs off before its next attempt"
    clock.advance(backoff_seconds(1))
    assert worker.run_once() is True


def test_a_job_that_keeps_failing_is_dead_lettered_and_its_order_marked_failed(
    make_worker: Any, store: Store, clock: Any, metric: Callable[..., float]
) -> None:
    order_id = store.create_order("ada", [], now=clock())
    dead_before = metric("jobs_processed_total", outcome="dead")
    worker = make_worker(always_fails)

    for _ in range(store.max_attempts):
        assert worker.run_once() is True
        clock.advance(worker_module.MAX_BACKOFF_SECONDS)

    order = store.get_order(order_id)
    assert order is not None and order["status"] == "failed"
    assert metric("jobs_processed_total", outcome="dead") - dead_before == 1
    assert "payment provider said no" in store.dead_letters()[0]["last_error"]
    assert worker.run_once() is False


def test_a_job_abandoned_by_hung_workers_is_dead_lettered_with_an_event(
    make_worker: Any, store: Store, clock: Any, emitted: Any, metric: Callable[..., float]
) -> None:
    lease = 4.0
    poison_order = store.create_order("poison", [], now=clock())
    for _ in range(store.max_attempts):
        store.claim(clock(), lease)  # a worker takes it, hangs and is restarted without finishing
        clock.advance(lease + 1)
    healthy_order = store.create_order("healthy", [], now=clock())
    dead_before = metric("jobs_processed_total", outcome="dead")

    worked = make_worker(JOB_LEASE_SECONDS=str(lease)).run_once()

    events = emitted("dead-letter")
    poison, healthy = store.get_order(poison_order), store.get_order(healthy_order)
    assert worked is True
    assert poison is not None and poison["status"] == "failed"
    assert healthy is not None and healthy["status"] == "done", "the queue flows again in the same pass"
    assert len(events) == 1
    assert (events[0]["source"], events[0]["role"]) == ("worker", "mitigate")
    assert metric("jobs_processed_total", outcome="dead") - dead_before == 1


def test_a_database_error_on_claim_is_counted_and_the_loop_carries_on(
    make_worker: Any, store: Store, clock: Any, write_lock: Any, metric: Callable[..., float]
) -> None:
    order_id = store.create_order("ada", [], now=clock())
    errors_before = metric("worker_db_errors_total")
    worker = make_worker()

    with write_lock():
        worked = worker.run_once()

    assert worked is False
    assert metric("worker_db_errors_total") - errors_before == 1
    assert worker.run_once() is True, "once the lock is gone the job is processed"
    order = store.get_order(order_id)
    assert order is not None and order["status"] == "done"


def test_a_job_whose_result_could_not_be_saved_is_picked_up_again_after_its_lease(
    make_worker: Any, store: Store, clock: Any, write_lock: Any, metric: Callable[..., float]
) -> None:
    order_id = store.create_order("ada", [], now=clock())
    errors_before = metric("worker_db_errors_total")
    with contextlib.ExitStack() as held:

        def lock_database_then_return(_items: Items, _faults: Collection[str]) -> int:
            held.enter_context(write_lock())  # the database becomes unwritable while the job is being handled
            return 700

        make_worker(lock_database_then_return, JOB_LEASE_SECONDS="4").run_once()
    in_limbo = store.get_order(order_id)
    clock.advance(5.0)

    make_worker(lambda _items, _faults: 700, JOB_LEASE_SECONDS="4").run_once()

    saved = store.get_order(order_id)
    assert metric("worker_db_errors_total") - errors_before == 1
    assert in_limbo is not None and in_limbo["status"] == "queued"
    assert saved is not None
    assert (saved["status"], saved["total_cents"]) == ("done", 700)


def test_a_failed_job_that_cannot_be_given_back_is_counted_and_picked_up_again_after_its_lease(
    make_worker: Any, store: Store, clock: Any, write_lock: Any, metric: Callable[..., float]
) -> None:
    order_id = store.create_order("ada", [], now=clock())
    errors_before = metric("worker_db_errors_total")
    with contextlib.ExitStack() as held:

        def lock_database_then_fail(_items: Items, _faults: Collection[str]) -> int:
            held.enter_context(write_lock())
            raise RuntimeError("payment provider said no")

        worked = make_worker(lock_database_then_fail, JOB_LEASE_SECONDS="4").run_once()
    clock.advance(5.0)

    make_worker(JOB_LEASE_SECONDS="4").run_once()

    order = store.get_order(order_id)
    assert worked is True, "the loop carries on instead of crashing"
    assert metric("worker_db_errors_total") - errors_before == 1
    assert order is not None and order["status"] == "done"


def test_a_worker_slower_than_its_lease_drops_its_result_when_another_worker_took_the_job(
    make_worker: Any, store: Store, clock: Any, metric: Callable[..., float]
) -> None:
    order_id = store.create_order("ada", [], now=clock())
    slow_worker = make_worker()
    lease = slow_worker.settings.lease_seconds
    taken_over = []

    def slower_than_the_lease(_items: Items, _faults: Collection[str]) -> int:
        clock.advance(lease + 1)
        taken_over.append(store.claim(clock(), lease).job)
        return 666

    slow_worker.handler = slower_than_the_lease
    superseded_before = metric("jobs_processed_total", outcome="superseded")
    done_before = metric("jobs_processed_total", outcome="done")

    slow_worker.run_once()

    order = store.get_order(order_id)
    assert taken_over[0] is not None, "the second worker did get the job"
    assert order is not None and (order["status"], order["total_cents"]) == ("queued", None)
    assert metric("jobs_processed_total", outcome="superseded") - superseded_before == 1
    assert metric("jobs_processed_total", outcome="done") == done_before


def test_a_worker_slower_than_its_lease_cannot_send_back_a_job_another_worker_holds(
    make_worker: Any, store: Store, clock: Any, metric: Callable[..., float]
) -> None:
    store.create_order("ada", [], now=clock())
    slow_worker = make_worker()
    lease = slow_worker.settings.lease_seconds

    def fails_after_the_lease(_items: Items, _faults: Collection[str]) -> int:
        clock.advance(lease + 1)
        store.claim(clock(), lease)
        raise RuntimeError("too late to matter")

    slow_worker.handler = fails_after_the_lease
    superseded_before = metric("jobs_processed_total", outcome="superseded")
    retried_before = metric("jobs_processed_total", outcome="retried")

    slow_worker.run_once()

    assert store.queue_stats(clock()).depth["running"] == 1, "the job stays with the worker that holds it"
    assert store.dead_letters() == []
    assert metric("jobs_processed_total", outcome="superseded") - superseded_before == 1
    assert metric("jobs_processed_total", outcome="retried") == retried_before


def test_the_worker_continues_the_trace_stored_with_the_job(
    store: Store, make_settings: Callable[..., Any], clock: Any
) -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    trace_id = "0af7651916cd43dd8448eb211c80319c"
    store.create_order("ada", [], now=clock(), traceparent=f"00-{trace_id}-b7ad6b7169203331-01")
    worker = Worker(make_settings("worker"), store, provider.get_tracer("test"), clock=clock)

    worker.run_once()

    (span,) = exporter.get_finished_spans()
    assert span.name == "job.process"
    assert format(span.context.trace_id, "032x") == trace_id
    assert span.attributes is not None and span.attributes["job.attempt"] == 1


def test_stalled_turns_true_when_the_loop_has_not_come_round_in_time(make_worker: Any) -> None:
    worker = make_worker(WORKER_STALL_SECONDS="0.02")
    fresh = worker.stalled()

    time.sleep(0.05)
    hung = worker.stalled()
    worker.run_once()

    assert (fresh, hung) == (False, True)
    assert worker.stalled() is False, "one pass of the loop counts as progress"


def test_run_forever_drains_the_queue_and_stops_when_asked(make_worker: Any, store: Store, clock: Any) -> None:
    for name in ("one", "two", "three"):
        store.create_order(name, [], now=clock())
    stop = threading.Event()
    handled: list[int] = []

    def count_then_stop(_items: Items, _faults: Collection[str]) -> int:
        handled.append(1)
        if len(handled) == 3:
            stop.set()
        return 0

    runner = threading.Thread(target=make_worker(count_then_stop).run_forever, args=(stop,), daemon=True)
    runner.start()
    runner.join(timeout=5)

    assert not runner.is_alive()
    assert store.order_counts() == {"done": 3}


@pytest.fixture
def serve_health(close_later: Any) -> Iterator[Callable[[Worker], str]]:
    servers = []

    def start(worker: Worker) -> str:
        server = health_server(worker, "127.0.0.1", 0)
        servers.append(server)
        return f"http://127.0.0.1:{server.server_address[1]}"

    yield start
    for server in servers:
        close_later(server)


def test_healthz_answers_200_while_the_loop_is_making_progress(make_worker: Any, serve_health: Any) -> None:
    worker = make_worker()
    worker.run_once()

    status, body = get(f"{serve_health(worker)}/healthz")

    assert (status, body) == (200, '{"status": "ok"}')


def test_healthz_answers_503_once_the_loop_has_stalled(make_worker: Any, serve_health: Any) -> None:
    worker = make_worker(WORKER_STALL_SECONDS="0.02")
    url = serve_health(worker)
    time.sleep(0.05)

    status, body = get(f"{url}/healthz")

    assert (status, body) == (503, '{"status": "stalled"}')


def test_the_health_server_serves_metrics_and_nothing_else(make_worker: Any, serve_health: Any) -> None:
    url = serve_health(make_worker())

    metrics_status, metrics_body = get(f"{url}/metrics")
    other_status, _ = get(f"{url}/anything-else")

    assert metrics_status == 200
    assert "jobs_processed_total" in metrics_body
    assert other_status == 404
