# Runbook: service unreachable

**Alert:** `ServiceUnreachable` (page). **Protects:** availability.

Nothing answers from outside. This alert exists because the burn-rate alerts are blind here: they
divide failed requests by all requests, and when no request arrives there is nothing to divide.
A complete outage would otherwise be the quietest incident of all.

No drill fires this alert yet. Treat the steps below as untested.

## First steps

1. See what is running: `lab status`. A stopped or restarting edge, or no API process that is ready, explains it.
2. Ask from outside, the way a customer does: `curl --cacert .lab/tls/ca.pem https://localhost:47143/healthz`.
3. A certificate error on that request means the certificate, not the service: [expiring-certificate.md](expiring-certificate.md).
4. If a release is in progress, take it out: `lab rollback`.

## Telling the causes apart

| What you see | Likely cause |
|---|---|
| Connection refused | The edge is not running. Its log says why it stopped |
| Certificate rejected | Expired or wrong certificate: [expiring-certificate.md](expiring-certificate.md) |
| 502 from the edge | No API process is ready. Look at its restarts and their reasons |
| 503 on writes only | Not this alert: [database-lock.md](database-lock.md) |

## On Kubernetes

The rule there asks whether any API pod is ready.

```bash
kubectl get pods -n incident-lab -l app.kubernetes.io/name=api
kubectl describe pods -n incident-lab -l app.kubernetes.io/name=api | grep -A6 "Conditions"
kubectl argo rollouts get rollout api -n incident-lab
```

Pods that run but are not ready have a failing readiness probe. Here that probe checks the
database, so start with the database.
