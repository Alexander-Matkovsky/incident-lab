"""The bugs shipped on purpose do nothing unless they are switched on, and misbehave as described when they are."""

from __future__ import annotations

import threading

import pytest

from incidentlab import faults


class FixedRandom:
    """Stands in for random.Random: always draws the same number."""

    def __init__(self, value: float) -> None:
        self.value = value

    def random(self) -> float:
        return self.value


def test_error_burst_fails_a_write_whose_draw_falls_inside_the_share() -> None:
    inside = FixedRandom(faults.ERROR_BURST_SHARE - 0.01)

    with pytest.raises(faults.InjectedFault):
        faults.maybe_fail_write({faults.ERROR_BURST}, inside)  # type: ignore[arg-type]


def test_error_burst_lets_a_write_through_whose_draw_falls_outside_the_share() -> None:
    outside = FixedRandom(faults.ERROR_BURST_SHARE)

    faults.maybe_fail_write({faults.ERROR_BURST}, outside)  # type: ignore[arg-type]


def test_no_write_fails_while_the_fault_is_switched_off() -> None:
    always_inside = FixedRandom(0.0)

    faults.maybe_fail_write(set(), always_inside)  # type: ignore[arg-type]
    faults.maybe_fail_write({faults.LEAK, faults.POISON_HANG}, always_inside)  # type: ignore[arg-type]


def test_the_leak_keeps_a_fixed_amount_of_memory_per_request() -> None:
    before = faults.retained_bytes()

    faults.maybe_leak({faults.LEAK})
    faults.maybe_leak({faults.LEAK})

    assert faults.retained_bytes() - before == 2 * faults.LEAK_BYTES_PER_REQUEST


def test_nothing_is_retained_while_the_leak_is_switched_off() -> None:
    before = faults.retained_bytes()

    faults.maybe_leak(set())
    faults.maybe_leak({faults.ERROR_BURST})

    assert faults.retained_bytes() == before


def test_the_poison_order_hangs_the_handler_for_good() -> None:
    poison = [{"sku": "WIDGET"}, {"sku": faults.POISON_SKU}]
    handler = threading.Thread(target=faults.maybe_hang, args=({faults.POISON_HANG}, poison), daemon=True)

    handler.start()
    handler.join(timeout=0.2)

    assert handler.is_alive(), "the handler must still be stuck, that is the failure the liveness probe has to catch"


def test_an_ordinary_order_passes_a_worker_that_carries_the_poison_bug() -> None:
    faults.maybe_hang({faults.POISON_HANG}, [{"sku": "WIDGET"}])


def test_the_poison_order_is_harmless_while_the_fault_is_switched_off() -> None:
    faults.maybe_hang(set(), [{"sku": faults.POISON_SKU}])
