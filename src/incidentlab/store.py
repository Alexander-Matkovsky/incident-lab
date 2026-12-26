"""Orders and the job queue, in one database.

The queue is a table. Accepting an order and enqueueing its job happen in one transaction, so there
is no moment where an order exists without a job or a job without an order.

A job is claimed with a lease. A worker that dies simply stops being the owner when the lease runs
out and another worker picks the job up. After `max_attempts` claims the job is dead-lettered so one
bad job cannot block the queue for ever.

The same statements run on SQLite (the lab) and PostgreSQL (containers). On PostgreSQL the claim
uses FOR UPDATE SKIP LOCKED so two workers never wait on, or take, the same job.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import (
    JSON,
    Column,
    Float,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    and_,
    case,
    create_engine,
    event,
    func,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.engine import Engine

QUEUED, RUNNING, DONE, DEAD = "queued", "running", "done", "dead"

metadata = MetaData()

orders = Table(
    "orders",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("customer", String(120), nullable=False),
    Column("items", JSON, nullable=False),
    Column("status", String(16), nullable=False),
    Column("total_cents", Integer),
    Column("created_at", Float, nullable=False),
    Column("completed_at", Float),
)

jobs = Table(
    "jobs",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("order_id", String(36), ForeignKey("orders.id"), nullable=False),
    Column("status", String(16), nullable=False),
    Column("attempts", Integer, nullable=False),
    Column("enqueued_at", Float, nullable=False),
    Column("available_at", Float, nullable=False),
    Column("leased_until", Float),
    Column("last_error", Text),
    Column("traceparent", String(64)),
    # The claim and the queue statistics both look jobs up by status.
    Index("jobs_status_available_idx", "status", "available_at"),
)


@dataclass(frozen=True)
class Job:
    id: int
    order_id: str
    attempts: int
    enqueued_at: float
    traceparent: str | None
    items: list[dict[str, Any]]


@dataclass(frozen=True)
class Claim:
    job: Job | None
    dead_lettered: tuple[int, ...] = ()


@dataclass(frozen=True)
class QueueStats:
    depth: dict[str, int]
    oldest_waiting_seconds: float


CONNECT_TIMEOUT_SECONDS = 2
POOL_TIMEOUT_SECONDS = 2


def _engine(url: str, timeout_ms: int) -> Engine:
    if url.startswith("sqlite"):
        # `timeout` is SQLite's busy timeout: how long a writer waits for the write lock.
        engine = create_engine(url, connect_args={"timeout": timeout_ms / 1000})

        @event.listens_for(engine, "connect")
        def _relax_fsync(dbapi_connection: Any, _record: Any) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.close()

        return engine
    # A statement that cannot get its lock fails fast instead of holding a request open. The same
    # goes for a database that does not answer at all, and for waiting on a free pooled connection:
    # without these two limits a hung database would hold every request for the driver's defaults.
    options = f"-c lock_timeout={timeout_ms} -c statement_timeout={timeout_ms * 10}"
    return create_engine(
        url,
        connect_args={"options": options, "connect_timeout": CONNECT_TIMEOUT_SECONDS},
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=5,
        pool_timeout=POOL_TIMEOUT_SECONDS,
    )


class Store:
    def __init__(self, url: str, timeout_ms: int = 300, max_attempts: int = 3) -> None:
        self.engine = _engine(url, timeout_ms)
        self.max_attempts = max_attempts

    def close(self) -> None:
        """Give back the pooled connections. For short-lived users: commands, the drill runner."""
        self.engine.dispose()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def create_schema(self) -> None:
        """Idempotent. Run once before the service starts (`lab migrate`)."""
        metadata.create_all(self.engine)
        if self.engine.dialect.name == "sqlite":
            with self.engine.connect() as connection:
                # Write-ahead logging lets readers carry on while a writer holds the lock.
                connection.exec_driver_sql("PRAGMA journal_mode=WAL")

    def ping(self) -> None:
        with self.engine.connect() as connection:
            connection.execute(text("SELECT 1"))

    def create_order(
        self, customer: str, items: list[dict[str, Any]], now: float, traceparent: str | None = None
    ) -> str:
        order_id = str(uuid.uuid4())
        with self.engine.begin() as connection:
            connection.execute(
                orders.insert().values(id=order_id, customer=customer, items=items, status=QUEUED, created_at=now)
            )
            connection.execute(
                jobs.insert().values(
                    order_id=order_id,
                    status=QUEUED,
                    attempts=0,
                    enqueued_at=now,
                    available_at=now,
                    traceparent=traceparent,
                )
            )
        return order_id

    def get_order(self, order_id: str) -> dict[str, Any] | None:
        with self.engine.connect() as connection:
            row = connection.execute(select(orders).where(orders.c.id == order_id)).mappings().first()
        return dict(row) if row else None

    def claim(self, now: float, lease_seconds: float) -> Claim:
        """Take the oldest job that is waiting, or whose owner let its lease run out."""
        claimable = or_(
            and_(jobs.c.status == QUEUED, jobs.c.available_at <= now),
            and_(jobs.c.status == RUNNING, jobs.c.leased_until < now),
        )
        with self.engine.begin() as connection:
            # A job that used up its attempts is never handed out again.
            dead = connection.execute(
                update(jobs)
                .where(claimable, jobs.c.attempts >= self.max_attempts)
                .values(status=DEAD, leased_until=None, last_error=f"gave up after {self.max_attempts} attempts")
                .returning(jobs.c.id, jobs.c.order_id)
            ).all()
            if dead:
                connection.execute(
                    update(orders)
                    .where(orders.c.id.in_([row.order_id for row in dead]))
                    .values(status="failed", completed_at=now)
                )
            oldest = (
                select(jobs.c.id)
                .where(claimable)
                .order_by(jobs.c.id)
                .limit(1)
                .with_for_update(skip_locked=True)
                .scalar_subquery()
            )
            row = connection.execute(
                update(jobs)
                .where(jobs.c.id == oldest)
                .values(status=RUNNING, attempts=jobs.c.attempts + 1, leased_until=now + lease_seconds)
                .returning(jobs.c.id, jobs.c.order_id, jobs.c.attempts, jobs.c.enqueued_at, jobs.c.traceparent)
            ).first()
            dead_ids = tuple(row_.id for row_ in dead)
            if row is None:
                return Claim(job=None, dead_lettered=dead_ids)
            # By key, not attribute: `orders.c.items` is the collection's own `items()` method.
            items = connection.execute(select(orders.c["items"]).where(orders.c.id == row.order_id)).scalar_one()
        job = Job(row.id, row.order_id, row.attempts, row.enqueued_at, row.traceparent, items)
        return Claim(job=job, dead_lettered=dead_ids)

    def complete(self, job_id: int, attempt: int, total_cents: int, now: float) -> bool:
        """Record the result of the attempt that was claimed. False when the job is no longer ours.

        `attempt` is the claim's own number. A worker that was slower than its lease finds a higher
        number on the row, because another worker has claimed the job since, and must not touch it.
        """
        with self.engine.begin() as connection:
            order_id = connection.execute(
                update(jobs)
                .where(jobs.c.id == job_id, jobs.c.status == RUNNING, jobs.c.attempts == attempt)
                .values(status=DONE, leased_until=None)
                .returning(jobs.c.order_id)
            ).scalar()
            if order_id is not None:
                connection.execute(
                    update(orders)
                    .where(orders.c.id == order_id)
                    .values(status=DONE, total_cents=total_cents, completed_at=now)
                )
            return order_id is not None

    def retry(self, job_id: int, attempt: int, error: str, now: float, delay_seconds: float) -> str:
        """Put a failed job back, or dead-letter it when it is out of attempts. Returns the new status.

        "unknown" when the job is no longer held by this attempt (see `complete`).
        """
        new_status = case((jobs.c.attempts >= self.max_attempts, DEAD), else_=QUEUED)
        with self.engine.begin() as connection:
            row = connection.execute(
                update(jobs)
                .where(jobs.c.id == job_id, jobs.c.status == RUNNING, jobs.c.attempts == attempt)
                .values(status=new_status, available_at=now + delay_seconds, leased_until=None, last_error=error)
                .returning(jobs.c.status, jobs.c.order_id)
            ).first()
            if row is None:
                return "unknown"
            if row.status == DEAD:
                connection.execute(
                    update(orders).where(orders.c.id == row.order_id).values(status="failed", completed_at=now)
                )
            return row.status

    def queue_stats(self, now: float) -> QueueStats:
        waiting = or_(jobs.c.status == QUEUED, and_(jobs.c.status == RUNNING, jobs.c.leased_until < now))
        with self.engine.connect() as connection:
            counts = connection.execute(
                select(jobs.c.status, func.count()).where(jobs.c.status != DONE).group_by(jobs.c.status)
            ).all()
            oldest = connection.execute(select(func.min(jobs.c.enqueued_at)).where(waiting)).scalar()
        depth = {QUEUED: 0, RUNNING: 0, DEAD: 0} | {status: count for status, count in counts}
        return QueueStats(depth=depth, oldest_waiting_seconds=max(0.0, now - oldest) if oldest is not None else 0.0)

    def order_counts(self) -> dict[str, int]:
        """Orders by status. After a drill this answers "was any accepted order lost?"."""
        with self.engine.connect() as connection:
            rows = connection.execute(select(orders.c.status, func.count()).group_by(orders.c.status)).all()
        return {status: count for status, count in rows}

    def order_statuses(self) -> dict[str, str]:
        """Every order and its status, to compare with the orders a client was told were accepted."""
        with self.engine.connect() as connection:
            return {row.id: row.status for row in connection.execute(select(orders.c.id, orders.c.status))}

    def dead_letters(self, limit: int = 20) -> list[dict[str, Any]]:
        with self.engine.connect() as connection:
            rows = connection.execute(
                select(jobs.c.id, jobs.c.order_id, jobs.c.attempts, jobs.c.last_error)
                .where(jobs.c.status == DEAD)
                .order_by(jobs.c.id.desc())
                .limit(limit)
            ).mappings()
            return [dict(row) for row in rows]
