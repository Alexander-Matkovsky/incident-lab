"""The queue in the database: leases, retries, dead letters, and failing fast under a write lock."""

from __future__ import annotations

import time
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from incidentlab.store import DEAD, DONE, QUEUED, RUNNING, Store, jobs

LEASE = 60.0
T0 = 1_000.0


def job_row(store: Store, job_id: int) -> dict[str, Any]:
    with store.engine.connect() as connection:
        return dict(connection.execute(select(jobs).where(jobs.c.id == job_id)).mappings().one())


def test_create_order_stores_the_order_and_its_job_in_one_step(store: Store, order_items: list[dict[str, Any]]) -> None:
    order_id = store.create_order("ada", order_items, now=T0, traceparent="00-abc-def-01")

    order = store.get_order(order_id)
    claimed = store.claim(T0, LEASE).job

    assert order is not None
    assert (order["customer"], order["status"], order["items"]) == ("ada", QUEUED, order_items)
    assert order["total_cents"] is None and order["completed_at"] is None
    assert claimed is not None
    assert (claimed.order_id, claimed.items, claimed.traceparent) == (order_id, order_items, "00-abc-def-01")


def test_get_order_returns_none_for_an_unknown_id(store: Store) -> None:
    assert store.get_order("no-such-order") is None


def test_claim_returns_no_job_when_the_queue_is_empty(store: Store) -> None:
    claim = store.claim(T0, LEASE)

    assert claim.job is None
    assert claim.dead_lettered == ()


def test_claim_hands_out_the_oldest_job_first(store: Store) -> None:
    first = store.create_order("first", [], now=T0)
    second = store.create_order("second", [], now=T0 + 1)

    claimed = [store.claim(T0 + 2, LEASE).job, store.claim(T0 + 2, LEASE).job]

    assert [job.order_id for job in claimed if job] == [first, second]


def test_claim_counts_the_attempt_and_sets_the_lease(store: Store) -> None:
    store.create_order("ada", [], now=T0)

    job = store.claim(T0 + 5, LEASE).job

    assert job is not None and job.attempts == 1
    row = job_row(store, job.id)
    assert (row["status"], row["leased_until"]) == (RUNNING, T0 + 5 + LEASE)


def test_claim_skips_a_job_whose_lease_is_still_valid(store: Store) -> None:
    store.create_order("ada", [], now=T0)
    owner = store.claim(T0, LEASE).job

    second_worker = store.claim(T0 + LEASE - 1, LEASE)

    assert owner is not None
    assert second_worker.job is None


def test_claim_takes_over_a_job_whose_lease_ran_out(store: Store) -> None:
    store.create_order("ada", [], now=T0)
    dead_worker = store.claim(T0, LEASE).job

    rescued = store.claim(T0 + LEASE + 1, LEASE).job

    assert dead_worker is not None and rescued is not None
    assert rescued.id == dead_worker.id
    assert rescued.attempts == 2


def test_claim_dead_letters_a_job_that_used_up_its_attempts_and_fails_its_order(store: Store) -> None:
    order_id = store.create_order("poison", [], now=T0)
    now = T0
    for _ in range(store.max_attempts):
        assert store.claim(now, LEASE).job is not None
        now += LEASE + 1

    claim = store.claim(now, LEASE)

    assert claim.job is None
    assert len(claim.dead_lettered) == 1
    row = job_row(store, claim.dead_lettered[0])
    assert row["status"] == DEAD
    assert row["leased_until"] is None
    assert str(store.max_attempts) in row["last_error"]
    order = store.get_order(order_id)
    assert order is not None
    assert (order["status"], order["completed_at"]) == ("failed", now)


def test_a_dead_lettered_job_does_not_hold_up_the_job_behind_it(store: Store) -> None:
    store.create_order("poison", [], now=T0)
    now = T0
    for _ in range(store.max_attempts):
        store.claim(now, LEASE)
        now += LEASE + 1
    healthy_order = store.create_order("healthy", [], now=now)

    claim = store.claim(now, LEASE)

    assert len(claim.dead_lettered) == 1
    assert claim.job is not None and claim.job.order_id == healthy_order


def test_a_dead_job_is_never_handed_out_again(store: Store) -> None:
    store.create_order("poison", [], now=T0)
    now = T0
    for _ in range(store.max_attempts + 1):
        store.claim(now, LEASE)
        now += LEASE + 1

    much_later = store.claim(now + 10 * LEASE, LEASE)

    assert much_later.job is None
    assert much_later.dead_lettered == ()


