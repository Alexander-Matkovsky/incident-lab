"""The customer's view during a drill: a fixed rate of orders, and an honest count of how they went."""

from __future__ import annotations

import json
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from incidentlab import certs
from incidentlab.lab import load
from incidentlab.lab.load import Load, Result, Stats

FOREVER = float("inf")


class Shop:
    """A stand-in for the order service behind the edge. Says what the test tells it to say."""

    def __init__(self) -> None:
        self.post_status = 202
        self.get_status = 200
        self.delay = 0.0
        self.calls: list[tuple[str, str, Any]] = []
        self._lock = threading.Lock()

    def __call__(self, method: str, path: str, body: bytes) -> tuple[int, Any]:
        with self._lock:
            self.calls.append((method, path, json.loads(body) if body else None))
            number = len(self.calls)
        time.sleep(self.delay)
        if method == "POST":
            return self.post_status, {"id": f"order-{number}", "status": "queued"}
        return self.get_status, {"id": path.rsplit("/", 1)[-1], "status": "done"}

    def posted(self) -> list[Any]:
        return [body for method, _path, body in self.calls if method == "POST"]


@pytest.fixture
def shop() -> Shop:
    return Shop()


@pytest.fixture
def start_load(
    shop: Shop, serve: Callable[..., int], tls_dir: Path, server_tls: Callable[[Path], ssl.SSLContext]
) -> Iterator[Callable[..., Load]]:
    """A Load pointed at the stand-in shop over real TLS, trusted through the lab CA like in a drill."""
    started: list[Load] = []

    def build(**options: Any) -> Load:
        port = serve(shop, tls=server_tls(tls_dir))
        made = Load(f"https://localhost:{port}", str(tls_dir / certs.CA_CERT), **{"rps": 100.0, **options})
        started.append(made)
        made.start()
        return made

    yield build
    for made in started:
        made.stop()


def results(running: Load) -> list[Result]:
    return running.between(0, FOREVER)


# --- the summary ------------------------------------------------------------------------------------


def test_summarise_counts_failed_and_slow_requests_and_takes_the_95th_percentile() -> None:
    answers = [Result(float(n), ok=n not in (3, 7), latency_ms=float(n * 10)) for n in range(1, 21)]

    stats = load.summarise(answers, slow_ms=150.0)

    assert stats == Stats(requests=20, failed=2, slow=5, p95_ms=200.0)
    assert stats.error_ratio == pytest.approx(0.1)


def test_summarise_of_no_requests_has_no_percentile_and_no_error_ratio() -> None:
    stats = load.summarise([], slow_ms=500.0)

    assert stats == Stats(requests=0, failed=0, slow=0, p95_ms=None)
    assert stats.error_ratio is None, "no traffic is not the same as no errors"


def test_one_slow_request_among_few_shows_in_the_95th_percentile() -> None:
    answers = [Result(1.0, True, 20.0), Result(2.0, True, 30.0), Result(3.0, True, 900.0)]

    assert load.summarise(answers, slow_ms=500.0).p95_ms == 900.0


# --- against a service ------------------------------------------------------------------------------


def test_a_healthy_service_gets_orders_written_and_read_back_and_nothing_counts_as_failed(
    start_load: Any, shop: Shop, eventually: Any
) -> None:
    running = start_load()

    eventually(lambda: len(results(running)) >= 6)
    running.stop()

    stats = running.stats(0, FOREVER)
    methods = {method for method, _path, _body in shop.calls}
    assert stats.failed == 0 and stats.requests >= 6
    assert methods == {"POST", "GET"}, "it writes orders and reads them back"
    assert all(body == load.ORDER for body in shop.posted())
    assert all(path.startswith("/orders/order-") for method, path, _body in shop.calls if method == "GET")


def test_every_order_the_service_accepted_is_remembered_by_its_id(start_load: Any, shop: Shop, eventually: Any) -> None:
    running = start_load()

    eventually(lambda: len(running.accepted()) >= 3)
    running.stop()

    accepted = running.accepted()
    assert len(accepted) == len(set(accepted)) == len(shop.posted())
    assert all(order_id.startswith("order-") for order_id in accepted)


def test_a_server_error_counts_as_a_failed_request_and_no_order_as_accepted(
    start_load: Any, shop: Shop, eventually: Any
) -> None:
    shop.post_status = 503
    running = start_load()

    eventually(lambda: len(results(running)) >= 4)
    running.stop()

    stats = running.stats(0, FOREVER)
    assert stats.failed == stats.requests
    assert stats.error_ratio == 1.0
    assert running.accepted() == []


