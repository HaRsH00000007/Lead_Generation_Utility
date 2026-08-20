"""Controlled per-vertical test with a full funnel report.

Runs one query end to end through the real pipeline and prints every stage, so
it is visible exactly where candidates are lost rather than only how many
survive. Bounded by the limits passed on the command line - this is a
measurement harness, not a bulk crawler.

    python run_vertical_test.py "recruitment agencies in New York City" --domains 25
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.config import Settings
from app.constants import JobStatus
from app.db.session import init_db, session_scope
from app.models.job import DiscoveredDomain, LeadJob
from app.models.lead import Lead
from app.services.extraction_service import ExtractionPipeline
from app.source.analyzer import analyze_input


async def run(query: str, *, domains: int, pages: int, profiles: int, show: int) -> None:
    init_db()
    parsed = analyze_input(query)
    job_id = str(uuid.uuid4())

    with session_scope() as session:
        session.add(LeadJob(
            job_id=job_id, source_url=parsed.url or "", input_value=query,
            search_query=parsed.query or query, input_kind=parsed.kind.value,
            status=JobStatus.PENDING.value,
        ))

    config = Settings(
        respect_robots=True,
        per_host_delay_seconds=1.0,
        max_retries=1,
        max_domains_per_run=domains,
        max_pages_per_domain=pages,
        max_total_pages=domains * pages,
        discovery_max_profile_fetches=profiles,
    )

    started = time.monotonic()
    await ExtractionPipeline(job_id, parsed=parsed, config=config).run()
    runtime = time.monotonic() - started

    with session_scope() as session:
        job = session.query(LeadJob).filter_by(job_id=job_id).one()
        f = job.funnel()
        rows = session.query(Lead).filter_by(job_id=job.id).order_by(Lead.lead_score.desc()).all()
        doms = session.query(DiscoveredDomain).filter_by(job_id=job.id).all()

        print("\n" + "=" * 74)
        print(f"  {query}")
        print(f"  intent={parsed.intent.industry or '-'} | status={job.status} "
              f"{job.error_code or ''} | {runtime:.0f}s")
        print("=" * 74)
        print("  FUNNEL")
        for label, key in (
            ("sources scanned",        "sources_scanned"),
            ("listings seen",          "businesses_discovered"),
            ("unique companies",       "unique_companies"),
            ("profiles discovered",    "profiles_discovered"),
            ("profiles fetched",       "profiles_fetched"),
            ("profiles resolved",      "profiles_resolved"),
            ("profiles failed",        "profiles_failed"),
            ("relevant domains",       "relevant_domains"),
            ("domains queued",         "domains_queued"),
            ("domains crawled",        "domains_crawled"),
            ("domains failed",         "domains_failed"),
            ("domains blocked",        "domains_blocked"),
            ("pages crawled",          "pages_crawled"),
            ("emails found",           "emails_found"),
            ("named contacts",         "contacts_found"),
            ("duplicates removed",     "duplicates_removed"),
            ("low quality removed",    "low_quality_removed"),
            ("FINAL LEADS",            "final_leads"),
        ):
            print(f"    {label:22s} {f.get(key, 0)}")

        if job.failure_breakdown:
            print(f"  failures: {job.failure_breakdown}")
        crawled = [d for d in doms if d.status == "CRAWLED"]
        print(f"  domains: {len(doms)} recorded, {len(crawled)} crawled")
        for d in sorted(doms, key=lambda x: -(x.leads_found or 0))[:6]:
            print(f"    {d.status:10s} {d.domain[:34]:36s} pages={d.pages_crawled} leads={d.leads_found}")

        print(f"\n  SAMPLE LEADS ({len(rows)} total)")
        for lead in rows[:show]:
            print(f"    {lead.lead_score:3d} {lead.email[:38]:40s} "
                  f"{(lead.full_name or '-')[:20]:22s} {(lead.company_name or '-')[:22]:24s} "
                  f"{lead.phone or ''}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("query")
    ap.add_argument("--domains", type=int, default=25)
    ap.add_argument("--pages", type=int, default=6)
    ap.add_argument("--profiles", type=int, default=60)
    ap.add_argument("--show", type=int, default=8)
    a = ap.parse_args()
    asyncio.run(run(a.query, domains=a.domains, pages=a.pages,
                    profiles=a.profiles, show=a.show))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
