"""The Lead model - the product of the whole pipeline."""

from __future__ import annotations

from sqlalchemy import JSON, Boolean, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..constants import EmailType
from ..db.base import Base, TimestampMixin


class Lead(Base, TimestampMixin):
    __tablename__ = "leads"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("lead_jobs.id", ondelete="CASCADE"), index=True)

    # --- identity ---------------------------------------------------------
    email: Mapped[str] = mapped_column(String(320), nullable=False, index=True)
    email_type: Mapped[str] = mapped_column(String(24), default=EmailType.UNKNOWN.value, index=True)
    first_name: Mapped[str] = mapped_column(String(120), default="")
    last_name: Mapped[str] = mapped_column(String(120), default="")
    full_name: Mapped[str] = mapped_column(String(200), default="", index=True)
    job_title: Mapped[str] = mapped_column(String(200), default="")

    # --- company ----------------------------------------------------------
    company_name: Mapped[str] = mapped_column(String(255), default="", index=True)
    company_domain: Mapped[str] = mapped_column(String(255), default="", index=True)
    website: Mapped[str] = mapped_column(Text, default="")

    # --- contact ----------------------------------------------------------
    phone: Mapped[str] = mapped_column(String(64), default="")
    mobile: Mapped[str] = mapped_column(String(64), default="")
    linkedin_url: Mapped[str] = mapped_column(Text, default="")
    facebook_url: Mapped[str] = mapped_column(Text, default="")
    instagram_url: Mapped[str] = mapped_column(Text, default="")
    x_url: Mapped[str] = mapped_column(Text, default="")
    youtube_url: Mapped[str] = mapped_column(Text, default="")

    # --- location ---------------------------------------------------------
    address: Mapped[str] = mapped_column(Text, default="")
    #: The company's own published location, never the search query's.
    city: Mapped[str] = mapped_column(String(120), default="", index=True)
    state: Mapped[str] = mapped_column(String(120), default="")
    country: Mapped[str] = mapped_column(String(120), default="")
    #: What was searched for, kept separately so the two can be compared
    #: instead of one silently standing in for the other.
    search_city: Mapped[str] = mapped_column(String(120), default="")
    search_state: Mapped[str] = mapped_column(String(120), default="")
    search_country: Mapped[str] = mapped_column(String(120), default="")
    #: Finer-grained geography than area_match, decided before the crawl:
    #: EXACT_CITY | METRO_AREA | STATE | COUNTRY | UNKNOWN | OUT_OF_AREA.
    geo_tier: Mapped[str] = mapped_column(String(16), default="UNKNOWN", index=True)
    #: Which public surface the location came from. Never inferred.
    geo_confidence: Mapped[str] = mapped_column(String(24), default="unknown")
    #: The company's own published location text the verdict rested on, and the
    #: page it was read from. Never the searched city, never the directory's.
    geo_matched_on: Mapped[str] = mapped_column(String(200), default="")
    geo_source_url: Mapped[str] = mapped_column(Text, default="")
    #: IN_AREA | OUT_OF_AREA | UNKNOWN. UNKNOWN means the company published no
    #: location - it is not a judgement, and never a reason to drop a lead.
    area_match: Mapped[str] = mapped_column(String(16), default="UNKNOWN", index=True)
    postal_code: Mapped[str] = mapped_column(String(32), default="")

    # --- classification ---------------------------------------------------
    industry: Mapped[str] = mapped_column(String(120), default="", index=True)
    business_category: Mapped[str] = mapped_column(String(120), default="")
    description: Mapped[str] = mapped_column(Text, default="")

    # --- provenance (section 18) ------------------------------------------
    source_url: Mapped[str] = mapped_column(Text, default="")
    source_domain: Mapped[str] = mapped_column(String(255), default="")
    #: Which kind of public source this came from (SourceType) and its name in
    #: the registry, so every lead can be traced back to how it was found.
    source_type: Mapped[str] = mapped_column(String(32), default="")
    source_name: Mapped[str] = mapped_column(String(160), default="")
    #: Every public source that listed this company. A firm found in Chambers,
    #: the ABA and NABE is crawled once and keeps all three attributions.
    discovery_sources: Mapped[list] = mapped_column(JSON, default=list)
    #: The directory's own profile page for this company, when the company was
    #: reached through one. Distinct from the company's website.
    directory_profile_url: Mapped[str] = mapped_column(Text, default="")
    company_website: Mapped[str] = mapped_column(Text, default="")
    discovered_at: Mapped[str] = mapped_column(String(40), default="")
    discovered_from_url: Mapped[str] = mapped_column(Text, default="")
    contact_page_url: Mapped[str] = mapped_column(Text, default="")
    profile_page_url: Mapped[str] = mapped_column(Text, default="")
    page_kind: Mapped[str] = mapped_column(String(32), default="")
    all_source_urls: Mapped[list] = mapped_column(JSON, default=list)
    extraction_method: Mapped[str] = mapped_column(String(32), default="")
    association: Mapped[str] = mapped_column(String(48), default="")
    extraction_timestamp: Mapped[str] = mapped_column(String(40), default="")

    # --- quality ----------------------------------------------------------
    lead_score: Mapped[int] = mapped_column(Integer, default=0, index=True)
    score_reasons: Mapped[list] = mapped_column(JSON, default=list)
    relevance_score: Mapped[int] = mapped_column(Integer, default=50, index=True)
    relevance_reasons: Mapped[list] = mapped_column(JSON, default=list)
    confidence: Mapped[int] = mapped_column(Integer, default=0)
    is_inferred_email: Mapped[bool] = mapped_column(Boolean, default=False)
    inferred_email: Mapped[str] = mapped_column(String(320), default="")

    job = relationship("LeadJob", back_populates="leads")

    __table_args__ = (
        # One row per email per job.
        Index("ix_leads_job_email", "job_id", "email", unique=True),
        Index("ix_leads_job_score", "job_id", "lead_score"),
        Index("ix_leads_job_domain", "job_id", "company_domain"),
    )

    def has_name(self) -> bool:
        return bool(self.full_name or self.first_name)

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "job_id": self.job_id,
            "email": self.email,
            "email_type": self.email_type,
            "first_name": self.first_name,
            "last_name": self.last_name,
            "full_name": self.full_name,
            "job_title": self.job_title,
            "company_name": self.company_name,
            "company_domain": self.company_domain,
            "website": self.website,
            "phone": self.phone,
            "mobile": self.mobile,
            "linkedin_url": self.linkedin_url,
            "facebook_url": self.facebook_url,
            "instagram_url": self.instagram_url,
            "x_url": self.x_url,
            "youtube_url": self.youtube_url,
            "address": self.address,
            "city": self.city,
            "state": self.state,
            "country": self.country,
            "search_city": self.search_city or "",
            "search_state": self.search_state or "",
            "search_country": self.search_country or "",
            "area_match": self.area_match or "UNKNOWN",
            "postal_code": self.postal_code,
            "industry": self.industry,
            "business_category": self.business_category,
            "description": self.description,
            "source_url": self.source_url,
            "source_domain": self.source_domain,
            "source_type": self.source_type,
            "source_name": self.source_name,
            "discovery_sources": self.discovery_sources or [],
            "directory_profile_url": self.directory_profile_url,
            "company_website": self.company_website,
            "discovered_at": self.discovered_at,
            "discovered_from_url": self.discovered_from_url,
            "contact_page_url": self.contact_page_url,
            "profile_page_url": self.profile_page_url,
            "page_kind": self.page_kind,
            "all_source_urls": self.all_source_urls or [],
            "extraction_method": self.extraction_method,
            "association": self.association,
            "extraction_timestamp": self.extraction_timestamp,
            "lead_score": self.lead_score,
            "score_reasons": self.score_reasons or [],
            "relevance_score": self.relevance_score,
            "relevance_reasons": self.relevance_reasons or [],
            "confidence": self.confidence,
            "is_inferred_email": self.is_inferred_email,
            "inferred_email": self.inferred_email,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }
