# Incident Lab

**An alert that has never fired is a guess.** This is a small order service that gets broken on
purpose, five different ways. Each failure has a command that causes it, the alert that must fire,
a runbook, and an automatic check that the system noticed and recovered. Every run is recorded, and
the incident page is drawn from those records and nothing else.

![The incident page: five failures on one time axis](docs/img/incident-page.jpg)

Each failure has its own sheet with the recording, the timeline and the checks
([desktop](docs/img/incident-sheet.jpg), [timeline and checks](docs/img/incident-timeline.jpg),
[phone](docs/img/incident-sheet-phone.jpg)).

The same failure in containers looks like this in [Grafana](docs/img/grafana-rehearsal.jpg), and
one order crossing edge, API, queue and worker looks like this in [Jaeger](docs/img/trace.jpg).

<!-- results:start (written by `lab publish` from runs/, do not edit) -->
| Failure | Alert that fired | Noticed | Recovered | Healed | Runs passed | Range over passed runs |
|---|---|---|---|---|---|---|
| [Bad release](docs/runbooks/bad-release.md) | `CanaryAnalysisFailed` | 6.3 s | 7.0 s | by itself | 3 of 3 | noticed 6.3 to 6.3 s, recovered 6.5 to 7.0 s |
| [Database lock](docs/runbooks/database-lock.md) | `AvailabilityFastBurn` | 10.6 s | 11.0 s | after one runbook step | 3 of 3 | noticed 10.6 to 10.7 s, recovered 11.0 to 11.0 s |
| [Stuck queue](docs/runbooks/stuck-queue.md) | `QueueStalled` | 6.6 s | 17.0 s | by itself | 3 of 3 | noticed 6.6 to 6.6 s, recovered 17.0 to 17.0 s |
| [Memory leak](docs/runbooks/memory-leak.md) | `MemoryNearLimit` | 33.8 s | 44.0 s | after one runbook step | 3 of 3 | noticed 33.8 to 34.8 s, recovered 44.0 to 44.2 s |
| [Expiring certificate](docs/runbooks/expiring-certificate.md) | `CertExpiringSoon` | 21.7 s | 22.4 s | after one runbook step | 3 of 3 | noticed 21.7 to 21.7 s, recovered 22.4 to 22.5 s |

Latest run of each drill, commit `dea21ff`, macOS 27.0.1, arm64, 20 requests per second. Lab time is compressed 60 to 1: these numbers show that the loop closes, not how fast production would be.
<!-- results:end -->

## Run it

