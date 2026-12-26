"""The lab's process list and the client that talks to a running lab."""

from __future__ import annotations

import importlib.util
import json
import socket
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from incidentlab import certs, config
from incidentlab.platform import stack, supervisor
from incidentlab.platform.stack import Counts, LabClient, Layout, Ports
from incidentlab.store import Store

EDGE_METRICS = """\
# TYPE edge_requests_total counter
edge_requests_total{upstream="a",method="POST",code="202",code_class="2xx"} 100.0
edge_requests_total{upstream="a",method="GET",code="404",code_class="4xx"} 2.0
edge_requests_total{upstream="a",method="POST",code="503",code_class="5xx"} 3.0
edge_requests_total{upstream="a",method="POST",code="500",code_class="5xx"} 1.0
edge_requests_total{upstream="b",method="POST",code="202",code_class="2xx"} 7.0
edge_requests_total{upstream="b",method="POST",code="500",code_class="5xx"} 5.0
# TYPE edge_upstream_retries_total counter
edge_upstream_retries_total{upstream="a"} 40.0
"""


# --- ports and layout -------------------------------------------------------------------------------


def test_ports_follow_the_offsets_of_the_design_contract() -> None:
    ports = Ports(50000)

    assert (ports.api("a"), ports.api("b"), ports.worker, ports.monitor) == (50001, 50002, 50011, 50020)
    assert (ports.supervisor, ports.page, ports.edge_admin, ports.edge) == (50030, 50040, 50080, 50443)


def test_layout_from_env_reads_the_state_directory_and_the_port_base(tmp_path: Path) -> None:
    layout = Layout.from_env({"LAB_STATE_DIR": str(tmp_path / "lab"), "LAB_PORT_BASE": "51000"})

    assert layout.state_dir == (tmp_path / "lab").resolve()
    assert layout.ports == Ports(51000)


def test_layout_from_env_defaults_to_dot_lab_and_the_documented_port_base() -> None:
    layout = Layout.from_env({})

    assert layout.state_dir == Path(".lab").resolve()
    assert layout.ports.base == 47100


def test_everything_a_lab_writes_lives_under_its_state_directory(layout: Layout) -> None:
    paths = [layout.events_file, layout.spans_file, layout.tls_dir, layout.log_dir, layout.rollout_file]

    assert all(path.parent == layout.state_dir for path in paths)
    assert layout.database_url == f"sqlite:///{layout.state_dir / 'lab.db'}"
    assert layout.edge_url == f"https://localhost:{layout.ports.edge}"


def test_prepare_creates_the_schema_the_certificates_and_the_events_file(layout: Layout) -> None:
    layout.prepare()

    store = Store(layout.database_url)
    order_id = store.create_order("ada", [], now=1.0)
    assert store.get_order(order_id) is not None
    assert {path.name for path in layout.tls_dir.iterdir()} == {certs.CA_KEY, certs.CA_CERT, certs.EDGE_PEM}
    assert layout.events_file.read_text() == ""
    store.engine.dispose()


def test_prepare_can_run_again_and_keeps_data_and_certificates(prepared_layout: Layout) -> None:
    store = Store(prepared_layout.database_url)
    order_id = store.create_order("ada", [], now=1.0)
    prepared_layout.events_file.write_text('{"ts": 1.0}\n')
    certificate = (prepared_layout.tls_dir / certs.EDGE_PEM).read_bytes()

    prepared_layout.prepare()

    assert store.get_order(order_id) is not None
    assert (prepared_layout.tls_dir / certs.EDGE_PEM).read_bytes() == certificate
    assert prepared_layout.events_file.read_text() == '{"ts": 1.0}\n'
    store.engine.dispose()


