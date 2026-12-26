# Progress

Last updated: 2026-12-26, about 02:15 local. Stopped by the usage limit in the middle of step 8.

## State in one paragraph

The lab works end to end on local processes: `lab up`, five drills, records, incident page. All five
drills passed twice as development runs (records in the session scratchpad, not in `runs/`). The
delivery files are written and statically validated, never executed. `runs/` is still empty on
purpose: recorded runs are made once, from a clean commit, when the code is frozen.

## Done and committed

- Service, platform stand-ins, load generator, drill engine, five scenarios, runbooks, CLI, Makefile.
- Delivery: Dockerfile, Compose, Kubernetes with Argo Rollouts canary, Terraform, CI workflow,
  `scripts/validate_deploy.py` (passes), all nine pinned GitHub Action commits checked against upstream.
- Rule generator renders per environment (`kubernetes:` selectors, `kubernetes_expr`); rules regenerated.
- Incident page (`site/`), sample-data fallback removed, chart trimmed to 15 s before injection.
- README with a generated results block (`lab publish` fills it), `docs/decisions.md`, `docs/design.md`.

## Not done yet, in order

1. Tests: a subagent was writing `tests/` (untracked, state unknown). Run
   `.venv/bin/pytest --cov -m "not drill"`, fix, reach 80%. Add tests for `record.results_table`,
   `record.write_results`, `record.commit` and the `URLError` message in `cli.main`.
2. Confirm the second development run of `memory-leak` and `expiring-certificate` passed
   (scratchpad `drills-2.log`) after the monitor change (burn alerts wait for a full long window)
   and the 60 s baseline for every scenario.
3. Freeze, commit, then record: `lab drills` three times into `runs/`, `lab publish`, commit the
   records, `site/data/runs.*` and the README table. The commit in the records must not say `-dirty`.
4. Browser check of the page at desktop and phone width with the real records (reload without cache:
   the page server sends no cache headers). Save `docs/img/incident-page.png`, which the README shows.
5. Sceptical SRE review of `src/` and `deploy/`, fix findings.
6. Final report with screenshots.

## Needs Alexander's OK (nothing here was done)

- Start Colima and pull images: python:3.13-slim-trixie, ghcr.io/astral-sh/uv:0.12.0,
  postgres:17-alpine, prom/prometheus:v3.17.0, grafana/grafana:13.4.1, jaegertracing/jaeger:2.23.0.
  Sizes not measured yet.
- Install kind, kubectl, helm, terraform, trivy to run the Kubernetes path locally.
- Push to GitHub so the CI workflow can run.

## Notes for whoever continues

- Development data must never be published: `site/data/` is empty now and is filled only by
  `lab publish` from `runs/`.
- Drills use port base 47300, the interactive lab 47100, the page 47140.
- The GateGuard hook blocks the first Bash command and the first write of each new file: state the
  request and what the file is for, then retry.
