"""The lab's Prometheus and Alertmanager: samples, burn rates, holds, and the probe from outside."""

from __future__ import annotations

import json
import socket
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from incidentlab import certs
from incidentlab.platform import monitor, slo
from incidentlab.platform.monitor import AlertBook, Monitor, ProbeResult, Samples

# One hour lasts 60 s here and five minutes last 5 s, as in the lab.
LONG_WINDOW_S, SHORT_WINDOW_S, BURN = 60, 5, 10
QUEUE_HOLD_S, QUEUE_LIMIT_S = 2, 5
CERT_HOLD_S, CERT_LIMIT_S = 1, 25
DOCUMENT: dict[str, Any] = {
    "time_compression": 60,
    "slos": [
        {
            "name": "availability",
            "description": "Requests answered without a server error.",
            "objective": 0.99,
            "total": "edge_requests_total",
            "bad": 'edge_requests_total{code_class="5xx"}',
            "runbook": "docs/runbooks/database-lock.md",
        }
    ],
    "burn_alerts": [{"suffix": "FastBurn", "severity": "page", "burn": BURN, "long": "1h", "short": "5m"}],
    "alerts": [
        {
            "name": "QueueStalled",
            "severity": "page",
            "protects": "availability",
            "summary": "No job is being started.",
            "metric": "queue_oldest_age_seconds",
            "op": ">",
            "value": 300,
            "lab_value": QUEUE_LIMIT_S,
            "for": "2m",
            "runbook": "docs/runbooks/stuck-queue.md",
        },
        {
            "name": "CertExpiringSoon",
            "severity": "page",
            "protects": "availability",
            "summary": "The certificate is close to expiry.",
            "metric": "probe_cert_seconds_remaining",
            "op": "<",
            "value": 1209600,
            "lab_value": CERT_LIMIT_S,
            "for": "1m",
            "runbook": "docs/runbooks/expiring-certificate.md",
        },
    ],
    "notifications": [
        {
            "name": "CanaryAnalysisFailed",
            "severity": "ticket",
            "protects": "availability",
            "summary": "A canary was rolled back.",
            "runbook": "docs/runbooks/bad-release.md",
        }
    ],
}
REQUESTS = slo.Selector.parse("edge_requests_total")
ERRORS = slo.Selector.parse('edge_requests_total{code_class="5xx"}')


@pytest.fixture
def spec() -> slo.Spec:
    return slo.parse(DOCUMENT)


class FakeTargets:
    """Plays the /metrics pages of the lab's processes. The test moves the counters."""

    def __init__(self) -> None:
        self.ok = 0
        self.failed = 0
        self.queue_age: float | None = None
        self.down = False
        self.scraped: list[str] = []

    def traffic(self, ok: int = 0, failed: int = 0) -> None:
        self.ok += ok
        self.failed += failed

    def restart(self) -> None:
        self.ok = self.failed = 0

    def __call__(self, url: str) -> str:
        self.scraped.append(url)
        if self.down:
            raise ConnectionRefusedError(url)
        lines = [
            "# TYPE edge_requests_total counter",
            f'edge_requests_total{{upstream="a",code_class="2xx"}} {self.ok}',
        ]
        if self.failed:
            # As with a real counter, the series does not exist before the first error.
            lines.append(f'edge_requests_total{{upstream="a",code_class="5xx"}} {self.failed}')
        lines += ["# TYPE edge_requests_created gauge", 'edge_requests_created{upstream="a",code_class="2xx"} 1.7e9']
        if self.queue_age is not None:
            lines += ["# TYPE queue_oldest_age_seconds gauge", f"queue_oldest_age_seconds {self.queue_age}"]
        return "\n".join(lines) + "\n"


class Lab:
    """A monitor on a fake clock, scraping fake targets once a simulated second."""

    def __init__(self, spec: slo.Spec, clock: Any, probe: Callable[[], ProbeResult] | None = None) -> None:
        self.clock = clock
        self.targets = FakeTargets()
        self.monitor = Monitor(spec, {"edge": "http://edge/metrics"}, probe=probe, scrape=self.targets, clock=clock)

    def second(self, ok: int = 0, failed: int = 0) -> list[dict[str, Any]]:
        self.targets.traffic(ok, failed)
        self.clock.advance(1.0)
        return self.monitor.tick()

    def seconds(self, count: int, ok: int = 0, failed: int = 0) -> list[list[dict[str, Any]]]:
        return [self.second(ok, failed) for _ in range(count)]


@pytest.fixture
def lab(spec: slo.Spec, clock: Any) -> Lab:
    return Lab(spec, clock)


def states(rounds: list[list[dict[str, Any]]]) -> list[tuple[int, str, str]]:
    """(second, alert, state) for every alert event, with seconds counted from 1."""
    return [(index + 1, event["alert"], event["state"]) for index, events in enumerate(rounds) for event in events]


# --- samples ----------------------------------------------------------------------------------------


def test_increase_sums_the_growth_of_every_matching_series_in_the_window() -> None:
    samples = Samples(retention_seconds=300)
    for ts, a_ok, b_ok, a_bad in [(0, 100, 50, 1), (10, 130, 60, 4), (20, 160, 70, 9)]:
        samples.add(ts, "edge_requests_total", {"upstream": "a", "code_class": "2xx"}, a_ok)
        samples.add(ts, "edge_requests_total", {"upstream": "b", "code_class": "2xx"}, b_ok)
        samples.add(ts, "edge_requests_total", {"upstream": "a", "code_class": "5xx"}, a_bad)
        samples.add(ts, "http_requests_total", {"code": "500"}, 1000 * ts)

    assert samples.increase(REQUESTS, window=5, now=20) == 30 + 10 + 5
    assert samples.increase(ERRORS, window=5, now=20) == 5
    assert samples.increase(ERRORS, window=15, now=20) == 3 + 5


def test_increase_treats_a_drop_as_a_restart_from_zero_not_as_negative_traffic() -> None:
    samples = Samples(retention_seconds=300)
    for ts, value in [(0, 100), (1, 110), (2, 5), (3, 15)]:
        samples.add(ts, "edge_requests_total", {}, value)

    assert samples.increase(REQUESTS, window=2.5, now=3) == 10 + 5 + 10


def test_increase_counts_the_first_error_of_a_kind_from_zero() -> None:
    samples = Samples(retention_seconds=300)

    samples.add(10, "edge_requests_total", {"code_class": "5xx"}, 3, born_at=9)

    assert samples.increase(ERRORS, window=5, now=10) == 3


def test_increase_does_not_invent_growth_for_a_series_seen_at_the_very_first_scrape() -> None:
    samples = Samples(retention_seconds=300)

    samples.add(10, "edge_requests_total", {"code_class": "5xx"}, 5000, born_at=None)

    assert samples.increase(ERRORS, window=5, now=10) == 0


def test_increase_is_zero_for_a_metric_nobody_reported() -> None:
    assert Samples(retention_seconds=300).increase(REQUESTS, window=60, now=100) == 0


def test_samples_older_than_the_retention_are_forgotten() -> None:
    samples = Samples(retention_seconds=10)
    for ts in range(0, 101):
        samples.add(ts, "edge_requests_total", {}, ts * 2)

    assert samples.increase(REQUESTS, window=1000, now=100) == pytest.approx(20, abs=2)


def test_latest_returns_the_newest_value_of_each_fresh_series_with_its_labels() -> None:
    samples = Samples(retention_seconds=300)
    selector = slo.Selector.parse("lab_process_memory_utilisation")
    samples.add(8, "lab_process_memory_utilisation", {"process": "api-a"}, 0.3)
    samples.add(9, "lab_process_memory_utilisation", {"process": "api-a"}, 0.4)
    samples.add(9, "lab_process_memory_utilisation", {"process": "api-b"}, 0.9)

    latest = samples.latest(selector, now=10, max_age=3)

    assert sorted(latest, key=lambda entry: entry[1]) == [({"process": "api-a"}, 0.4), ({"process": "api-b"}, 0.9)]


