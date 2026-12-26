"""Objectives and alerts as data: parsing, burn rate arithmetic and the generated Prometheus rules."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
import yaml

from incidentlab.platform import monitor, slo
from incidentlab.platform.stack import REPO_ROOT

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
            "kubernetes": {
                "total": 'http_requests_total{route=~"/orders.*"}',
                "bad": 'http_requests_total{route=~"/orders.*", code=~"5.."}',
            },
        },
        {
            "name": "latency",
            "description": "Requests answered within 500 ms.",
            "objective": 0.9,
            "total": "edge_request_duration_seconds_count",
            "good": 'edge_request_duration_seconds_bucket{le="0.5"}',
            "runbook": "docs/runbooks/database-lock.md",
        },
    ],
    "burn_alerts": [
        {"suffix": "FastBurn", "severity": "page", "burn": 14.4, "long": "1h", "short": "5m"},
        {"suffix": "SlowBurn", "severity": "ticket", "burn": 6, "long": "6h", "short": "30m"},
    ],
    "alerts": [
        {
            "name": "QueueStalled",
            "severity": "page",
            "protects": "latency",
            "summary": "No job is being started.",
            "metric": "queue_oldest_age_seconds",
            "op": ">",
            "value": 300,
            "lab_value": 5,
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
            "for": "2m",
            "runbook": "docs/runbooks/expiring-certificate.md",
            "kubernetes_expr": "certmanager_certificate_expiration_timestamp_seconds\n  - time() < 1209600",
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


def document() -> dict[str, Any]:
    return copy.deepcopy(DOCUMENT)


@pytest.fixture
def spec() -> slo.Spec:
    return slo.parse(document())


def rules(groups: list[dict[str, Any]], group: str) -> dict[str, dict[str, Any]]:
    found = next(entry for entry in groups if entry["name"] == group)
    return {rule.get("alert") or f"{rule['record']}/{rule['labels']['slo']}": rule for rule in found["rules"]}


# --- durations and selectors ------------------------------------------------------------------------


@pytest.mark.parametrize(("text", "seconds"), [("30s", 30), ("5m", 300), ("1h", 3600), ("1.5h", 5400), ("2d", 172800)])
def test_parse_duration_reads_prometheus_style_durations(text: str, seconds: float) -> None:
    assert slo.parse_duration(text) == seconds


@pytest.mark.parametrize("text", ["", "5", "m", "5 m", "5min", "-5m", "1h30m"])
def test_parse_duration_rejects_what_it_cannot_read(text: str) -> None:
    with pytest.raises(ValueError, match="not a duration"):
        slo.parse_duration(text)


def test_a_selector_without_labels_matches_every_series_of_the_metric() -> None:
    selector = slo.Selector.parse("edge_requests_total")

    assert selector.matches("edge_requests_total", {"code_class": "2xx"})
    assert selector.matches("edge_requests_total", {})
    assert not selector.matches("edge_requests_created", {})


def test_a_selector_with_labels_matches_only_series_that_carry_all_of_them() -> None:
    selector = slo.Selector.parse(' edge_requests_total{ code_class="5xx", upstream = "b" } ')

    assert selector.labels == (("code_class", "5xx"), ("upstream", "b"))
    assert selector.matches("edge_requests_total", {"code_class": "5xx", "upstream": "b", "method": "POST"})
    assert not selector.matches("edge_requests_total", {"code_class": "5xx", "upstream": "a"})
    assert not selector.matches("edge_requests_total", {"code_class": "5xx"})


def test_a_selector_renders_back_to_promql_with_and_without_a_window() -> None:
    selector = slo.Selector.parse('job_wait_seconds_bucket{le="2.0"}')

    assert selector.promql() == 'job_wait_seconds_bucket{le="2.0"}'
    assert selector.promql("5m") == 'job_wait_seconds_bucket{le="2.0"}[5m]'
    assert slo.Selector.parse("up").promql("1h") == "up[1h]"


@pytest.mark.parametrize("text", ["", "9lives", "rate(x[5m])", 'm{code="5xx"', "m{code=5xx}", 'm{code!="5xx"}'])
def test_selector_parse_rejects_text_that_is_not_a_plain_selector(text: str) -> None:
    with pytest.raises(ValueError):
        slo.Selector.parse(text)


@pytest.mark.parametrize(
    "text",
    ['m{code_class="5xx" upstream="b"}', 'm{code_class="5xx", upstream!="b"}', 'm{code_class="5xx", junk}'],
    ids=["missing comma", "unsupported operator", "junk"],
)
def test_selector_parse_rejects_a_label_list_it_can_only_read_in_part(text: str) -> None:
    with pytest.raises(ValueError):
        slo.Selector.parse(text)


# --- parsing the spec -------------------------------------------------------------------------------


def test_parse_reads_objectives_policies_alerts_and_notifications(spec: slo.Spec) -> None:
    availability, latency = spec.slos

    assert spec.time_compression == 60
    assert availability.error_budget == pytest.approx(0.01)
    assert availability.bad == slo.Selector("edge_requests_total", (("code_class", "5xx"),))
    assert availability.good is None and latency.bad is None
    assert [policy.suffix for policy in spec.burn_policies] == ["FastBurn", "SlowBurn"]
    assert [alert.name for alert in spec.alerts] == ["QueueStalled", "CertExpiringSoon"]
    assert [notification.name for notification in spec.notifications] == ["CanaryAnalysisFailed"]


def test_one_hour_of_production_lasts_one_minute_in_the_lab(spec: slo.Spec) -> None:
    assert spec.lab_seconds("1h") == 60
    assert spec.lab_seconds("5m") == 5


def test_time_is_not_compressed_unless_the_spec_says_so() -> None:
    raw = document()
    del raw["time_compression"]

    assert slo.parse(raw).lab_seconds("5m") == 300


def test_burn_alert_names_join_the_objective_and_the_policy(spec: slo.Spec) -> None:
    names = [slo.burn_alert_name(objective, policy) for objective in spec.slos for policy in spec.burn_policies]

    assert names == ["AvailabilityFastBurn", "AvailabilitySlowBurn", "LatencyFastBurn", "LatencySlowBurn"]


def test_a_threshold_alert_uses_its_lab_value_in_the_lab_and_its_real_value_elsewhere(spec: slo.Spec) -> None:
    stalled = spec.alerts[0]

    assert stalled.breached(6, lab=True) is True
    assert stalled.breached(6, lab=False) is False
    assert stalled.breached(301, lab=False) is True
    assert stalled.breached(5, lab=True) is False, "the threshold itself is not a breach"


def test_a_threshold_alert_without_a_lab_value_uses_the_same_threshold_everywhere(spec: slo.Spec) -> None:
    expiring = spec.alerts[1]

    assert expiring.lab_value == expiring.value
    assert expiring.breached(1209599, lab=True) is True
    assert expiring.breached(1209601, lab=True) is False


def test_a_multi_line_kubernetes_expression_is_folded_to_one_line(spec: slo.Spec) -> None:
    assert spec.alerts[1].kubernetes_expr == "certmanager_certificate_expiration_timestamp_seconds - time() < 1209600"
    assert spec.alerts[0].kubernetes_expr is None


def break_objective_with_both(raw: dict[str, Any]) -> None:
    raw["slos"][0]["good"] = "edge_requests_total"


def break_objective_with_neither(raw: dict[str, Any]) -> None:
    del raw["slos"][0]["bad"]


def break_objective_of_one(raw: dict[str, Any]) -> None:
    raw["slos"][0]["objective"] = 1.0


def break_windows(raw: dict[str, Any]) -> None:
    raw["burn_alerts"][0]["short"] = "1h"


def break_operator(raw: dict[str, Any]) -> None:
    raw["alerts"][0]["op"] = ">="


def break_protects(raw: dict[str, Any]) -> None:
    raw["alerts"][0]["protects"] = "durability"


def break_hold(raw: dict[str, Any]) -> None:
    raw["alerts"][0]["for"] = "two minutes"


def break_kubernetes_sli(raw: dict[str, Any]) -> None:
    raw["slos"][0]["kubernetes"]["good"] = "http_requests_total"


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        (break_objective_with_both, "exactly one of `good` or `bad`"),
        (break_objective_with_neither, "exactly one of `good` or `bad`"),
        (break_objective_of_one, "between 0 and 1"),
        (break_windows, "short window must be shorter"),
        (break_operator, "operator must be one of"),
        (break_protects, "protects an objective that does not exist"),
        (break_hold, "not a duration"),
        (break_kubernetes_sli, "`kubernetes` needs exactly one"),
    ],
)
def test_parse_refuses_a_spec_that_could_not_work(damage: Any, message: str) -> None:
    raw = document()
    damage(raw)

    with pytest.raises(ValueError, match=message):
        slo.parse(raw)


# --- burn rate arithmetic ---------------------------------------------------------------------------


def test_error_ratio_is_bad_over_total_for_an_objective_that_counts_failures(spec: slo.Spec) -> None:
    availability = spec.slos[0]
    grew = {"edge_requests_total": 200.0, 'edge_requests_total{code_class="5xx"}': 10.0}

    assert slo.error_ratio(availability, lambda selector: grew[selector.promql()]) == pytest.approx(0.05)


def test_error_ratio_is_what_is_not_good_for_an_objective_that_counts_successes(spec: slo.Spec) -> None:
    latency = spec.slos[1]
    grew = {"edge_request_duration_seconds_count": 200.0, 'edge_request_duration_seconds_bucket{le="0.5"}': 150.0}

    assert slo.error_ratio(latency, lambda selector: grew[selector.promql()]) == pytest.approx(0.25)


def test_error_ratio_is_unknown_without_traffic_because_silence_is_not_an_outage(spec: slo.Spec) -> None:
    assert slo.error_ratio(spec.slos[0], lambda _selector: 0.0) is None


def test_error_ratio_stays_between_zero_and_one_when_counters_were_scraped_out_of_step(spec: slo.Spec) -> None:
    availability, latency = spec.slos
    more_bad_than_total = {"edge_requests_total": 10.0, 'edge_requests_total{code_class="5xx"}': 12.0}
    more_good_than_total = {
        "edge_request_duration_seconds_count": 10.0,
        'edge_request_duration_seconds_bucket{le="0.5"}': 12.0,
    }

    assert slo.error_ratio(availability, lambda selector: more_bad_than_total[selector.promql()]) == 1.0
    assert slo.error_ratio(latency, lambda selector: more_good_than_total[selector.promql()]) == 0.0


def test_burn_rate_is_one_when_errors_arrive_exactly_as_fast_as_the_budget_allows(spec: slo.Spec) -> None:
    availability = spec.slos[0]

    assert slo.burn_rate(0.01, availability) == pytest.approx(1.0)
    assert slo.burn_rate(0.5, availability) == pytest.approx(50.0)
    assert slo.burn_rate(0.0, availability) == 0.0


# --- generated rules --------------------------------------------------------------------------------


def test_there_is_one_recording_rule_per_objective_and_window(spec: slo.Spec) -> None:
    recording = rules(slo.rule_groups(spec), "incident-lab-slo-recording")

    assert list(recording) == [
        f"slo:error_ratio:rate{window}/{objective}"
        for objective in ("availability", "latency")
        for window in ("5m", "30m", "1h", "6h")
    ]


def test_the_ratio_of_an_objective_that_counts_failures_is_zero_not_absent_without_failures(spec: slo.Spec) -> None:
    recording = rules(slo.rule_groups(spec), "incident-lab-slo-recording")

    assert recording["slo:error_ratio:rate5m/availability"]["expr"] == (
        '(sum(rate(edge_requests_total{code_class="5xx"}[5m])) or vector(0)) / sum(rate(edge_requests_total[5m]))'
    )


def test_the_ratio_of_an_objective_that_counts_successes_is_one_minus_good_over_total(spec: slo.Spec) -> None:
    recording = rules(slo.rule_groups(spec), "incident-lab-slo-recording")

    assert recording["slo:error_ratio:rate1h/latency"]["expr"] == (
        '1 - (sum(rate(edge_request_duration_seconds_bucket{le="0.5"}[1h]))'
        " / sum(rate(edge_request_duration_seconds_count[1h])))"
    )


def test_a_burn_alert_needs_both_windows_above_burn_times_the_error_budget(spec: slo.Spec) -> None:
    burn = rules(slo.rule_groups(spec), "incident-lab-slo-burn")

    fast = burn["AvailabilityFastBurn"]

    assert fast["expr"] == (
        'slo:error_ratio:rate1h{slo="availability"} > 0.144 and slo:error_ratio:rate5m{slo="availability"} > 0.144'
    )
    assert fast["labels"] == {"severity": "page", "slo": "availability"}
    assert fast["annotations"]["runbook"] == "docs/runbooks/database-lock.md"
    assert burn["LatencySlowBurn"]["expr"].count("> 0.6") == 2
    assert list(burn) == ["AvailabilityFastBurn", "AvailabilitySlowBurn", "LatencyFastBurn", "LatencySlowBurn"]


def test_a_threshold_alert_uses_the_production_value_and_hold_not_the_lab_ones(spec: slo.Spec) -> None:
    symptoms = rules(slo.rule_groups(spec), "incident-lab-symptoms")

    stalled = symptoms["QueueStalled"]

    assert stalled["expr"] == "queue_oldest_age_seconds > 300"
    assert stalled["for"] == "2m"
    assert stalled["labels"] == {"severity": "page", "slo": "latency"}


def test_the_compose_rules_leave_out_alerts_whose_signal_only_exists_in_kubernetes(spec: slo.Spec) -> None:
    symptoms = rules(slo.rule_groups(spec), "incident-lab-symptoms")

    assert list(symptoms) == ["QueueStalled"]


def test_the_kubernetes_rules_carry_every_alert_with_its_kubernetes_expression(spec: slo.Spec) -> None:
    symptoms = rules(slo.rule_groups(spec, kubernetes=True), "incident-lab-symptoms")

    assert list(symptoms) == ["QueueStalled", "CertExpiringSoon"]
    assert symptoms["CertExpiringSoon"]["expr"] == spec.alerts[1].kubernetes_expr
    assert symptoms["QueueStalled"]["expr"] == "queue_oldest_age_seconds > 300"


def with_compose_expression() -> slo.Spec:
    """The hand-built spec, with the certificate alert given a signal of its own under Compose."""
    document = copy.deepcopy(DOCUMENT)
    document["alerts"][1]["compose_expr"] = "probe_ssl_earliest_cert_expiry\n  - time() < 1209600"
    return slo.parse(document)


def test_an_alert_with_its_own_compose_expression_is_kept_in_the_compose_rules_with_that_expression() -> None:
    spec = with_compose_expression()

    compose = rules(slo.rule_groups(spec), "incident-lab-symptoms")
    kubernetes = rules(slo.rule_groups(spec, kubernetes=True), "incident-lab-symptoms")

    assert compose["CertExpiringSoon"]["expr"] == "probe_ssl_earliest_cert_expiry - time() < 1209600"
    assert kubernetes["CertExpiringSoon"]["expr"] == spec.alerts[1].kubernetes_expr
    assert "CertExpiringSoon" not in slo.render(spec)[slo.PLAIN_RULES].split("groups:")[0], "nothing is left out"


def test_expr_is_none_only_where_an_environment_has_no_signal_for_the_alert(spec: slo.Spec) -> None:
    everywhere, kubernetes_only = spec.alerts

    assert everywhere.expr(kubernetes=False) == everywhere.expr(kubernetes=True) == "queue_oldest_age_seconds > 300"
    assert kubernetes_only.expr(kubernetes=False) is None
    assert kubernetes_only.expr(kubernetes=True) == kubernetes_only.kubernetes_expr


def test_the_kubernetes_rules_measure_an_objective_where_the_spec_says_kubernetes_exposes_it(spec: slo.Spec) -> None:
    recording = rules(slo.rule_groups(spec, kubernetes=True), "incident-lab-slo-recording")

    assert recording["slo:error_ratio:rate5m/availability"]["expr"] == (
        '(sum(rate(http_requests_total{route=~"/orders.*", code=~"5.."}[5m])) or vector(0))'
        ' / sum(rate(http_requests_total{route=~"/orders.*"}[5m]))'
    )
    assert "edge_request_duration_seconds_count" in recording["slo:error_ratio:rate5m/latency"]["expr"], (
        "an objective without a kubernetes block is measured the same way everywhere"
    )


def test_render_produces_a_plain_rule_file_and_a_prometheusrule_resource(spec: slo.Spec) -> None:
    rendered = slo.render(spec)

    plain = yaml.safe_load(rendered[slo.PLAIN_RULES])
    resource = yaml.safe_load(rendered[slo.K8S_RULES])

    assert set(rendered) == {slo.PLAIN_RULES, slo.K8S_RULES}
    assert all(text.startswith(slo.HEADER) for text in rendered.values())
    assert plain == {"groups": slo.rule_groups(spec)}
    assert (resource["kind"], resource["metadata"]["namespace"]) == ("PrometheusRule", "incident-lab")
    assert resource["spec"]["groups"] == slo.rule_groups(spec, kubernetes=True)


def test_the_compose_file_says_which_alerts_it_leaves_out(spec: slo.Spec) -> None:
    rendered = slo.render(spec)

    note = [line for line in rendered[slo.PLAIN_RULES].splitlines() if line.startswith("#")]

    assert any("CertExpiringSoon" in line for line in note)
    assert not any("QueueStalled" in line for line in note)
    assert "Left out" not in rendered[slo.K8S_RULES]


def test_there_is_no_note_when_nothing_is_left_out() -> None:
    raw = document()
    raw["alerts"] = raw["alerts"][:1]

    plain = slo.render(slo.parse(raw))[slo.PLAIN_RULES]

    assert "Left out" not in plain


def test_freshly_written_rules_are_up_to_date(spec: slo.Spec, tmp_path: Path) -> None:
    missing_before = slo.outdated(spec, tmp_path)

    written = slo.write(spec, tmp_path)

    assert missing_before == [slo.PLAIN_RULES, slo.K8S_RULES]
    assert written == [slo.PLAIN_RULES, slo.K8S_RULES]
    assert slo.outdated(spec, tmp_path) == []
    assert (tmp_path / slo.PLAIN_RULES).read_text() == slo.render(spec)[slo.PLAIN_RULES]


def test_rules_are_outdated_after_the_spec_changed_or_a_file_was_edited_by_hand(spec: slo.Spec, tmp_path: Path) -> None:
    slo.write(spec, tmp_path)
    stricter = document()
    stricter["slos"][0]["objective"] = 0.999
    with (tmp_path / slo.K8S_RULES).open("a") as handle:
        handle.write("# tweaked by hand\n")

    assert slo.outdated(slo.parse(stricter), tmp_path) == [slo.PLAIN_RULES, slo.K8S_RULES]
    assert slo.outdated(spec, tmp_path) == [slo.K8S_RULES]


# --- the real spec ----------------------------------------------------------------------------------


def test_the_real_spec_loads_and_compresses_time(real_spec: slo.Spec) -> None:
    assert real_spec.time_compression > 1
    assert {objective.name for objective in real_spec.slos} >= {"availability", "latency", "freshness"}
    assert all(0 < objective.objective < 1 for objective in real_spec.slos)


def test_every_alert_in_the_real_spec_has_a_unique_name_and_a_runbook_that_exists(real_spec: slo.Spec) -> None:
    names = list(monitor.iter_alert_names(real_spec))
    runbooks = {objective.runbook for objective in real_spec.slos}
    runbooks |= {alert.runbook for alert in real_spec.alerts}
    runbooks |= {notification.runbook for notification in real_spec.notifications}

    assert len(names) == len(set(names))
    assert [path for path in sorted(runbooks) if not (REPO_ROOT / path).is_file()] == []


def test_the_real_compose_rules_contain_no_alert_compose_has_no_signal_for(real_spec: slo.Spec) -> None:
    no_signal = {alert.name for alert in real_spec.alerts if alert.expr(kubernetes=False) is None}

    symptoms = rules(slo.rule_groups(real_spec), "incident-lab-symptoms")

    assert no_signal, "the real spec is expected to have alerts only the Kubernetes platform can feed"
    assert no_signal.isdisjoint(symptoms)
    assert set(symptoms) == {alert.name for alert in real_spec.alerts} - no_signal
    assert all(rule["expr"] for rule in symptoms.values())


def test_the_real_kubernetes_rule_has_every_rule_based_alert_and_reads_the_api_counters(real_spec: slo.Spec) -> None:
    groups = slo.rule_groups(real_spec, kubernetes=True)
    alerts = {**rules(groups, "incident-lab-slo-burn"), **rules(groups, "incident-lab-symptoms")}
    notifications = {notification.name for notification in real_spec.notifications}
    availability = rules(groups, "incident-lab-slo-recording")["slo:error_ratio:rate5m/availability"]["expr"]

    assert set(alerts) == set(monitor.iter_alert_names(real_spec)) - notifications
    assert len(alerts) == len(real_spec.slos) * len(real_spec.burn_policies) + len(real_spec.alerts)
    assert "http_requests_total" in availability and 'code=~"5.."' in availability


def test_the_real_spec_renders_to_yaml_that_parses(real_spec: slo.Spec) -> None:
    for text in slo.render(real_spec).values():
        assert yaml.safe_load(text)
