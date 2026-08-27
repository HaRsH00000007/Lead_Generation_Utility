"""Durable work-queue semantics: idempotency, leasing, retries, dead-lettering."""

from __future__ import annotations

from datetime import timedelta

from conftest_pipeline import pipeline_db  # noqa: F401  (pytest fixture)


def _q():
    from pipeline import queue
    return queue


def test_enqueue_is_idempotent_within_topic_dedup(pipeline_db):
    q = _q()
    assert q.enqueue("crawl", {"domain": "a.com"}, dedup_key="a.com") is True
    # Same (topic, dedup_key) -> no-op.
    assert q.enqueue("crawl", {"domain": "a.com"}, dedup_key="a.com") is False
    assert q.depth("crawl") == 1
    # A different topic with the same dedup key is a separate task.
    assert q.enqueue("quality", {"domain": "a.com"}, dedup_key="a.com") is True
    assert q.depth("quality") == 1


def test_enqueue_null_dedup_allows_repeats(pipeline_db):
    q = _q()
    assert q.enqueue("crawl", {"n": 1}) is True
    assert q.enqueue("crawl", {"n": 2}) is True
    assert q.depth("crawl") == 2


def test_enqueue_many_returns_new_count(pipeline_db):
    q = _q()
    items = [({"d": "a.com"}, "a.com"), ({"d": "b.com"}, "b.com"), ({"d": "a.com"}, "a.com")]
    added = q.enqueue_many("crawl", items)
    assert added == 2
    assert q.depth("crawl") == 2
    # Re-running the same batch adds nothing.
    assert q.enqueue_many("crawl", items) == 0


def test_claim_marks_claimed_and_increments_attempts(pipeline_db):
    from pipeline.models import TaskState
    q = _q()
    q.enqueue("crawl", {"domain": "a.com"}, dedup_key="a.com")

    claimed = q.claim("crawl", limit=5)
    assert len(claimed) == 1
    task = claimed[0]
    assert task.topic == "crawl"
    assert task.payload == {"domain": "a.com"}
    assert q.depth("crawl", TaskState.READY.value) == 0
    assert q.depth("crawl", TaskState.CLAIMED.value) == 1

    # attempts is 1 after one claim, and the returned ClaimedTask agrees with
    # the persisted DB value.
    assert task.attempts == 1
    from pipeline.db import session_scope
    from pipeline.models import Task
    with session_scope() as s:
        assert s.get(Task, task.id).attempts == 1


def test_two_claims_never_return_the_same_row(pipeline_db):
    q = _q()
    q.enqueue("crawl", {"domain": "a.com"}, dedup_key="a.com")
    q.enqueue("crawl", {"domain": "b.com"}, dedup_key="b.com")

    first = q.claim("crawl", limit=1)
    second = q.claim("crawl", limit=1)
    assert len(first) == 1 and len(second) == 1
    assert first[0].id != second[0].id
    # Both rows now claimed; nothing left to hand out.
    assert q.claim("crawl", limit=5) == []


def test_complete_settles_to_done(pipeline_db):
    from pipeline.models import TaskState
    q = _q()
    q.enqueue("crawl", {"domain": "a.com"}, dedup_key="a.com")
    task = q.claim("crawl")[0]
    q.complete(task.id)
    assert q.depth("crawl", TaskState.DONE.value) == 1
    assert q.depth("crawl", TaskState.CLAIMED.value) == 0


def test_fail_requeues_ready_with_future_not_before(pipeline_db):
    from pipeline.models import TaskState
    q = _q()
    q.enqueue("crawl", {"domain": "a.com"}, dedup_key="a.com")
    task = q.claim("crawl")[0]

    # A retry scheduled in the future is not immediately claimable.
    state = q.fail(task.id, "boom", retry_after_seconds=300)
    assert state == TaskState.READY.value
    assert q.depth("crawl", TaskState.READY.value) == 1
    assert q.claim("crawl") == []  # not_before is in the future