def test_complete_marks_the_job_and_the_order_done_with_the_total(store: Store) -> None:
    order_id = store.create_order("ada", [], now=T0)
    job = store.claim(T0, LEASE).job
    assert job is not None

    recorded = store.complete(job.id, job.attempts, total_cents=2500, now=T0 + 3)

    assert recorded is True
    order = store.get_order(order_id)
    assert order is not None
    assert (order["status"], order["total_cents"], order["completed_at"]) == (DONE, 2500, T0 + 3)
    row = job_row(store, job.id)
    assert (row["status"], row["leased_until"]) == (DONE, None)


def test_complete_does_nothing_for_a_job_that_was_never_claimed(store: Store) -> None:
    order_id = store.create_order("ada", [], now=T0)
    job_id = 1

    recorded = store.complete(job_id, 0, total_cents=2500, now=T0 + 3)

    assert recorded is False
    order = store.get_order(order_id)
    assert order is not None
    assert (order["status"], order["total_cents"]) == (QUEUED, None)
    assert job_row(store, job_id)["status"] == QUEUED


def test_a_worker_that_outlived_its_lease_cannot_complete_the_job_another_worker_holds_now(store: Store) -> None:
    order_id = store.create_order("ada", [], now=T0)
    slow = store.claim(T0, LEASE).job
    taken_over = store.claim(T0 + LEASE + 1, LEASE).job
    assert slow is not None and taken_over is not None and taken_over.id == slow.id

    late_result = store.complete(slow.id, slow.attempts, total_cents=1, now=T0 + LEASE + 2)

    order = store.get_order(order_id)
    assert late_result is False
    assert order is not None and (order["status"], order["total_cents"]) == (QUEUED, None)
    assert job_row(store, slow.id)["status"] == RUNNING, "the second worker still holds it"
    assert store.complete(taken_over.id, taken_over.attempts, total_cents=2500, now=T0 + LEASE + 3) is True
    assert store.get_order(order_id)["total_cents"] == 2500  # type: ignore[index]


def test_a_worker_that_outlived_its_lease_cannot_send_the_job_back_to_the_queue(store: Store) -> None:
    store.create_order("ada", [], now=T0)
    slow = store.claim(T0, LEASE).job
    taken_over = store.claim(T0 + LEASE + 1, LEASE).job
    assert slow is not None and taken_over is not None

    status = store.retry(slow.id, slow.attempts, "too late", now=T0 + LEASE + 2, delay_seconds=0)

    row = job_row(store, slow.id)
    assert status == "unknown"
    assert (row["status"], row["last_error"]) == (RUNNING, None)


def test_retry_puts_the_job_back_with_its_error_and_makes_it_wait(store: Store) -> None:
    store.create_order("ada", [], now=T0)
    job = store.claim(T0, LEASE).job
    assert job is not None

    status = store.retry(job.id, job.attempts, "boom", now=T0 + 1, delay_seconds=10)

    assert status == QUEUED
    row = job_row(store, job.id)
    assert (row["last_error"], row["available_at"], row["leased_until"]) == ("boom", T0 + 11, None)
    assert store.claim(T0 + 10, LEASE).job is None, "still backing off"
    again = store.claim(T0 + 11, LEASE).job
    assert again is not None and again.attempts == 2


def test_retry_dead_letters_the_job_on_its_last_attempt_and_fails_the_order(store: Store) -> None:
    order_id = store.create_order("ada", [], now=T0)
    now = T0
    for _ in range(store.max_attempts - 1):
        job = store.claim(now, LEASE).job
        assert job is not None
        assert store.retry(job.id, job.attempts, "boom", now, delay_seconds=0) == QUEUED
    last = store.claim(now, LEASE).job
    assert last is not None and last.attempts == store.max_attempts

    status = store.retry(last.id, last.attempts, "boom again", now + 1, delay_seconds=0)

    assert status == DEAD
    order = store.get_order(order_id)
    assert order is not None
    assert (order["status"], order["completed_at"]) == ("failed", now + 1)
    assert store.claim(now + 100, LEASE).job is None


def test_retry_reports_unknown_for_a_job_it_does_not_own(store: Store) -> None:
    store.create_order("ada", [], now=T0)

    status = store.retry(1, 1, "boom", now=T0, delay_seconds=0)

    assert status == "unknown"
    assert job_row(store, 1)["last_error"] is None