Needs Python 3.12 or newer and [uv](https://docs.astral.sh/uv/). No containers, and no downloads
beyond the Python packages.

```bash
make setup                    # install into .venv
make up                       # start the service and its platform (Ctrl-C to stop)
make drill S=stuck-queue      # break it one way, in a fresh lab of its own, and record what happened
make drills                   # all five, then rebuild the page data
make page                     # the incident page on http://127.0.0.1:47140
make test                     # unit tests with the coverage gate
```

A drill takes about two minutes. It exits 0 when every check passed, 1 when one failed, 2 when it
could not be carried out.

The same service in containers, and on a local Kubernetes cluster, needs Docker:

```bash
docker compose -f deploy/compose.yaml up --build --wait -d   # PostgreSQL, Prometheus, Grafana, Jaeger
scripts/compose_check.sh                                     # five end to end checks of the running stack
scripts/compose_rehearsal.sh                                 # the bad release, with a real Prometheus alerting
terraform -chdir=deploy/terraform apply                      # kind cluster, operators and the manifests
bash scripts/ci/rollout_rehearsal.sh                         # the bad release, stopped by the canary analysis
```

## What is in it

```mermaid
flowchart LR
    load([load generator]) -->|HTTPS| edge
    subgraph service [The service]
        edge[edge<br/>TLS, traffic split] --> apiA[api, stable]
        edge -.->|canary share| apiB[api, new version]
        apiA --> db[(database<br/>orders + job queue)]
        apiB --> db
        worker --> db
    end
    subgraph platform [The platform]
        supervisor[supervisor<br/>probes, memory limit, restarts]
        monitor[monitor<br/>SLO burn rates, alerts]
        rollout[rollout<br/>canary steps, auto rollback]
    end
    supervisor -. restarts .-> service
    monitor -. scrapes and probes .-> service
    rollout -. shifts traffic .-> edge
    monitor --> events[[events.jsonl]]
    rollout --> events
    supervisor --> events
    events --> drill[drill runner] --> record[[runs/*.json]] --> page[incident page]
```

- **The service** (`src/incidentlab/`): an API that accepts orders, a worker that fulfils them, and
  a queue that is a table in the same database, so an order and its job are written in one
  transaction. Metrics, JSON logs and traces from every process.
- **The platform** (`src/incidentlab/platform/`): on a laptop, a few small modules play the roles
  that kubelet, Prometheus with Alertmanager, Argo Rollouts and an ingress with cert-manager play in
  a cluster. Each one is short enough to read in a sitting.
- **Objectives as code** (`slo/slos.yaml`): three SLOs and every alert in one file. The lab monitor
  evaluates it directly, and `lab rules` generates the Prometheus rules for containers and
  Kubernetes from it. The pages on the objectives are multi-window burn rates. Three more pages
  watch what a burn rate cannot see: a queue that starts nothing, a certificate that is running
  out, and a service nobody can reach.
- **The failure lab** (`src/incidentlab/lab/`): the five scenarios, the drill runner, the record
  format and the runbook commands.
- **Delivery** (`deploy/`, `.github/workflows/ci.yml`): one container image, Compose with
  Prometheus, Grafana and Jaeger, Kubernetes manifests with an Argo Rollouts canary, Terraform for
  a local cluster, and a CI workflow that tests, runs the drills, scans the image and rehearses a
  bad release on a real cluster.

## The five failures

| Drill | What breaks | What must notice | How it heals |
|---|---|---|---|
| `bad-release` | A new version fails half of its writes | The canary analysis of the rollout | Automatic rollback at 20% of traffic |
| `database-lock` | A migration holds the write lock | `AvailabilityFastBurn`, a burn-rate page | Runbook: end the migration |
| `stuck-queue` | One poisoned order hangs the worker | `QueueStalled` | Liveness restarts, then the job is dead-lettered after three attempts |
| `memory-leak` | A release leaks memory on every order | `MemoryNearLimit`, before the first kill | Runbook: roll back |
| `expiring-certificate` | Renewal fails silently and the certificate runs out | `CertExpiringSoon`, from an outside probe | Runbook: give the renewer its access back |

Runbooks are in [docs/runbooks](docs/runbooks). Every drill follows each order the service
accepted to its end by id, and fails if an alert fired that the scenario does not explain. Each
one also checks something specific to its failure, for example that the alert came before the damage.

Three things the drills made visible:

- A burn-rate page is slow on purpose. With a 99.5% objective and every write failing, the page
  comes after roughly ten minutes of real time. That is the price of an alert that does not flap,
  and the database-lock drill shows the number instead of tuning it away.
- The freshness objective counts jobs when they start. A stuck queue starts nothing, so that
  objective stays perfect during the outage. `QueueStalled` exists because of that blind spot.
- A release that leaks memory passes a canary that judges only errors. The drill promotes it, then
  catches it with the memory alert. Watching memory during the canary is the next step.

## What was run, and what was not

The lab and its drills ran on a Mac. The container and cluster paths ran on a second machine:
Linux x86_64, 4 cores, Docker 27. The CI workflow ran on GitHub's runners. The raw output is in
[`docs/evidence`](docs/evidence).

| Part | State |
|---|---|
| Service, platform stand-ins, five drills, incident page | Run. The numbers above are measured. |
| Unit tests and coverage gate | Run: 660 tests, 93% branch coverage, gate at 80%. |
| Container image and Compose stack | Built and run. `scripts/compose_check.sh` passes: an order over TLS is fulfilled by the worker through PostgreSQL, Prometheus scrapes all three targets, Grafana draws the dashboard, Jaeger holds a trace across edge, API and worker. |
| Alert rules in a real Prometheus | Loaded and evaluating: 8 in the Compose stack, all 10 in the cluster. `promtool` accepts them. |
| Bad release in containers | Run once. `AvailabilityFastBurn` fired 80 s after the faulty API started, and 382 of 1601 requests failed until the fix. The Prometheus was three minutes old, see the limits below. |
| Image scan | Trivy 0.77: no HIGH or CRITICAL finding that has a fix. The first scan found five, all inside pip, which the image no longer carries. Findings without a fix remain in the Debian base. |
| Kubernetes manifests and the canary | Applied to a kind cluster (Kubernetes 1.37). `rollout_rehearsal.sh` passed on two clusters: Argo Rollouts measured 58% and 51% failed requests on the canary and rolled back in 66 s, with 4 of 4 stable pods serving and 20 of 20 orders accepted. A healthy release was promoted through both steps in 3 min 52 s. |
| Terraform | `apply` builds the cluster, the image, three operators and the manifests from nothing, and `destroy` removes them. The first `destroy` hung, which is now fixed in `main.tf`. |
| CI workflow | Run on GitHub Actions. The first run passed all six jobs in eight and a half minutes: tests, the five drills, validation, image build and scan, the rollout rehearsal on a kind cluster (53% failed requests on the canary, rolled back in 71 s), and the image push. |
| Ingress | The kind cluster has no ingress controller, so the Ingress was accepted by the API and never served a request. |

Alerts that no drill has fired yet, so by this project's own rule they are still guesses:

- `ServiceUnreachable`, the page for a total outage. It exists because a burn rate divides by
  traffic and an outage has none. Its runbook is marked untested.
- `LatencyFastBurn`. No drill makes the service slow without making it fail.
- The three `SlowBurn` tickets. Their six hour window is six minutes in the lab, longer than a drill.
  `AvailabilitySlowBurn` did fire in the real Prometheus after each container rehearsal, as a side
  effect that no check asserts.

Known limits:

- Lab time is compressed 60 to 1 and the lab runs on SQLite. The times prove that the loop closes
  and in which order things happen. They are not production latency.
- Where a drill needs a person, a script runs the runbook's own command the moment its condition
  holds. Time to acknowledge a page is not measured.
- In Kubernetes the objectives are measured at the API pods, not at the ingress, so requests that
  never reach a pod are not counted there.
- The Compose rules leave out `MemoryNearLimit` and `CertExpiringSoon`: nothing in that stack
  exports a container limit or probes the certificate from outside.
- A burn rate page is slow for a partly broken release, by design. With an hour of healthy
  history, a release that fails a quarter of all requests needs about 18 minutes to push the one
  hour window over 14.4 times the budget. The 80 s above came from a Prometheus that had seen only
  three minutes of traffic. The canary analysis is what stops a bad release quickly.
- In Compose there is one API container, so replacing it is a few seconds of 502: 35 of 300
  requests failed right after the fix in the rehearsal. The cluster runs four pods behind a rollout.
- On a new cluster the migration Job fails twice before it succeeds, because the database's name
  does not resolve until its pod is ready. The Job's retries cover that, and the API waits for it.
- `MemoryNearLimit` waits two minutes. A leak that is faster than that kills the process before
  the alert fires, and nothing alerts on the restarts themselves yet.
- In the certificate drill the time to notice is arithmetic: the certificate gets 45 seconds, the
  threshold is 25. The drill proves the order of events, not a speed.
- The lab runs one API process, so a kill is a short outage. Requests in flight at a kill are
  lost, because the edge does not send a write twice. The memory-leak drill counts them.

## Reading order

1. [slo/slos.yaml](slo/slos.yaml): what is promised, and when someone gets paged.
2. [src/incidentlab/lab/scenarios.py](src/incidentlab/lab/scenarios.py): the five failures.
3. [src/incidentlab/lab/runner.py](src/incidentlab/lab/runner.py): how a drill measures.
4. [docs/decisions.md](docs/decisions.md): eleven decisions and what each one costs.
5. [docs/design.md](docs/design.md): ports, settings, event and record formats.

Built with AI assistance (Claude Code), under the author's direction.

Released under the [MIT License](LICENSE).
