"""Bugs this service ships on purpose.

A drill needs a real failure to find. The three below are real code paths that misbehave, and a
process runs them only when their names are listed in LAB_FAULTS at start. With LAB_FAULTS empty,
which is the default everywhere outside a drill, none of this code does anything.

The other two failures in the lab (a database lock and an expiring certificate) need no bug in the
service: they are caused from outside.
"""

from __future__ import annotations

import random
import threading
from collections.abc import Collection, Iterable, Mapping
from typing import Any

ERROR_BURST = "error-burst"  # a release that fails half of its writes
LEAK = "leak"  # a release that keeps a copy of every request forever
POISON_HANG = "poison-hang"  # a handler that never returns for one kind of order

POISON_SKU = "POISON"
ERROR_BURST_SHARE = 0.5
LEAK_BYTES_PER_REQUEST = 512 * 1024

_retained: list[bytes] = []


class InjectedFault(RuntimeError):
    """Raised by a bug that was switched on deliberately."""


def maybe_fail_write(active: Collection[str], rng: random.Random | None = None) -> None:
    if ERROR_BURST in active and (rng or random).random() < ERROR_BURST_SHARE:
        raise InjectedFault("error-burst: this release cannot write orders")


def maybe_leak(active: Collection[str]) -> None:
    if LEAK in active:
        # Filled with a non-zero byte so the pages are really resident, as a cached request body would be.
        _retained.append(b"x" * LEAK_BYTES_PER_REQUEST)


def maybe_hang(active: Collection[str], items: Iterable[Mapping[str, Any]]) -> None:
    if POISON_HANG in active and any(item.get("sku") == POISON_SKU for item in items):
        # A deadlock, not a busy loop: the process stays alive, uses no CPU and never comes back.
        threading.Event().wait()


def retained_bytes() -> int:
    return sum(len(chunk) for chunk in _retained)
