"""A durable, at-least-once work queue backed by the ``tasks`` table.

Semantics, chosen so a crash or a kill -9 loses no work:

* **enqueue** is idempotent within (topic, dedup_key): re-enqueuing a domain
  already queued is a no-op, so feeders can be careless and the frontier stays
  clean.
* **claim** hands out READY rows whose ``not_before`` has passed, marks them
  CLAIMED with a timestamp, and increments ``attempts``. A claim is a lease,
  not a promise.
* **reclaim_expired** returns CLAIMED rows whose lease is older than the
  visibility timeout to READY - this is how a dead worker's work comes back.
* **complete / fail** settle a claim. A task that has been claimed more than
  ``max_task_attempts`` times is dead-lettered (DEAD) with its last error
  rather than looping forever.

The implementation is deliberately storage-portable: ``SELECT ... LIMIT`` then
a conditional ``UPDATE`` guarded by state, so it works on SQLite today and on
PostgreSQL (where the same pattern upgrades to ``FOR UPDATE SKIP LOCKED``)
tomorrow. Claims are single-row conditional updates, so two workers racing for
the same row cannot both win.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import select, update

from .config import get_pipeline_settings
from .db import session_scope
from .models import Task, TaskState, utcnow


@dataclass
class ClaimedTask:
    id: int
    topic: str
    payload: dict
    attempts: int


def enqueue(topic: str, payload: dict, *, dedup_key: str | None = None,
            not_before_seconds: float = 0.0) -> bool:
    """Add a task. Returns False if an identical (topic, dedup_key) exists."""
    nb = utcnow() + timedelta(seconds=not_before_seconds) if not_before_seconds else utcnow()
    with session_scope() as s:
        if dedup_key is not None:
            existing = s.scalar(
                select(Task.id).where(Task.topic == topic, Task.dedup_key == dedup_key)
            )
            if existing is not None:
                return False
        s.add(Task(topic=topic, payload=payload, dedup_key=dedup_key,
                   state=TaskState.READY.value, not_before=nb))
    return True


def enqueue_many(topic: str, items: list[tuple[dict, str | None]]) -> int:
    """Bulk enqueue [(payload, dedup_key), ...]. Returns how many were new."""
    added = 0
    with session_scope() as s:
        for payload, dedup_key in items:
            if dedup_key is not None:
                exists = s.scalar(
                    select(Task.id).where(Task.topic == topic, Task.dedup_key == dedup_key)
                )
                if exists is not None:
                    continue
            s.add(Task(topic=topic, payload=payload, dedup_key=dedup_key,
                       state=TaskState.READY.value, not_before=utcnow()))
            added += 1
    return added


def claim(topic: str, limit: int = 1) -> list[ClaimedTask]:
    """Lease up to ``limit`` claimable tasks for ``topic``."""
    out: list[ClaimedTask] = []
    now = utcnow()
    with session_scope() as s:
        rows = s.scalars(
            select(Task)
            .where(Task.topic == topic,
                   Task.state == TaskState.READY.value,
                   Task.not_before <= now)
            .order_by(Task.not_before, Task.id)
            .limit(limit)
        ).all()
        for row in rows:
            # Snapshot the fields the caller needs BEFORE the Core UPDATE, which
            # expires the ORM row - reading row.attempts afterwards would reload
            # the already-incremented value and double-count.
            next_attempts = (row.attempts or 0) + 1
            topic_name, payload = row.topic, dict(row.payload or {})
            # Conditional update: only the worker that flips READY->CLAIMED wins.
            changed = s.execute(
                update(Task)
                .where(Task.id == row.id, Task.state == TaskState.READY.value)
                .values(state=TaskState.CLAIMED.value, claimed_at=now,
                        attempts=Task.attempts + 1)
            ).rowcount
            if changed:
                out.append(ClaimedTask(id=row.id, topic=topic_name,
                                       payload=payload, attempts=next_attempts))
    return out


def complete(task_id: int) -> None:
    with session_scope() as s:
        s.execute(update(Task).where(Task.id == task_id)
                  .values(state=TaskState.DONE.value))


def fail(task_id: int, error: str, *, retry_after_seconds: float = 30.0) -> str:
    """Settle a failed claim. Returns the resulting state (READY or DEAD)."""
    settings = get_pipeline_settings()
    with session_scope() as s:
        task = s.get(Task, task_id)
        if task is None:
            return "MISSING"
        if task.attempts >= settings.max_task_attempts:
            task.state = TaskState.DEAD.value
            task.last_error = error
            return TaskState.DEAD.value
        task.state = TaskState.READY.value
        task.last_error = error
        task.not_before = utcnow() + timedelta(seconds=retry_after_seconds)
        return TaskState.READY.value


def reclaim_expired() -> int:
    """Return leases older than the visibility timeout to READY."""
    settings = get_pipeline_settings()
    cutoff = utcnow() - timedelta(seconds=settings.claim_timeout_seconds)
    with session_scope() as s:
        return s.execute(
            update(Task)
            .where(Task.state == TaskState.CLAIMED.value, Task.claimed_at <= cutoff)
            .values(state=TaskState.READY.value)
        ).rowcount


def depth(topic: str, state: str = TaskState.READY.value) -> int:
    from sqlalchemy import func
    with session_scope() as s:
        return int(s.scalar(
            select(func.count()).select_from(Task)
            .where(Task.topic == topic, Task.state == state)
        ) or 0)
