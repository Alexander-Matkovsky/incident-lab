# Runbook: bad release

**Alert:** `CanaryAnalysisFailed` (ticket). **Protects:** availability.

A new version was rolled out to a small share of traffic, too many of its requests failed, and the
rollout sent all traffic back to the old version and stopped the new one. By the time you read this
the service is already healthy. Your job is to confirm that, and to stop the same release from being
tried again.

## First steps

1. Confirm the rollback finished: `lab status` must show all traffic on the old version and no alert firing.
2. Read why the analysis failed: the `CanaryAnalysisFailed` event says what share of the canary's requests failed.
3. Find the failing requests of the new version in its log and traces (`.lab/logs/api-b.log`, `.lab/spans.jsonl`).
4. Stop the pipeline from retrying the same release, and open a ticket with the evidence.

## What customers saw

Only the canary's share of traffic was exposed (20% at the first step), and only for one analysis
interval. If the failed share was much larger than that, the rollback did not work: treat it as an
incident and go to [database-lock.md](database-lock.md) for the general availability steps.

## If the rollback did not happen

1. Roll back by hand: `lab rollback`. While a rollout is unfinished this removes the canary and gives
   the promoted version all traffic. It never moves traffic to a version that was not promoted before.
2. Check the edge weights again with `lab status`.

`lab rollback` after the automatic rollback has finished does something else: it returns to the
version before the one that is live now. If there is none it refuses and changes nothing.

## On Kubernetes

The same steps with Argo Rollouts:

```bash
kubectl argo rollouts get rollout api -n incident-lab
kubectl argo rollouts abort api -n incident-lab      # only if it did not abort by itself
kubectl argo rollouts undo api -n incident-lab
```

## Why the canary can miss things

The analysis only looks at the error ratio of the new version. A release that is slow, or that
leaks memory, passes it. See [memory-leak.md](memory-leak.md) for exactly that case.
