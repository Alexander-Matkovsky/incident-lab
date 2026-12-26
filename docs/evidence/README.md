# Output of the container and cluster runs

Recorded on 2026-12-26 on a Linux x86_64 machine (Debian 12, 4 cores, Docker 27.5, Compose 2.32).
Tools: kind 0.33.0, kubectl 1.37.0, Helm 4.3.3, Terraform 1.17.3, Trivy 0.77.0. Home paths are
shortened to `~`. Nothing else was edited.

| File | What it is |
|---|---|
| `compose-check.txt` | `scripts/compose_check.sh` against a stack started from nothing |
| `compose-memory.txt` | Memory of each container shortly after start, next to its limit |
| `compose-rehearsal.txt` | `scripts/compose_rehearsal.sh`: the bad release with a real Prometheus alerting. One run |
| `image-scan.txt` | The Trivy gate of the CI workflow on the built image |
| `rollout-rehearsal-1.txt` | `scripts/ci/rollout_rehearsal.sh` on a kind cluster set up with the commands of the CI job |
| `rollout-rehearsal-2-terraform.txt` | The same script on a cluster built by `terraform apply` |
| `terraform-cycle.txt` | `terraform apply`, a look at the application, `terraform destroy`, each timed |
| `ci-run-1.txt` | The first run of the CI workflow on GitHub Actions: each job's result and the lines that matter |

Not in a file, read from the terminal during the second cluster run: a healthy release
(the same image, fault switched off) went through both canary steps and was promoted.

```
06:42:32Z released
06:42:42Z Progressing step=1 stable=c66588c99 current=bcb968595
06:44:23Z Progressing step=2 stable=c66588c99 current=bcb968595
06:44:33Z Progressing step=3 stable=c66588c99 current=bcb968595
06:46:04Z Progressing step=4 stable=c66588c99 current=bcb968595
06:46:24Z Healthy     step=4 stable=bcb968595 current=bcb968595
```

Two runs failed before these and are not shown as passes anywhere: the first image scan found
five fixable HIGH findings (all inside pip, since removed from the image), and the first
`terraform destroy` failed after ten minutes with "Error uninstalling release" (fixed in
`deploy/terraform/main.tf`, and `terraform-cycle.txt` is the run after the fix).
