# Design decisions

Each entry: the situation, what was chosen, and what it costs. Newest last.

## 1. The lab runs as local processes with small stand-ins for the platform

**Situation.** The point of the lab is to measure detection and recovery. That needs the whole loop
(scrape, evaluate, alert, restart, roll back) to run on any laptop in under two minutes per drill,
without pulling gigabytes of images first.

**Decision.** The service is ordinary twelve-factor code configured by environment variables. On a
laptop a supervisor starts it as local processes, and four small modules play the platform:
`supervisor.py` (kubelet), `monitor.py` (Prometheus and Alertmanager), `rollout.py` (Argo Rollouts),
`edge.py` with `certs.py` (ingress and cert-manager). The same code is packaged for containers and
Kubernetes under `deploy/`, where the real tools take those roles.

**Cost.** The drills prove the service's behaviour and the alert definitions, not the Kubernetes
manifests. The README says which parts were run and which were only written and validated.

## 2. The queue is a table in the database

**Situation.** An order and its job must be created together or not at all.

**Decision.** `jobs` is a table. The API inserts the order and the job in one transaction. A worker
claims the oldest job with `UPDATE ... WHERE id = (SELECT ... FOR UPDATE SKIP LOCKED)`, holds a lease,
and a job that fails or hangs three times is dead-lettered.

**Cost.** Throughput is bounded by the database, which is fine at this size. In exchange there is no
second system to run, no dual write, and "was any order lost?" is one SQL query that every drill runs.

## 3. Objectives live in one file, and the alerts are generated from it

**Situation.** Alert rules written by hand drift away from the objectives they are meant to protect.

**Decision.** `slo/slos.yaml` defines three objectives and every alert. `lab rules` generates the
Prometheus rules for containers and Kubernetes from it, and the lab monitor evaluates the same file.
CI fails when the generated files are stale. The alerts on the objectives are multi-window,
multi-burn-rate (14.4 times over 1 h and 5 min as a page, 6 times over 6 h and 30 min as a ticket).
Three threshold pages cover what a ratio cannot see: `QueueStalled`, `CertExpiringSoon` and
`ServiceUnreachable`. A total outage has no traffic, so it burns no budget at all.

**Cost.** Burn-rate alerts are slow on purpose. With a 99.5% objective and half of all requests
failing, the page comes after about nine minutes. The database-lock drill shows that number honestly
instead of tuning it away.

## 4. Time is compressed 60 to 1 in the lab, and the page says so

**Situation.** A one hour alert window cannot be rehearsed in a two minute drill.

**Decision.** The lab monitor divides every window and hold time by `time_compression: 60`. The
service's own timers (job lease, stall detection) run 15 times faster in `platform/stack.py`, and
the queue alert's lab threshold is scaled by the same 15, so the alert and the self-healing it
watches keep their production order: the page comes before the job is dead-lettered.

**Cost.** The recorded times are lab times. They show that the loop closes and in which order things
happen; they are not a promise about production latency. Every record carries the compression factor.

## 5. Customer-facing signals are measured at the edge, and from outside

**Decision.** Availability and latency are counted at the edge, where the customer's request arrives,
not inside the API. A probe connects from outside over TLS and reads the certificate it is given.

**Why.** A dead API reports no errors. An expired certificate produces no request at all. Both are
invisible to the service's own metrics.

## 6. The freshness objective has a known blind spot, covered by a second alert

**Situation.** "Jobs started within 2 s" is counted when a job starts. A stuck queue starts nothing,
so the ratio stays perfect until the queue moves again.

**Decision.** `QueueStalled` watches the age of the oldest waiting job, a gauge that grows while
nothing happens. The stuck-queue drill shows both: `QueueStalled` fires during the stall,
`FreshnessFastBurn` only after it.

## 7. Failures are real code paths, switched on by name

**Decision.** The three in-service bugs (`error-burst`, `leak`, `poison-hang`) are real misbehaving
code in `faults.py`, active only when listed in `LAB_FAULTS` at process start. Unknown names are
rejected. The other two failures (database lock, expiring certificate) are caused from outside and
need no bug in the service.

**Cost.** Fault code ships in the service. It is thirty lines, off by default, and visible in
`app_info` and `lab status` when on.

## 8. Fail fast when the database is unavailable

**Decision.** A write that cannot get its lock within 300 ms fails, and the API answers 503 with
`Retry-After`. Liveness does not touch the database; readiness does.

**Why.** A hung request holds a connection and tells the client nothing. And a liveness probe that
depends on the database turns a database problem into a restart storm.

## 9. A canary with no traffic fails

**Decision.** The rollout shifts 20%, then 50% of traffic to the new version and judges the error
ratio of that version only. Fewer than ten requests in a step is a failed step, not a passed one.

**Cost.** The analysis sees errors, nothing else. The memory-leak drill shows a release that passes
its canary and still has to be rolled back. Watching memory during the canary is the obvious next step.

## 10. A drill records what happened, and a person's time is left out

**Decision.** Each drill starts a fresh lab, waits for a boring baseline, injects one failure and
writes one JSON record. Every time in it comes from an event another process wrote or from a request
the load generator timed. Where a runbook step is needed, the drill runs the runbook's own command
the moment its condition holds.

**Cost.** For the three failures that need a person, "time to recover" is the machine part only:
detection plus the time the fix takes to work. Time to acknowledge a page is not measured, and the
page says so.

## 11. A rollback only goes to a version that was promoted

**Situation.** The first rollback picked "the other slot". After an automatic rollback the other
slot is the release that was just rejected, so the escape hatch could send all traffic to the bug.
A review caught it; no drill had.

**Decision.** The rollout writes down what it promoted, what that replaced, and what it is in the
middle of. `lab rollback` reads that file. During an unfinished rollout it removes the canary.
Otherwise it restarts the replaced version with the settings it was promoted with. With nothing
to go back to it refuses and changes nothing. A deploy refuses to start while another is unfinished,
and the edge writes its traffic split to disk so a restart does not undo a promotion.

**Cost.** One more small file of state, and one level of history: there is no "two versions back".

## Left out on purpose

- Authentication, rate limiting and multi-tenant concerns: the subject is operations, not the API.
- Several replicas per service in the lab runtime: one of each keeps cause and effect readable.
- A second database engine in the lab: SQLite gives the same lock, lease and transaction behaviour
  the drills need. PostgreSQL is wired in for the container and Kubernetes paths.
