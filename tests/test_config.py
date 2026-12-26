"""Settings come from the environment, and a typo in them must stop the process, not pass silently."""

from __future__ import annotations

from pathlib import Path

import pytest

from incidentlab import config


def test_parse_faults_accepts_every_known_fault_and_ignores_blanks() -> None:
    parsed = config.parse_faults(" error-burst, leak ,,poison-hang")

    assert parsed == config.KNOWN_FAULTS


def test_parse_faults_of_an_empty_string_switches_nothing_on() -> None:
    assert config.parse_faults("") == frozenset()


def test_parse_faults_rejects_a_misspelt_fault_and_names_it() -> None:
    with pytest.raises(ValueError, match="eror-burst"):
        config.parse_faults("leak,eror-burst")


def test_parse_pairs_reads_names_and_values_and_keeps_urls_whole() -> None:
    pairs = config.parse_pairs("a=http://127.0.0.1:8001, b=http://127.0.0.1:8002/?x=1,")

    assert pairs == {"a": "http://127.0.0.1:8001", "b": "http://127.0.0.1:8002/?x=1"}


def test_parse_pairs_of_an_empty_string_is_empty() -> None:
    assert config.parse_pairs("") == {}


@pytest.mark.parametrize("raw", ["a", "a=", "=1", "a=1,b"], ids=["no separator", "no value", "no name", "second bad"])
def test_parse_pairs_rejects_anything_that_is_not_name_equals_value(raw: str) -> None:
    with pytest.raises(ValueError, match="expected name=value"):
        config.parse_pairs(raw)


def test_port_reads_the_variable_and_falls_back_to_the_default() -> None:
    assert config.port("PORT", 8000, {"PORT": "9000"}) == 9000
    assert config.port("PORT", 8000, {}) == 8000


@pytest.mark.parametrize("value", ["0", "65536", "-1"])
def test_port_rejects_numbers_that_are_not_ports(value: str) -> None:
    with pytest.raises(ValueError, match="PORT must be a port number"):
        config.port("PORT", 8000, {"PORT": value})


def test_port_reads_the_process_environment_when_none_is_given(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOME_TEST_PORT", "1234")

    assert config.port("SOME_TEST_PORT", 8000) == 1234


def test_load_without_any_variables_gives_the_documented_defaults() -> None:
    settings = config.load("api", {})

    assert settings.service == "api"
    assert settings.version == "1.0.0"
    assert settings.state_dir == Path(".lab")
    assert settings.database_url == "sqlite:///.lab/lab.db"
    assert settings.db_timeout_ms == 300
    assert settings.faults == frozenset()
    assert (settings.lease_seconds, settings.max_attempts, settings.stall_seconds) == (60.0, 3, 30.0)


def test_load_reads_every_setting_from_the_environment() -> None:
    env = {
        "APP_VERSION": "2.0.0",
        "HOST": "127.0.0.1",
        "LAB_STATE_DIR": "/var/lab",
        "DB_TIMEOUT_MS": "50",
        "LAB_FAULTS": "leak",
        "JOB_LEASE_SECONDS": "4",
        "JOB_MAX_ATTEMPTS": "5",
        "WORKER_STALL_SECONDS": "2",
        "WORKER_POLL_SECONDS": "0.1",
    }

    settings = config.load("worker", env)

    assert settings.version == "2.0.0"
    assert settings.host == "127.0.0.1"
    assert settings.database_url == "sqlite:////var/lab/lab.db", "the database follows the state directory"
    assert settings.db_timeout_ms == 50
    assert settings.faults == {"leak"}
    assert (settings.lease_seconds, settings.max_attempts) == (4.0, 5)
    assert (settings.stall_seconds, settings.poll_seconds) == (2.0, 0.1)


def test_load_prefers_an_explicit_database_url() -> None:
    settings = config.load("api", {"LAB_STATE_DIR": "/var/lab", "DATABASE_URL": "postgresql+psycopg://db/lab"})

    assert settings.database_url == "postgresql+psycopg://db/lab"


def test_load_refuses_to_start_with_an_unknown_fault() -> None:
    with pytest.raises(ValueError, match="unknown fault"):
        config.load("api", {"LAB_FAULTS": "leek"})


def test_load_reads_the_process_environment_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_VERSION", "3.1.4")

    assert config.load("api").version == "3.1.4"
