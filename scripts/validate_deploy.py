"""Static checks for the delivery files, for machines with no Docker, kubectl, Terraform or promtool.

It cannot prove that anything runs. It proves that the files agree with each other and with
docs/design.md: every file parses, every kustomize resource exists, our containers set only
documented environment variables, ports and probe paths are the ones the processes really use,
every image is pinned, and versions that are written in two places are the same in both.

Run:  python scripts/validate_deploy.py        (needs PyYAML, nothing else)
Exits 1 and lists every problem if any check fails.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
DEPLOY = ROOT / "deploy"
CI = ROOT / ".github" / "workflows" / "ci.yml"
COMPOSE = DEPLOY / "compose.yaml"
REHEARSAL = ROOT / "scripts" / "ci" / "rollout_rehearsal.sh"

OUR_IMAGE = "incident-lab"
# Files that `lab rules` generates. They may be missing while the generator has not run yet.
GENERATED = frozenset({"prometheusrule.yaml", "rules.yaml"})
# Allowed for our containers on top of the variables documented in docs/design.md.
EXTRA_ENV = frozenset({"PORT", "METRICS_PORT", "EDGE_PORT", "EDGE_ADMIN_PORT", "PYTHONUNBUFFERED"})
EXTRA_ENV_PREFIXES = ("OTEL_", "POSTGRES_")


@dataclass(frozen=True)
class Process:
    """What docs/design.md says about one process: its port variables and its health endpoints."""

    port_env: Mapping[str, int]
    liveness: tuple[str, int]
    readiness: tuple[str, int]


PROCESSES: Mapping[str, Process] = {
    "incidentlab.api": Process({"PORT": 8000}, ("/healthz", 8000), ("/readyz", 8000)),
    "incidentlab.worker": Process({"METRICS_PORT": 9100}, ("/healthz", 9100), ("/healthz", 9100)),
    "incidentlab.edge": Process({"EDGE_PORT": 8443, "EDGE_ADMIN_PORT": 9101}, ("/healthz", 9101), ("/healthz", 9101)),
}
SCRAPE_TARGETS = {"api": "api:8000", "worker": "worker:9100", "edge": "edge:9101"}


@dataclass(frozen=True)
class Report:
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    def __add__(self, other: Report) -> Report:
        return Report(self.errors + other.errors, self.warnings + other.warnings)


def errors(messages: Iterable[str]) -> Report:
    return Report(errors=tuple(messages))


def rel(path: Path) -> str:
    return str(path.relative_to(ROOT))


# ---- reading files -----------------------------------------------------------------------------


def structured_files() -> list[Path]:
    roots = (DEPLOY, ROOT / ".github")
    return sorted(p for root in roots for p in root.rglob("*") if p.suffix in {".yaml", ".yml", ".json"})


def load(path: Path) -> list[Any]:
    text = path.read_text()
    if path.suffix == ".json":
        return [json.loads(text)]
    return [doc for doc in yaml.safe_load_all(text) if doc is not None]


def parse_all(paths: Iterable[Path]) -> tuple[dict[Path, list[Any]], Report]:
    parsed: dict[Path, list[Any]] = {}
    problems: list[str] = []
    for path in paths:
        try:
            parsed[path] = load(path)
        except (yaml.YAMLError, json.JSONDecodeError) as error:
            problems.append(f"{rel(path)}: does not parse: {str(error).splitlines()[0]}")
    return parsed, errors(problems)


def manifests(parsed: Mapping[Path, list[Any]]) -> Iterator[tuple[Path, dict[str, Any]]]:
    """Every Kubernetes object under deploy/k8s, with the file it came from."""
    for path, docs in parsed.items():
        if DEPLOY / "k8s" in path.parents:
            yield from ((path, doc) for doc in docs if isinstance(doc, dict) and "kind" in doc)


# ---- containers, from Compose and from Kubernetes ----------------------------------------------


@dataclass(frozen=True)
class Container:
    where: str
    image: str
    command: tuple[str, ...]
    env: Mapping[str, str | None]  # None: the value comes from a Secret or ConfigMap reference
    ports: tuple[int, ...]
    probes: Mapping[str, tuple[str, int] | str]  # Kubernetes: liveness/readiness -> (path, port)
    healthcheck: str  # Compose: the healthcheck command, empty when there is none
    spec: Mapping[str, Any]
    pod: Mapping[str, Any]

    @property
    def ours(self) -> bool:
        return self.image.split(":")[0] == OUR_IMAGE

    @property
    def process(self) -> Process | None:
        return next((p for module, p in PROCESSES.items() if module in self.command), None)


def as_list(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    return tuple(str(v) for v in value) if isinstance(value, list) else tuple(str(value).split())


def compose_containers(compose: Mapping[str, Any]) -> list[Container]:
    found = []
    for name, service in compose.get("services", {}).items():
        test = " ".join(as_list(service.get("healthcheck", {}).get("test")))
        found.append(
            Container(
                where=f"{rel(COMPOSE)} service {name}",
                image=service.get("image", ""),
                command=as_list(service.get("command")),
                env={key: str(value) for key, value in service.get("environment", {}).items()},
                ports=tuple(int(str(p).rsplit(":", 1)[-1]) for p in service.get("ports", [])),
                probes={},
                healthcheck=test,
                spec=service,
                pod=service,
            )
        )
    return found


def pod_specs(node: Any) -> Iterator[dict[str, Any]]:
    """Find every pod spec in an object, whatever its kind: a dict with a list of containers."""
    if isinstance(node, dict):
        if isinstance(node.get("containers"), list):
            yield node
        for value in node.values():
            yield from pod_specs(value)
    elif isinstance(node, list):
        for value in node:
            yield from pod_specs(value)


def k8s_probe(container: Mapping[str, Any], kind: str, named_ports: Mapping[str, int]) -> tuple[str, int] | str | None:
    probe = container.get(f"{kind}Probe")
    if probe is None:
        return None
    if "httpGet" not in probe:
        return " ".join(as_list(probe.get("exec", {}).get("command")))
    port = probe["httpGet"].get("port")
    return (probe["httpGet"].get("path", "/"), named_ports.get(port, port))


def k8s_env(container: Mapping[str, Any], configmaps: Mapping[str, Mapping[str, str]]) -> dict[str, str | None]:
    from_maps = {
        key: value
        for source in container.get("envFrom", [])
        for key, value in configmaps.get(source.get("configMapRef", {}).get("name", ""), {}).items()
    }
    direct = {item["name"]: item.get("value") for item in container.get("env", [])}
    return {**from_maps, **direct}


def k8s_containers(parsed: Mapping[Path, list[Any]]) -> list[Container]:
    objects = list(manifests(parsed))
    configmaps = {doc["metadata"]["name"]: doc.get("data", {}) for _, doc in objects if doc["kind"] == "ConfigMap"}
    found = []
    for path, doc in objects:
        for pod in pod_specs(doc):
            for container in pod["containers"]:
                named = {p["name"]: p["containerPort"] for p in container.get("ports", []) if "name" in p}
                probes = {kind: k8s_probe(container, kind, named) for kind in ("liveness", "readiness")}
                found.append(
                    Container(
                        where=f"{rel(path)} {doc['kind']}/{doc['metadata']['name']} container {container['name']}",
                        image=container.get("image", ""),
                        command=as_list(container.get("command")) + as_list(container.get("args")),
                        env=k8s_env(container, configmaps),
                        ports=tuple(p["containerPort"] for p in container.get("ports", [])),
                        probes={kind: probe for kind, probe in probes.items() if probe is not None},
                        healthcheck="",
                        spec=container,
                        pod=pod,
                    )
                )
    return found


# ---- checks ------------------------------------------------------------------------------------


def missing_files(references: Iterable[tuple[str, Path]]) -> Report:
    """Report every referenced file that does not exist: a warning if `lab rules` generates it, else an error."""
    absent = [(where, path) for where, path in references if not path.exists()]
    return Report(
        tuple(f"{where}: {rel(path)} does not exist" for where, path in absent if path.name not in GENERATED),
        tuple(
            f"{where}: {rel(path)} does not exist yet (generated by `lab rules`, run it first)"
            for where, path in absent
            if path.name in GENERATED
        ),
    )


def check_kustomizations(parsed: Mapping[Path, list[Any]]) -> Report:
    return missing_files(
        (rel(path), (path.parent / resource).resolve())
        for path, docs in parsed.items()
        if path.name == "kustomization.yaml"
        for resource in docs[0].get("resources", [])
    )


def check_compose_mounts(compose: Mapping[str, Any]) -> Report:
    """A bind mount whose source is missing makes Docker create an empty directory in its place."""
    return missing_files(
        (f"{rel(COMPOSE)} service {name}", COMPOSE.parent / str(volume).split(":")[0])
        for name, service in compose.get("services", {}).items()
        for volume in service.get("volumes", [])
        if str(volume).startswith("./")
    )


def documented_env() -> frozenset[str]:
    """The variable names in the 'Environment variables' table of docs/design.md."""
    section = (ROOT / "docs" / "design.md").read_text().split("## Environment variables", 1)[1].split("\n## ", 1)[0]
    return frozenset(re.findall(r"^\| `([A-Z][A-Z0-9_]*)` \|", section, flags=re.MULTILINE))


def check_env(containers: Iterable[Container]) -> Report:
    allowed = documented_env() | EXTRA_ENV
    return errors(
        f"{c.where}: sets {name}, which docs/design.md does not document"
        for c in containers
        if c.ours
        for name in c.env
        if name not in allowed and not name.startswith(EXTRA_ENV_PREFIXES)
    )


def calls(healthcheck: str, endpoint: tuple[str, int]) -> bool:
    """True when a Compose healthcheck command requests this path on this port."""
    path, port = endpoint
    return re.search(rf":{port}{re.escape(path)}\b", healthcheck) is not None


def check_process(container: Container) -> list[str]:
    process = container.process
    if process is None:
        return []
    problems = [
        f"{container.where}: {name}={container.env[name]}, but the process is documented on {port}"
        for name, port in process.port_env.items()
        if name in container.env and container.env[name] != str(port)
    ]
    wrong_ports = set(container.ports) - set(process.port_env.values())
    if wrong_ports:
        problems.append(
            f"{container.where}: exposes {sorted(wrong_ports)}, expected only {sorted(process.port_env.values())}"
        )
    if container.healthcheck or not container.probes:
        # Compose: one healthcheck, which may use either health endpoint of the process.
        if not any(calls(container.healthcheck, endpoint) for endpoint in (process.liveness, process.readiness)):
            problems.append(f"{container.where}: healthcheck must call {process.readiness} or {process.liveness}")
        return problems
    for kind, expected in (("liveness", process.liveness), ("readiness", process.readiness)):
        if container.probes.get(kind) != expected:
            problems.append(f"{container.where}: {kind} probe is {container.probes.get(kind)!r}, expected {expected}")
    return problems


def check_k8s_ports(containers: Iterable[Container]) -> list[str]:
    """In Kubernetes the declared container ports must be exactly the documented ones."""
    return [
        f"{c.where}: containerPorts {sorted(c.ports)}, expected {sorted(c.process.port_env.values())}"
        for c in containers
        if c.process and "k8s" in c.where and set(c.ports) != set(c.process.port_env.values())
    ]


def check_scrape_targets(parsed: Mapping[Path, list[Any]]) -> list[str]:
    config = parsed.get(DEPLOY / "prometheus" / "prometheus.yml", [{}])[0]
    actual = {job["job_name"]: job["static_configs"][0]["targets"][0] for job in config.get("scrape_configs", [])}
    problems = (
        []
        if actual == SCRAPE_TARGETS
        else [f"deploy/prometheus/prometheus.yml: scrapes {actual}, expected {SCRAPE_TARGETS}"]
    )
    if config.get("rule_files") != ["rules.yaml"]:
        problems.append("deploy/prometheus/prometheus.yml: rule_files must be [rules.yaml]")
    return problems


def check_published_ports(compose: Mapping[str, Any]) -> list[str]:
    return [
        f"{rel(COMPOSE)} service {name}: port {port} is not bound to 127.0.0.1"
        for name, service in compose.get("services", {}).items()
        for port in service.get("ports", [])
        if not str(port).startswith("127.0.0.1:")
    ]


def image_references(parsed: Mapping[Path, list[Any]], containers: Iterable[Container]) -> dict[str, set[str]]:
    """Every image named anywhere in the delivery files, with the places that name it."""
    found: dict[str, set[str]] = {}

    def add(image: str, where: str) -> None:
        found.setdefault(image, set()).add(where)

    for container in containers:
        add(container.image, container.where.split(" ")[0])
    dockerfile = (DEPLOY / "Dockerfile").read_text()
    stages = set(re.findall(r"^FROM \S+ AS (\S+)", dockerfile, flags=re.MULTILINE))
    for image in re.findall(r"^FROM (\S+)|--from=(\S+)", dockerfile, flags=re.MULTILINE):
        name = image[0] or image[1]
        if name not in stages:
            add(name, "deploy/Dockerfile")
    for key, value in parsed.get(CI, [{}])[0].get("env", {}).items():
        if key.endswith("_IMAGE"):
            add(str(value), rel(CI))
    for image in re.findall(r'_IMAGE:-([^}"]+)\}', REHEARSAL.read_text()):
        add(image, rel(REHEARSAL))
    for image in re.findall(r'"(kindest/node:[^"]+)"', (DEPLOY / "terraform" / "variables.tf").read_text()):
        add(image, "deploy/terraform/variables.tf")
    return found


def check_images(images: Mapping[str, set[str]]) -> Report:
    problems = []
    for image, places in sorted(images.items()):
        name = image.split("@")[0]
        tag = name.rsplit(":", 1)[1] if ":" in name.rsplit("/", 1)[-1] else ""
        if tag in {"", "latest"}:
            problems.append(f"{', '.join(sorted(places))}: image {image!r} must have a tag other than latest")
    return errors(problems)


def check_hardening_k8s(containers: Iterable[Container]) -> list[str]:
    problems = []
    for c in (c for c in containers if "k8s" in c.where):
        pod_context, context = c.pod.get("securityContext", {}), c.spec.get("securityContext", {})
        resources = c.spec.get("resources", {})
        long_running = c.pod.get("restartPolicy", "Always") == "Always"
        required = {
            "runAsNonRoot": pod_context.get("runAsNonRoot") is True,
            "seccompProfile RuntimeDefault": pod_context.get("seccompProfile", {}).get("type") == "RuntimeDefault",
            "readOnlyRootFilesystem": context.get("readOnlyRootFilesystem") is True,
            "allowPrivilegeEscalation: false": context.get("allowPrivilegeEscalation") is False,
            "capabilities drop ALL": context.get("capabilities", {}).get("drop") == ["ALL"],
            "resource requests and limits": bool(resources.get("requests")) and bool(resources.get("limits")),
            "terminationGracePeriodSeconds": "terminationGracePeriodSeconds" in c.pod,
            "liveness and readiness probes": not long_running or set(c.probes) == {"liveness", "readiness"},
        }
        problems.extend(f"{c.where}: missing {name}" for name, present in required.items() if not present)
    return problems


def check_hardening_compose(compose: Mapping[str, Any]) -> list[str]:
    problems = []
    for name, service in compose.get("services", {}).items():
        required = {
            "read_only: true": service.get("read_only") is True,
            "cap_drop: [ALL]": service.get("cap_drop") == ["ALL"],
            "no-new-privileges": "no-new-privileges:true" in service.get("security_opt", []),
            "mem_limit": "mem_limit" in service,
            "restart": "restart" in service,
        }
        problems.extend(
            f"{rel(COMPOSE)} service {name}: missing {key}" for key, present in required.items() if not present
        )
    return problems


def check_labels(parsed: Mapping[Path, list[Any]]) -> list[str]:
    return [
        f"{rel(path)} {doc['kind']}/{doc['metadata']['name']}: missing label app.kubernetes.io/part-of"
        for path, doc in manifests(parsed)
        if doc["kind"] != "Kustomization" and "app.kubernetes.io/part-of" not in doc["metadata"].get("labels", {})
    ]


def check_versions_agree(parsed: Mapping[Path, list[Any]]) -> list[str]:
    """Values that have to be written in two files: fail when the copies differ."""
    ci_env = {key: str(value) for key, value in parsed.get(CI, [{}])[0].get("env", {}).items()}
    variables = (DEPLOY / "terraform" / "variables.tf").read_text()
    defaults = dict(re.findall(r'variable "(\w+)" \{.*?default\s+= "([^"]+)"', variables, flags=re.DOTALL))
    pairs = [(f"{name.upper()}", defaults.get(name)) for name in defaults if name.endswith("_chart_version")]
    pairs.append(("KIND_NODE_IMAGE", defaults.get("node_image")))
    uv_in_image = re.search(r"astral-sh/uv:(\S+)", (DEPLOY / "Dockerfile").read_text())
    pairs.append(("UV_VERSION", uv_in_image.group(1) if uv_in_image else None))
    problems = [
        f"{rel(CI)} env {key}={ci_env.get(key)!r} but Terraform or the Dockerfile says {value!r}"
        for key, value in pairs
        if ci_env.get(key) != value
    ]

    overlay = parsed.get(DEPLOY / "k8s" / "overlays" / "lab" / "kustomization.yaml", [{}])[0]
    lab_images = {f"{image['name']}:{image['newTag']}" for image in overlay.get("images", [])}
    compose_image = parsed.get(COMPOSE, [{}])[0].get("services", {}).get("api", {}).get("image")
    terraform_image = re.search(r'image = "([^"]+)"', (DEPLOY / "terraform" / "main.tf").read_text())
    if lab_images != {compose_image} or terraform_image is None or terraform_image.group(1) != compose_image:
        in_terraform = terraform_image.group(1) if terraform_image else None
        problems.append(
            f"local image differs: overlay {sorted(lab_images)}, compose {compose_image!r}, terraform {in_terraform!r}"
        )
    return problems


def check_actions_pinned() -> list[str]:
    """A third-party action must be pinned to a commit, or carry a TODO that says it still has to be."""
    problems = []
    for number, line in enumerate(CI.read_text().splitlines(), 1):
        match = re.search(r"uses:\s*(\S+)@(\S+)", line)
        if match and not re.fullmatch(r"[0-9a-f]{40}", match.group(2)) and "TODO pin to SHA" not in line:
            problems.append(f"{rel(CI)}:{number}: {match.group(1)} is pinned to {match.group(2)}, not to a commit SHA")
    return problems


def check_plain_text() -> list[str]:
    """House rule for these files: no long dashes and no emoji."""
    owned = [*DEPLOY.rglob("*"), CI, REHEARSAL, Path(__file__), ROOT / ".dockerignore"]
    banned = re.compile("[\u2013\u2014\u2600-\u27bf\U0001f000-\U0001faff]")
    return [
        f"{rel(path)}:{number}: contains a long dash or an emoji"
        for path in owned
        if path.is_file() and path.name not in GENERATED
        for number, line in enumerate(path.read_text().splitlines(), 1)
        if banned.search(line)
    ]


# ---- main --------------------------------------------------------------------------------------


def run() -> tuple[Report, Mapping[str, set[str]]]:
    parsed, report = parse_all(structured_files())
    if report.errors:
        return report, {}  # the other checks need every file to parse
    compose = parsed[COMPOSE][0]
    containers = [*compose_containers(compose), *k8s_containers(parsed)]
    images = image_references(parsed, containers)
    checks = [
        *[problem for c in containers if c.ours for problem in check_process(c)],
        *check_k8s_ports(containers),
        *check_scrape_targets(parsed),
        *check_published_ports(compose),
        *check_hardening_k8s(containers),
        *check_hardening_compose(compose),
        *check_labels(parsed),
        *check_versions_agree(parsed),
        *check_actions_pinned(),
        *check_plain_text(),
    ]
    report = report + check_kustomizations(parsed) + check_compose_mounts(compose)
    report = report + check_env(containers) + check_images(images) + errors(checks)
    return report, images


def main() -> int:
    report, images = run()
    print(f"Parsed {len(structured_files())} YAML and JSON files under deploy/ and .github/")
    if images:
        print("Images referenced:")
        for image, places in sorted(images.items()):
            print(f"  {image}  ({', '.join(sorted(places))})")
    for warning in report.warnings:
        print(f"WARNING  {warning}")
    for error in report.errors:
        print(f"ERROR    {error}")
    if report.errors:
        print(f"FAILED: {len(report.errors)} problem(s)")
        return 1
    print("OK: the delivery files agree with each other and with docs/design.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
