# Runbook: stuck queue

**Alert:** `QueueStalled` (page). **Protects:** freshness.

Orders are accepted but not fulfilled. The oldest waiting job keeps getting older, which means the
worker has stopped taking jobs. The API is fine, so customers see no error. They see orders that
stay "queued".

## First steps

1. Look at the queue: `lab queue` shows the depth, the age of the oldest waiting job and the dead letters.
2. Look at the worker: `lab status` shows its restarts. Restarts for `liveness` mean it hangs on a job.
3. Wait for the third attempt. A job that hangs the worker three times is dead-lettered and the queue moves again.
4. Confirm the backlog drains, then read the dead letter: that order needs a person.

## What the platform does by itself

1. The worker's liveness probe fails once the job loop has made no progress for a while.
2. The supervisor (the kubelet, on Kubernetes) kills and restarts the worker.
3. The poison job's lease runs out, the restarted worker claims it again and hangs again.
4. After `JOB_MAX_ATTEMPTS` (3) the job is moved to the dead letters and its order is marked failed.

If the queue is still stuck after that, the cause is not one bad job: check the database
([database-lock.md](database-lock.md)) and whether the worker can start at all.

## To unblock by hand

There is deliberately no command that deletes a job. If the job must go before its third attempt,
scale the worker to zero, dead-letter the job and fail its order in one transaction, and scale up
again. Both rows, or the order stays "queued" forever:

```sql
BEGIN;
UPDATE jobs SET status = 'dead', leased_until = NULL, last_error = 'dead-lettered by hand'
WHERE id = <job id> RETURNING order_id;
UPDATE orders SET status = 'failed' WHERE id = '<that order_id>';
COMMIT;
```

## If `AvailabilityFastBurn` is firing too

Then the queue is not the problem. The worker cannot claim jobs because the database refuses
writes: go to [database-lock.md](database-lock.md).

## A second alert arrives late

`FreshnessFastBurn` usually fires when the queue starts moving again, not while it is stuck. The
freshness objective counts jobs when they start, and a stuck queue starts nothing, so there is
nothing to count until the backlog is worked off. That blind spot is why `QueueStalled` exists.

## On Kubernetes

```bash
kubectl get pods -n incident-lab -l app.kubernetes.io/name=worker    # restart count
kubectl logs -n incident-lab deploy/worker --previous                # what it was doing when it hung
```
