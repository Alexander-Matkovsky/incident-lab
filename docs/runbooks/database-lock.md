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
| 500 from one version only, right after a deploy | Bad release: `lab rollback` |
| 502 or 504 from the edge | The API is down or restarting: see `lab status` for restarts |
| Everything fails, the probe fails too | Edge or certificate: [expiring-certificate.md](expiring-certificate.md) |

## After the fix

1. Check that no accepted order was lost: `lab queue` must show the queue draining to zero.
2. Jobs that were running when the lock was taken are retried after their lease runs out. That is expected.
3. Do not run the migration again as it is. Rewrite it to work in small batches without one long transaction.

## On PostgreSQL

```sql
-- who is blocked, and by whom
SELECT pid, pg_blocking_pids(pid) AS blocked_by, state, left(query, 60) AS query
FROM pg_stat_activity WHERE cardinality(pg_blocking_pids(pid)) > 0;

-- end the blocker (its transaction rolls back)
SELECT pg_terminate_backend(<pid>);
```

## Why the page takes a while

The alert is a burn rate over two windows, so that a short blip does not page anyone. With a 99.5%
objective and half of all requests failing, the one hour window needs about nine minutes to cross
14.4 times the sustainable rate. That is the price of an alert that does not cry wolf.
