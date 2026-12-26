"""The edge: weighted routing, the proxy as the customer sees it, and certificate renewal."""

from __future__ import annotations

import logging
import os
import random
import re
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from opentelemetry.sdk.trace import TracerProvider
from starlette.testclient import TestClient

from incidentlab import certs, config, edge
from incidentlab.platform import monitor

UPSTREAMS = {"a": "http://a.internal:8001", "b": "http://b.internal:8002"}
HOUR = 3600.0


# --- routing ----------------------------------------------------------------------------------------


def test_routing_sends_everything_to_the_first_upstream_by_default() -> None:
    routing = edge.Routing(dict(UPSTREAMS))

    assert routing.weights == {"a": 100, "b": 0}
    assert {routing.pick() for _ in range(50)} == {"a"}


def test_routing_needs_at_least_one_upstream() -> None:
    with pytest.raises(ValueError, match="at least one upstream"):
        edge.Routing({})


def test_set_weights_gives_an_upstream_that_is_not_mentioned_no_traffic() -> None:
    routing = edge.Routing(dict(UPSTREAMS))

    routing.set_weights({"b": 100})

    assert routing.weights == {"a": 0, "b": 100}
    assert {routing.pick() for _ in range(50)} == {"b"}


def test_set_weights_is_published_as_a_gauge_per_upstream(metric: Callable[..., float]) -> None:
    routing = edge.Routing(dict(UPSTREAMS))

    routing.set_weights({"a": 80, "b": 20})

    assert metric("edge_upstream_weight", upstream="a") == 80
    assert metric("edge_upstream_weight", upstream="b") == 20


@pytest.mark.parametrize(
    ("weights", "message"),
    [
        ({"c": 100}, "unknown upstream"),
        ({"a": -1, "b": 100}, "whole numbers"),
        ({"a": 50.5, "b": 49.5}, "whole numbers"),
        ({"a": "100"}, "whole numbers"),
        ({"a": 0, "b": 0}, "above zero"),
        ({}, "above zero"),
    ],
    ids=["unknown name", "negative", "fraction", "text", "all zero", "empty"],
)
def test_set_weights_refuses_a_split_that_makes_no_sense_and_keeps_the_old_one(
    weights: dict[str, Any], message: str
) -> None:
    routing = edge.Routing(dict(UPSTREAMS), {"a": 70, "b": 30})

    with pytest.raises(ValueError, match=message):
        routing.set_weights(weights)

    assert routing.weights == {"a": 70, "b": 30}


def test_pick_splits_traffic_in_proportion_to_the_weights() -> None:
    routing = edge.Routing(dict(UPSTREAMS), {"a": 80, "b": 20})
    rng = random.Random(7)

    picks = [routing.pick(rng) for _ in range(2000)]

    assert picks.count("b") / len(picks) == pytest.approx(0.20, abs=0.03)


def test_the_split_is_written_down_so_a_restarted_edge_keeps_sending_traffic_to_the_live_slot(tmp_path: Path) -> None:
    saved = tmp_path / config.EDGE_WEIGHTS_FILE
    before_restart = edge.Routing(dict(UPSTREAMS), {"a": 100, "b": 0}, saved=saved)
    before_restart.set_weights({"a": 0, "b": 100})

    after_restart = edge.Routing(dict(UPSTREAMS), {"a": 100, "b": 0}, saved=saved)

    assert after_restart.weights == {"a": 0, "b": 100}
    assert [path.name for path in tmp_path.iterdir()] == [config.EDGE_WEIGHTS_FILE], "no scratch file is left"


def test_an_edge_that_never_saved_a_split_starts_with_its_configured_weights(tmp_path: Path) -> None:
    routing = edge.Routing(dict(UPSTREAMS), {"a": 30, "b": 70}, saved=tmp_path / config.EDGE_WEIGHTS_FILE)

    assert routing.weights == {"a": 30, "b": 70}


