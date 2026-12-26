# Runbook: database lock

**Alert:** `AvailabilityFastBurn` (page). **Protects:** availability.

The service is answering too many requests with a server error. This runbook starts from the symptom
and leads to the most likely cause in this system: something is holding the database write lock, so
every write times out after 300 ms and the API answers 503.

## First steps

1. Look at what fails: `lab status`, then the API log. `database unavailable` on writes while reads work means a lock.
2. Find who holds the lock: `lab migration status`.
3. End the holder: `lab migration stop`. Its transaction rolls back, nothing is half applied.
4. Watch the error ratio fall to zero and the alert clear within a few seconds.

## Telling a lock from other causes

| What you see | Likely cause |
|---|---|
| 503 on `POST /orders`, `GET` works, `db_errors_total` rising | Write lock held (this runbook) |
| 500 from one version only, right after a deploy | Bad release: [bad-release.md](bad-release.md) |
| 502 or 504 from the edge | The API is down or restarting: see `lab status` for restarts |
| Everything fails, the probe fails too | Nothing answers: [service-unreachable.md](service-unreachable.md) |

## The queue alert may page first

`QueueStalled` can fire as well, and when it does it comes a few seconds before this alert. The
worker needs the same write lock to claim a job, so a job that was waiting when the lock was taken
keeps waiting, while a burn rate needs time to build up. Whether a job was waiting at that moment
is chance: it happened in one of the three recorded drills. Two pages, one cause: when both fire,
start here. The queue alert clears by itself once the lock is gone.

## After the fix

1. Check that no accepted order was lost: `lab queue` must show the queue draining to zero.
2. Jobs that were running when the lock was taken are retried after their lease runs out. That is expected.
3. Do not run the migration again as it is. Rewrite it to work in small batches without one long transaction.

## On PostgreSQL

The service gives up on a lock after 300 ms, so a blocked statement is gone before you can look at
it. Look for the holder instead: the session with the oldest open transaction that holds a strong
lock on one of the two tables.

```sql
SELECT a.pid, now() - a.xact_start AS open_for, a.state, l.mode, c.relname, left(a.query, 60) AS query
FROM pg_locks l
JOIN pg_class c ON c.oid = l.relation
JOIN pg_stat_activity a ON a.pid = l.pid
WHERE c.relname IN ('orders', 'jobs') AND l.granted
  AND l.mode IN ('AccessExclusiveLock', 'ExclusiveLock', 'ShareRowExclusiveLock', 'ShareLock')
ORDER BY a.xact_start;

-- end the holder (its transaction rolls back)
SELECT pg_terminate_backend(<pid>);
```

## Why the page takes a while

The alert is a burn rate over two windows, so that a short blip does not page anyone. With a 99.5%
objective and half of all requests failing, the one hour window needs about nine minutes to cross
14.4 times the sustainable rate. That is the price of an alert that does not cry wolf.
