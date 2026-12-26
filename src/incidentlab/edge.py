"""The edge: TLS, weighted routing between API versions, and certificate renewal.

In Kubernetes these jobs belong to the Ingress, Argo Rollouts and cert-manager. The lab keeps them in
one small process so that a canary release and an expiring certificate can be rehearsed on a laptop.

Requests are counted and timed here, outside the service, because that is the customer's view:
an API that is down cannot report its own errors.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import random
import signal
import ssl
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import uvicorn
from opentelemetry.trace import SpanKind, Tracer
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from incidentlab import certs, config, events, telemetry

log = logging.getLogger("edge")

REQUESTS = Counter(
    "edge_requests_total", "Requests answered at the edge.", ["upstream", "method", "code", "code_class"]
)
DURATION = Histogram(
    "edge_request_duration_seconds",
    "Time from request to response, as the client sees it.",
    ["upstream"],
    buckets=(0.025, 0.05, 0.1, 0.2, 0.3, 0.5, 1, 2, 5),
)
WEIGHT = Gauge("edge_upstream_weight", "Share of traffic each upstream is configured to receive.", ["upstream"])
RETRIES = Counter("edge_upstream_retries_total", "Connections refused by an upstream and tried again.", ["upstream"])
RENEWAL_FAILURES = Counter("edge_cert_renewal_failures_total", "Certificate renewals that failed.")

# Headers that describe one connection and must not be copied to the next hop (RFC 9110, section 7.6.1).
HOP_BY_HOP = frozenset(
    {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer", "transfer-encoding"}
    | {"upgrade", "host", "content-length", "content-encoding"}
)
# A refused connection means the request never reached the upstream, so trying again is safe even
# for a POST. This covers the second or two a process needs to restart.
RETRY_BUDGET_SECONDS = 5.0
RETRY_PAUSE_SECONDS = 0.1
UPSTREAM_TIMEOUT_SECONDS = 2.0


@dataclass
class Routing:
    """Which upstreams exist and how traffic is split between them."""

    upstreams: dict[str, str]
    weights: dict[str, int] = field(default_factory=dict)
    # Where the split is written down. Without it a restarted edge would go back to its starting
    # weights, and after a promotion those point at a slot that no longer runs.
    saved: Path | None = None

    def __post_init__(self) -> None:
        if not self.upstreams:
            raise ValueError("at least one upstream is required")
        remembered = self._remembered()
        if remembered:
            self.weights = remembered
        if not self.weights:
            first = next(iter(self.upstreams))
            self.weights = {name: (100 if name == first else 0) for name in self.upstreams}
        self.set_weights(self.weights)

    def set_weights(self, weights: Mapping[str, int]) -> None:
        unknown = set(weights) - set(self.upstreams)
        if unknown:
            raise ValueError(f"unknown upstream(s): {', '.join(sorted(unknown))}")
        # `type is int`, not isinstance: True is an int to Python and is not a traffic share.
        if any(type(value) is not int or value < 0 for value in weights.values()):
            raise ValueError("weights must be whole numbers, zero or more")
        merged = {name: int(weights.get(name, 0)) for name in self.upstreams}
        if sum(merged.values()) <= 0:
            raise ValueError("at least one upstream needs a weight above zero")
        self.weights = merged
        for name, value in merged.items():
            WEIGHT.labels(name).set(value)
        if self.saved is not None:
            scratch = self.saved.with_suffix(".tmp")
            scratch.write_text(json.dumps(merged))
            scratch.replace(self.saved)

    def _remembered(self) -> dict[str, int]:
        if self.saved is None:
            return {}
        try:
            found = json.loads(self.saved.read_text())
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as error:
            log.warning("ignoring the saved traffic split in %s: %s", self.saved.name, error)
            return {}
        usable = (
            isinstance(found, dict)
            and not set(found) - set(self.upstreams)
            and all(type(value) is int and value >= 0 for value in found.values())
            and sum(found.values()) > 0
        )
        if not usable:
            log.warning("ignoring the saved traffic split in %s: it does not fit these upstreams", self.saved.name)
            return {}
        return found

    def pick(self, rng: random.Random | None = None) -> str:
        names = [name for name, weight in self.weights.items() if weight > 0]
        return (rng or random).choices(names, weights=[self.weights[name] for name in names])[0]


def create_apps(routing: Routing, client: httpx.AsyncClient, tracer: Tracer) -> tuple[Starlette, Starlette]:
    """Build the public app (the proxy) and the admin app (health, metrics, weights)."""

    async def proxy(request: Request) -> Response:
        started = time.perf_counter()
        body = await request.body()
        with tracer.start_as_current_span(f"edge {request.method}", kind=SpanKind.SERVER) as span:
            headers = {key: value for key, value in request.headers.items() if key.lower() not in HOP_BY_HOP}
            headers["x-forwarded-for"] = request.client.host if request.client else "unknown"
            headers["traceparent"] = telemetry.current_traceparent() or ""
            deadline = time.monotonic() + RETRY_BUDGET_SECONDS
            while True:
                upstream = routing.pick()
                url = routing.upstreams[upstream] + request.url.path
                try:
                    answer = await client.request(
                        request.method, url, params=request.query_params, headers=headers, content=body
                    )
                    response = Response(
                        answer.content,
                        status_code=answer.status_code,
                        headers={k: v for k, v in answer.headers.items() if k.lower() not in HOP_BY_HOP},
                    )
                    break
                except httpx.ConnectError:
                    RETRIES.labels(upstream).inc()
                    if time.monotonic() >= deadline:
                        response = JSONResponse({"detail": "upstream unreachable"}, status_code=502)
                        break
                    await asyncio.sleep(RETRY_PAUSE_SECONDS)
                except httpx.TimeoutException:
                    response = JSONResponse({"detail": "upstream did not answer in time"}, status_code=504)
                    break
                except httpx.HTTPError:
                    # The upstream took the request and then went away, for example because it was
                    # killed. Not retried: a write may or may not have been stored.
                    response = JSONResponse({"detail": "upstream closed the connection"}, status_code=502)
                    break
            code = response.status_code
            span.set_attribute("edge.upstream", upstream)
            span.set_attribute("http.status_code", code)
            REQUESTS.labels(upstream, request.method, str(code), f"{code // 100}xx").inc()
            DURATION.labels(upstream).observe(time.perf_counter() - started)
            return response

    async def healthz(_request: Request) -> Response:
        return JSONResponse({"status": "ok"})

    async def metrics(_request: Request) -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    async def get_weights(_request: Request) -> Response:
        return JSONResponse({"upstreams": routing.upstreams, "weights": routing.weights})

    async def put_weights(request: Request) -> Response:
        try:
            routing.set_weights(await request.json())
        except (ValueError, TypeError, AttributeError) as error:
            return JSONResponse({"detail": str(error)}, status_code=400)
        log.info("weights set to %s", routing.weights)
        return JSONResponse({"weights": routing.weights})

    methods = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]
    public = Starlette(routes=[Route("/{path:path}", proxy, methods=methods)])
    admin = Starlette(
        routes=[
            Route("/healthz", healthz),
            Route("/metrics", metrics),
            Route("/weights", get_weights, methods=["GET"]),
            Route("/weights", put_weights, methods=["PUT"]),
        ]
    )
    return public, admin


def _reason(error: Exception) -> str:
    """Why a renewal failed, without the absolute path: events end up in published run records."""
    if isinstance(error, OSError) and error.filename:
        return f"{error.strerror or type(error).__name__}: {Path(str(error.filename)).name}"
    return str(error) or type(error).__name__


class Renewer:
    """Keeps the edge certificate fresh and tells the running TLS context about a new one.

    `check` is one pass of the loop: reload if the file changed, renew if it is due. A failed renewal
    is counted and reported once, then retried on every pass until it works.
    """

    def __init__(self, tls_dir: Path, context: ssl.SSLContext, valid_for: float) -> None:
        self.tls_dir = tls_dir
        self.context = context
        self.valid_for = valid_for
        self.failing = False
        self._loaded_mtime = self._mtime()

    def _mtime(self) -> float:
        return (self.tls_dir / certs.EDGE_PEM).stat().st_mtime

    def _reload(self) -> None:
        # New handshakes use the new certificate; open connections keep theirs. No restart, no dropped request.
        self.context.load_cert_chain(str(self.tls_dir / certs.EDGE_PEM))
        self._loaded_mtime = self._mtime()

    def check(self, now: float) -> None:
        if self._mtime() != self._loaded_mtime:
            self._reload()
            log.info("certificate file changed, reloaded")
        info = certs.read(self.tls_dir / certs.EDGE_PEM)
        if not info.due_for_renewal(now):
            return
        try:
            certs.issue(self.tls_dir, now, self.valid_for)
            self._reload()
        except Exception as error:
            RENEWAL_FAILURES.inc()
            if not self.failing:
                self.failing = True
                events.emit(
                    "edge",
                    "renewal-failed",
                    f"Certificate renewal failed: {_reason(error)}. {info.remaining(now):.0f} s of validity left",
                    role="symptom",
                )
            return
        self.failing = False
        events.emit("edge", "renewed", f"Certificate renewed, valid for {self.valid_for:.0f} s", role="recover")


class _Server(uvicorn.Server):
    """uvicorn installs its own signal handlers per server; with two servers the edge handles signals itself."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


async def serve(env: Mapping[str, str]) -> None:
    settings = config.load("edge", env)
    tls_dir = Path(env.get("EDGE_TLS_DIR", str(settings.state_dir / "tls")))
    valid_for = float(env.get("EDGE_CERT_SECONDS", str(90 * 86400)))
    check_every = float(env.get("EDGE_RENEW_CHECK_SECONDS", "60"))
    certs.ensure(tls_dir, time.time(), valid_for)

    upstreams = config.parse_pairs(env.get("EDGE_UPSTREAMS", "api=http://127.0.0.1:8000"))
    weights = {name: int(value) for name, value in config.parse_pairs(env.get("EDGE_WEIGHTS", "")).items()}
    routing = Routing(upstreams, weights, saved=tls_dir / config.EDGE_WEIGHTS_FILE)

    async with httpx.AsyncClient(timeout=UPSTREAM_TIMEOUT_SECONDS) as client:
        public_app, admin_app = create_apps(routing, client, telemetry.tracer("edge", settings.version))
        public = uvicorn.Config(
            public_app,
            host=settings.host,
            port=config.port("EDGE_PORT", 8443, env),
            ssl_certfile=str(tls_dir / certs.EDGE_PEM),
            log_config=None,
            access_log=False,
        )
        admin = uvicorn.Config(
            admin_app,
            host=settings.host,
            port=config.port("EDGE_ADMIN_PORT", 9101, env),
            log_config=None,
            access_log=False,
        )
        public.load()
        renewer = Renewer(tls_dir, public.ssl, valid_for)
        servers = [_Server(public), _Server(admin)]

        def stop() -> None:
            for server in servers:
                server.should_exit = True

        loop = asyncio.get_running_loop()
        for signal_number in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(signal_number, stop)

        async def renew_forever() -> None:
            while True:
                try:
                    renewer.check(time.time())
                except Exception:
                    log.exception("certificate check failed")
                await asyncio.sleep(check_every)

        renew_task = asyncio.create_task(renew_forever())
        log.info("routing %s with weights %s", routing.upstreams, routing.weights)
        try:
            await asyncio.gather(*(server.serve() for server in servers))
        finally:
            renew_task.cancel()


def main() -> None:
    telemetry.setup_logging("edge")
    asyncio.run(serve(os.environ))


if __name__ == "__main__":
    main()
