#!/usr/bin/env bash
# Checks a running Compose stack from the outside, the way a person at the machine would.
#
#   docker compose -f deploy/compose.yaml up --build --wait -d
#   scripts/compose_check.sh
#
#   1. every service is running, the health checks pass, the migration ended with 0
#   2. an order sent over TLS (verified against the lab CA) is accepted and then fulfilled,
#      which takes the edge, the API, PostgreSQL and the worker
#   3. Prometheus scrapes all three targets and loaded the generated rules, and promtool accepts them
#   4. Grafana is up and serves the dashboard from its files
#   5. Jaeger has one trace that crosses edge, api and worker
#
# Needs docker, curl and python3 on the host. Exits non-zero at the first check that fails.
set -euo pipefail

cd "$(dirname "$0")/.."
compose=(docker compose -f deploy/compose.yaml)
ORDER='{"customer":"compose-check","items":[{"sku":"WIDGET","quantity":2,"unit_price_cents":1250}]}'
# Counted from the file Prometheus is given, which `lab rules` generates from slo/slos.yaml.
EXPECTED_ALERTS="$(grep -c '^ *- alert:' deploy/prometheus/rules.yaml)"

pass() { printf 'ok    %s\n' "$1"; }
fail() { printf 'FAIL  %s\n' "$1" >&2; exit 1; }
json() { python3 -c "import json,sys; data=json.load(sys.stdin); print($1)"; }

work="$(mktemp -d)"
trap 'rm -r "$work"' EXIT

# 1 ------------------------------------------------------------------------------------------------
states="$("${compose[@]}" ps --all --format '{{.Service}} {{.State}} {{.Health}} {{.ExitCode}}')"
for service in postgres api worker edge; do
  grep -q "^$service running healthy " <<<"$states" || fail "$service is not running and healthy"
done
for service in prometheus grafana jaeger; do
  grep -q "^$service running " <<<"$states" || fail "$service is not running"
done
grep -q "^migrate exited .*0$" <<<"$states" || fail "the migration did not end with exit code 0"
pass "seven services running, four health checks passing, migration exited 0"

# 2 ------------------------------------------------------------------------------------------------
# The CA lives in a tmpfs, which `docker cp` cannot read, so it is read through the container.
"${compose[@]}" exec -T edge cat /tls/ca.pem >"$work/ca.pem"
edge=(curl --silent --show-error --fail --max-time 5 --cacert "$work/ca.pem")
if curl --silent --max-time 5 --output /dev/null https://localhost:8443/healthz 2>/dev/null; then
  fail "the edge certificate was accepted without the lab CA"
fi
order_id="$("${edge[@]}" --header 'content-type: application/json' --data "$ORDER" https://localhost:8443/orders | json 'data["id"]')"
status=queued
for _ in $(seq 1 20); do
  status="$("${edge[@]}" "https://localhost:8443/orders/$order_id" | json 'data["status"]')"
  [ "$status" = "done" ] && break
  sleep 0.5
done
[ "$status" = "done" ] || fail "order $order_id was accepted but is still '$status' after 10 s"
pass "order accepted over TLS (lab CA verified, refused without it) and fulfilled by the worker"

