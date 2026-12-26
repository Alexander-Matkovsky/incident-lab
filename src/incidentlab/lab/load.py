"""Steady traffic for a drill, and the customer's view of how each request went.

Requests are sent at a fixed rate whether or not earlier ones have answered. A load generator that
waits for each answer slows down exactly when the service is in trouble and so hides the outage
it is supposed to measure.
"""

from __future__ import annotations

import ssl
import threading
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

import httpx

ORDER = {"customer": "drill", "items": [{"sku": "WIDGET", "quantity": 2, "unit_price_cents": 1250}]}


@dataclass(frozen=True)
class Result:
    at: float  # epoch seconds when the answer (or the failure) arrived
    ok: bool
    latency_ms: float


@dataclass(frozen=True)
class Stats:
    requests: int
    failed: int
    slow: int
    p95_ms: float | None

    @property
    def error_ratio(self) -> float | None:
        return self.failed / self.requests if self.requests else None


def summarise(results: Sequence[Result], slow_ms: float) -> Stats:
    latencies = sorted(result.latency_ms for result in results)
    p95 = latencies[min(len(latencies) - 1, int(0.95 * len(latencies)))] if latencies else None
    return Stats(
        requests=len(results),
        failed=sum(1 for result in results if not result.ok),
        slow=sum(1 for result in results if result.latency_ms > slow_ms),
        p95_ms=round(p95, 1) if p95 is not None else None,
    )


class Load:
    def __init__(
        self,
        base_url: str,
        ca_path: str,
        rps: float = 20.0,
        timeout: float = 2.0,
        slow_ms: float = 500.0,
        max_in_flight: int = 64,
    ) -> None:
        self.rps = rps
        self.slow_ms = slow_ms
        # A new connection for every request, like so many separate customers. A client that keeps
        # its connections open never does a second TLS handshake, and would not notice a certificate
        # that expired or an edge that went away and came back.
        self._client = httpx.Client(
            base_url=base_url,
            verify=ssl.create_default_context(cafile=ca_path),
            timeout=timeout,
            limits=httpx.Limits(max_keepalive_connections=0),
        )
        self._pool = ThreadPoolExecutor(max_workers=max_in_flight, thread_name_prefix="load")
        self._free = threading.BoundedSemaphore(max_in_flight)
        self._results: list[Result] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_order_id: str | None = None
        self._accepted: list[str] = []

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="load", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        self._pool.shutdown(wait=True, cancel_futures=True)
        self._client.close()

    def _run(self) -> None:
        interval = 1.0 / self.rps
        next_at = time.monotonic()
        sent = 0
        while not self._stop.is_set():
            self._send(sent)
            sent += 1
            next_at += interval
            delay = next_at - time.monotonic()
            if delay < -1.0:
                # The machine stalled. Carry on from now instead of firing a burst to catch up.
                next_at = time.monotonic()
            elif delay > 0:
                self._stop.wait(delay)

    def _send(self, number: int) -> None:
        if not self._free.acquire(blocking=False):
            # Every sender is still waiting on an earlier request: for the customer that is a failure too.
            self._record(False, 0.0)
            return
        self._pool.submit(self._one, number)

    def _one(self, number: int) -> None:
        started = time.perf_counter()
        ok = False
        try:
            # Only the answer a correct service gives counts as success: 202 for a valid order,
            # 200 for reading back an order that was accepted. A 4xx here is the service's fault.
            if number % 2 == 0 or self._last_order_id is None:
                response = self._client.post("/orders", json=ORDER)
                ok = response.status_code == 202 and self._note_accepted(response)
            else:
                response = self._client.get(f"/orders/{self._last_order_id}")
                ok = response.status_code == 200
        except Exception:
            ok = False
        finally:
            self._free.release()
        self._record(ok, (time.perf_counter() - started) * 1000)

    def _note_accepted(self, response: httpx.Response) -> bool:
        order_id = response.json()["id"]
        with self._lock:
            self._accepted.append(order_id)
        self._last_order_id = order_id
        return True

    def _record(self, ok: bool, latency_ms: float) -> None:
        with self._lock:
            self._results.append(Result(time.time(), ok, latency_ms))

    def order(self, items: list[dict[str, Any]]) -> httpx.Response:
        """Send one specific order outside the steady stream. A drill uses it to send the order that breaks things."""
        response = self._client.post("/orders", json={"customer": "drill", "items": items})
        if response.status_code == 202:
            self._note_accepted(response)
        return response

    def accepted(self) -> list[str]:
        """The id of every order the service said it had accepted. Each one must end up fulfilled or dead-lettered."""
        with self._lock:
            return list(self._accepted)

    def between(self, start: float, end: float) -> list[Result]:
        with self._lock:
            return [result for result in self._results if start <= result.at < end]

    def stats(self, start: float, end: float) -> Stats:
        return summarise(self.between(start, end), self.slow_ms)
