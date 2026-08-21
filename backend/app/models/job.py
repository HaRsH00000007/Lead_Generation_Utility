"""Job, source page, discovered domain and crawled page models."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..constants import DomainStatus, JobStage, JobStatus, SourceType
from ..db.base import Base, TimestampMixin


class LeadJob(Base, TimestampMixin):
    """One end-to-end run: a search query, or one or more pasted URLs."""

    __tablename__ = "lead_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[str] = mapped_column(String(36), unique=True, index=True, nullable=False)

    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    #: Every page a direct-URL run was told to crawl, in the order given. A
    #: single-URL run stores one entry, so nothing has to special-case it.
    #: Rows written before this column existed read back NULL - always go
    #: through ``source_url_list`` rather than touching this directly.
    source_urls: Mapped[list] = mapped_column(JSON, default=list)
    source_domain: Mapped[str] = mapped_column(String(255), index=True, default="")
    source_type: Mapped[str] = mapped_column(String(32), default=SourceType.UNKNOWN.value)

    # --- what the user actually typed -------------------------------------
    # ``input_kind`` is one of discovery.models.InputKind. For a search query
    # or a search-engine URL, ``source_url`` holds the URL only for the record;
    # it is never fetched.
    input_kind: Mapped[str] = mapped_column(String(24), default="DIRECT_WEBPAGE", index=True)
    input_value: Mapped[str] = mapped_column(Text, default="")
    search_query: Mapped[str] = mapped_column(Text, default="")
    search_engine: Mapped[str] = mapped_column(String(24), default="")
    target_leads: Mapped[int] = mapped_column(Integer, default=0)

    status: Mapped[str] = mapped_column(String(16), default=JobStatus.PENDING.value, index=True)
    stage: Mapped[str] = mapped_column(String(32), default=JobStage.QUEUED.value)
    progress: Mapped[int] = mapped_column(Integer, default=0)          # 0-100
    status_message: Mapped[str] = mapped_column(Text, default="")
    error: Mapped[str] = mapped_column(Text, default="")
    error_code: Mapped[str] = mapped_column(String(32), default="")

    search_intent: Mapped[dict] = mapped_column(JSON, default=dict)
    settings_snapshot: Mapped[dict] = mapped_column(JSON, default=dict)

    # --- source-discovery counters (search-query runs) --------------------
    queries_generated: Mapped[int] = mapped_column(Integer, default=0)
    sources_discovered: Mapped[int] = mapped_column(Integer, default=0)
    sources_scanned: Mapped[int] = mapped_column(Integer, default=0)
    source_pages_processed: Mapped[int] = mapped_column(Integer, default=0)
    businesses_discovered: Mapped[int] = mapped_column(Integer, default=0)
    # Directory profile resolution: listing -> internal profile -> company site.
    profiles_discovered: Mapped[int] = mapped_column(Integer, default=0)
    profiles_fetched: Mapped[int] = mapped_column(Integer, default=0)
    profiles_resolved: Mapped[int] = mapped_column(Integer, default=0)
    profiles_failed: Mapped[int] = mapped_column(Integer, default=0)
    unique_companies: Mapped[int] = mapped_column(Integer, default=0)
    sources_blocked: Mapped[int] = mapped_column(Integer, default=0)
    discovery_report: Mapped[dict] = mapped_column(JSON, default=dict)

    # --- discovery funnel counters (section 30) ---------------------------
    raw_links_found: Mapped[int] = mapped_column(Integer, default=0)
    unique_urls: Mapped[int] = mapped_column(Integer, default=0)
    unique_domains: Mapped[int] = mapped_column(Integer, default=0)
    relevant_domains: Mapped[int] = mapped_column(Integer, default=0)
    domains_queued: Mapped[int] = mapped_column(Integer, default=0)
    domains_crawled: Mapped[int] = mapped_column(Integer, default=0)
    domains_failed: Mapped[int] = mapped_column(Integer, default=0)
    domains_blocked: Mapped[int] = mapped_column(Integer, default=0)
    pages_crawled: Mapped[int] = mapped_column(Integer, default=0)
    pages_failed: Mapped[int] = mapped_column(Integer, default=0)

    emails_found: Mapped[int] = mapped_column(Integer, default=0)
    contacts_found: Mapped[int] = mapped_column(Integer, default=0)
    role_emails: Mapped[int] = mapped_column(Integer, default=0)
    duplicates_removed: Mapped[int] = mapped_column(Integer, default=0)
    low_quality_removed: Mapped[int] = mapped_column(Integer, default=0)
    final_leads: Mapped[int] = mapped_column(Integer, default=0)

    failure_breakdown: Mapped[dict] = mapped_column(JSON, default=dict)
    notes: Mapped[list] = mapped_column(JSON, default=list)

    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    runtime_seconds: Mapped[float] = mapped_column(Float, default=0.0)

    leads = relationship("Lead", back_populates="job", cascade="all, delete-orphan", lazy="selectin")
    domains = relationship("DiscoveredDomain", back_populates="job", cascade="all, delete-orphan")
    pages = relationship("CrawlPage", back_populates="job", cascade="all, delete-orphan")
    source_pages = relationship("SourcePage", back_populates="job", cascade="all, delete-orphan")

    __table_args__ = (Index("ix_jobs_status_created", "status", "created_at"),)

    @property
    def source_url_list(self) -> list[str]:
        """Every source URL, whatever the row's vintage.

        A job written before ``source_urls`` existed reads back NULL there, so
        fall back to the single ``source_url`` it did store.
        """
        return list(self.source_urls or ([self.source_url] if self.source_url else []))

    def funnel(self) -> dict:
        """The mandatory discovery funnel, in order.

        The first block is only populated for search-query runs; a direct-URL
        run leaves those at zero because it discovers no sources - the user
        supplied the one source themselves.
        """
        return {
            "queries_generated": self.queries_generated,
            "sources_discovered": self.sources_discovered,
            "sources_scanned": self.sources_scanned,
            "source_pages_processed": self.source_pages_processed,
            "businesses_discovered": self.businesses_discovered,
            "profiles_discovered": self.profiles_discovered,
            "profiles_fetched": self.profiles_fetched,
            "profiles_resolved": self.profiles_resolved,
            "profiles_failed": self.profiles_failed,
            "unique_companies": self.unique_companies,
            "sources_blocked": self.sources_blocked,
            "raw_links_found": self.raw_links_found,
            "unique_urls": self.unique_urls,
            "unique_domains": self.unique_domains,
            "relevant_domains": self.relevant_domains,
            "domains_queued": self.domains_queued,
            "domains_crawled": self.domains_crawled,
            "domains_failed": self.domains_failed,
            "domains_blocked": self.domains_blocked,
            "pages_crawled": self.pages_crawled,
            "pages_failed": self.pages_failed,
            "emails_found": self.emails_found,
            "contacts_found": self.contacts_found,
            "role_emails": self.role_emails,
            "duplicates_removed": self.duplicates_removed,
            "low_quality_removed": self.low_quality_removed,
            "final_leads": self.final_leads,
        }


class SourcePage(Base, TimestampMixin):
    """The pasted page (and any pagination pages) we analysed."""

    __tablename__ = "source_pages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("lead_jobs.id", ondelete="CASCADE"), index=True)

    url: Mapped[str] = mapped_column(Text, nullable=False)
    final_url: Mapped[str] = mapped_column(Text, default="")
    domain: Mapped[str] = mapped_column(String(255), index=True, default="")
    source_type: Mapped[str] = mapped_column(String(32), default=SourceType.UNKNOWN.value)
    fetch_status: Mapped[str] = mapped_column(String(32), default="")
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    title: Mapped[str] = mapped_column(Text, default="")
    description: Mapped[str] = mapped_column(Text, default="")
    links_found: Mapped[int] = mapped_column(Integer, default=0)
    domains_found: Mapped[int] = mapped_column(Integer, default=0)
    is_pagination: Mapped[bool] = mapped_column(Boolean, default=False)
    signals: Mapped[list] = mapped_column(JSON, default=list)
    error: Mapped[str] = mapped_column(Text, default="")

    job = relationship("LeadJob", back_populates="source_pages")


class DiscoveredDomain(Base, TimestampMixin):
    """A company domain found on the source page."""

    __tablename__ = "discovered_domains"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("lead_jobs.id", ondelete="CASCADE"), index=True)

    domain: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default=DomainStatus.DISCOVERED.value, index=True)
    company_name: Mapped[str] = mapped_column(String(255), default="")
    discovered_from_url: Mapped[str] = mapped_column(Text, default="")
    anchor_text: Mapped[str] = mapped_column(Text, default="")
    link_relevance: Mapped[int] = mapped_column(Integer, default=0)
    relevance_score: Mapped[int] = mapped_column(Integer, default=0)
    relevance_reasons: Mapped[list] = mapped_column(JSON, default=list)
    candidate_urls: Mapped[list] = mapped_column(JSON, default=list)

    pages_crawled: Mapped[int] = mapped_column(Integer, default=0)
    pages_failed: Mapped[int] = mapped_column(Integer, default=0)
    emails_found: Mapped[int] = mapped_column(Integer, default=0)
    leads_found: Mapped[int] = mapped_column(Integer, default=0)
    failure_breakdown: Mapped[dict] = mapped_column(JSON, default=dict)
    error: Mapped[str] = mapped_column(Text, default="")

    job = relationship("LeadJob", back_populates="domains")

    __table_args__ = (
        Index("ix_domains_job_domain", "job_id", "domain", unique=True),
        Index("ix_domains_job_status", "job_id", "status"),
    )


class CrawlPage(Base, TimestampMixin):
    """One fetched page, kept for provenance and debugging."""

    __tablename__ = "crawl_pages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("lead_jobs.id", ondelete="CASCADE"), index=True)
    domain_id: Mapped[int | None] = mapped_column(
        ForeignKey("discovered_domains.id", ondelete="CASCADE"), nullable=True, index=True
    )

    url: Mapped[str] = mapped_column(Text, nullable=False)
    domain: Mapped[str] = mapped_column(String(255), index=True, default="")
    page_kind: Mapped[str] = mapped_column(String(32), default="")
    status: Mapped[str] = mapped_column(String(32), default="", index=True)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    emails_found: Mapped[int] = mapped_column(Integer, default=0)
    people_found: Mapped[int] = mapped_column(Integer, default=0)
    elapsed_ms: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(Text, default="")

    job = relationship("LeadJob", back_populates="pages")

    __table_args__ = (Index("ix_pages_job_domain", "job_id", "domain"),)
