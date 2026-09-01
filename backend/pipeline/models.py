"""Pipeline entities. Uniqueness is a database guarantee, not a CSV ritual.

Three ideas the legacy schema lacked, all enforced here by constraints:

* **A company exists once.** ``companies.domain`` is the PSL-canonical
  registrable domain and is globally unique. Every discovery source funnels
  into the same row; re-discovering a company is an upsert, never a duplicate.
* **A contact exists once.** ``contacts.email`` is normalized (lowercased,
  NFC) and globally unique. Re-extraction enriches the existing row - richer
  fields win, provenance accumulates - instead of being skipped or duplicated.
* **Work is a row.** ``tasks`` is the durable queue: a crash loses nothing,
  a claim times out back to READY, and a task that keeps failing dead-letters
  with its error instead of poisoning the queue.
"""

from __future__ import annotations

import enum
from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    DateTime,
    Float,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


class CompanyState(str, enum.Enum):
    DISCOVERED = "DISCOVERED"   # frontier accepted it; not yet queued to crawl
    QUEUED = "QUEUED"           # a crawl task exists
    CRAWLED = "CRAWLED"         # crawl finished; contacts (possibly zero) recorded
    BLOCKED = "BLOCKED"         # robots/anti-bot; retried only after the refresh window
    FAILED = "FAILED"           # DNS/TLS/timeouts exhausted
    SKIPPED = "SKIPPED"         # frontier rejected it (platform domain, SSRF, blocklist)


class TaskState(str, enum.Enum):
    READY = "READY"
    CLAIMED = "CLAIMED"
    DONE = "DONE"
    DEAD = "DEAD"


class Company(Base):
    """One registrable domain, once, forever."""

    __tablename__ = "companies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    #: PSL-canonical registrable domain (``app.scraper.validators.registrable_domain``).
    domain: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(500), default="")
    website_url: Mapped[str] = mapped_column(Text, default="")
    state: Mapped[str] = mapped_column(String(20), default=CompanyState.DISCOVERED.value, index=True)

    industry: Mapped[str] = mapped_column(String(120), default="", index=True)
    city: Mapped[str] = mapped_column(String(120), default="")
    state_region: Mapped[str] = mapped_column(String(120), default="")
    country: Mapped[str] = mapped_column(String(120), default="", index=True)
    phone: Mapped[str] = mapped_column(String(60), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    socials: Mapped[dict] = mapped_column(JSON, default=dict)

    #: Which feeders have seen this company: {source_name: first_seen_iso}.
    sources: Mapped[dict] = mapped_column(JSON, default=dict)
    contact_count: Mapped[int] = mapped_column(Integer, default=0)
    pages_crawled: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str] = mapped_column(String(60), default="")

    discovered_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    crawled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)

    __table_args__ = (Index("ix_companies_state_discovered", "state", "discovered_at"),)


class Contact(Base):
    """One published address, once. Re-extraction enriches, never duplicates."""

    __tablename__ = "contacts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    email_type: Mapped[str] = mapped_column(String(30), default="")
    company_id: Mapped[int] = mapped_column(Integer, index=True)
    company_domain: Mapped[str] = mapped_column(String(255), index=True)

    first_name: Mapped[str] = mapped_column(String(120), default="")
    last_name: Mapped[str] = mapped_column(String(120), default="")
    full_name: Mapped[str] = mapped_column(String(240), default="", index=True)
    job_title: Mapped[str] = mapped_column(String(240), default="")
    phone: Mapped[str] = mapped_column(String(60), default="")

    score: Mapped[int] = mapped_column(Integer, default=0, index=True)
    score_reasons: Mapped[list] = mapped_column(JSON, default=list)
    #: SYNTAX (regex only) / MX_OK / MX_FAIL. Never a deliverability promise.
    verification: Mapped[str] = mapped_column(String(20), default="SYNTAX")
    #: Kept-but-flagged records replace the legacy tool's silent drops.
    flagged_low_quality: Mapped[int] = mapped_column(Integer, default=0)

    source_url: Mapped[str] = mapped_column(Text, default="")
    extraction_method: Mapped[str] = mapped_column(String(40), default="")
    seen_count: Mapped[int] = mapped_column(Integer, default=1)
    first_seen: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_seen: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Task(Base):
    """Durable queue row. Topics: ``discovery``, ``crawl``, ``quality``."""

    __tablename__ = "tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    topic: Mapped[str] = mapped_column(String(30), index=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    state: Mapped[str] = mapped_column(String(20), default=TaskState.READY.value)
    #: Dedup handle within a topic (e.g. the domain); NULL allows repeats.
    dedup_key: Mapped[str | None] = mapped_column(String(300), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    #: READY rows become claimable at this time (politeness / retry backoff).
    not_before: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    __table_args__ = (
        UniqueConstraint("topic", "dedup_key", name="uq_tasks_topic_dedup"),
        Index("ix_tasks_claimable", "topic", "state", "not_before"),
    )


class SourceStat(Base):
    """Per-feeder yield ledger: what each discovery source is actually worth."""

    __tablename__ = "source_stats"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String(120), unique=True, index=True)
    candidates_emitted: Mapped[int] = mapped_column(Integer, default=0)
    accepted: Mapped[int] = mapped_column(Integer, default=0)      # new companies
    rejected: Mapped[int] = mapped_column(Integer, default=0)      # duplicates/blocklist
    contacts_yielded: Mapped[int] = mapped_column(Integer, default=0)
    cost_cents: Mapped[float] = mapped_column(Float, default=0.0)  # paid feeders
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
