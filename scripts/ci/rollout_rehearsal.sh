#!/usr/bin/env bash
# Rehearses a bad release on a real cluster and checks that it never reaches customers.
#
#   1. wait until the first version is fully deployed
#   2. send a steady stream of orders through the `api` Service, from inside the cluster
#   3. release the same image with LAB_FAULTS=error-burst (about half of its writes fail)
#   4. check that Argo Rollouts aborted the release because the canary's error ratio was
#      measured as too high, that the stable ReplicaSet is unchanged and at full strength,
#      and that orders sent to the stable Service all succeed
#
# Expects kubectl to point at a cluster where deploy/k8s/overlays/lab has been applied and
# Argo Rollouts and Prometheus are running. Needs kubectl and jq. Exits non-zero on any failure.
set -euo pipefail

NAMESPACE="${NAMESPACE:-incident-lab}"
ROLLOUT="${ROLLOUT:-api}"
# Pinned: this script is the only user of this image.
LOADGEN_IMAGE="${LOADGEN_IMAGE:-curlimages/curl:8.24.0}"
LOADGEN="rehearsal-loadgen"
# A valid order (see OrderIn in src/incidentlab/api.py). An invalid one would be answered 422
# before the faulty code runs, and the rehearsal would prove nothing.
ORDER='{"customer":"rehearsal","items":[{"sku":"WIDGET","quantity":2,"unit_price_cents":1250}]}'
# The AnalysisTemplate passes a canary at up to this share of failed requests.
MAX_ERROR_RATIO="0.05"
STABLE_REQUESTS=20

log() { printf '%s  %s\n' "$(date -u +%H:%M:%S)" "$*"; }

k() { kubectl --namespace "$NAMESPACE" "$@"; }

rollout_field() { k get rollout "$ROLLOUT" --output "jsonpath={$1}"; }

fail() {
  log "FAIL: $*" >&2
  # Enough state to see why, without a second run.
  k get rollout,analysisrun,replicaset,pod --output wide >&2 || true
  k get rollout "$ROLLOUT" --output "jsonpath={.status.message}" >&2 || true
  exit 1
}

# Send one order from the load generator pod and print the HTTP status code.
post_order() {
  k exec "$LOADGEN" -- curl --silent --output /dev/null --max-time 5 \
    --write-out '%{http_code}' --header 'content-type: application/json' \
    --data "$ORDER" "http://$1:8000/orders" || true
}

# Poll a command until it prints the expected value or the time runs out.
wait_for_value() {
  local description="$1" expected="$2" timeout_seconds="$3" actual=""
  shift 3
  local deadline=$((SECONDS + timeout_seconds))
  while ((SECONDS < deadline)); do
    actual="$("$@" 2>/dev/null || true)"
    if [[ "$actual" == "$expected" ]]; then
      return 0
    fi
    sleep 5
  done
  fail "$description: expected '$expected', last saw '$actual' after ${timeout_seconds}s"
}

wait_for_first_version() {
  log "Waiting for the database, the migration, the worker and the first API version"
  k rollout status statefulset/postgres --timeout=300s
  # The Job removes itself ten minutes after it finishes, so on a cluster that has been up
  # for a while it is gone. An accepted order, checked below, proves the schema exists.
  if k get job/migrate >/dev/null 2>&1; then
    k wait --for=condition=complete job/migrate --timeout=300s
  fi
  k rollout status deployment/worker --timeout=300s
  wait_for_value "rollout phase" "Healthy" 300 rollout_field .status.phase
}

start_traffic() {
  log "Starting the load generator"
  # The namespace denies all incoming connections by default, so the load generator gets an
  # explicit rule, the same way any new client of the API would.
  k apply --filename - <<EOF
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: $LOADGEN
spec:
  podSelector:
    matchLabels:
      app.kubernetes.io/name: api
  policyTypes: ["Ingress"]
  ingress:
    - from:
        - podSelector:
            matchLabels:
              app.kubernetes.io/name: $LOADGEN
      ports:
        - protocol: TCP
          port: 8000
---
apiVersion: v1
kind: Pod
metadata:
  name: $LOADGEN
  labels:
    app.kubernetes.io/name: $LOADGEN
spec:
  restartPolicy: Always
  automountServiceAccountToken: false
  terminationGracePeriodSeconds: 1
  securityContext:
    runAsNonRoot: true
    runAsUser: 65534
    runAsGroup: 65534
    seccompProfile:
      type: RuntimeDefault
  containers:
    - name: loadgen
      image: $LOADGEN_IMAGE
      env:
        - name: ORDER
          value: '$ORDER'
      # About ten orders a second to the Service that selects every API pod, so the canary
      # receives its share by pod count. Failures are expected and ignored here: judging
      # them is the job of the canary analysis, not of the load generator.
      command:
        - sh
        - -c
        - |
          while true; do
            curl --silent --output /dev/null --max-time 2 --header 'content-type: application/json' --data "\$ORDER" http://api:8000/orders || true
            sleep 0.1
          done
      resources:
        requests:
          cpu: 50m
          memory: 16Mi
        limits:
          cpu: 250m
          memory: 64Mi
      securityContext:
        allowPrivilegeEscalation: false
        readOnlyRootFilesystem: true
        capabilities:
          drop: ["ALL"]
EOF
  k wait --for=condition=Ready "pod/$LOADGEN" --timeout=120s

  # Fail early and clearly if orders are not accepted at all (wrong payload, blocked network).
  wait_for_value "an order through the api Service" "202" 60 post_order api
  log "Orders are accepted. Letting the stable version take traffic for 30 s"
  sleep 30
}

