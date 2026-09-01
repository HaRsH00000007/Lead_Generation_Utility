"""Pipeline metrics: the funnel, per-source yield, and the daily headline.

The legacy tool printed a per-run funnel to stdout. At fleet scale the funnel
is a live query over the durable tables, and the number that matters is a
single one: how many unique companies exist, and how many were added today.
"""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import func, select

from .db import session_scope
from .frontier import country_is_us
from .models import Company, CompanyState, Contact, SourceStat, Task, TaskState, utcnow


def snapshot() -> dict:
    """One call the CLI/dashboard renders: universe, states, queues, contacts."""
    with session_scope() as s:
        total_companies = int(s.scalar(select(func.count()).select_from(Company)) or 0)
        by_state = {
            state: int(s.scalar(
                select(func.count()).select_from(Company).where(Company.state == state)
            ) or 0)
            for state in [e.value for e in CompanyState]
        }
        day_ago = utcnow() - timedelta(days=1)
        added_today = int(s.scalar(
            select(func.count()).select_from(Company)
            .where(Company.discovered_at >= day_ago)
        ) or 0)
        crawled_today = int(s.scalar(
            select(func.count()).select_from(Company)
            .where(Company.crawled_at >= day_ago)
        ) or 0)
        total_contacts = int(s.scalar(select(func.count()).select_from(Contact)) or 0)
        named_contacts = int(s.scalar(
            select(func.count()).select_from(Contact).where(Contact.full_name != "")
        ) or 0)
        mx_ok = int(s.scalar(
            select(func.count()).select_from(Contact).where(Contact.verification == "MX_OK")
        ) or 0)
        # Published-country split: the top slice by count, plus the US total
        # called out so `status` shows the US vs non-US balance at a glance.
        country_rows = s.execute(
            select(Company.country, func.count())
            .group_by(Company.country)
            .order_by(func.count().desc())
        ).all()
        country_counts = {(country or ""): int(cnt) for country, cnt in country_rows}
        companies_by_country = dict(
            sorted(country_counts.items(), key=lambda kv: kv[1], reverse=True)[:12]
        )
        us_companies = sum(n for c, n in country_counts.items() if country_is_us(c))
        queues = {
            topic: {
                st: int(s.scalar(
                    select(func.count()).select_from(Task)
                    .where(Task.topic == topic, Task.state == st)
                ) or 0)
                for st in [TaskState.READY.value, TaskState.CLAIMED.value,
                           TaskState.DEAD.value]
            }
            for topic in ("crawl", "quality")
        }
    return {
        "unique_companies": total_companies,
        "companies_by_state": by_state,
        "added_last_24h": added_today,
        "crawled_last_24h": crawled_today,
        "total_contacts": total_contacts,
        "named_contacts": named_contacts,
        "mx_verified": mx_ok,
        "companies_by_country": companies_by_country,
        "us_companies": us_companies,
        "queues": queues,
    }


def source_ledger() -> list[dict]:
    """Per-feeder yield and cost: what each discovery source is actually worth."""
    with session_scope() as s:
        rows = s.scalars(select(SourceStat).order_by(SourceStat.contacts_yielded.desc())).all()
        out = []
        for r in rows:
            emitted = r.candidates_emitted or 0
            accept_rate = (r.accepted / emitted) if emitted else 0.0
            cost_per_k = (r.cost_cents / 100.0 / r.accepted * 1000) if r.accepted else 0.0
            out.append({
                "source": r.source,
                "candidates_emitted": emitted,
                "accepted": r.accepted,
                "rejected": r.rejected,
                "accept_rate": round(accept_rate, 3),
                "contacts_yielded": r.contacts_yielded,
                "usd_per_1k_companies": round(cost_per_k, 2),
            })
    return out
