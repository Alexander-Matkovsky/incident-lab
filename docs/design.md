# Design contract

Every other file in this repository has to agree with this page. If code and this page disagree, one of
them is a bug.

## The idea

An alert that has never fired is a guess. This lab makes each alert fire on purpose: it runs a small
order service, breaks it in five known ways, and records how long the system takes to notice and to
recover. The record is a JSON file per drill, and the incident page is drawn from those files only.

## The service

`POST /orders` accepts an order and puts a job on the queue in the same database transaction.
A worker claims the job, computes the total, and marks the order done. `GET /orders/{id}` reads it back.
The queue is a table (`jobs`) with leases, retries and a dead-letter state.

## Processes

| Process | Module | Listens on (env, default) | Health |
|---|---|---|---|
| api | `incidentlab.api` | `PORT` 8000 | `GET /healthz`, `GET /readyz` |
| worker | `incidentlab.worker` | `METRICS_PORT` 9100 | `GET /healthz` (503 when the job loop has stalled) |
| edge | `incidentlab.edge` | `EDGE_PORT` 8443 (HTTPS), `EDGE_ADMIN_PORT` 9101 (HTTP, internal) | `GET /healthz` on the admin port |
| monitor | `incidentlab.platform.monitor` | `MONITOR_PORT` 9102 | `GET /healthz` |
| supervisor | `incidentlab.platform.supervisor` | `SUPERVISOR_PORT` 9103 | `GET /healthz` |

All of them serve Prometheus text on `GET /metrics` (edge on the admin port).

On a laptop ("lab runtime") the supervisor starts the others as local processes and the ports are
`LAB_PORT_BASE` (47100) plus: api slot a +1, api slot b +2, worker +11, monitor +20, supervisor +30,
page +40, edge admin +80, edge HTTPS +443.

### Who plays which role

| Role | Lab runtime (runs anywhere Python runs) | Kubernetes |
|---|---|---|
| Restart on failed liveness, memory limit | `platform/supervisor.py` | kubelet, container limits |
| Scrape, evaluate SLO burn, fire alerts | `platform/monitor.py` | Prometheus with the generated rules |
| Canary steps, analysis, automatic rollback | `platform/rollout.py` plus edge weights | Argo Rollouts with an AnalysisTemplate |
| TLS, certificate renewal | `edge.py`, `certs.py` (a lab CA) | Ingress, cert-manager |
| Database and queue | SQLite file | PostgreSQL |

## Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | `sqlite:///.lab/lab.db` | SQLAlchemy URL. Containers use `postgresql+psycopg://...` |
| `DB_TIMEOUT_MS` | `300` | Lock and busy timeout. Past it the API answers 503 instead of hanging |
| `APP_VERSION` | `1.0.0` | Reported in logs, metrics and rollout events |
| `LAB_FAULTS` | empty | Comma list of bugs shipped on purpose: `error-burst`, `leak`, `poison-hang` |
| `JOB_LEASE_SECONDS` | `60` | How long a claimed job belongs to a worker before another may take it |
| `JOB_MAX_ATTEMPTS` | `3` | Attempts before a job is dead-lettered |
| `WORKER_STALL_SECONDS` | `30` | Worker `/healthz` fails when the loop made no progress for this long |
| `EDGE_UPSTREAMS` | `api=http://127.0.0.1:8000` | Comma list `name=url` |
| `EDGE_WEIGHTS` | first upstream 100 | Comma list `name=weight` |
| `EDGE_TLS_DIR` | `.lab/tls` | Holds `edge.pem` (key and certificate), `ca.pem`, `ca.key` |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | unset | When set, spans go to this OTLP HTTP endpoint |
| `LAB_SPANS_FILE` | unset | When set, spans are appended to this file as JSON lines |
| `LAB_EVENTS_FILE` | unset | When set, platform events are appended to this file as JSON lines |
| `LAB_STATE_DIR` | `.lab` | Database, logs, traces, certificates of the lab runtime |
| `LAB_PORT_BASE` | `47100` | See above |
| `HOST` | `0.0.0.0` | Listen address. The lab runtime sets `127.0.0.1` |
| `EDGE_CERT_SECONDS` | `7776000` (90 days) | Lifetime of a certificate the edge issues. 3600 in the lab |
| `EDGE_RENEW_CHECK_SECONDS` | `60` | How often the edge checks whether its certificate is due. 1 in the lab |
| `MONITOR_TARGETS` | empty | Comma list `name=url` of `/metrics` endpoints to scrape |
| `MONITOR_PROBE`, `MONITOR_CA` | unset | `host:port` of the edge to probe from outside, and the CA to trust |
| `MONITOR_INTERVAL` | `1` | Seconds between scrape and evaluation rounds |
| `SLO_FILE` | `slo/slos.yaml` | The objectives the monitor evaluates |
| `LAB_BOOT_OVERRIDES` | `{}` | JSON, per process extra environment at start (a drill's starting state) |

The lab monitor adds a `target` label to every sample it scrapes, as Prometheus adds `instance`, because
the two API slots export the same series names.

## Metrics that alerts and dashboards depend on

- edge: `edge_requests_total{upstream,method,code,code_class}`,
  `edge_request_duration_seconds` (histogram, label `upstream`, buckets 0.025 0.05 0.1 0.2 0.3 0.5 1 2 5),
  `edge_upstream_weight{upstream}`, `edge_upstream_retries_total{upstream}`,
  `edge_cert_renewal_failures_total`
- api: `http_requests_total{method,route,code}`, `http_request_duration_seconds` (histogram, label `route`),
  `queue_depth{status}`, `queue_oldest_age_seconds`, `db_errors_total{op}`, `app_info{version,faults}`
- worker: `jobs_processed_total{outcome}` with outcome `done`, `retried`, `dead` or `superseded`
  (finished after its lease ran out, so another worker's result counts),
  `job_wait_seconds` (histogram, buckets 0.1 0.25 0.5 1 2 5 10 30 60), `job_duration_seconds` (histogram)
- supervisor: `lab_process_up{process}`, `lab_process_restarts_total{process,reason}`,
  `lab_process_memory_utilisation{process}` (0 to 1 of the limit)
- monitor: `probe_success{target}`, `probe_cert_seconds_remaining{target}`, `slo_burn_rate{slo,window}`,
  `alert_firing{alertname}`

## Objectives and alerts

`slo/slos.yaml` is the only place objectives and alerts are defined. `lab rules` generates
`deploy/prometheus/rules.yaml` and `deploy/k8s/base/prometheusrule.yaml` from it. The lab monitor evaluates
the same file with every window divided by `time_compression` (60), so a one hour window lasts one minute
and a drill fits in two minutes.

An alert may carry its own expression per environment (`compose_expr`, `kubernetes_expr`) where the
signal has another source there. `ServiceUnreachable` is the outside probe in the lab, `up` of the edge
in Compose and "no API pod is ready" in Kubernetes.

## Rollout state

`rollout.json` in the state directory holds what the rollout promoted (`live`), what that replaced
(`previous`) and a rollout that has not finished (`canary`), each as slot, version and faults.
`lab rollback` acts on this file only: it removes an unfinished canary, or returns to `previous`, or
refuses. The edge writes its traffic split to `tls/weights.json` on every change and reads it at
start, so an edge restart keeps a promotion. `lab up` removes both files: a new session starts with
slot `a` live and no history.

## The five failures

| Id | What breaks | How it is caused | Expected alert | Heals by |
|---|---|---|---|---|
| `bad-release` | New version fails half of its writes | Canary started with `LAB_FAULTS=error-burst` | `CanaryAnalysisFailed` | Automatic rollback |
| `database-lock` | Writes time out | A migration holds the write lock | `AvailabilityFastBurn` | Runbook step: end the blocker |
| `stuck-queue` | Jobs stop flowing | One poison job hangs the worker | `QueueStalled` | Liveness restart, then dead-letter |
| `memory-leak` | API memory grows without bound | Release with `LAB_FAULTS=leak` | `MemoryNearLimit` | Restart at the limit, then runbook rollback |
| `expiring-certificate` | Certificate about to expire, renewal failing | Aged certificate, renewer loses the CA key | `CertExpiringSoon` | Runbook step: restore access, renew |

## Events

Every component appends one JSON object per line to `LAB_EVENTS_FILE`:

```json
{"ts": 1798222212.41, "source": "rollout", "kind": "rollback", "role": "mitigate", "text": "Canary 1.1.0 rolled back: 52% of its requests failed"}
```

`source` is one of `lab`, `operator`, `monitor`, `rollout`, `supervisor`, `edge`, `worker`, `migration`.
`role` is one of `inject`, `symptom`, `detect`, `mitigate`, `operator`, `recover`, `info`.
Alert events also carry `alert` and `state` (`firing` or `resolved`).

## Run record

A drill writes `runs/<scenario>/<run_id>.json`. `lab publish` bundles the latest run of each scenario,
with history, into `site/data/runs.json` and `site/data/runs.js` (the same document assigned to
`window.INCIDENT_LAB`, so the page also opens straight from the file system). The page reads nothing else.

```json
{
  "schema": 1,
  "generated_at": "2026-12-25T18:10:00Z",
  "commit": "a1b2c3d",
  "environment": {
    "runtime": "local processes on one machine",
    "machine": "macOS 27, arm64",
    "python": "3.13.7",
    "time_compression": 60,
    "load": "20 requests per second",
    "note": "Alert windows are compressed 60 to 1, so one hour of burn takes one minute."
  },
  "slos": [{"name": "availability", "objective": 0.995, "description": "..."}],
  "scenarios": [
    {
      "id": "bad-release",
      "title": "Bad release",
      "what_breaks": "A new version fails half of its writes.",
      "mechanism": "Version 1.1.0 is deployed as a canary with a bug switched on.",
      "healing": "self",
      "expected_alert": "CanaryAnalysisFailed",
      "protects": "availability",
      "runbook_path": "docs/runbooks/bad-release.md",
      "runbook_first_steps": ["Confirm the rollout was aborted", "..."],
      "command": "make drill S=bad-release",
      "history": {
        "runs": 3, "passed": 3,
        "detect_s": {"median": 8.4, "min": 7.9, "max": 9.2},
        "recover_s": {"median": 9.0, "min": 8.2, "max": 9.9}
      },
      "run": {
        "run_id": "20261225T181002Z-bad-release",
        "scenario": "bad-release",
        "started_at": "2026-12-25T18:10:02Z",
        "duration_s": 58.0,
        "passed": true,
        "marks": {"injected": 12.0, "detected": 20.4, "mitigated": 20.6, "recovered": 27.0},
        "durations": {"detect_s": 8.4, "mitigate_s": 8.6, "recover_s": 15.0},
        "impact": {"requests": 160, "failed": 8, "slow": 0, "window_s": 8.0},
        "orders": {"done": 575},
        "other_alerts": [],
        "events": [
          {"t": 12.0, "source": "lab", "role": "inject", "text": "Deployed 1.1.0 as a canary"},
          {"t": 20.4, "source": "rollout", "role": "detect", "text": "CanaryAnalysisFailed: 52% of canary requests failed"},
          {"t": 20.6, "source": "rollout", "role": "mitigate", "text": "Rolled back to 1.0.0"}
        ],
        "series": {
          "t": [0, 1, 2],
          "error_ratio": [0, 0, 0.05],
          "p95_ms": [21, 24, 22],
          "rps": [20, 20, 20],
          "queue_age_s": [0.1, 0.1, 0.2],
          "memory_ratio": [0.31, 0.31, 0.31],
          "cert_remaining_s": [3590, 3589, 3588],
          "canary_weight": [0, 0, 20]
        },
        "focus": {"series": "error_ratio", "label": "Failed requests", "unit": "percent", "threshold": null},
        "checks": [{"name": "Alert fired", "passed": true, "observed": "8.4 s", "limit": "30 s"}]
      }
    }
  ]
}
```

- All `t` values and `marks` are seconds since the drill started measuring. `durations` are seconds since
  `marks.injected`. `marks.resolved` and `durations.resolve_s` say when the expected alert cleared.
- `recovered` is the start of the first five seconds in a row in which no customer request failed and
  the scenario's own signal was back on the good side of its alert threshold. Samples are taken once a
  second, so recovery is known to the second, detection and mitigation to the millisecond of their events.
- `impact` counts the load generator's requests between injection and recovery (`window_s` seconds).
  Every request opens a new connection. A request succeeded when a valid order got 202 or a read of an
  accepted order got 200. Anything else is `failed`: another status, a timeout, a refused connection,
  a rejected certificate. `slow` is an answer that took over 500 ms.
- `orders` is where every order ended up for which the load generator holds a 202, counted by id
  after the load has stopped: `done`, `failed` (dead-lettered), `queued`, or `missing` when the
  database has no such order. `other_alerts` names every alert that fired besides the expected one.
- Each run also carries `commit` and `environment` (with `load_average`, the machine's one minute load
  when the record was written). The bundle shows those of the latest run.
- `history` covers every recorded run of the scenario. Failed runs count in `runs`; only passed runs
  enter the `detect_s` and `recover_s` spreads, which are `null` when there is none. A drill that
  could not be carried out leaves a short record with `aborted` (the reason) instead of a timeline.
  It counts in `runs` and in `history.aborted`, and is never the run the page draws.
- `marks.resolved` is when the expected alert last cleared, and only counts if it stayed clear until
  the run ended. A crash clears a memory alert too, so the first clearing proves nothing.
- `healing` is `self` (the system recovered without a person) or `runbook` (a scripted runbook step was
  needed; it appears as an event with role `operator`).
- A series value is `null` where nothing was sampled. `focus.unit` is `percent` (values are 0 to 1),
  `ms`, `s`, `ratio` (0 to 1 of a limit) or `x` (a burn rate). `series.burn_rate` is the lower of the
  two fast-burn windows of the protected objective: the alert fires exactly while it is above the threshold.
- `mitigated` may be `null` when recovery needed no separate mitigation.
