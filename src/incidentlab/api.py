"""The orders API. Accepts an order, queues its job, reports its state."""

from __future__ import annotations

import logging
import time
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from opentelemetry.trace import SpanKind, StatusCode
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from pydantic import BaseModel, Field
from sqlalchemy.exc import SQLAlchemyError

from incidentlab import config, faults, telemetry
from incidentlab.store import Store

log = logging.getLogger("api")

REQUESTS = Counter("http_requests_total", "Requests handled by the API.", ["method", "route", "code"])
DURATION = Histogram(
    "http_request_duration_seconds",
    "Time the API took to answer.",
    ["route"],
    buckets=(0.025, 0.05, 0.1, 0.2, 0.3, 0.5, 1, 2, 5),
)
DB_ERRORS = Counter("db_errors_total", "Database calls that failed.", ["op"])
QUEUE_DEPTH = Gauge("queue_depth", "Jobs in the queue by status.", ["status"])
QUEUE_OLDEST = Gauge("queue_oldest_age_seconds", "Age of the oldest job still waiting for a worker.")
APP_INFO = Gauge("app_info", "Version and switched-on faults of this process.", ["version", "faults"])


class Item(BaseModel):
    sku: str = Field(min_length=1, max_length=40)
    quantity: int = Field(ge=1, le=1000)
    unit_price_cents: int = Field(ge=0, le=10_000_000)


class OrderIn(BaseModel):
    customer: str = Field(min_length=1, max_length=120)
    items: list[Item] = Field(min_length=1, max_length=50)


def create_app(settings: config.Settings | None = None, store: Store | None = None) -> FastAPI:
    settings = settings or config.load("api")
    store = store or Store(settings.database_url, settings.db_timeout_ms, settings.max_attempts)
    tracer = telemetry.tracer("api", settings.version)
    app = FastAPI(title="Incident Lab orders", version=settings.version, docs_url=None, redoc_url=None)
    APP_INFO.labels(version=settings.version, faults=",".join(sorted(settings.faults)) or "none").set(1)

    @app.middleware("http")
    async def observe(request: Request, call_next: Any) -> Response:
        """One span, one counter and one timing per request, with the trace continued from the caller."""
        started = time.perf_counter()
        parent = telemetry.context_from(request.headers.get("traceparent"))
        name = f"{request.method} {request.url.path}"
        with tracer.start_as_current_span(name, context=parent, kind=SpanKind.SERVER) as span:
            try:
                response = await call_next(request)
            except Exception:
                # A bug, not a known failure mode: answer 500, keep the trace, and keep serving.
                log.exception("unhandled error")
                span.set_status(StatusCode.ERROR)
                response = JSONResponse({"detail": "internal error"}, status_code=500)
            matched = request.scope.get("route")
            # Unmatched paths share one label, or a scanner could create a time series per URL.
            route = getattr(matched, "path", "unmatched")
            span.set_attribute("http.route", route)
            span.set_attribute("http.status_code", response.status_code)
            REQUESTS.labels(request.method, route, str(response.status_code)).inc()
            DURATION.labels(route).observe(time.perf_counter() - started)
            return response

    @app.exception_handler(SQLAlchemyError)
    async def database_unavailable(_request: Request, error: SQLAlchemyError) -> JSONResponse:
        """Fail fast and say when to come back. The client can retry; a hung request helps nobody."""
        DB_ERRORS.labels("request").inc()
        log.warning("database error: %s", str(error).splitlines()[0])
        return JSONResponse({"detail": "database unavailable"}, status_code=503, headers={"Retry-After": "1"})

    @app.post("/orders", status_code=202)
    def create_order(order: OrderIn) -> dict[str, str]:
        faults.maybe_fail_write(settings.faults)
        faults.maybe_leak(settings.faults)
        items = [item.model_dump() for item in order.items]
        with tracer.start_as_current_span("store.create_order"):
            order_id = store.create_order(order.customer, items, time.time(), telemetry.current_traceparent())
        return {"id": order_id, "status": "queued"}

    @app.get("/orders/{order_id}")
    def get_order(order_id: str) -> dict[str, Any]:
        with tracer.start_as_current_span("store.get_order"):
            order = store.get_order(order_id)
        if order is None:
            raise HTTPException(status_code=404, detail="order not found")
        return order

    # `async`, so it is answered on the event loop and not in the thread pool the database calls
    # use. A database that hangs must not be able to make the process look dead.
    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        """Liveness: the process answers. Deliberately does not touch the database."""
        return {"status": "ok", "version": settings.version}

    @app.get("/readyz", include_in_schema=False)
    def readyz() -> dict[str, str]:
        """Readiness: this instance can do useful work, so the database must answer."""
        store.ping()
        return {"status": "ready"}

    @app.get("/metrics", include_in_schema=False)
    def metrics() -> Response:
        try:
            stats = store.queue_stats(time.time())
        except SQLAlchemyError:
            # Leave the last known values in place rather than failing the whole scrape.
            DB_ERRORS.labels("queue_stats").inc()
        else:
            for status, count in stats.depth.items():
                QUEUE_DEPTH.labels(status).set(count)
            QUEUE_OLDEST.set(stats.oldest_waiting_seconds)
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    return app


def main() -> None:
    settings = config.load("api")
    telemetry.setup_logging("api")
    log.info("starting version %s with faults %s", settings.version, sorted(settings.faults) or "none")
    uvicorn.run(
        create_app(settings), host=settings.host, port=config.port("PORT", 8000), log_config=None, access_log=False
    )


if __name__ == "__main__":
    main()