def test_queue_stats_counts_jobs_by_status_and_leaves_out_finished_ones(store: Store) -> None:
    for name in ("done", "running", "waiting", "waiting-too"):
        store.create_order(name, [], now=T0)
    finished = store.claim(T0, LEASE).job
    assert finished is not None
    store.complete(finished.id, finished.attempts, 1, T0)
    store.claim(T0, LEASE)

    stats = store.queue_stats(T0 + 1)

    assert stats.depth == {QUEUED: 2, RUNNING: 1, DEAD: 0}


def test_queue_stats_reports_the_age_of_the_oldest_waiting_job(store: Store) -> None:
    store.create_order("old", [], now=T0)
    store.create_order("young", [], now=T0 + 30)

    stats = store.queue_stats(T0 + 40)

    assert stats.oldest_waiting_seconds == 40


def test_queue_stats_does_not_count_a_job_in_good_hands_as_waiting(store: Store) -> None:
    store.create_order("ada", [], now=T0)
    store.claim(T0, LEASE)

    stats = store.queue_stats(T0 + LEASE - 1)

    assert stats.oldest_waiting_seconds == 0.0


def test_queue_stats_counts_a_job_with_an_expired_lease_as_waiting(store: Store) -> None:
    store.create_order("ada", [], now=T0)
    store.claim(T0, LEASE)

    stats = store.queue_stats(T0 + LEASE + 5)

    assert stats.oldest_waiting_seconds == LEASE + 5


def test_order_counts_answers_whether_any_accepted_order_was_lost(store: Store) -> None:
    for name in ("done", "failed", "waiting"):
        store.create_order(name, [], now=T0)
    done = store.claim(T0, LEASE).job
    assert done is not None
    store.complete(done.id, done.attempts, 1, T0)
    for attempt in range(1, store.max_attempts + 1):
        failing = store.claim(T0, LEASE).job
        assert failing is not None
        store.retry(failing.id, attempt, "boom", T0, 0)

    counts = store.order_counts()

    assert counts == {DONE: 1, "failed": 1, QUEUED: 1}


def test_order_statuses_lets_a_client_check_every_order_it_was_told_was_accepted(store: Store) -> None:
    fulfilled = store.create_order("fulfilled", [], now=T0)
    waiting = store.create_order("waiting", [], now=T0)
    job = store.claim(T0, LEASE).job
    assert job is not None
    store.complete(job.id, job.attempts, 1, T0)

    statuses = store.order_statuses()

    assert statuses == {fulfilled: DONE, waiting: QUEUED}


def test_dead_letters_lists_the_newest_first_with_the_reason(store: Store) -> None:
    single_attempt = Store(str(store.engine.url), timeout_ms=50, max_attempts=1)
    orders = [single_attempt.create_order(f"order-{n}", [], now=T0) for n in range(3)]
    for n in range(3):
        job = single_attempt.claim(T0, LEASE).job
        assert job is not None
        single_attempt.retry(job.id, job.attempts, f"error {n}", T0, 0)

    listed = single_attempt.dead_letters(limit=2)

    assert [entry["order_id"] for entry in listed] == [orders[2], orders[1]]
    assert listed[0]["last_error"] == "error 2"
    assert listed[0]["attempts"] == 1
    single_attempt.engine.dispose()


def test_a_write_fails_fast_while_another_connection_holds_the_write_lock(store: Store, write_lock: Any) -> None:
    with write_lock():
        started = time.perf_counter()
        with pytest.raises(SQLAlchemyError):
            store.create_order("ada", [], now=T0)
        waited = time.perf_counter() - started

    # The busy timeout is 50 ms. Two seconds leaves room for a loaded machine and still proves "not hanging".
    assert waited < 2.0
    assert store.order_counts() == {}, "the failed write left nothing behind"


def test_reads_carry_on_while_the_write_lock_is_held(store: Store, write_lock: Any) -> None:
    order_id = store.create_order("ada", [], now=T0)

    with write_lock():
        store.ping()
        order = store.get_order(order_id)
        stats = store.queue_stats(T0 + 1)

    assert order is not None
    assert stats.depth[QUEUED] == 1


def test_writes_work_again_as_soon_as_the_lock_is_released(store: Store, write_lock: Any) -> None:
    with write_lock(), pytest.raises(SQLAlchemyError):
        store.create_order("blocked", [], now=T0)

    order_id = store.create_order("after", [], now=T0)

    assert store.get_order(order_id) is not None


def test_create_schema_can_run_again_without_touching_the_data(store: Store) -> None:
    order_id = store.create_order("ada", [], now=T0)

    store.create_schema()

    assert store.get_order(order_id) is not None
