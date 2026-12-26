#!/usr/bin/env bash
# Rehearses the bad release on the running Compose stack, where a real Prometheus does the alerting
# with the real windows (5 minutes and 1 hour), not the lab's compressed ones.
#
#   docker compose -f deploy/compose.yaml up --build --wait -d
#   scripts/compose_rehearsal.sh
#
#   1. steady traffic through the TLS edge for BASELINE_SECONDS, all of it healthy
#   2. the API is replaced by one started with LAB_FAULTS=error-burst (half of its writes fail)
#   3. wait until Prometheus reports AvailabilityFastBurn as firing, and print how long that took
#   4. the API is replaced by a healthy one again
#   5. wait until the alert is gone by itself, and print how long that took
#
# How soon the alert fires depends on how much healthy traffic the 1 hour window already holds,
# so the baseline length is printed with the result. Needs docker, curl and python3 on the host.
set -euo pipefail

cd "$(dirname "$0")/.."
compose=(docker compose -f deploy/compose.yaml)
BASELINE_SECONDS="${BASELINE_SECONDS:-180}"
RPS="${RPS:-20}"
ALERT=AvailabilityFastBurn
FIRE_LIMIT_SECONDS=900
CLEAR_LIMIT_SECONDS=900
LOADGEN=incident-lab-loadgen

say() { printf '%s  %s\n' "$(date -u +%H:%M:%SZ)" "$1"; }

alert_state() {
  curl --silent --fail --max-time 5 http://localhost:9090/api/v1/alerts | python3 -c "
import json, sys
states = [a['state'] for a in json.load(sys.stdin)['data']['alerts'] if a['labels']['alertname'] == '$ALERT']
print('firing' if 'firing' in states else 'pending' if states else 'inactive')"
}

# Seconds until the alert is in the wanted state, or a failure after the limit.
wait_for() {
  local wanted="$1" limit="$2" started
  started="$(date +%s)"
  until [ "$(alert_state)" = "$wanted" ]; do
    [ $(($(date +%s) - started)) -lt "$limit" ] || { say "FAIL  $ALERT was not $wanted after $limit s"; exit 1; }
    sleep 1
  done
  echo $(($(date +%s) - started))
}

work="$(mktemp -d)"
cleanup() {
  docker stop --time 2 "$LOADGEN" >/dev/null 2>&1 || true
  # Whatever happened above, leave a healthy API behind.
  LAB_FAULTS="" "${compose[@]}" up --detach --wait --no-deps api >/dev/null 2>&1 || true
  rm -r "$work"
}
trap cleanup EXIT

[ "$(alert_state)" = inactive ] || { say "FAIL  $ALERT is already active, start from a quiet stack"; exit 1; }

"${compose[@]}" exec -T edge cat /tls/ca.pem >"$work/ca.pem"
# The project's own load generator, from the image that is being tested: a new connection for
# every request, and only 202 for an order or 200 for reading one back counts as success.
docker run --rm --detach --name "$LOADGEN" --network host --volume "$work/ca.pem:/ca.pem:ro" incident-lab:dev \
  python -c "
import signal, sys, time
from incidentlab.lab.load import Load
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
load = Load('https://localhost:8443', '/ca.pem', rps=$RPS)
load.start()
while True:
    time.sleep(5)
    stats = load.stats(time.time() - 5, time.time())
    print(int(time.time()), stats.requests, stats.failed, flush=True)
" >/dev/null

say "baseline: $RPS requests per second for $BASELINE_SECONDS s"
sleep "$BASELINE_SECONDS"
[ "$(alert_state)" = inactive ] || { say "FAIL  $ALERT became active during the healthy baseline"; exit 1; }

say "injecting: api restarted with LAB_FAULTS=error-burst"
injected="$(date +%s)"
LAB_FAULTS=error-burst "${compose[@]}" up --detach --wait --no-deps api >/dev/null 2>&1
wait_for firing "$FIRE_LIMIT_SECONDS" >/dev/null
fired_after=$(($(date +%s) - injected))
say "$ALERT firing $fired_after s after the injection"

say "mitigating: api restarted without the fault"
mitigated="$(date +%s)"
LAB_FAULTS="" "${compose[@]}" up --detach --wait --no-deps api >/dev/null 2>&1
healthy_after=$(($(date +%s) - mitigated))
wait_for inactive "$CLEAR_LIMIT_SECONDS" >/dev/null
cleared_after=$(($(date +%s) - mitigated))
say "healthy API back after $healthy_after s, $ALERT cleared by itself $cleared_after s after the mitigation"

docker logs "$LOADGEN" 2>/dev/null | python3 -c "
import sys
rows = [tuple(map(int, line.split())) for line in sys.stdin if line.strip()]
def total(since, until):
    chosen = [r for r in rows if since <= r[0] < until]
    return sum(r[1] for r in chosen), sum(r[2] for r in chosen)
phases = [('baseline', 0, $injected), ('faulty release', $injected, $mitigated), ('after the mitigation', $mitigated, 10**12)]
for name, since, until in phases:
    requests, failed = total(since, until)
    print(f'{name}: {failed} of {requests} requests failed')
"
say "PASSED  baseline $BASELINE_SECONDS s, fired after $fired_after s, cleared after $cleared_after s"
