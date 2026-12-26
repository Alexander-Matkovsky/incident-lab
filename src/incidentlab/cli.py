"""The `lab` command: run the lab, break it, and follow a runbook.

lab up                      start the service and its platform in the foreground
lab load                    send steady traffic
lab status                  processes, traffic split, firing alerts
lab deploy --version X      progressive rollout with automatic rollback
lab rollback                go back to the previous version
lab drill NAME | lab drills run one failure drill, or all five, and record the result
lab publish | lab page      build the incident page data, serve the page
lab rules [--check]         generate the Prometheus rules from slo/slos.yaml
lab migration | queue | cert   what the runbooks ask a person to look at and do
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import http.server
import json
import os
import sys
import time
import urllib.error
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from sqlalchemy.engine import make_url

from incidentlab import certs, config
from incidentlab.lab import record, runbook, runner, scenarios
from incidentlab.lab.load import Load
from incidentlab.platform import rollout, slo, supervisor
from incidentlab.platform.stack import REPO_ROOT, LabClient, Layout
from incidentlab.store import Store

SITE_DIR = REPO_ROOT / "site"
README = REPO_ROOT / "README.md"
RUNS_DIR = REPO_ROOT / "runs"


def _say(text: str = "") -> None:
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def _layout() -> Layout:
    return Layout.from_env(os.environ)


def _client() -> LabClient:
    return LabClient(_layout().ports)


def _lab_events() -> None:
    """Send this command's events to the running lab's file, so they show up in its timeline."""
    os.environ.setdefault("LAB_EVENTS_FILE", str(_layout().events_file))


# --- running the lab ------------------------------------------------------------------------------


def cmd_up(_args: argparse.Namespace) -> int:
    layout = _layout()
    _say(f"Starting the lab. Service: {layout.edge_url}  (trust {layout.tls_dir / certs.CA_CERT})")
    _say("Stop with Ctrl-C. In another terminal: `lab load`, `lab status`, `lab drill bad-release`.")
    supervisor.main()
    return 0


def cmd_migrate(_args: argparse.Namespace) -> int:
    # The database the service itself would use: DATABASE_URL when set, else the lab's SQLite file.
    url = make_url(config.load("migrate").database_url)
    if url.get_backend_name() == "sqlite" and url.database:
        Path(url.database).parent.mkdir(parents=True, exist_ok=True)
    with Store(url.render_as_string(hide_password=False)) as store:
        store.create_schema()
    _say(f"Schema is in place in {url.render_as_string(hide_password=True)}")
    return 0


def cmd_status(_args: argparse.Namespace) -> int:
    client = _client()
    for name, state in client.status().items():
        health = "ready" if state["ready"] else "running" if state["running"] else "stopped"
        memory = f"  {state['memory_mb']:.0f}/{state['memory_limit_mb']} MB" if state["memory_limit_mb"] else ""
        faults = f"  faults: {state['faults']}" if state["faults"] else ""
        _say(f"{name:<10} {health:<8} version {state['version']}  restarts {state['restarts']}{memory}{faults}")
    _say("traffic    " + ", ".join(f"{slot} {weight}%" for slot, weight in client.weights().items()))
    firing = client.snapshot()["firing"]
    _say("alerts     " + (", ".join(f"{alert['alert']} ({alert['severity']})" for alert in firing) or "none firing"))
    return 0


def cmd_load(args: argparse.Namespace) -> int:
    layout = _layout()
    load = Load(layout.edge_url, str(layout.tls_dir / certs.CA_CERT), rps=args.rps)
    load.start()
    started = time.time()
    _say(f"Sending {args.rps:g} requests per second to {layout.edge_url}. Stop with Ctrl-C.")
    try:
        while args.seconds is None or time.time() - started < args.seconds:
            time.sleep(5)
            stats = load.stats(time.time() - 5, time.time())
            _say(f"last 5 s: {stats.requests} requests, {stats.failed} failed, p95 {stats.p95_ms} ms")
    except KeyboardInterrupt:
        pass
    finally:
        load.stop()
    return 0


def cmd_deploy(args: argparse.Namespace) -> int:
    _lab_events()
    try:
        outcome = rollout.deploy(_client(), args.version, _layout().rollout_file, args.faults)
    except rollout.RolloutError as error:
        _say(str(error))
        return 2
    _say(f"{'Promoted' if outcome.promoted else 'Rolled back'}: {outcome.reason}. Live version: {outcome.version}")
    return 0 if outcome.promoted else 1


def cmd_rollback(_args: argparse.Namespace) -> int:
    _lab_events()
    try:
        outcome = rollout.rollback(_client(), _layout().rollout_file)
    except rollout.RolloutError as error:
        _say(str(error))
        return 2
    _say(f"Live version: {outcome.version} ({outcome.reason})")
    return 0


# --- drills and their records ---------------------------------------------------------------------


def cmd_scenarios(_args: argparse.Namespace) -> int:
    for scenario in scenarios.SCENARIOS:
        healing = "heals by itself" if scenario.healing == "self" else "needs one runbook step"
        _say(f"{scenario.id:<22} {scenario.expected_alert:<22} {healing}")
        _say(f"{'':<22} {scenario.what_breaks}")
    return 0


def _run_drill(scenario: scenarios.Scenario, args: argparse.Namespace) -> bool:
    options = runner.Options(port_base=args.port_base, rps=args.rps, runs_dir=args.runs_dir, keep_state=args.keep)
    _say(f"Drill {scenario.id}: {scenario.what_breaks}")
    result, path = runner.run(scenario, options)
    for check in result["checks"]:
        _say(
            f"  {'pass' if check['passed'] else 'FAIL'}  {check['name']}: {check['observed']} (limit: {check['limit']})"
        )
    durations, impact = result["durations"], result["impact"]
    _say(
        f"  detected after {durations['detect_s']} s, healthy after {durations['recover_s']} s, "
        f"{impact['failed']} of {impact['requests']} requests failed"
    )
    _say(f"  {'PASSED' if result['passed'] else 'FAILED'}  record: {path}")
    return result["passed"]


def cmd_drill(args: argparse.Namespace) -> int:
    try:
        return 0 if _run_drill(scenarios.BY_ID[args.name], args) else 1
    except scenarios.DrillError as error:
        _say(f"Drill not carried out: {error}")
        return 2


def cmd_drills(args: argparse.Namespace) -> int:
    try:
        results = [_run_drill(scenario, args) for scenario in scenarios.SCENARIOS]
    except scenarios.DrillError as error:
        _say(f"Drill not carried out: {error}")
        return 2
    _say(f"{sum(results)} of {len(results)} drills passed")
    return 0 if all(results) else 1


def cmd_publish(args: argparse.Namespace) -> int:
    spec = slo.load(_layout().slo_file)
    document = record.bundle(args.runs_dir, scenarios.SCENARIOS, spec, REPO_ROOT, time.time())
    written = record.publish(document, SITE_DIR)
    recorded = sum(1 for entry in document["scenarios"] if entry["run"])
    _say(f"{recorded} of {len(document['scenarios'])} scenarios have a recorded run")
    _say("Wrote " + ", ".join(str(path.relative_to(REPO_ROOT)) for path in written))
    if record.write_results(document, README):
        _say("Updated the results table in README.md")
    return 0


def cmd_page(args: argparse.Namespace) -> int:
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(SITE_DIR))
    with http.server.ThreadingHTTPServer(("127.0.0.1", args.port), handler) as server:
        _say(f"Incident page: http://127.0.0.1:{args.port}/  (Ctrl-C to stop)")
        with contextlib.suppress(KeyboardInterrupt):
            server.serve_forever()
    return 0


def cmd_rules(args: argparse.Namespace) -> int:
    spec = slo.load(_layout().slo_file)
    if args.check:
        stale = slo.outdated(spec, REPO_ROOT)
        for path in stale:
            _say(f"out of date: {path} (run `lab rules`)")
        return 1 if stale else 0
    for path in slo.write(spec, REPO_ROOT):
        _say(f"wrote {path}")
    return 0


# --- what the runbooks ask for --------------------------------------------------------------------


def cmd_migration(args: argparse.Namespace) -> int:
    layout = _layout()
    if args.action == "status":
        pid = runbook.blocking_migration(layout)
        _say(f"A migration is running and holds the write lock: pid {pid}" if pid else "No migration is running")
        return 0
    _lab_events()
    try:
        _say(f"Ended migration pid {runbook.end_blocking_migration(layout)}. Its transaction was rolled back")
    except LookupError as error:
        _say(str(error))
        return 1
    return 0


def cmd_queue(_args: argparse.Namespace) -> int:
    _say(json.dumps(runbook.queue_report(_layout()), indent=2))
    return 0


def cmd_cert(args: argparse.Namespace) -> int:
    layout = _layout()
    if args.action == "restore-access":
        runbook.restore_ca_access(layout)
        _say("The renewer can read the CA key again. It retries within a second")
    _say(json.dumps(runbook.cert_report(layout), indent=2))
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="lab", description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")

    def add(name: str, handler: Callable[[argparse.Namespace], int], summary: str) -> argparse.ArgumentParser:
        command = commands.add_parser(name, help=summary, description=summary)
        command.set_defaults(handler=handler)
        return command

    def drill_options(command: argparse.ArgumentParser) -> None:
        command.add_argument("--port-base", type=int, default=47300, help="ports for the drill's own lab")
        command.add_argument("--rps", type=float, default=20.0, help="requests per second during the drill")
        command.add_argument("--runs-dir", type=Path, default=RUNS_DIR, help="where run records are written")
        command.add_argument("--keep", action="store_true", help="keep the drill's logs even when it passes")

    add("up", cmd_up, "Start the service and its platform in the foreground")
    add("migrate", cmd_migrate, "Create the database schema")
    add("status", cmd_status, "Processes, traffic split and firing alerts")
    load = add("load", cmd_load, "Send steady traffic through the edge")
    load.add_argument("--rps", type=float, default=20.0)
    load.add_argument("--seconds", type=float, default=None)
    deploy = add("deploy", cmd_deploy, "Roll out a version step by step, with automatic rollback")
    deploy.add_argument("--version", required=True)
    deploy.add_argument("--faults", default="", help="bugs to ship on purpose, e.g. error-burst")
    add("rollback", cmd_rollback, "Go back to the previous version")
    add("scenarios", cmd_scenarios, "List the five failures")
    drill = add("drill", cmd_drill, "Run one failure drill in a fresh lab and record it")
    drill.add_argument("name", choices=sorted(scenarios.BY_ID))
    drill_options(drill)
    drill_options(add("drills", cmd_drills, "Run all five drills, one after another"))
    publish = add("publish", cmd_publish, "Bundle the recorded runs for the incident page")
    publish.add_argument("--runs-dir", type=Path, default=RUNS_DIR)
    page = add("page", cmd_page, "Serve the incident page on localhost")
    page.add_argument("--port", type=int, default=47140)
    rules = add("rules", cmd_rules, "Generate the Prometheus rules from slo/slos.yaml")
    rules.add_argument("--check", action="store_true", help="fail when the generated files are out of date")
    migration = add("migration", cmd_migration, "Runbook: find or end a migration that holds the write lock")
    migration.add_argument("action", choices=("status", "stop"))
    add("queue", cmd_queue, "Runbook: queue depth, oldest waiting job, dead letters")
    cert = add("cert", cmd_cert, "Runbook: certificate validity and whether renewal can work")
    cert.add_argument("action", nargs="?", choices=("status", "restore-access"), default="status")
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    args: Any = _parser().parse_args(argv)
    try:
        sys.exit(args.handler(args))
    except urllib.error.URLError as error:
        # Commands that talk to a running lab: say what is wrong instead of printing a traceback.
        sys.exit(f"The lab does not answer ({error.reason}). Start it with `make up` and check LAB_PORT_BASE.")


if __name__ == "__main__":
    main()
