"""Bulk accounting-lead harvest.

Runs the normal ExtractionPipeline over a long list of accounting search
queries (city x query-variant), a few concurrently, until the database holds
the requested number of unique accounting leads.

    python harvest_accounting.py --goal 5200 --concurrency 3

State lives in harvest_state.json, so the run is resumable: queries that
already completed are skipped on the next invocation. Every fetch still goes
through the normal Fetcher, so robots.txt, the SSRF guard and the per-host
politeness delays all apply exactly as in a UI-driven run.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
import uuid
from pathlib import Path

from sqlalchemy import select

from app.config import Settings, settings as base_settings
from app.db.session import init_db, session_scope
from app.models.job import LeadJob
from app.models.lead import Lead

STATE_PATH = Path(__file__).resolve().parent / "harvest_state.json"

# Metro areas, ordered so the biggest accounting markets are worked first.
CITIES = [
    "New York City", "Los Angeles", "Chicago", "Houston", "Phoenix",
    "Philadelphia", "San Antonio", "San Diego", "Dallas", "Austin",
    "Jacksonville", "Fort Worth", "San Jose", "Columbus", "Charlotte",
    "Indianapolis", "San Francisco", "Seattle", "Denver", "Boston",
    "Nashville", "Baltimore", "Oklahoma City", "Louisville", "Portland",
    "Las Vegas", "Milwaukee", "Albuquerque", "Tucson", "Fresno",
    "Sacramento", "Kansas City", "Mesa", "Atlanta", "Omaha",
    "Colorado Springs", "Raleigh", "Virginia Beach", "Long Beach", "Miami",
    "Oakland", "Minneapolis", "Tulsa", "Bakersfield", "Wichita",
    "Arlington", "Tampa", "New Orleans", "Cleveland", "Honolulu",
    "Pittsburgh", "St. Louis", "Cincinnati", "Orlando", "Salt Lake City",
    "Hartford", "Richmond", "Buffalo", "Detroit", "Memphis",
]

# Query shapes. Different wording reaches different directories, which is
# where the extra volume comes from once one shape is exhausted.
TEMPLATES = [
    "Accounting firms in {city}",
    "CPA firms in {city}",
    "Bookkeeping firms in {city}",
    "Tax preparation firms in {city}",
    "Outsourced accounting services in {city}",
    "Audit and assurance firms in {city}",
    "Payroll and accounting services in {city}",
    "Certified public accountants in {city}",
]


def build_queries() -> list[str]:
    """Interleaved by template so every city gets its first shape early."""
    out: list[str] = []
    for template in TEMPLATES:
        for city in CITIES:
            out.append(template.format(city=city))
    return out


def load_state() -> dict:
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    return {"done": [], "runs": []}


def save_state(state: dict) -> None:
    STATE_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")


def accounting_lead_count() -> int:
    """Unique accounting emails currently stored."""
    with session_scope() as session:
        rows = session.execute(
            select(Lead.email).where(Lead.industry == "accounting")
        ).scalars().all()
    return len({(e or "").strip().lower() for e in rows if e})


async def run_query(query: str, config: Settings) -> dict:
    from app.services.extraction_service import ExtractionPipeline, RunOverrides
    from app.source.analyzer import route_input

    job_id = f"acct-{uuid.uuid4().hex[:8]}"
    with session_scope() as session:
        session.add(LeadJob(
            job_id=job_id, source_url="", input_kind="SEARCH_QUERY",
            input_value=query, search_query=query, status="PENDING",
            stage="QUEUED", settings_snapshot={}, search_intent={},
            failure_breakdown={}, notes=[],
        ))

    started = time.perf_counter()
    error = ""
    try:
        pipeline = ExtractionPipeline(
            job_id, parsed=route_input(query), config=config,
            overrides=RunOverrides(target_leads=0),
        )
        await pipeline.run()
    except Exception as exc:  # one bad query must not end the harvest
        error = f"{type(exc).__name__}: {exc}"
    elapsed = time.perf_counter() - started

    with session_scope() as session:
        job = session.execute(
            select(LeadJob).where(LeadJob.job_id == job_id)
        ).scalar_one()
        leads = session.execute(
            select(Lead).where(Lead.job_id == job.id)
        ).scalars().all()
        return {
            "query": query, "job_id": job_id, "status": job.status,
            "error": error or (job.error or ""), "elapsed": round(elapsed),
            "leads": len(leads),
            "named": sum(1 for lead in leads if lead.full_name),
        }


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--goal", type=int, default=5200,
                        help="stop once this many unique accounting emails are stored")
    parser.add_argument("--concurrency", type=int, default=3)
    parser.add_argument("--max-domains", type=int, default=220)
    parser.add_argument("--max-profiles", type=int, default=350)
    parser.add_argument("--pages-per-domain", type=int, default=8)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.ERROR,
        format="%(levelname)s %(name)s | %(message)s",
    )

    init_db()
    config = Settings(**{
        **base_settings.model_dump(),
        "max_domains_per_run": args.max_domains,
        "max_pages_per_domain": args.pages_per_domain,
        "discovery_max_profile_fetches": args.max_profiles,
        "max_total_pages": args.max_domains * args.pages_per_domain + 600,
    })

    state = load_state()
    done = set(state["done"])
    queries = [q for q in build_queries() if q not in done]

    baseline = accounting_lead_count()
    print(f"start: {baseline} unique accounting emails stored, "
          f"goal {args.goal}, {len(queries)} queries left", flush=True)

    semaphore = asyncio.Semaphore(args.concurrency)
    stop = asyncio.Event()
    lock = asyncio.Lock()

    async def worker(query: str) -> None:
        if stop.is_set():
            return
        async with semaphore:
            if stop.is_set():
                return
            result = await run_query(query, config)
        async with lock:
            total = accounting_lead_count()
            state["done"].append(query)
            state["runs"].append({**result, "total_after": total})
            save_state(state)
            flag = "ERR " if result["error"] else "ok  "
            print(f"{flag}{result['leads']:>4} leads ({result['named']:>3} named) "
                  f"{result['elapsed']:>4}s  total={total:<6} | {query}"
                  + (f"  <- {result['error'][:90]}" if result["error"] else ""),
                  flush=True)
            if total >= args.goal:
                stop.set()

    # Bounded fan-out: the semaphore keeps only `concurrency` runs live at once.
    await asyncio.gather(*(worker(q) for q in queries))

    final = accounting_lead_count()
    print(f"\ndone: {final} unique accounting emails "
          f"(+{final - baseline} this session)", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
