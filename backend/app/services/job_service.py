"""Job lifecycle: creation, background execution, cancellation, cleanup.

Crawls never run inside the HTTP request. ``POST /jobs`` writes a row, hands
the work to a background asyncio task and returns a ``job_id`` immediately; the
frontend polls for progress.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..constants import JobStage, JobStatus
from ..discovery.models import InputKind
from ..models.job import LeadJob
from ..models.schemas import JobCreateRequest
from ..source.models import ParsedSource, SearchEngine
from ..db.session import session_scope
from .extraction_service import ExtractionPipeline, RunOverrides

logger = logging.getLogger(__name__)


class JobRegistry:
    """Tracks in-flight jobs so they can be cancelled and bounded."""

    def __init__(self, max_concurrent: int):
        self._tasks: dict[str, asyncio.Task] = {}
        self._cancels: dict[str, asyncio.Event] = {}
        #: Why a job was told to stop ("user", ...). A timeout never records
        #: one, which is how the runner tells the two cancel sources apart.
        self._cancel_reasons: dict[str, str] = {}
        self._slots = asyncio.Semaphore(max_concurrent)
        self._lock = asyncio.Lock()

    async def register(self, job_id: str, task: asyncio.Task, cancel_event: asyncio.Event) -> None:
        async with self._lock:
            self._tasks[job_id] = task
            self._cancels[job_id] = cancel_event

    async def discard(self, job_id: str) -> None:
        async with self._lock:
            self._tasks.pop(job_id, None)
            self._cancels.pop(job_id, None)
            self._cancel_reasons.pop(job_id, None)

    async def cancel(self, job_id: str, reason: str = "user") -> bool:
        """Signal the job to stop. True when a running job was signalled."""
        async with self._lock:
            event = self._cancels.get(job_id)
            task = self._tasks.get(job_id)
            if event is None or task is None or task.done():
                return False
            # Recorded before the event fires, so whoever observes the
            # cancellation can already see who asked for it.
            self._cancel_reasons[job_id] = reason
        event.set()
        # Give the pipeline a beat to unwind cleanly at its next checkpoint.
        await asyncio.sleep(0)
        return True

    def cancel_reason(self, job_id: str) -> str:
        """Who asked this job to stop; '' when nobody did."""
        return self._cancel_reasons.get(job_id, "")

    def is_running(self, job_id: str) -> bool:
        task = self._tasks.get(job_id)
        return task is not None and not task.done()

    def task_for(self, job_id: str) -> asyncio.Task | None:
        return self._tasks.get(job_id)

    @property
    def running_count(self) -> int:
        return sum(1 for t in self._tasks.values() if not t.done())

    @property
    def slots(self) -> asyncio.Semaphore:
        return self._slots

    async def shutdown(self, timeout: float = 10.0) -> None:
        async with self._lock:
            events = list(self._cancels.values())
            tasks = [t for t in self._tasks.values() if not t.done()]
        for event in events:
            event.set()
        if tasks:
            await asyncio.wait(tasks, timeout=timeout)
            for task in tasks:
                if not task.done():
                    task.cancel()


registry = JobRegistry(settings.max_concurrent_jobs)


def create_job(session: Session, request: JobCreateRequest, parsed: ParsedSource) -> LeadJob:
    """Persist a PENDING job row and return it.

    ``parsed`` has already decided what the input is. For a search query there
    is no source URL at all, and for a search-engine URL the URL is stored only
    as a record - neither will ever be fetched. A direct-URL run may carry
    several pages; ``source_url`` keeps the first so every existing reader
    still works, and ``source_urls`` holds the whole list.
    """
    from ..scraper.validators import registrable_domain

    is_direct = parsed.kind is InputKind.DIRECT_WEBPAGE
    source_urls = parsed.source_urls if is_direct else []
    source_url = source_urls[0] if source_urls else ""
    job = LeadJob(
        job_id=str(uuid.uuid4()),
        source_url=source_url or parsed.url or request.user_input,
        source_urls=list(source_urls),
        source_domain=registrable_domain(source_url) if source_url else "",
        input_kind=parsed.kind.value,
        input_value=request.user_input,
        search_query=parsed.query,
        search_engine=parsed.engine.value if parsed.engine is not SearchEngine.UNKNOWN else "",
        target_leads=request.target_leads or 0,
        search_intent=parsed.intent.as_dict() if parsed.needs_discovery else {},
        status=JobStatus.PENDING.value,
        stage=JobStage.QUEUED.value,
        progress=0,
        status_message="Queued.",
        settings_snapshot={
            **settings.as_public_dict(),
            "max_domains_per_run": request.max_domains or settings.max_domains_per_run,
            "max_pages_per_domain": request.max_pages_per_domain or settings.max_pages_per_domain,
            "max_total_pages": request.max_total_pages or settings.max_total_pages,
            "min_lead_score": request.min_lead_score if request.min_lead_score is not None else settings.min_lead_score,
            "max_sources": request.max_sources or settings.discovery_max_sources,
            "target_leads": request.target_leads or 0,
            "label": request.label or "",
        },
        failure_breakdown={},
        notes=[
            f"Not crawled - {entry.get('url', '')}: {entry.get('reason', '')}"
            for entry in parsed.skipped
        ],
    )
    session.add(job)
    session.flush()
    return job


async def start_job(job_id: str, request: JobCreateRequest, parsed: ParsedSource) -> None:
    """Launch the pipeline in the background."""
    overrides = RunOverrides(
        max_domains=request.max_domains,
        max_pages_per_domain=request.max_pages_per_domain,
        max_total_pages=request.max_total_pages,
        min_lead_score=request.min_lead_score,
        keep_role_emails=request.keep_role_emails,
        follow_pagination=request.follow_pagination,
        max_sources=request.max_sources,
        target_leads=request.target_leads,
    )
    cancel_event = asyncio.Event()

    async def runner() -> None:
        try:
            async with registry.slots:
                if cancel_event.is_set():
                    await _mark_cancelled(job_id)
                    return
                await _mark_started(job_id)
                pipeline = ExtractionPipeline(
                    job_id,
                    parsed=parsed,
                    overrides=overrides,
                    cancel_event=cancel_event,
                )
                try:
                    await asyncio.wait_for(pipeline.run(), timeout=settings.job_timeout_seconds)
                except asyncio.TimeoutError:
                    if registry.cancel_reason(job_id) == "user":
                        # The user asked first; the timeout merely raced the
                        # unwind, so their cancellation is what stands.
                        await _mark_cancelled(job_id)
                    else:
                        # The pipeline's CancelledError handler has already
                        # written CANCELLED "by user" - which is a lie here,
                        # so the timeout verdict overrides it.
                        await _mark_failed(
                            job_id,
                            f"The job exceeded the {settings.job_timeout_seconds}s time limit and was stopped.",
                            "JOB_TIMEOUT",
                            override_cancelled=True,
                        )
        except asyncio.CancelledError:
            await _mark_cancelled(job_id)
        except Exception as exc:  # pragma: no cover - defensive
            logger.exception("job.runner_failed job_id=%s", job_id)
            await _mark_failed(job_id, f"{type(exc).__name__}: {exc}"[:500], "RUNNER_ERROR")
        finally:
            await registry.discard(job_id)

    task = asyncio.create_task(runner(), name=f"leadgen-job-{job_id}")
    await registry.register(job_id, task, cancel_event)


async def cancel_job(job_id: str) -> bool:
    signalled = await registry.cancel(job_id)
    if not signalled:
        # Not running: only a queued job can still be cancelled.
        def write() -> bool:
            with session_scope() as session:
                job = session.execute(
                    select(LeadJob).where(LeadJob.job_id == job_id)
                ).scalar_one_or_none()
                if job is None or job.status not in (JobStatus.PENDING.value, JobStatus.RUNNING.value):
                    return False
                job.status = JobStatus.CANCELLED.value
                job.stage = JobStage.DONE.value
                job.status_message = "Job cancelled by user."
                job.finished_at = datetime.now(timezone.utc)
                return True

        return await asyncio.to_thread(write)
    return True


async def stop_job(job_id: str, timeout: float = 10.0) -> None:
    """Block until a running job's task has fully unwound.

    Deleting a job row while its pipeline is mid-write leaves the pipeline
    working against a row that no longer exists, so callers about to delete
    must wait here first. A task that ignores its cancel signal past the
    grace period is hard-cancelled and awaited again.
    """
    task = registry.task_for(job_id)
    if task is None or task.done():
        return
    _done, pending = await asyncio.wait({task}, timeout=timeout)
    if pending:
        task.cancel()
        await asyncio.wait({task}, timeout=5.0)


def get_job(session: Session, job_id: str) -> LeadJob | None:
    return session.execute(select(LeadJob).where(LeadJob.job_id == job_id)).scalar_one_or_none()


async def _mark_started(job_id: str) -> None:
    def write() -> None:
        with session_scope() as session:
            job = session.execute(select(LeadJob).where(LeadJob.job_id == job_id)).scalar_one_or_none()
            if job is None:
                return
            job.status = JobStatus.RUNNING.value
            job.started_at = datetime.now(timezone.utc)
            job.status_message = "Starting..."

    await asyncio.to_thread(write)


async def _mark_failed(job_id: str, error: str, code: str, *, override_cancelled: bool = False) -> None:
    def write() -> None:
        with session_scope() as session:
            job = session.execute(select(LeadJob).where(LeadJob.job_id == job_id)).scalar_one_or_none()
            terminal = {JobStatus.COMPLETED.value}
            if not override_cancelled:
                # A timeout kill passes override_cancelled=True: the pipeline
                # wrote CANCELLED while being torn down, but the job FAILED.
                terminal.add(JobStatus.CANCELLED.value)
            if job is None or job.status in terminal:
                return
            job.status = JobStatus.FAILED.value
            job.stage = JobStage.DONE.value
            job.error = error
            job.error_code = code
            job.status_message = error
            job.finished_at = datetime.now(timezone.utc)

    await asyncio.to_thread(write)


async def _mark_cancelled(job_id: str) -> None:
    def write() -> None:
        with session_scope() as session:
            job = session.execute(select(LeadJob).where(LeadJob.job_id == job_id)).scalar_one_or_none()
            if job is None or job.status in (JobStatus.COMPLETED.value, JobStatus.FAILED.value):
                return
            job.status = JobStatus.CANCELLED.value
            job.stage = JobStage.DONE.value
            job.status_message = "Job cancelled by user."
            job.finished_at = datetime.now(timezone.utc)

    await asyncio.to_thread(write)


def recover_orphaned_jobs() -> int:
    """Mark jobs left RUNNING by a crash/restart as failed. Returns the count."""
    with session_scope() as session:
        rows = session.execute(
            select(LeadJob).where(LeadJob.status.in_([JobStatus.RUNNING.value, JobStatus.PENDING.value]))
        ).scalars().all()
        for job in rows:
            job.status = JobStatus.FAILED.value
            job.stage = JobStage.DONE.value
            job.error = "Interrupted by a server restart."
            job.error_code = "SERVER_RESTART"
            job.status_message = job.error
            job.finished_at = datetime.now(timezone.utc)
        return len(rows)
