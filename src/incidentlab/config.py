"""Settings come from the environment, so the same code runs as a local process, a container or a pod."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

# The edge writes its traffic split here, inside its TLS directory: the one place it may write.
EDGE_WEIGHTS_FILE = "weights.json"

KNOWN_FAULTS = frozenset({"error-burst", "leak", "poison-hang"})


@dataclass(frozen=True)
class Settings:
    service: str
    version: str
    host: str
    state_dir: Path
    database_url: str
    db_timeout_ms: int
    faults: frozenset[str]
    lease_seconds: float
    max_attempts: int
    stall_seconds: float
    poll_seconds: float


def parse_faults(raw: str) -> frozenset[str]:
    """Reject unknown names: a typo here would silently run a drill against a healthy service."""
    names = frozenset(part.strip() for part in raw.split(",") if part.strip())
    unknown = names - KNOWN_FAULTS
    if unknown:
        raise ValueError(f"unknown fault(s) in LAB_FAULTS: {', '.join(sorted(unknown))}")
    return names


def parse_pairs(raw: str) -> dict[str, str]:
    """Parse `name=value,name=value`, the form used for upstreams and weights."""
    pairs: dict[str, str] = {}
    for part in raw.split(","):
        if not part.strip():
            continue
        name, separator, value = part.partition("=")
        if not separator or not name.strip() or not value.strip():
            raise ValueError(f"expected name=value, got {part!r}")
        pairs[name.strip()] = value.strip()
    return pairs


def port(name: str, default: int, env: Mapping[str, str] | None = None) -> int:
    value = int((os.environ if env is None else env).get(name, default))
    if not 0 < value < 65536:
        raise ValueError(f"{name} must be a port number, got {value}")
    return value


def load(service: str, env: Mapping[str, str] | None = None) -> Settings:
    env = os.environ if env is None else env
    state_dir = Path(env.get("LAB_STATE_DIR", ".lab"))
    return Settings(
        service=service,
        version=env.get("APP_VERSION", "1.0.0"),
        # Containers must listen on every interface. The lab runtime passes 127.0.0.1.
        host=env.get("HOST", "0.0.0.0"),
        state_dir=state_dir,
        database_url=env.get("DATABASE_URL", f"sqlite:///{state_dir / 'lab.db'}"),
        db_timeout_ms=int(env.get("DB_TIMEOUT_MS", "300")),
        faults=parse_faults(env.get("LAB_FAULTS", "")),
        lease_seconds=float(env.get("JOB_LEASE_SECONDS", "60")),
        max_attempts=int(env.get("JOB_MAX_ATTEMPTS", "3")),
        stall_seconds=float(env.get("WORKER_STALL_SECONDS", "30")),
        poll_seconds=float(env.get("WORKER_POLL_SECONDS", "0.2")),
    )