def test_a_gauge_that_was_not_updated_recently_is_missing_not_current() -> None:
    samples = Samples(retention_seconds=300)
    selector = slo.Selector.parse("queue_oldest_age_seconds")
    samples.add(5, "queue_oldest_age_seconds", {}, 42.0)

    assert samples.latest(selector, now=8, max_age=3) == [({}, 42.0)]
    assert samples.latest(selector, now=9, max_age=3) == []
    assert samples.snapshot(now=8, max_age=3) == [{"name": "queue_oldest_age_seconds", "labels": {}, "value": 42.0}]
    assert samples.snapshot(now=9, max_age=3) == []


# --- alert states -----------------------------------------------------------------------------------


def test_an_alert_fires_once_its_condition_has_held_for_the_whole_hold_and_only_once() -> None:
    book = AlertBook()

    changes = [book.update("QueueStalled", True, now, hold=2, detail={}) for now in (0, 1, 2, 3)]

    assert changes == [None, None, "firing", None]


def test_a_condition_that_clears_before_the_hold_never_fires_and_the_hold_starts_over() -> None:
    book = AlertBook()
    evaluations = [(0, True), (1, True), (1.5, False), (2, True), (3, True), (4, True)]

    changes = [book.update("QueueStalled", condition, now, hold=2, detail={}) for now, condition in evaluations]

    assert changes == [None, None, None, None, None, "firing"]


def test_a_firing_alert_resolves_when_its_condition_clears_and_says_so_once() -> None:
    book = AlertBook()
    book.update("QueueStalled", True, now=0, hold=0, detail={})

    changes = [book.update("QueueStalled", False, now, hold=0, detail={}) for now in (1, 2)]

    assert changes == ["resolved", None]
    assert book.firing() == []


def test_an_alert_without_a_hold_fires_at_once() -> None:
    assert AlertBook().update("AvailabilityFastBurn", True, now=0, hold=0, detail={}) == "firing"


def test_firing_lists_only_firing_alerts_with_when_and_why() -> None:
    book = AlertBook()
    book.update("QueueStalled", True, now=7, hold=0, detail={"severity": "page"})
    book.update("CertExpiringSoon", True, now=7, hold=60, detail={"severity": "page"})
    book.update("AvailabilityFastBurn", True, now=9, hold=0, detail={"severity": "page", "protects": "availability"})

    assert book.firing() == [
        {"alert": "AvailabilityFastBurn", "since": 9, "severity": "page", "protects": "availability"},
        {"alert": "QueueStalled", "since": 7, "severity": "page"},
    ]


# --- the evaluation round ---------------------------------------------------------------------------


def test_steady_healthy_traffic_raises_no_alert(lab: Lab) -> None:
    rounds = lab.seconds(LONG_WINDOW_S + 30, ok=20)

    assert states(rounds) == []
    assert lab.monitor.view()["burn"]["availability"] == {"1h": 0.0, "5m": 0.0}


def test_a_burst_of_server_errors_fires_the_fast_burn_alert_and_it_resolves_after_recovery(
    lab: Lab, emitted: Any, metric: Callable[..., float]
) -> None:
    lab.seconds(LONG_WINDOW_S + 10, ok=20)

    outage = lab.seconds(12, failed=20)
    gauge_during = metric("alert_firing", alertname="AvailabilityFastBurn")
    recovery = lab.seconds(12, ok=20)

    assert len(states(outage)) == 1 and len(states(recovery)) == 1
    fired_after, alert, state = states(outage)[0]
    assert (alert, state) == ("AvailabilityFastBurn", "firing")
    # All requests fail: the long window crosses 10 times the 1% budget once a tenth of its requests are errors.
    assert 5 <= fired_after <= 8
    assert states(recovery)[0][1:] == ("AvailabilityFastBurn", "resolved")
    assert states(recovery)[0][0] <= SHORT_WINDOW_S + 2, "the short window is what lets the alert clear quickly"
    assert gauge_during == 1
    assert metric("alert_firing", alertname="AvailabilityFastBurn") == 0
    firing, resolved = emitted("alert")
    assert (firing["source"], firing["role"], firing["severity"]) == ("monitor", "detect", "page")
    assert (firing["protects"], firing["runbook"]) == ("availability", "docs/runbooks/database-lock.md")
    assert (resolved["role"], resolved["state"]) == ("recover", "resolved")


