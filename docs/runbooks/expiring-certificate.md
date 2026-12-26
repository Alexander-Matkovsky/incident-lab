# Runbook: expiring certificate

**Alert:** `CertExpiringSoon` (page). **Protects:** availability.

The certificate the edge presents is close to its expiry. Certificates here renew themselves when a
third of their lifetime is left, so this alert only fires when renewal has been failing. Nothing is
broken for customers yet. When the certificate expires, every client refuses to connect, and no
server-side metric will show a single error.

## First steps

1. Check the certificate and the renewer: `lab cert` shows the seconds left and whether the renewer can read the CA key.
2. Read the renewal error in the edge log (`renewal-failed` event). It names what the renewer could not do.
3. Give the renewer back what it lost: `lab cert restore-access`.
4. Confirm the renewal: a `renewed` event, and `lab cert` shows a full lifetime again.

## If renewal still fails

1. Issue a certificate by hand from a machine that can reach the CA and put it in place of `edge.pem`.
   The edge picks up a changed file within a second, without a restart.
2. If the certificate has already expired, customers are failing now: say so in the incident channel first.

## What the drill's number means

In the drill the certificate is given 45 seconds to live and the alert threshold is 25 seconds, held
for 2. Detection after about 22 seconds is therefore arithmetic, not speed. What the drill proves
is that the alert fires while the certificate is still valid, that the runbook step works, and that
no connection was refused in between.

## Why this needs a probe

The alert comes from a probe that connects to the edge from outside and reads the certificate it is
given. The edge's own metrics cannot see this failure: a client that rejects the certificate never
sends a request, so there is no error to count.

## On Kubernetes

```bash
kubectl get certificate -n incident-lab                 # READY and the renewal time
kubectl describe certificaterequest -n incident-lab     # why the last request failed
cmctl renew incident-lab-tls -n incident-lab
```

The usual causes there: the issuer's credentials were rotated, the DNS or HTTP challenge cannot be
completed, or the CA's rate limit was hit.