def test_a_valid_order_that_is_rejected_counts_as_failed_because_the_fault_is_the_services(
    start_load: Any, shop: Shop, eventually: Any
) -> None:
    shop.post_status = 422
    running = start_load()

    eventually(lambda: len(results(running)) >= 4)
    running.stop()

    assert running.stats(0, FOREVER).error_ratio == 1.0


def test_an_accepted_order_that_cannot_be_read_back_counts_as_failed(
    start_load: Any, shop: Shop, eventually: Any
) -> None:
    shop.get_status = 404
    running = start_load()

    eventually(lambda: len(results(running)) >= 8)
    running.stop()

    reads = sum(1 for method, _path, _body in shop.calls if method == "GET")
    stats = running.stats(0, FOREVER)
    assert reads > 0
    assert stats.failed == reads, "the writes went well, every read did not"


def test_a_service_that_is_not_there_counts_as_failed_requests(tls_dir: Path, eventually: Any) -> None:
    with socket.socket() as placeholder:
        placeholder.bind(("127.0.0.1", 0))
        closed_port = placeholder.getsockname()[1]
    running = Load(f"https://localhost:{closed_port}", str(tls_dir / certs.CA_CERT), rps=100.0)
    running.start()

    try:
        eventually(lambda: len(results(running)) >= 3)
    finally:
        running.stop()

    assert running.stats(0, FOREVER).error_ratio == 1.0


def test_a_certificate_the_customer_cannot_verify_counts_as_failed_requests(
    shop: Shop, serve: Callable[..., int], tls_dir: Path, tmp_path: Path, server_tls: Any, eventually: Any
) -> None:
    other_ca = tmp_path / "other-ca"
    other_ca.mkdir()
    certs.create_ca(other_ca, time.time())
    port = serve(shop, tls=server_tls(tls_dir))
    running = Load(f"https://localhost:{port}", str(other_ca / certs.CA_CERT), rps=100.0)
    running.start()

    try:
        eventually(lambda: len(results(running)) >= 3)
    finally:
        running.stop()

    assert running.stats(0, FOREVER).error_ratio == 1.0
    assert shop.calls == [], "no request got past the handshake"


def test_requests_keep_their_pace_when_the_service_stops_answering_and_the_unsent_ones_count_as_failed(
    start_load: Any, shop: Shop, eventually: Any
) -> None:
    shop.delay = 0.4
    running = start_load(max_in_flight=2)

    eventually(lambda: len(results(running)) >= 10)
    running.stop()

    turned_away = [result for result in results(running) if not result.ok and result.latency_ms == 0.0]
    assert len(shop.calls) <= 4, "only two can be in flight at a time"
    assert len(turned_away) >= 8, "a load generator that waits would hide the outage it should measure"


def test_slow_answers_are_counted_against_the_latency_threshold(start_load: Any, shop: Shop, eventually: Any) -> None:
    shop.delay = 0.06
    running = start_load(rps=40.0, slow_ms=50.0)

    eventually(lambda: len(results(running)) >= 4)
    running.stop()

    stats = running.stats(0, FOREVER)
    assert stats.failed == 0
    assert stats.slow == stats.requests
    assert stats.p95_ms is not None and stats.p95_ms >= 60.0


def test_stats_only_look_at_the_window_they_are_asked_about(start_load: Any, shop: Shop, eventually: Any) -> None:
    settle = 0.1  # longer than any request here takes, so no answer straddles the change
    running = start_load()
    eventually(lambda: len(results(running)) >= 3)
    turned_bad = time.time()
    shop.post_status = shop.get_status = 500
    eventually(lambda: len(running.between(turned_bad + settle, FOREVER)) >= 3)
    running.stop()

    before = running.stats(0, turned_bad)
    after = running.stats(turned_bad + settle, FOREVER)

    assert before.requests >= 3 and before.failed == 0
    assert after.requests >= 3 and after.failed == after.requests
    assert running.stats(turned_bad + 3600, FOREVER) == Stats(0, 0, 0, None)


def test_order_sends_one_specific_order_outside_the_stream_and_remembers_it_when_accepted(
    start_load: Any, shop: Shop
) -> None:
    running = start_load(rps=0.5)
    poison = [{"sku": "POISON", "quantity": 1, "unit_price_cents": 1}]

    response = running.order(poison)
    running.stop()

    assert response.status_code == 202
    assert {"customer": "drill", "items": poison} in shop.posted()
    assert response.json()["id"] in running.accepted()


def test_order_hands_back_a_refusal_without_remembering_an_order(start_load: Any, shop: Shop) -> None:
    shop.post_status = 503
    running = start_load(rps=0.5)

    response = running.order([])
    running.stop()

    assert response.status_code == 503
    assert running.accepted() == []