def test_a_short_blip_does_not_page_because_the_long_window_does_not_agree(lab: Lab) -> None:
    lab.seconds(LONG_WINDOW_S + 10, ok=20)

    blip = lab.seconds(2, failed=20)
    short_window_burn = lab.monitor.view()["burn"]["availability"]["5m"]
    after = lab.seconds(20, ok=20)

    assert short_window_burn > BURN, "the short window alone would have fired"
    assert states(blip) == [] and states(after) == []


def test_a_burn_alert_is_not_judged_before_the_monitor_has_watched_its_whole_long_window(lab: Lab) -> None:
    rounds = lab.seconds(LONG_WINDOW_S + 5, failed=20)

    assert states(rounds) == [(LONG_WINDOW_S, "AvailabilityFastBurn", "firing")], (
        "every request failed from the first second, yet the alert waits for a full long window"
    )


def test_no_traffic_at_all_is_not_an_outage(lab: Lab) -> None:
    rounds = lab.seconds(LONG_WINDOW_S + 10)

    assert states(rounds) == []
    assert lab.monitor.view()["burn"]["availability"] == {"1h": None, "5m": None}


def test_a_process_restart_does_not_look_like_a_burst_of_errors(lab: Lab) -> None:
    lab.seconds(LONG_WINDOW_S + 10, ok=20)
    lab.second(ok=19, failed=1)

    lab.targets.restart()
    rounds = lab.seconds(20, ok=20)

    burn = lab.monitor.view()["burn"]["availability"]
    assert states(rounds) == []
    assert 0 < burn["1h"] < 1, "one failed request in a minute of traffic, before and after the restart"


def test_a_threshold_alert_waits_for_its_hold_before_it_fires(lab: Lab) -> None:
    lab.targets.queue_age = QUEUE_LIMIT_S + 1

    rounds = lab.seconds(QUEUE_HOLD_S + 2)

    assert states(rounds) == [(QUEUE_HOLD_S + 1, "QueueStalled", "firing")]


def test_a_threshold_alert_does_not_fire_at_or_below_its_lab_threshold(lab: Lab) -> None:
    lab.targets.queue_age = QUEUE_LIMIT_S

    rounds = lab.seconds(QUEUE_HOLD_S + 5)

    assert states(rounds) == []


def test_a_threshold_alert_resolves_when_the_value_is_healthy_again(lab: Lab) -> None:
    lab.targets.queue_age = 30.0
    lab.seconds(QUEUE_HOLD_S + 1)

    lab.targets.queue_age = 0.1
    rounds = lab.seconds(2)

    assert states(rounds) == [(1, "QueueStalled", "resolved")]


def test_a_threshold_alert_clears_when_its_signal_goes_stale(lab: Lab) -> None:
    lab.targets.queue_age = 30.0
    lab.seconds(QUEUE_HOLD_S + 1)

    lab.targets.down = True
    rounds = lab.seconds(monitor.STALE_AFTER_INTERVALS + 2)

    assert states(rounds) == [(monitor.STALE_AFTER_INTERVALS + 1, "QueueStalled", "resolved")]


def test_a_failed_scrape_marks_the_target_down_and_a_good_one_marks_it_up(
    lab: Lab, metric: Callable[..., float]
) -> None:
    lab.targets.down = True
    lab.second()
    down = metric("scrape_up", target="edge")
    down_sample = [value for value in lab.monitor.view()["values"] if value["name"] == "scrape_up"]

    lab.targets.down = False
    lab.second()

    assert down == 0
    assert down_sample == [{"name": "scrape_up", "labels": {"target": "edge"}, "value": 0.0}]
    assert metric("scrape_up", target="edge") == 1


