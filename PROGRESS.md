# Progress

Brief: portfolio DevOps sample. A small order service, broken on purpose in five ways, with the alerts,
runbooks and recorded timelines an on-call team needs. Contract: `docs/design.md`.

Last update: 2026-12-25, stopped by the usage limit in the middle of the drill engine.

## Done (committed)

- [x] Tool check, plan, design contract, SLO spec (`slo/slos.yaml`)
- [x] Service: `api.py`, `worker.py`, `store.py` (queue in the database), `faults.py`, `telemetry.py`,
      `events.py`, `config.py`, `certs.py`, `edge.py`
- [x] Platform stand-ins: `platform/supervisor.py`, `monitor.py`, `rollout.py`, `slo.py`, `stack.py`
- [x] `lab/__init__.py`, `lab/load.py` (open-loop load generator)
- [x] `ruff check src` passes. Nothing has been run end to end yet. No tests yet. No measurements yet.

## In progress, not finished

- Subagent "Build incident page frontend": owns `site/index.html`, `site/style.css`, `site/app.js`,
  `site/data/sample.js`. Was still running when the limit hit. Check what exists, finish or restart.
- Subagent "Write delivery and infrastructure files": owns `deploy/**`, `.dockerignore`,
  `.github/workflows/ci.yml`, `scripts/ci/rollout_rehearsal.sh`, `scripts/validate_deploy.py`.
  Was still running. Nothing of it was on disk at the last check. Check, finish or restart.

## Exact next step

Write the remaining source files (the gate facts for `migration.py` and `Makefile` are already stated):

1. `src/incidentlab/lab/migration.py`: `python -m incidentlab.lab.migration --database-url --pid-file
   --hold-seconds 120`. SQLAlchemy engine with `isolation_level="AUTOCOMMIT"`, then `BEGIN IMMEDIATE`
   (SQLite) or `BEGIN` + `LOCK TABLE orders, jobs IN EXCLUSIVE MODE` (PostgreSQL), hold until SIGTERM,
   `ROLLBACK`. Writes a pid file. Helpers `running_pid(pid_file)` (check the command line with psutil)
   and `stop(pid_file)`.
2. `src/incidentlab/lab/runbook.py`: what the runbooks tell a person to do, as functions used by both the
   CLI and the scripted operator: `end_blocking_migration`, `restore_ca_access` (chmod 600 `ca.key`),
   `queue_report`, `cert_report`.
3. `src/incidentlab/lab/scenarios.py`: five `Scenario` objects (id, title, what_breaks, mechanism,
   healing, expected_alert, protects, focus, baseline_seconds, detect/recover budgets, boot_overrides,
   inject, respond, respond_ready, mitigated_by, healthy).
   - bad-release: `rollout.deploy(client, "1.1.0", "error-burst")`; mitigated by the rollout `rollback` event.
   - database-lock: start the migration; baseline 60 s (the full 1 h window, or detection is flattered);
     operator ends the migration; focus series `burn_rate` with the fast-burn threshold.
   - stuck-queue: boot override `worker: LAB_FAULTS=poison-hang`, send one order with SKU `POISON`;
     mitigated by the `dead-letter` event; healthy when queue age is under 2 s.
   - memory-leak: `rollout.deploy(client, "1.2.0", "leak")` (the canary passes, a leak is not an error);
     operator rolls back after the alert and the first `restart` with reason `memory`.
   - expiring-certificate: copy the CA into a scratch dir inside the state dir, `chmod 000` the real
     `ca.key`, issue an aged certificate (`valid_for=45`, `already_used=3555`) in the scratch dir,
     `os.replace` it over `tls/edge.pem`; operator restores access; recovered on the `renewed` event.
4. `src/incidentlab/lab/runner.py`: fresh state dir under `.lab/drills/<run_id>`, port base 47300, check
   ports are free, start `python -m incidentlab.cli up` in its own session, wait ready, start `Load`
   (20 rps), sample once a second in a thread (load stats, monitor snapshot), baseline and steady-state
   gate, emit the inject event, wait for the expected alert in the events file, run the scripted operator
   step with an `operator` event, find the first 5 consecutive healthy seconds, wait for the alert to
   resolve, check no accepted order was lost (add `Store.order_counts()`), stop everything, write the record.
   Operator steps run the moment their condition holds, and the page must say a person would be slower.
5. `src/incidentlab/lab/record.py`: write `runs/<scenario>/<run_id>.json`, history (median, min, max),
   bundle to `site/data/runs.json` and `runs.js`, runbook first steps parsed from `docs/runbooks/<id>.md`.
6. `src/incidentlab/cli.py`: `up`, `migrate`, `status`, `load`, `deploy`, `rollback`, `rules [--check]`,
   `drill NAME`, `drills`, `scenarios`, `publish`, `page`, `migration status|stop`, `queue`, `cert`.
7. Monitor: add burn rates per objective and window to `Monitor.view()` so the runner can record them.
8. `Makefile`: `up`, `drill S=...`, `drills`, `test`, `page`, `rules`.

Then: boot with `LAB_STATE_DIR=<fresh dir> LAB_PORT_BASE=47300 .venv/bin/python -m incidentlab.cli up`,
measure the idle API memory and tune `API_MEMORY_LIMIT_MB` in `platform/stack.py` (the "70 MB" comment
there is NOT measured yet), run the five drills, record runs, generate rules with `lab rules`.

## After that

- [ ] Review subagent files, run `scripts/validate_deploy.py` and `docker compose -f deploy/compose.yaml config -q`
- [ ] Incident page on real runs only (no invented numbers shown as real)
- [ ] Tests to 80% coverage (`uv run pytest --cov`)
- [ ] README with diagram and a verified / not yet run table, decisions in `docs/decisions/`,
      five runbooks in `docs/runbooks/`, update `docs/design.md` (new env vars, `target` label)
- [ ] Sceptical SRE review and fixes
- [ ] Page checked in the built-in browser at desktop and phone sizes, screenshots to Alexander
- [ ] Final report: what works, what does not, what to be able to explain in an interview

## Machine facts

- Python 3.13.7 through `uv` (`.venv`, 35 packages). Run tools as `.venv/bin/...`.
- Installed: docker CLI, docker compose 5.5.0, colima (stopped, never started by this work).
- Not installed: kind, kubectl, helm, terraform, trivy, PostgreSQL, Prometheus.
- GateGuard hook: the first Bash command and the first Write of each new file are blocked until the
  request and the file's callers, schema and instruction are stated. `rm -rf` is blocked: use fresh directories.
- Other sessions render video: keep CPU use light.

## Waiting for Alexander's OK (nothing below has been done)

- Start Colima and pull images (python slim, postgres, prometheus, grafana, jaeger) to run the container stack
- Install kind, kubectl, helm, terraform to run the Kubernetes path
- Push to GitHub so the CI workflow can run