release_bad_version() {
  log "Releasing a bad version: the same image with LAB_FAULTS=error-burst"
  # A JSON patch, because a merge patch on a custom resource would replace the whole
  # container list. The API container is the only one and already has an env list.
  k patch rollout "$ROLLOUT" --type=json --patch \
    '[{"op":"add","path":"/spec/template/spec/containers/0/env/-","value":{"name":"LAB_FAULTS","value":"error-burst"}}]'
}

assert_analysis_failed_on_errors() {
  local canary_hash="$1" failed_value
  # The newest failed AnalysisRun of the canary, and the value of its last measurement.
  # Prometheus results arrive as a string such as "[0.4871]".
  failed_value="$(k get analysisrun --selector "rollouts-pod-template-hash=$canary_hash" --output json |
    jq --raw-output '
      [.items[] | select(.status.phase == "Failed")]
      | sort_by(.metadata.creationTimestamp) | last
      | .status.metricResults[0].measurements[-1].value // ""
      | gsub("[\\[\\] ]"; "")')"
  if [[ -z "$failed_value" ]]; then
    fail "no failed AnalysisRun with a measured value for canary $canary_hash: the release was stopped for another reason (no data, or Prometheus unreachable)"
  fi
  # NaN and other non-numbers compare as false here, which is what we want.
  if ! awk -v value="$failed_value" -v limit="$MAX_ERROR_RATIO" \
    'BEGIN { exit !(value ~ /^[0-9.eE+-]+$/ && value + 0 > limit + 0) }'; then
    fail "the analysis failed, but its measured error ratio '$failed_value' is not above $MAX_ERROR_RATIO"
  fi
  log "PASS  canary analysis measured an error ratio of $failed_value (limit $MAX_ERROR_RATIO)"
}

assert_stable_still_serving() {
  local stable_hash="$1" replicas code succeeded=0
  replicas="$(rollout_field .spec.replicas)"
  wait_for_value "ready pods in stable ReplicaSet $ROLLOUT-$stable_hash" "$replicas" 180 \
    k get replicaset "$ROLLOUT-$stable_hash" --output "jsonpath={.status.readyReplicas}"
  log "PASS  stable ReplicaSet $ROLLOUT-$stable_hash has $replicas of $replicas pods ready"

  for _ in $(seq "$STABLE_REQUESTS"); do
    code="$(post_order api-stable)"
    if [[ "$code" == "202" ]]; then
      succeeded=$((succeeded + 1))
    fi
  done
  # The bad version fails half of its writes, so twenty out of twenty cannot be luck.
  if ((succeeded != STABLE_REQUESTS)); then
    fail "only $succeeded of $STABLE_REQUESTS orders to the stable Service succeeded"
  fi
  log "PASS  $succeeded of $STABLE_REQUESTS orders to the stable Service succeeded"
}

main() {
  local stable_before stable_after canary_hash phase

  wait_for_first_version
  start_traffic

  stable_before="$(rollout_field .status.stableRS)"
  [[ -n "$stable_before" ]] || fail "the rollout reports no stable ReplicaSet"
  log "Stable ReplicaSet before the release: $ROLLOUT-$stable_before"

  release_bad_version

  log "Waiting for Argo Rollouts to abort the release (canary pod, 60 s of traffic, first measurement)"
  wait_for_value "rollout aborted" "true" 420 rollout_field .status.abort

  phase="$(rollout_field .status.phase)"
  [[ "$phase" == "Degraded" ]] || fail "an aborted rollout should be Degraded, but its phase is '$phase'"
  log "PASS  rollout aborted, phase $phase: $(rollout_field .status.message)"

  stable_after="$(rollout_field .status.stableRS)"
  [[ "$stable_after" == "$stable_before" ]] ||
    fail "the stable ReplicaSet changed from $stable_before to $stable_after: the bad version was promoted"
  log "PASS  stable ReplicaSet is still $ROLLOUT-$stable_after"

  canary_hash="$(rollout_field .status.currentPodHash)"
  [[ -n "$canary_hash" && "$canary_hash" != "$stable_before" ]] ||
    fail "expected a canary ReplicaSet different from the stable one, got '$canary_hash'"
  assert_analysis_failed_on_errors "$canary_hash"

  wait_for_value "canary ReplicaSet $ROLLOUT-$canary_hash scaled to zero" "0" 180 \
    k get replicaset "$ROLLOUT-$canary_hash" --output "jsonpath={.spec.replicas}"
  log "PASS  canary ReplicaSet $ROLLOUT-$canary_hash is scaled to zero"

  assert_stable_still_serving "$stable_before"
  log "Rehearsal passed: the bad release was stopped at the canary and rolled back automatically"
}

main "$@"