def test_every_sample_is_labelled_with_its_target_so_two_api_slots_do_not_collide(spec: slo.Spec, clock: Any) -> None:
    pages = {
        "http://a/metrics": '# TYPE app_info gauge\napp_info{version="1.0.0"} 1\n',
        "http://b/metrics": '# TYPE app_info gauge\napp_info{version="1.1.0"} 1\n',
    }
    watching = Monitor(spec, {"api-a": "http://a/metrics", "api-b": "http://b/metrics"}, scrape=pages.get, clock=clock)

    watching.tick()

    info = [value["labels"] for value in watching.view()["values"] if value["name"] == "app_info"]
    assert info == [{"version": "1.0.0", "target": "api-a"}, {"version": "1.1.0", "target": "api-b"}]


def test_created_timestamps_are_not_stored_as_samples(lab: Lab) -> None:
    lab.second(ok=20)

    names = {value["name"] for value in lab.monitor.view()["values"]}

    assert "edge_requests_total" in names
    assert not any(name.endswith("_created") for name in names)


def test_the_view_holds_latest_values_burn_rates_and_firing_alerts(lab: Lab, clock: Any) -> None:
    lab.targets.queue_age = 30.0
    lab.seconds(QUEUE_HOLD_S + 1, ok=20)

    view = lab.monitor.view()

    assert view["ts"] == clock()
    assert {"name": "queue_oldest_age_seconds", "labels": {"target": "edge"}, "value": 30.0} in view["values"]
    assert set(view["burn"]["availability"]) == {"1h", "5m"}
    (firing,) = view["firing"]
    assert (firing["alert"], firing["severity"], firing["since"]) == ("QueueStalled", "page", clock())
    assert json.loads(json.dumps(view)) == view, "the view is served as JSON"


# --- the probe from outside -------------------------------------------------------------------------


def test_the_probe_result_becomes_gauges_and_a_low_certificate_fires_its_alert(
    spec: slo.Spec, clock: Any, metric: Callable[..., float]
) -> None:
    lab = Lab(spec, clock, probe=lambda: ProbeResult(True, CERT_LIMIT_S - 5.0))

    rounds = lab.seconds(CERT_HOLD_S + 2)

    assert states(rounds) == [(CERT_HOLD_S + 1, "CertExpiringSoon", "firing")]
    assert metric("probe_success", target="edge") == 1
    assert metric("probe_cert_seconds_remaining", target="edge") == CERT_LIMIT_S - 5.0


def test_a_certificate_with_plenty_of_validity_left_raises_nothing(spec: slo.Spec, clock: Any) -> None:
    lab = Lab(spec, clock, probe=lambda: ProbeResult(True, 3600.0))

    assert states(lab.seconds(5)) == []


def test_a_failed_probe_is_recorded_as_such(spec: slo.Spec, clock: Any, metric: Callable[..., float]) -> None:
    lab = Lab(spec, clock, probe=lambda: ProbeResult(False, None, "connection refused"))

    lab.second()

    values = {value["name"]: value["value"] for value in lab.monitor.view()["values"]}
    assert metric("probe_success", target="edge") == 0
    assert values["probe_success"] == 0.0
    assert "probe_cert_seconds_remaining" not in values


def test_probe_edge_succeeds_against_a_healthy_edge_and_reports_the_validity_left(
    tls_dir: Path, serve: Callable[..., int], server_tls: Any, healthz_route: Any
) -> None:
    port = serve(healthz_route, tls=server_tls(tls_dir))

    result = monitor.probe_edge("localhost", port, str(tls_dir / certs.CA_CERT))

    assert result.success is True and result.error is None
    assert result.cert_seconds_remaining == pytest.approx(3600.0, abs=5.0)


def test_probe_edge_fails_on_an_expired_certificate_and_still_reports_how_long_ago_it_expired(
    tls_dir: Path, serve: Callable[..., int], server_tls: Any, healthz_route: Any
) -> None:
    certs.issue(tls_dir, time.time(), valid_for=-30.0, already_used=3600.0)
    port = serve(healthz_route, tls=server_tls(tls_dir))

    result = monitor.probe_edge("localhost", port, str(tls_dir / certs.CA_CERT))

    assert result.success is False
    assert result.error is not None and "expired" in result.error
    assert result.cert_seconds_remaining == pytest.approx(-30.0, abs=5.0)