def test_prepare_forgets_the_release_history_and_traffic_split_of_the_last_session(prepared_layout: Layout) -> None:
    prepared_layout.rollout_file.write_text('{"live": {"slot": "b", "version": "1.1.0", "faults": ""}}')
    (prepared_layout.tls_dir / config.EDGE_WEIGHTS_FILE).write_text('{"a": 0, "b": 100}')

    prepared_layout.prepare()

    assert not prepared_layout.rollout_file.exists()
    assert not (prepared_layout.tls_dir / config.EDGE_WEIGHTS_FILE).exists()


# --- the process list -------------------------------------------------------------------------------


def by_name(specs: tuple[supervisor.ProcessSpec, ...]) -> dict[str, supervisor.ProcessSpec]:
    return {spec.name: spec for spec in specs}


def test_the_lab_is_an_edge_two_api_slots_a_worker_and_a_monitor(layout: Layout) -> None:
    specs = stack.process_specs(layout)

    assert [spec.name for spec in specs] == ["edge", "api-a", "api-b", "worker", "monitor"]
    assert [spec.name for spec in specs if not spec.autostart] == ["api-b"], "only the spare slot waits for a deploy"


def test_every_process_runs_a_module_that_exists_with_the_given_python(layout: Layout) -> None:
    specs = stack.process_specs(layout, python="/opt/python/bin/python3")

    for spec in specs:
        python, flag, module = spec.argv
        assert (python, flag) == ("/opt/python/bin/python3", "-m")
        assert importlib.util.find_spec(module) is not None, f"{spec.name} points at a module that does not exist"


def test_every_process_shares_the_database_the_events_file_and_a_loopback_host(layout: Layout) -> None:
    for spec in stack.process_specs(layout):
        assert spec.env["HOST"] == "127.0.0.1", f"{spec.name} must not listen on every interface on a laptop"
        assert spec.env["DATABASE_URL"] == layout.database_url
        assert spec.env["LAB_EVENTS_FILE"] == str(layout.events_file)
        assert spec.env["APP_VERSION"] == stack.INITIAL_VERSION


def test_the_environment_of_every_process_is_one_the_service_accepts(layout: Layout) -> None:
    for spec in stack.process_specs(layout):
        settings = config.load(spec.name, spec.env)

        assert settings.faults == frozenset(), "the lab starts healthy"
        assert settings.stall_seconds < settings.lease_seconds < 60, "durations are the compressed ones"


def test_each_process_is_probed_on_the_port_it_is_told_to_listen_on(layout: Layout) -> None:
    specs = by_name(stack.process_specs(layout))
    ports = layout.ports

    assert specs["api-a"].env["PORT"] == str(ports.api("a"))
    assert specs["api-a"].health_url == f"http://127.0.0.1:{ports.api('a')}/healthz"
    assert specs["api-b"].health_url == f"http://127.0.0.1:{specs['api-b'].env['PORT']}/healthz"
    assert specs["worker"].health_url == f"http://127.0.0.1:{specs['worker'].env['METRICS_PORT']}/healthz"
    assert specs["monitor"].health_url == f"http://127.0.0.1:{specs['monitor'].env['MONITOR_PORT']}/healthz"
    assert specs["edge"].health_url == f"http://127.0.0.1:{specs['edge'].env['EDGE_ADMIN_PORT']}/healthz"
    assert specs["edge"].env["EDGE_PORT"] == str(ports.edge)


def test_only_the_api_slots_have_a_memory_limit(layout: Layout) -> None:
    limits = {spec.name: spec.memory_limit_mb for spec in stack.process_specs(layout)}

    assert limits == {
        "edge": None,
        "api-a": stack.API_MEMORY_LIMIT_MB,
        "api-b": stack.API_MEMORY_LIMIT_MB,
        "worker": None,
        "monitor": None,
    }


def test_the_edge_starts_with_all_traffic_on_slot_a_and_knows_both_slots(layout: Layout) -> None:
    edge_env = by_name(stack.process_specs(layout))["edge"].env

    upstreams = config.parse_pairs(edge_env["EDGE_UPSTREAMS"])
    weights = config.parse_pairs(edge_env["EDGE_WEIGHTS"])

    assert upstreams == {slot: f"http://127.0.0.1:{layout.ports.api(slot)}" for slot in stack.SLOTS}
    assert weights == {"a": "100", "b": "0"}
    assert edge_env["EDGE_TLS_DIR"] == str(layout.tls_dir)
    assert float(edge_env["EDGE_CERT_SECONDS"]) == stack.EDGE_CERT_SECONDS


