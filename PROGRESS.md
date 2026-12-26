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

## Run and checked on a second machine (Linux x86_64, Docker 27)

- The image builds, and the Compose stack starts healthy (`scripts/compose_check.sh`, five checks).
- The generated rules load into a real Prometheus and every one evaluates; `promtool` accepts them.
- The bad release in containers (`scripts/compose_rehearsal.sh`): the page fired after 80 s.
- The Trivy gate of the CI workflow passes on the image.
- The Kubernetes manifests apply to a kind cluster, and `scripts/ci/rollout_rehearsal.sh` passed on
  two clusters. A healthy release was promoted through both canary steps.
- All ten alerts load in the cluster's Prometheus and evaluate. The certificate expiry, pod
  readiness, container memory and queue age metrics they read were checked to have data.
- `terraform apply` and `terraform destroy` both complete.

## Run on GitHub Actions

- The CI workflow ran on the first push and all six jobs passed: tests (660, coverage 93.5%), the
  five drills on the runner, validation, image build and Trivy gate, the rollout rehearsal on a kind
  cluster, and the image push to the registry. Summary in `docs/evidence/ci-run-1.txt`.

What running it found and fixed: Grafana could not start its Prometheus plugin on a read-only
filesystem, and its unused plugins filled the memory limit; five fixable HIGH findings sat inside
pip in the image; the CI cluster did not scrape cert-manager, so `CertExpiringSoon` had no data
there; `terraform destroy` hung on a finalizer. The output of each run is in `docs/evidence`.

## Written, not run yet

| Part | What it needs |
|---|---|
| Ingress | An ingress controller in the cluster |
| The image on arm64 | The container path ran on x86_64 only |

## Known gaps

- No drill fires `ServiceUnreachable`, `LatencyFastBurn` or the `SlowBurn` tickets. The README lists them.
- A leak faster than two minutes escapes `MemoryNearLimit`. An alert on restarts is the missing piece.
- The canary judges errors only. Watching memory during the canary is the next step.
- In Kubernetes the objectives are measured at the API pods, not at the ingress.
- The container rehearsal ran once, against a Prometheus with three minutes of history.
- In the cluster the alerts were loaded and have data, but none of them was made to fire on purpose
  there. Only the canary analysis was.

## Next steps

1. Add a drill for a total outage, so `ServiceUnreachable` stops being a guess.
2. Run the five drills against the Compose stack, not only the bad release.
3. Put an ingress controller in the kind cluster, so the Ingress serves a request.