@pytest.mark.parametrize(
    "content",
    ["{half a file", '["a", "b"]', '{"a": 0, "c": 100}'],
    ids=["not json", "not a mapping", "names another upstream"],
)
def test_a_saved_split_that_cannot_be_trusted_is_ignored_with_a_warning(
    tmp_path: Path, content: str, caplog: pytest.LogCaptureFixture
) -> None:
    saved = tmp_path / config.EDGE_WEIGHTS_FILE
    saved.write_text(content)

    with caplog.at_level(logging.WARNING, logger="edge"):
        routing = edge.Routing(dict(UPSTREAMS), {"a": 100, "b": 0}, saved=saved)

    assert routing.weights == {"a": 100, "b": 0}
    assert "ignoring the saved traffic split" in caplog.text


# --- the proxy --------------------------------------------------------------------------------------


class Upstream:
    """Plays the API processes behind the edge. Records what reached them."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.attempts = 0
        self.answer: Callable[[httpx.Request], httpx.Response] = lambda _request: httpx.Response(200, json={})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.attempts += 1
        response = self.answer(request)
        self.requests.append(request)
        return response


class Edge:
    def __init__(self, routing: edge.Routing, upstream: Upstream) -> None:
        client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        public, admin = edge.create_apps(routing, client, TracerProvider().get_tracer("edge"))
        self.routing = routing
        self.upstream = upstream
        self.public = TestClient(public)
        self.admin = TestClient(admin)


@pytest.fixture
def lab_edge() -> Iterator[Edge]:
    built = Edge(edge.Routing(dict(UPSTREAMS)), Upstream())
    yield built
    built.public.close()
    built.admin.close()


def refuse_connection(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused", request=request)


def test_the_proxy_forwards_method_path_query_and_body_to_the_live_upstream(lab_edge: Edge) -> None:
    lab_edge.upstream.answer = lambda _request: httpx.Response(202, json={"id": "o-1", "status": "queued"})

    response = lab_edge.public.post("/orders?source=test", json={"customer": "ada"})

    (forwarded,) = lab_edge.upstream.requests
    assert (response.status_code, response.json()) == (202, {"id": "o-1", "status": "queued"})
    assert forwarded.method == "POST"
    assert str(forwarded.url) == "http://a.internal:8001/orders?source=test"
    assert forwarded.content == b'{"customer":"ada"}'


@pytest.mark.parametrize("status", [404, 422, 500, 503])
def test_the_proxy_passes_the_upstream_status_through_unchanged(lab_edge: Edge, status: int) -> None:
    lab_edge.upstream.answer = lambda _request: httpx.Response(status, json={"detail": "from the api"})

    response = lab_edge.public.get("/orders/unknown")

    assert response.status_code == status
    assert response.json() == {"detail": "from the api"}


def test_the_proxy_keeps_end_to_end_headers_and_drops_per_connection_ones(lab_edge: Edge) -> None:
    lab_edge.upstream.answer = lambda _request: httpx.Response(
        503, json={}, headers={"Retry-After": "1", "Connection": "close", "Keep-Alive": "timeout=5"}
    )

    response = lab_edge.public.post("/orders", json={}, headers={"X-Request-Id": "r-1", "Keep-Alive": "timeout=9"})

    (forwarded,) = lab_edge.upstream.requests
    assert forwarded.headers["x-request-id"] == "r-1"
    assert forwarded.headers["host"] == "a.internal:8001", "the upstream sees its own name, not the edge's"
    assert "keep-alive" not in forwarded.headers
    assert response.headers["retry-after"] == "1"
    assert "keep-alive" not in response.headers


def test_the_proxy_tells_the_upstream_who_called_and_which_trace_this_is(lab_edge: Edge) -> None:
    lab_edge.public.get("/orders/o-1")

    (forwarded,) = lab_edge.upstream.requests
    version, trace_id, span_id, _flags = forwarded.headers["traceparent"].split("-")
    assert forwarded.headers["x-forwarded-for"] == "testclient"
    assert (version, len(trace_id), len(span_id)) == ("00", 32, 16)


def test_traffic_follows_the_weights(lab_edge: Edge) -> None:
    lab_edge.routing.set_weights({"a": 0, "b": 100})

    for _ in range(5):
        lab_edge.public.get("/orders/o-1")

    assert {request.url.host for request in lab_edge.upstream.requests} == {"b.internal"}


def test_every_answer_is_counted_at_the_edge_with_upstream_method_code_and_class(
    lab_edge: Edge, metric: Callable[..., float]
) -> None:
    failed = {"upstream": "a", "method": "POST", "code": "503", "code_class": "5xx"}
    before = metric("edge_requests_total", **failed)
    timed_before = metric("edge_request_duration_seconds_count", upstream="a")
    lab_edge.upstream.answer = lambda _request: httpx.Response(503, json={})

    lab_edge.public.post("/orders", json={})
    lab_edge.public.post("/orders", json={})

    assert metric("edge_requests_total", **failed) - before == 2
    assert metric("edge_request_duration_seconds_count", upstream="a") - timed_before == 2


def test_a_refused_connection_is_tried_again_so_a_restarting_upstream_costs_no_request(
    lab_edge: Edge, metric: Callable[..., float], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(edge, "RETRY_PAUSE_SECONDS", 0.0)
    retries_before = metric("edge_upstream_retries_total", upstream="a")

    def refuse_twice_then_accept(request: httpx.Request) -> httpx.Response:
        if lab_edge.upstream.attempts <= 2:
            return refuse_connection(request)
        return httpx.Response(202, json={"id": "o-1"})

    lab_edge.upstream.answer = refuse_twice_then_accept

    response = lab_edge.public.post("/orders", json={"customer": "ada"})

    assert response.status_code == 202
    assert metric("edge_upstream_retries_total", upstream="a") - retries_before == 2
    assert len(lab_edge.upstream.requests) == 1, "the order reached the upstream exactly once"


def test_an_upstream_that_stays_unreachable_past_the_retry_budget_gives_502(
    lab_edge: Edge, metric: Callable[..., float], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(edge, "RETRY_BUDGET_SECONDS", 0.05)
    monkeypatch.setattr(edge, "RETRY_PAUSE_SECONDS", 0.01)
    labels = {"upstream": "a", "method": "POST", "code": "502", "code_class": "5xx"}
    before = metric("edge_requests_total", **labels)
    lab_edge.upstream.answer = refuse_connection

    response = lab_edge.public.post("/orders", json={})

    assert response.status_code == 502
    assert response.json() == {"detail": "upstream unreachable"}
    assert lab_edge.upstream.attempts > 1, "it kept trying for the length of the budget"
    assert metric("edge_requests_total", **labels) - before == 1, "the customer saw a server error, so it counts"


def test_an_upstream_that_does_not_answer_in_time_gives_504_without_a_second_try(lab_edge: Edge) -> None:
    def too_slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    lab_edge.upstream.answer = too_slow

    response = lab_edge.public.post("/orders", json={})

    assert response.status_code == 504
    assert lab_edge.upstream.attempts == 1, "the request may have been carried out, so a POST is not repeated"


def test_an_upstream_that_dies_mid_request_gives_502_and_the_write_is_not_sent_twice(
    lab_edge: Edge, metric: Callable[..., float]
) -> None:
    labels = {"upstream": "a", "method": "POST", "code": "502", "code_class": "5xx"}
    before = metric("edge_requests_total", **labels)
    retries_before = metric("edge_upstream_retries_total", upstream="a")

    def killed_while_answering(request: httpx.Request) -> httpx.Response:
        raise httpx.RemoteProtocolError("server disconnected without sending a response", request=request)

    lab_edge.upstream.answer = killed_while_answering

    response = lab_edge.public.post("/orders", json={})

    assert response.status_code == 502
    assert response.json() == {"detail": "upstream closed the connection"}
    assert lab_edge.upstream.attempts == 1, "the order may already be stored, so it must not be sent again"
    assert metric("edge_upstream_retries_total", upstream="a") == retries_before
    assert metric("edge_requests_total", **labels) - before == 1


# --- the admin port ---------------------------------------------------------------------------------


def test_admin_healthz_answers_ok(lab_edge: Edge) -> None:
    response = lab_edge.admin.get("/healthz")

    assert (response.status_code, response.json()) == (200, {"status": "ok"})


def test_admin_metrics_serves_the_edge_series(lab_edge: Edge) -> None:
    lab_edge.public.get("/orders/o-1")

    text = lab_edge.admin.get("/metrics").text

    assert 'edge_upstream_weight{upstream="a"} 100.0' in text
    assert "edge_requests_total{" in text


def test_get_weights_shows_the_upstreams_and_the_current_split(lab_edge: Edge) -> None:
    response = lab_edge.admin.get("/weights")

    assert response.json() == {"upstreams": UPSTREAMS, "weights": {"a": 100, "b": 0}}


def test_put_weights_changes_where_the_next_request_goes(lab_edge: Edge) -> None:
    response = lab_edge.admin.put("/weights", json={"a": 0, "b": 100})
    lab_edge.public.get("/orders/o-1")

    assert (response.status_code, response.json()) == (200, {"weights": {"a": 0, "b": 100}})
    assert lab_edge.upstream.requests[-1].url.host == "b.internal"


@pytest.mark.parametrize(
    "body",
    ['{"c": 100}', '{"a": 0, "b": 0}', '{"a": "lots"}', '["a", "b"]', "not json"],
    ids=["unknown upstream", "all zero", "text weight", "a list", "not json"],
)
def test_put_weights_answers_400_and_keeps_the_split_when_the_body_is_wrong(lab_edge: Edge, body: str) -> None:
    response = lab_edge.admin.put("/weights", content=body, headers={"Content-Type": "application/json"})

    assert response.status_code == 400
    assert response.json()["detail"]
    assert lab_edge.routing.weights == {"a": 100, "b": 0}


# --- certificate renewal ----------------------------------------------------------------------------


class RecordingContext:
    """Stands in for the TLS context of the running server: remembers every certificate it was told to load."""

    def __init__(self) -> None:
        self.loaded: list[str] = []

    def load_cert_chain(self, path: str) -> None:
        self.loaded.append(path)


def make_renewer(tls_dir: Path) -> tuple[edge.Renewer, RecordingContext]:
    context = RecordingContext()
    return edge.Renewer(tls_dir, context, valid_for=HOUR), context  # type: ignore[arg-type]


def touch_later(path: Path) -> None:
    """Move the modification time forward, as a new file from another process would have."""
    stamp = path.stat().st_mtime + 10
    os.utime(path, (stamp, stamp))


def test_check_leaves_a_fresh_unchanged_certificate_alone(tls_dir: Path, emitted: Any) -> None:
    renewer, context = make_renewer(tls_dir)
    before = (tls_dir / certs.EDGE_PEM).read_bytes()

    renewer.check(time.time())

    assert context.loaded == []
    assert (tls_dir / certs.EDGE_PEM).read_bytes() == before
    assert emitted() == []


def test_check_reloads_a_certificate_that_was_replaced_on_disk(tls_dir: Path, emitted: Any) -> None:
    renewer, context = make_renewer(tls_dir)
    certs.issue(tls_dir, time.time(), valid_for=HOUR)
    touch_later(tls_dir / certs.EDGE_PEM)

    renewer.check(time.time())
    renewer.check(time.time())

    assert context.loaded == [str(tls_dir / certs.EDGE_PEM)], "loaded once, not on every pass"
    assert emitted() == [], "somebody else renewed it, so there is nothing to report"


def test_check_renews_a_certificate_that_is_due_and_reports_it(tls_dir: Path, emitted: Any) -> None:
    now = time.time()
    certs.issue(tls_dir, now, valid_for=45.0, already_used=HOUR)
    renewer, context = make_renewer(tls_dir)

    renewer.check(now)

    renewed = certs.read(tls_dir / certs.EDGE_PEM)
    (event,) = emitted()
    assert renewed.due_for_renewal(now) is False
    assert renewed.remaining(now) == pytest.approx(HOUR, abs=1.0)
    assert context.loaded == [str(tls_dir / certs.EDGE_PEM)]
    assert (event["source"], event["kind"], event["role"]) == ("edge", "renewed", "recover")


def test_a_failing_renewal_is_counted_on_every_pass_but_reported_once(
    tls_dir: Path, emitted: Any, metric: Callable[..., float]
) -> None:
    now = time.time()
    certs.issue(tls_dir, now, valid_for=45.0, already_used=HOUR)
    aged = (tls_dir / certs.EDGE_PEM).read_bytes()
    renewer, _context = make_renewer(tls_dir)
    os.chmod(tls_dir / certs.CA_KEY, 0)
    failures_before = metric("edge_cert_renewal_failures_total")

    for second in range(3):
        renewer.check(now + second)

    (event,) = emitted()
    assert metric("edge_cert_renewal_failures_total") - failures_before == 3
    assert (event["kind"], event["role"]) == ("renewal-failed", "symptom")
    seconds_left = re.search(r"(\d+) s of validity left", event["text"])
    assert seconds_left is not None and 43 <= int(seconds_left.group(1)) <= 45
    assert certs.CA_KEY in event["text"]
    assert str(tls_dir) not in event["text"], "events are published, so no absolute path may appear in them"
    assert (tls_dir / certs.EDGE_PEM).read_bytes() == aged, "the old certificate stays in place"


def test_renewal_recovers_by_itself_once_the_ca_key_is_readable_again(tls_dir: Path, emitted: Any) -> None:
    now = time.time()
    certs.issue(tls_dir, now, valid_for=45.0, already_used=HOUR)
    renewer, _context = make_renewer(tls_dir)
    os.chmod(tls_dir / certs.CA_KEY, 0)
    renewer.check(now)
    failing_meanwhile = renewer.failing

    os.chmod(tls_dir / certs.CA_KEY, 0o600)
    renewer.check(now + 1)

    assert failing_meanwhile is True
    assert renewer.failing is False
    assert [event["kind"] for event in emitted()] == ["renewal-failed", "renewed"]
    assert certs.read(tls_dir / certs.EDGE_PEM).due_for_renewal(now + 1) is False


def test_new_handshakes_get_the_renewed_certificate_without_a_restart(
    tls_dir: Path, serve: Callable[..., int], server_tls: Any, healthz_route: Any
) -> None:
    context = server_tls(tls_dir)
    port = serve(healthz_route, tls=context)
    ca = str(tls_dir / certs.CA_CERT)
    renewer = edge.Renewer(tls_dir, context, valid_for=2 * HOUR)
    now = time.time()
    certs.issue(tls_dir, now, valid_for=45.0, already_used=HOUR)
    before = monitor.probe_edge("localhost", port, ca)

    renewer.check(now)

    after = monitor.probe_edge("localhost", port, ca)
    assert before.cert_seconds_remaining == pytest.approx(HOUR, abs=5.0), "still the certificate loaded at start"
    assert after.success is True
    assert after.cert_seconds_remaining == pytest.approx(2 * HOUR, abs=5.0), "the same listener, the new certificate"


def test_reason_names_the_file_without_its_directory() -> None:
    denied = PermissionError(13, "Permission denied", "/Users/someone/lab/tls/ca.key")

    assert edge._reason(denied) == "Permission denied: ca.key"
    assert edge._reason(ValueError("could not deserialize key data")) == "could not deserialize key data"
    assert edge._reason(RuntimeError()) == "RuntimeError"


def test_a_boolean_is_not_accepted_as_a_traffic_weight() -> None:
    routing = edge.Routing({"a": "http://a", "b": "http://b"})

    with pytest.raises(ValueError, match="whole numbers"):
        routing.set_weights({"a": True, "b": 0})

    assert routing.weights == {"a": 100, "b": 0}