def test_the_monitor_scrapes_every_process_and_probes_the_edge_from_outside(layout: Layout) -> None:
    monitor_env = by_name(stack.process_specs(layout))["monitor"].env
    ports = layout.ports

    targets = config.parse_pairs(monitor_env["MONITOR_TARGETS"])

    assert targets == {
        "edge": f"http://127.0.0.1:{ports.edge_admin}/metrics",
        "worker": f"http://127.0.0.1:{ports.worker}/metrics",
        "supervisor": f"http://127.0.0.1:{ports.supervisor}/metrics",
        "api-a": f"http://127.0.0.1:{ports.api('a')}/metrics",
        "api-b": f"http://127.0.0.1:{ports.api('b')}/metrics",
    }
    assert monitor_env["MONITOR_PROBE"] == f"localhost:{ports.edge}"
    assert monitor_env["MONITOR_CA"] == str(layout.tls_dir / certs.CA_CERT)
    assert Path(monitor_env["SLO_FILE"]).is_file()


def test_an_override_changes_the_environment_of_that_process_only(layout: Layout) -> None:
    plain = by_name(stack.process_specs(layout))

    changed = by_name(stack.process_specs(layout, {"worker": {"LAB_FAULTS": "poison-hang"}}))

    assert changed["worker"].env["LAB_FAULTS"] == "poison-hang"
    assert changed["worker"].env["DATABASE_URL"] == plain["worker"].env["DATABASE_URL"]
    assert all("LAB_FAULTS" not in spec.env for name, spec in changed.items() if name != "worker")
    assert changed["api-a"] == plain["api-a"]


def test_an_override_for_a_process_that_does_not_exist_is_refused() -> None:
    layout = Layout(Path("/unused"), Ports(50000))

    with pytest.raises(ValueError, match=r"unknown process.*wroker"):
        stack.process_specs(layout, {"wroker": {"LAB_FAULTS": "poison-hang"}})


# --- the client -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class OnePort:
    """Stands in for Ports when supervisor, edge admin and monitor are all played by one test server."""

    supervisor: int
    edge_admin: int
    monitor: int


class FakeLabApi:
    """The three local HTTP APIs of a lab, with canned answers. Records what it was asked to change."""

    def __init__(self) -> None:
        self.ready = {"api-a": True, "api-b": False}
        self.split = {"a": 100, "b": 0}
        self.changes: list[tuple[str, str, Any]] = []

    def __call__(self, method: str, path: str, body: bytes) -> tuple[int, Any]:
        if method != "GET":
            self.changes.append((method, path, json.loads(body or b"null")))
        if path == "/status":
            return 200, {"processes": {name: {"ready": ready} for name, ready in self.ready.items()}}
        if path.startswith("/processes/api-"):
            return 200, {"running": not path.endswith("/stop")}
        if path == "/weights" and method == "GET":
            return 200, {"upstreams": {}, "weights": self.split}
        if path == "/weights":
            return 200, {"weights": self.changes[-1][2]}
        if path == "/snapshot":
            return 200, {"ts": 1.0, "values": [], "burn": {}, "firing": []}
        if path == "/metrics":
            return 200, EDGE_METRICS
        return 404, {"detail": "no process named ghost"}


@pytest.fixture
def lab_api() -> FakeLabApi:
    return FakeLabApi()


@pytest.fixture
def client(lab_api: FakeLabApi, serve: Callable[..., int]) -> LabClient:
    port = serve(lab_api)
    return LabClient(OnePort(port, port, port), timeout=2.0)  # type: ignore[arg-type]