def test_fail_with_zero_retry_is_reclaimable_immediately(pipeline_db):
    q = _q()
    q.enqueue("crawl", {"domain": "a.com"}, dedup_key="a.com")
    task = q.claim("crawl")[0]
    q.fail(task.id, "transient", retry_after_seconds=0)
    reclaimed = q.claim("crawl")
    assert len(reclaimed) == 1
    # Two claims total; both the returned value and the DB show attempts == 2.
    assert reclaimed[0].attempts == 2
    from pipeline.db import session_scope
    from pipeline.models import Task
    with session_scope() as s:
        assert s.get(Task, reclaimed[0].id).attempts == 2


def test_dead_letter_after_max_attempts(pipeline_db):
    from pipeline.config import get_pipeline_settings
    from pipeline.models import TaskState
    q = _q()
    max_attempts = get_pipeline_settings().max_task_attempts
    assert max_attempts == 3  # documented default

    q.enqueue("crawl", {"domain": "a.com"}, dedup_key="a.com")
    last_state = None
    for _ in range(max_attempts + 2):
        claimed = q.claim("crawl")
        if not claimed:
            break
        last_state = q.fail(claimed[0].id, "always fails", retry_after_seconds=0)
    assert last_state == TaskState.DEAD.value
    assert q.depth("crawl", TaskState.DEAD.value) == 1
    assert q.depth("crawl", TaskState.READY.value) == 0


def test_reclaim_expired_is_noop_when_nothing_expired(pipeline_db):
    q = _q()
    q.enqueue("crawl", {"domain": "a.com"}, dedup_key="a.com")
    q.claim("crawl")  # fresh lease, well within the 600s timeout
    assert q.reclaim_expired() == 0


def test_reclaim_expired_returns_stale_lease(pipeline_db):
    from sqlalchemy import select
    from pipeline.config import get_pipeline_settings
    from pipeline.db import session_scope
    from pipeline.models import Task, TaskState, utcnow
    q = _q()
    q.enqueue("crawl", {"domain": "a.com"}, dedup_key="a.com")
    task = q.claim("crawl")[0]

    timeout = get_pipeline_settings().claim_timeout_seconds
    # Backdate the lease past the visibility timeout.
    with session_scope() as s:
        row = s.get(Task, task.id)
        row.claimed_at = utcnow() - timedelta(seconds=timeout + 60)

    assert q.reclaim_expired() == 1
    assert q.depth("crawl", TaskState.READY.value) == 1
    assert q.depth("crawl", TaskState.CLAIMED.value) == 0
    # And it is claimable again.
    assert len(q.claim("crawl")) == 1


def test_claimed_task_attempts_matches_the_db(pipeline_db):
    """Regression: the returned ClaimedTask.attempts equals the persisted value.

    queue.claim() runs a Core UPDATE (attempts = attempts + 1) which expires the
    ORM row, so it must snapshot the next attempts count BEFORE the update rather
    than re-read row.attempts afterwards (which would double-count).
    """
    from pipeline.db import session_scope
    from pipeline.models import Task
    q = _q()
    q.enqueue("crawl", {"domain": "a.com"}, dedup_key="a.com")
    claimed = q.claim("crawl")[0]
    with session_scope() as s:
        db_attempts = s.get(Task, claimed.id).attempts
    assert db_attempts == 1
    assert claimed.attempts == db_attempts


def test_depth_counts_by_state(pipeline_db):
    from pipeline.models import TaskState
    q = _q()
    for i in range(3):
        q.enqueue("crawl", {"n": i}, dedup_key=f"d{i}")
    q.enqueue("quality", {"x": 1}, dedup_key="q1")

    assert q.depth("crawl", TaskState.READY.value) == 3
    assert q.depth("quality", TaskState.READY.value) == 1
    task = q.claim("crawl")[0]
    q.complete(task.id)
    assert q.depth("crawl", TaskState.READY.value) == 2
    assert q.depth("crawl", TaskState.DONE.value) == 1
