# Progress

Working notes for whoever resumes this build. Updated at every checkpoint.

## State

- [x] Repository, dependencies (`uv sync`, Python 3.13, 35 packages in `.venv`)
- [x] Design contract: `docs/design.md`
- [ ] Core service: `config`, `events`, `telemetry`, `faults`, `store`, `api`, `worker`
- [ ] Edge and certificates: `edge`, `certs`
- [ ] Platform stand-ins: `platform/slo`, `platform/monitor`, `platform/supervisor`, `platform/stack`, `platform/rollout`
- [ ] Lab: `lab/load`, `lab/scenarios`, `lab/runner`, `lab/record`, `cli`
- [ ] Incident page: `site/` (subagent)
- [ ] Delivery files: `deploy/`, `.github/workflows/ci.yml` (subagent)
- [ ] Tests at 80% coverage
- [ ] Five drills pass, runs recorded in `runs/`
- [ ] README with diagram, decisions in `docs/decisions/`, runbooks in `docs/runbooks/`
- [ ] Sceptical review, fixes
- [ ] Page checked in the browser at desktop and phone sizes, screenshots sent

## Exact next step

Write the core service modules listed above, then `tests/` for them.

## Facts found on this machine (25 Dec 2026)

- Docker CLI and Colima are installed. Colima is stopped and nothing was started.
- Not installed: kubectl, kind, helm, terraform, trivy, promtool, PostgreSQL, Prometheus.
- So the lab runtime uses local processes and SQLite, and runs with nothing but Python.
- Container images, Kubernetes manifests, Terraform and the CI workflow are written but cannot be run here
  until Alexander approves the downloads. What exactly is unverified is listed in the README.

## Waiting for Alexander's OK

- Starting Colima and pulling images (python slim, postgres, prometheus, grafana, jaeger).
- Installing kind, kubectl, helm, terraform to exercise the Kubernetes path locally.
- Pushing to GitHub (needed for the CI workflow to run even once).