def test_the_client_reads_process_status_weights_and_the_monitor_snapshot(client: LabClient) -> None:
    assert client.status() == {"api-a": {"ready": True}, "api-b": {"ready": False}}
    assert client.weights() == {"a": 100, "b": 0}
    assert client.snapshot() == {"ts": 1.0, "values": [], "burn": {}, "firing": []}


def test_the_client_asks_the_supervisor_to_act_on_a_process_with_optional_overrides(
    client: LabClient, lab_api: FakeLabApi
) -> None:
    client.process("api-b", "restart", {"APP_VERSION": "1.1.0", "LAB_FAULTS": "leak"})
    stopped = client.process("api-b", "stop")

    assert stopped == {"running": False}
    assert lab_api.changes == [
        ("POST", "/processes/api-b/restart", {"env": {"APP_VERSION": "1.1.0", "LAB_FAULTS": "leak"}}),
        ("POST", "/processes/api-b/stop", {}),
    ]


def test_the_client_puts_new_weights_to_the_edge(client: LabClient, lab_api: FakeLabApi) -> None:
    client.set_weights({"a": 80, "b": 20})

    assert lab_api.changes == [("PUT", "/weights", {"a": 80, "b": 20})]


def test_edge_counts_adds_up_one_upstream_and_counts_only_server_errors_as_errors(client: LabClient) -> None:
    assert client.edge_counts("a") == Counts(requests=106.0, errors=4.0)
    assert client.edge_counts("b") == Counts(requests=12.0, errors=5.0)
    assert client.edge_counts("c") == Counts(requests=0.0, errors=0.0)


def test_a_refused_call_raises_with_the_status_and_what_the_lab_said(client: LabClient) -> None:
    with pytest.raises(RuntimeError, match=r"POST /processes/ghost/start failed: 404 .*no process named ghost"):
        client.process("ghost", "start")


def test_wait_ready_returns_once_every_named_process_is_ready(client: LabClient) -> None:
    client.wait_ready(["api-a"], timeout=0)


def test_wait_ready_times_out_naming_the_processes_that_are_not_ready(client: LabClient) -> None:
    with pytest.raises(TimeoutError, match=r"not ready after 0 s: api-b$"):
        client.wait_ready(["api-a", "api-b"], timeout=0)


def test_wait_ready_keeps_waiting_when_the_supervisor_does_not_answer_yet() -> None:
    with socket.socket() as placeholder:
        placeholder.bind(("127.0.0.1", 0))
        closed_port = placeholder.getsockname()[1]
    unreachable = LabClient(OnePort(closed_port, closed_port, closed_port), timeout=0.5)  # type: ignore[arg-type]

    with pytest.raises(TimeoutError, match="api-a, api-b"):
        unreachable.wait_ready(["api-a", "api-b"], timeout=0)


def test_the_client_drives_a_real_supervisor_until_its_process_is_ready(
    tmp_path: Path, sleeper_argv: tuple[str, ...], close_later: Any
) -> None:
    spec = supervisor.ProcessSpec(
        "api-b", sleeper_argv, {"APP_VERSION": "1.0.0"}, health_url="http://x", autostart=False
    )
    real = supervisor.Supervisor([spec], tmp_path / "logs", probe=lambda _url: True, tick_seconds=0.01)
    server = supervisor.http_server(real, "127.0.0.1", 0)
    port = server.server_address[1]
    client = LabClient(OnePort(port, port, port), timeout=2.0)  # type: ignore[arg-type]
    real.run()
    try:
        started = client.process("api-b", "start", {"APP_VERSION": "1.1.0"})
        client.wait_ready(["api-b"], timeout=5)
        ready = client.status()["api-b"]
        with pytest.raises(RuntimeError, match="400"):
            client.process("api-b", "restart", {"DATABASE_URL": "sqlite://"})
        stopped = client.process("api-b", "stop")
    finally:
        real.shutdown()
        close_later(server)

    assert (started["running"], started["version"]) == (True, "1.1.0")
    assert ready["ready"] is True
    assert stopped["running"] is False
