"""Stand-ins for the platform, so the lab runs anywhere Python runs.

Each module here does, in a few hundred lines, the one job a drill needs from a real platform piece:

    supervisor.py   restart on failed liveness or memory limit    (kubelet)
    monitor.py      scrape, evaluate burn rates, fire alerts      (Prometheus and Alertmanager)
    rollout.py      canary steps, analysis, automatic rollback    (Argo Rollouts)

They are not replacements for those tools. The manifests under deploy/ use the real ones.
"""
