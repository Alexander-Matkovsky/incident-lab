# Status

What is finished, what has only been written, and what the unfinished parts need. The measured
results are in the [README](README.md) table, which `lab publish` writes from `runs/`.

## Run and checked on one machine

- The service, the platform stand-ins and the five drills (`make drills`).
- Unit tests with the coverage gate (`make test`), lint and formatting (`make lint`).
- The alert rules are generated from `slo/slos.yaml` and checked for drift (`lab rules --check`).
- `scripts/validate_deploy.py` cross-checks the delivery files against each other and `docs/design.md`.
- `docker compose -f deploy/compose.yaml config` accepts the Compose file.
- The pinned GitHub Action commits were compared with their upstream tags.
- The incident page was looked at in a browser at desktop and phone width.

## Written, not run yet

| Part | What it needs |
|---|---|
| Container image and Compose stack | A running Docker engine and the images below |
| Kubernetes manifests, Argo Rollouts canary, Terraform | kind, kubectl, helm, terraform, and the node image below |
| Image scan | trivy |
| CI workflow | A GitHub repository to run in |
| Prometheus rules in a real Prometheus | The Compose stack, or promtool |

Images, compressed size for linux/arm64 as the registries report it:

| Image | Size | Used by |
|---|---|---|
| `python:3.13-slim-trixie` | 43 MB | Dockerfile base |
| `ghcr.io/astral-sh/uv:0.12.0` | 21 MB | Dockerfile build stage |
| `postgres:17-alpine` | 118 MB | Compose |
| `prom/prometheus:v3.17.0` | 109 MB | Compose |
| `grafana/grafana:13.4.1` | 475 MB | Compose |
| `jaegertracing/jaeger:2.23.0` | 53 MB | Compose |
| `curlimages/curl:8.24.0` | 11 MB | Rollout rehearsal |
| `kindest/node:v1.37.0` | 355 MB | kind cluster |

The Compose path is about 820 MB in total. The images inside the three Helm charts (cert-manager,
Argo Rollouts, kube-prometheus-stack) were not measured.

## Known gaps

- No drill fires `ServiceUnreachable`, `LatencyFastBurn` or the `SlowBurn` tickets. The README lists them.
- A leak faster than two minutes escapes `MemoryNearLimit`. An alert on restarts is the missing piece.
- The canary judges errors only. Watching memory during the canary is the next step.
- In Kubernetes the objectives are measured at the API pods, not at the ingress.
- The cert-manager `honorLabels` setting and the Kubernetes expressions of three alerts
  (`MemoryNearLimit`, `CertExpiringSoon`, `ServiceUnreachable`) have never met a real cluster.

## Next steps

1. Build the image and start the Compose stack; load the generated rules into Prometheus.
2. Apply the Kubernetes path to a kind cluster and run `scripts/ci/rollout_rehearsal.sh`.
3. Push to GitHub and let the CI workflow run once.
4. Add a drill for a total outage, so `ServiceUnreachable` stops being a guess.