def test_probe_edge_fails_when_the_edge_answers_with_an_error(
    tls_dir: Path, serve: Callable[..., int], server_tls: Any
) -> None:
    port = serve(lambda _method, _path, _body: (503, {"detail": "starting"}), tls=server_tls(tls_dir))

    result = monitor.probe_edge("localhost", port, str(tls_dir / certs.CA_CERT))

    assert (result.success, result.error) == (False, "status 503")
    assert result.cert_seconds_remaining is not None


def test_probe_edge_fails_without_a_certificate_when_nothing_listens(tls_dir: Path) -> None:
    with socket.socket() as placeholder:
        placeholder.bind(("127.0.0.1", 0))
        closed_port = placeholder.getsockname()[1]

    result = monitor.probe_edge("127.0.0.1", closed_port, str(tls_dir / certs.CA_CERT), timeout=0.5)

    assert result.success is False
    assert result.cert_seconds_remaining is None
    assert result.error


# --- wiring -----------------------------------------------------------------------------------------


def test_the_default_scrape_reads_a_metrics_page_over_http(spec: slo.Spec, serve: Callable[..., int]) -> None:
    page = "# TYPE queue_oldest_age_seconds gauge\nqueue_oldest_age_seconds 1.5\n"
    port = serve(lambda _method, _path, _body: (200, page))
    watching = Monitor(spec, {"api-a": f"http://127.0.0.1:{port}/metrics"})

    watching.tick()

    assert {"name": "queue_oldest_age_seconds", "labels": {"target": "api-a"}, "value": 1.5} in watching.view()[
        "values"
    ]


def test_one_failed_round_does_not_stop_the_monitor(spec: slo.Spec, caplog: pytest.LogCaptureFixture) -> None:
    stop = threading.Event()
    calls: list[int] = []

    def flaky_probe() -> ProbeResult:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("probe blew up")
        if len(calls) == 3:
            stop.set()
        return ProbeResult(True, 3600.0)

    watching = Monitor(spec, {}, probe=flaky_probe, interval=0.001)

    runner = threading.Thread(target=watching.run_forever, args=(stop,), daemon=True)
    runner.start()
    runner.join(timeout=5)

    assert not runner.is_alive()
    assert len(calls) == 3
    assert "evaluation round failed" in caplog.text


@pytest.fixture
def monitor_url(lab: Lab, close_later: Any) -> Iterator[str]:
    server = monitor.http_server(lab.monitor, "127.0.0.1", 0)
    yield f"http://127.0.0.1:{server.server_address[1]}"
    close_later(server)


def test_the_monitor_serves_health_snapshot_and_metrics(lab: Lab, monitor_url: str) -> None:
    lab.second(ok=20)

    with urllib.request.urlopen(f"{monitor_url}/healthz", timeout=2) as response:
        health = json.loads(response.read())
    with urllib.request.urlopen(f"{monitor_url}/snapshot", timeout=2) as response:
        snapshot = json.loads(response.read())
    with urllib.request.urlopen(f"{monitor_url}/metrics", timeout=2) as response:
        metrics = response.read().decode()

    assert health == {"status": "ok"}
    assert snapshot == lab.monitor.view()
    assert "slo_burn_rate" in metrics and "scrape_up" in metrics


def test_the_monitor_answers_404_for_anything_else(monitor_url: str) -> None:
    with pytest.raises(urllib.error.HTTPError) as refused:
        urllib.request.urlopen(f"{monitor_url}/admin", timeout=2)

    assert refused.value.code == 404


def test_iter_alert_names_lists_burn_alerts_threshold_alerts_and_notifications(spec: slo.Spec) -> None:
    assert list(monitor.iter_alert_names(spec)) == [
        "AvailabilityFastBurn",
        "QueueStalled",
        "CertExpiringSoon",
        "CanaryAnalysisFailed",
    ]
