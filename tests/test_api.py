"""The orders API over HTTP, against a real SQLite store."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from incidentlab import api, faults
from incidentlab.store import Store

ORDER = {"customer": "ada", "items": [{"sku": "WIDGET", "quantity": 2, "unit_price_cents": 1250}]}


@pytest.fixture
def client(store: Store, make_settings: Callable[..., Any]) -> Iterator[TestClient]:
    with TestClient(api.create_app(make_settings(), store)) as test_client:
        yield test_client


def test_post_accepts_the_order_and_queues_exactly_one_job(client: TestClient, store: Store) -> None:
    response = client.post("/orders", json=ORDER)

    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "queued"
    job = store.claim(now=float("inf"), lease_seconds=1).job
    assert job is not None
    assert job.order_id == body["id"]
    assert job.items == ORDER["items"]


def test_the_job_carries_the_trace_of_the_request_that_created_it(client: TestClient, store: Store) -> None:
    trace_id = "0af7651916cd43dd8448eb211c80319c"

    client.post("/orders", json=ORDER, headers={"traceparent": f"00-{trace_id}-b7ad6b7169203331-01"})

    job = store.claim(now=float("inf"), lease_seconds=1).job
    assert job is not None and job.traceparent is not None
    assert job.traceparent.split("-")[1] == trace_id


def test_get_reads_back_an_accepted_order(client: TestClient) -> None:
    order_id = client.post("/orders", json=ORDER).json()["id"]

    response = client.get(f"/orders/{order_id}")

    assert response.status_code == 200
    assert response.json()["customer"] == "ada"
    assert response.json()["status"] == "queued"


def test_get_answers_404_for_an_unknown_order(client: TestClient) -> None:
    response = client.get("/orders/no-such-order")

    assert response.status_code == 404
    assert response.json() == {"detail": "order not found"}


@pytest.mark.parametrize(
    "body",
    [
        {"customer": "ada", "items": []},
        {"customer": "", "items": ORDER["items"]},
        {"customer": "ada", "items": [{"sku": "WIDGET", "quantity": 0, "unit_price_cents": 1}]},
        {"customer": "ada", "items": [{"sku": "WIDGET", "quantity": 1, "unit_price_cents": -1}]},
        {"customer": "ada"},
    ],
    ids=["no items", "empty customer", "zero quantity", "negative price", "items missing"],
)
def test_post_rejects_a_malformed_order_and_queues_nothing(
    client: TestClient, store: Store, body: dict[str, Any]
) -> None:
    response = client.post("/orders", json=body)

    assert response.status_code == 422
    assert store.order_counts() == {}


def test_healthz_reports_the_version_without_touching_the_database(
    client: TestClient, write_lock: Any, make_settings: Callable[..., Any]
) -> None:
    with write_lock():
        response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": make_settings().version}


def test_readyz_says_ready_when_the_database_answers(client: TestClient) -> None:
    response = client.get("/readyz")

    assert (response.status_code, response.json()) == (200, {"status": "ready"})


def test_readyz_answers_503_when_the_database_cannot_be_opened(
    make_settings: Callable[..., Any], tmp_path: Any
) -> None:
    unreachable = Store(f"sqlite:///{tmp_path / 'missing-directory' / 'lab.db'}", timeout_ms=50)

    with TestClient(api.create_app(make_settings(), unreachable)) as client:
        response = client.get("/readyz")

    assert response.status_code == 503


def test_a_write_under_a_database_lock_answers_503_with_retry_after(
    client: TestClient, write_lock: Any, metric: Callable[..., float]
) -> None:
    errors_before = metric("db_errors_total", op="request")

    with write_lock():
        response = client.post("/orders", json=ORDER)

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "1"
    assert response.json() == {"detail": "database unavailable"}
    assert metric("db_errors_total", op="request") - errors_before == 1


def test_reads_still_work_while_the_database_is_locked_for_writes(client: TestClient, write_lock: Any) -> None:
    order_id = client.post("/orders", json=ORDER).json()["id"]

    with write_lock():
        response = client.get(f"/orders/{order_id}")

    assert response.status_code == 200


def test_the_error_burst_fault_turns_a_write_into_a_500_and_the_api_keeps_serving(
    store: Store,
    make_settings: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The fault fails a share of writes at random. A share of 1 makes the one request under test fail for sure.
    monkeypatch.setattr(faults, "ERROR_BURST_SHARE", 1.0)
    broken = api.create_app(make_settings(LAB_FAULTS=faults.ERROR_BURST), store)

    with TestClient(broken) as client, caplog.at_level(logging.ERROR, logger="api"):
        failed = client.post("/orders", json=ORDER)
        alive = client.get("/healthz")

    assert failed.status_code == 500
    assert failed.json() == {"detail": "internal error"}
    assert alive.status_code == 200
    assert store.order_counts() == {}, "a failed write must not leave an order behind"
    assert "unhandled error" in caplog.text


def test_without_the_fault_switched_on_no_write_fails(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(faults, "ERROR_BURST_SHARE", 1.0)

    response = client.post("/orders", json=ORDER)

    assert response.status_code == 202


def test_every_request_is_counted_by_method_route_and_code(client: TestClient, metric: Callable[..., float]) -> None:
    accepted = {"method": "POST", "route": "/orders", "code": "202"}
    missing = {"method": "GET", "route": "/orders/{order_id}", "code": "404"}
    before = (metric("http_requests_total", **accepted), metric("http_requests_total", **missing))
    timed_before = metric("http_request_duration_seconds_count", route="/orders")

    client.post("/orders", json=ORDER)
    client.get("/orders/one")
    client.get("/orders/two")

    assert metric("http_requests_total", **accepted) - before[0] == 1
    assert metric("http_requests_total", **missing) - before[1] == 2
    assert metric("http_request_duration_seconds_count", route="/orders") - timed_before == 1


def test_unknown_paths_share_one_route_label(client: TestClient, metric: Callable[..., float]) -> None:
    labels = {"method": "GET", "route": "unmatched", "code": "404"}
    before = metric("http_requests_total", **labels)

    client.get("/wp-login.php")
    client.get("/.env")

    assert metric("http_requests_total", **labels) - before == 2


def test_metrics_reports_queue_depth_and_the_age_of_the_oldest_job(client: TestClient, store: Store) -> None:
    store.create_order("old", [], now=0.0)
    store.create_order("claimed", [], now=0.0)
    store.claim(now=float("inf"), lease_seconds=1)

    text = client.get("/metrics").text

    assert 'queue_depth{status="queued"} 1.0' in text
    assert 'queue_depth{status="running"} 1.0' in text
    assert 'queue_depth{status="dead"} 0.0' in text
    age_line = next(line for line in text.splitlines() if line.startswith("queue_oldest_age_seconds "))
    assert float(age_line.split()[1]) > 1_000_000, "the job enqueued at epoch 0 is the oldest one waiting"


def test_metrics_names_the_version_and_the_faults_of_the_process(
    store: Store, make_settings: Callable[..., Any]
) -> None:
    settings = make_settings(APP_VERSION="9.9.9", LAB_FAULTS="leak,error-burst")

    with TestClient(api.create_app(settings, store)) as client:
        text = client.get("/metrics").text

    assert 'app_info{faults="error-burst,leak",version="9.9.9"} 1.0' in text


def test_a_scrape_still_succeeds_when_the_queue_cannot_be_read(
    make_settings: Callable[..., Any], tmp_path: Any, metric: Callable[..., float]
) -> None:
    unreachable = Store(f"sqlite:///{tmp_path / 'missing-directory' / 'lab.db'}", timeout_ms=50)
    before = metric("db_errors_total", op="queue_stats")

    with TestClient(api.create_app(make_settings(), unreachable)) as client:
        response = client.get("/metrics")

    assert response.status_code == 200
    assert "http_requests_total" in response.text
    assert metric("db_errors_total", op="queue_stats") - before == 1