# 3 ------------------------------------------------------------------------------------------------
sleep 6   # one scrape interval, so the order above is in the numbers
targets="$(curl --silent --fail http://localhost:9090/api/v1/targets | json '" ".join(sorted(t["labels"]["job"] + "=" + t["health"] for t in data["data"]["activeTargets"]))')"
[ "$targets" = "api=up edge=up worker=up" ] || fail "Prometheus targets: $targets"
alerts="$(curl --silent --fail http://localhost:9090/api/v1/rules | json 'sum(1 for g in data["data"]["groups"] for r in g["rules"] if r["type"] == "alerting")')"
broken="$(curl --silent --fail http://localhost:9090/api/v1/rules | json 'sum(1 for g in data["data"]["groups"] for r in g["rules"] if r["health"] != "ok")')"
[ "$alerts" = "$EXPECTED_ALERTS" ] || fail "Prometheus loaded $alerts alerts, expected $EXPECTED_ALERTS"
[ "$broken" = 0 ] || fail "$broken rules do not evaluate"
"${compose[@]}" exec -T prometheus promtool check rules /etc/prometheus/rules.yaml >/dev/null || fail "promtool rejects the rules"
"${compose[@]}" exec -T prometheus promtool check config /etc/prometheus/prometheus.yml >/dev/null || fail "promtool rejects the config"
# A rate needs two scrapes, so on a stack that has just started the first answer is empty or
# NaN (no requests divided by no requests). A number means the order above has been counted.
ratio=""
for _ in $(seq 1 12); do
  ratio="$(curl --silent --fail --get --data-urlencode 'query=slo:error_ratio:rate5m{slo="availability"}' http://localhost:9090/api/v1/query \
    | json '(data["data"]["result"] or [{"value": [0, ""]}])[0]["value"][1]')"
  [ -n "$ratio" ] && [ "$ratio" != NaN ] && break
  sleep 5
done
[ -n "$ratio" ] && [ "$ratio" != NaN ] || fail "the availability error ratio has no value after a minute of scrapes"
pass "Prometheus scrapes api, edge and worker; $alerts alerts loaded, every rule evaluates, promtool accepts rules and config (share of failed requests now: $ratio)"

# 4 ------------------------------------------------------------------------------------------------
[ "$(curl --silent --fail http://localhost:3000/api/health | json 'data["database"]')" = ok ] || fail "Grafana is not healthy"
panels="$(curl --silent --fail 'http://localhost:3000/api/search?type=dash-db' | json 'len(data)')"
[ "$panels" = 1 ] || fail "Grafana serves $panels dashboards, expected 1"
uid="$(curl --silent --fail 'http://localhost:3000/api/search?type=dash-db' | json 'data[0]["uid"]')"
count="$(curl --silent --fail "http://localhost:3000/api/dashboards/uid/$uid" | json 'len(data["dashboard"]["panels"])')"
answer="$(curl --silent --fail --get --data-urlencode 'query=up' http://localhost:3000/api/datasources/proxy/uid/prometheus/api/v1/query | json 'data["status"]')"
[ "$answer" = success ] || fail "Grafana cannot query Prometheus"
pass "Grafana serves the dashboard ($count panels) to an anonymous viewer and reaches Prometheus"

# 5 ------------------------------------------------------------------------------------------------
# Jaeger 2 answers on /api/v3 in OTLP form: spans grouped by the service that sent them.
crossed=""
for _ in $(seq 1 10); do
  crossed="$(python3 - <<'PY'
import collections, datetime, json, urllib.parse, urllib.request

now = datetime.datetime.now(datetime.timezone.utc)
query = urllib.parse.urlencode({
    "query.service_name": "worker",
    "query.start_time_min": (now - datetime.timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "query.start_time_max": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
    "query.num_traces": 20,
})
with urllib.request.urlopen(f"http://localhost:16686/api/v3/traces?{query}", timeout=5) as response:
    result = json.load(response).get("result", {})
services = collections.defaultdict(set)
for batch in result.get("resourceSpans", []):
    name = next(a["value"]["stringValue"] for a in batch["resource"]["attributes"] if a["key"] == "service.name")
    for scope in batch["scopeSpans"]:
        for span in scope["spans"]:
            services[span["traceId"]].add(name)
print(next((" ".join(sorted(found)) for found in services.values() if len(found) == 3), ""))
PY
)" || crossed=""
  [ -n "$crossed" ] && break
  sleep 2
done
[ "$crossed" = "api edge worker" ] || fail "no trace in Jaeger crosses edge, api and worker"
pass "Jaeger holds a trace that crosses edge, api and worker"

echo "All checks passed."
