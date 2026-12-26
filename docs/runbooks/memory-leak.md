# Runbook: memory leak

**Alert:** `MemoryNearLimit` (ticket). **Protects:** availability.

A process is above 80% of its memory limit. At 100% it is killed and restarted. One restart costs
the requests that were in flight. A leak means it will happen again and again, each time a little
sooner under load.

## First steps

1. See which process and since when: `lab status` shows memory against the limit, the version and the restarts.
2. Compare with the last deploy. Memory that climbs steadily since a release is a leak in that release.
3. Roll back: `lab rollback`. Do not wait for a fix; the old version is known to be good.
4. Confirm memory is flat on the old version and the alert has cleared.

## Why a restart is not the fix

The platform already restarts the process at the limit. That keeps the service up, and it is also
what hides a leak for weeks: every restart resets the graph. Restarts for the reason `memory` in
`lab status` are the signal to act on.

## Why the rollout did not catch it

The canary analysis judges the error ratio, and a leaking version answers correctly until it is
killed. A canary would have to run for long enough, and watch memory, to catch this. That check is
not in the rollout today; it is the first follow-up this drill suggests.

## What this alert cannot see

The alert waits two minutes above 80% before it fires. A leak that goes from 80% to the limit
faster than that kills the process first, the usage drops, and the alert never fires. Nothing here
alerts on restarts themselves yet. Until it does, a rising restart count for the reason `memory` is
something a person has to notice.

In the lab one API process serves everything, so each kill is a second or two in which nothing
answers, and `ServiceUnreachable` may fire with it. In Kubernetes the other replicas keep answering.

## On Kubernetes

```bash
kubectl describe pods -n incident-lab -l app.kubernetes.io/name=api | grep -A4 "Last State"   # OOMKilled
kubectl get pods -n incident-lab -o wide        # RESTARTS column
kubectl argo rollouts undo api -n incident-lab
```
