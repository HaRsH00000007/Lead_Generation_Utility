"""The orchestrator: drive feeders into the frontier and run the worker pools.

Two independent responsibilities, deliberately decoupled through the queue so
either can run on its own box:

* ``run_discovery`` pulls candidates from configured feeders and admits them.
  This is the throttle on how fast the universe grows.
* ``run_workers`` spins up crawl and quality worker loops that drain the
  ``crawl`` and ``quality`` queues, plus a reclaimer that returns dead workers'
  leases. This is the throttle on how fast the universe is enriched.

At 1M/day you run many worker processes across several machines, all pointed at
one Postgres; the orchestrator here is the single-process reference that the
CLI and tests use, and the shape scales out unchanged.
"""

from __future__ import annotations

import asyncio
import logging

from .config import get_pipeline_settings
from .crawler_worker import run_crawl_loop
from .feeders.base import Feeder
from .frontier import AdmitResult, admit
from .queue import claim, complete, enqueue, fail, reclaim_expired
from .quality import ingest_bundle

logger = logging.getLogger("pipeline.orchestrator")


async def run_discovery(feeders: list[Feeder], queries: list[dict]) -> AdmitResult:
    """Run every available feeder over every query, admitting each batch.

    Returns the aggregate admit result so a caller can see how much the
    universe grew. Feeders run concurrently; batches are admitted as they
    arrive so a slow feeder never blocks a fast one.
    """
    total = AdmitResult()
    live = [f for f in feeders if f.available()]
    if not live:
        logger.warning("run_discovery: no feeders available")
        return total

    async def drive(feeder: Feeder, query: dict) -> None:
        try:
            async for batch in feeder.candidates(query):
                res = admit(batch)
                _merge(total, res)
        except Exception as exc:
            logger.warning("feeder=%s query=%s failed: %s", feeder.name, query, exc)

    # Route each query only to feeders shaped for it: a URL pattern goes to the
    # index feeders, a term/location cell to the search/directory feeders.
    # Without this, every feeder receives every query and wastes a request (or
    # hangs) on the shapes meant for another feeder.
    pairs = [(f, q) for f in live for q in queries if f.handles(q)]
    await asyncio.gather(*(drive(f, q) for f, q in pairs))
    return total


async def run_quality_loop(stop: asyncio.Event, worker_id: int = 0) -> None:
    """Drain the quality queue: fold each crawled bundle into contacts."""
    while not stop.is_set():
        tasks = claim("quality", limit=1)
        if not tasks:
            await _sleep_or_stop(stop, 0.5)
            continue
        task = tasks[0]
        try:
            ingest_bundle(task.payload)
            complete(task.id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            state = fail(task.id, f"{type(exc).__name__}: {exc}")
            logger.warning("quality worker=%s failed (%s): %s", worker_id, state, exc)


async def run_reclaimer(stop: asyncio.Event, interval: float = 30.0) -> None:
    """Return expired leases so a crashed worker's work is retried."""
    while not stop.is_set():
        try:
            n = reclaim_expired()
            if n:
                logger.info("reclaimed %d expired task lease(s)", n)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("reclaimer error: %s", exc)
        await _sleep_or_stop(stop, interval)


async def run_workers(stop: asyncio.Event, *, crawl_workers: int | None = None,
                      quality_workers: int | None = None) -> None:
    """Start the full worker fleet and run until ``stop`` is set."""
    settings = get_pipeline_settings()
    cw = crawl_workers if crawl_workers is not None else settings.crawl_workers
    qw = quality_workers if quality_workers is not None else settings.quality_workers

    tasks = [asyncio.create_task(run_reclaimer(stop))]
    for i in range(cw):
        tasks.append(asyncio.create_task(run_crawl_loop(stop, worker_id=i)))
    for i in range(qw):
        tasks.append(asyncio.create_task(run_quality_loop(stop, worker_id=i)))
    try:
        await stop.wait()
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def drain_once(stop: asyncio.Event | None = None) -> dict:
    """Process whatever is currently queued, then return - for tests/batch runs.

    Runs crawl then quality to quiescence (no READY tasks left in either),
    which makes a deterministic end-to-end pass without long-lived workers.
    """
    from app.scraper.fetcher import Fetcher
    from .crawler_worker import crawl_one
    from .queue import depth

    crawled = stored = 0
    fetcher = Fetcher()
    await fetcher.start()
    try:
        while depth("crawl") > 0:
            tasks = claim("crawl", limit=1)
            if not tasks:
                break
            task = tasks[0]
            try:
                bundle = await crawl_one(fetcher, task)
                if bundle["leads"]:
                    enqueue("quality", bundle)
                complete(task.id)
                crawled += 1
            except Exception as exc:
                fail(task.id, f"{type(exc).__name__}: {exc}")
    finally:
        await fetcher.close()

    while depth("quality") > 0:
        tasks = claim("quality", limit=1)
        if not tasks:
            break
        task = tasks[0]
        try:
            res = ingest_bundle(task.payload)
            stored += res.get("stored", 0)
            complete(task.id)
        except Exception as exc:
            fail(task.id, f"{type(exc).__name__}: {exc}")
    return {"crawled": crawled, "stored": stored}


def _merge(total: AdmitResult, part: AdmitResult) -> None:
    total.accepted += part.accepted
    total.refreshed += part.refreshed
    total.duplicates += part.duplicates
    total.rejected += part.rejected


async def _sleep_or_stop(stop: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass
