"""Pydantic request/response schemas for the API."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Literal

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from ..constants import JobStatus
from ..scraper.validators import UrlValidationError, normalize_input_url

InputType = Literal["auto", "query", "url"]

# Schemes we will never process. Rejecting them here means a hostile value is
# refused by validation rather than being mistaken for a search phrase.
_ALLOWED_SCHEMES = ("http", "https")
_SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.\-]*):")


#: A single query or URL stays well under this; the ceiling exists so a list
#: of pasted URLs is not truncated at one URL's worth of characters.
MAX_INPUT_LENGTH = 32768
#: How many URLs one run may be given. Past this the run is a crawl of its own.
MAX_INPUT_URLS = 100


def _check_user_input(value: str) -> str:
    """Accept a search phrase, an http(s) URL, or a list of URLs.

    Deliberately does *not* coerce the value into a URL: at this point we do
    not yet know whether it is one, and turning "law firms in nyc" into
    "https://law firms in nyc" would destroy the query.

    Every entry is scheme-checked, not just the first. Checking only the head
    of a multi-URL paste would let ``file://`` through on line two.
    """
    from ..source.analyzer import split_urls

    value = (value or "").strip()
    if not value:
        raise ValueError("Enter a search query or a public URL.")
    if len(value) > MAX_INPUT_LENGTH:
        raise ValueError("That input is too long.")

    entries = split_urls(value) or [value]
    if len(entries) > MAX_INPUT_URLS:
        raise ValueError(
            f"That is {len(entries)} entries. Up to {MAX_INPUT_URLS} URLs can be run at once."
        )
    for entry in entries:
        scheme = _SCHEME_RE.match(entry)
        if scheme and scheme.group(1).lower() not in _ALLOWED_SCHEMES:
            raise ValueError(
                f"Scheme '{scheme.group(1)}' is not allowed. Only http:// and https:// URLs "
                "can be processed."
            )
    return value


class JobCreateRequest(BaseModel):
    """A run request.

    ``input_value`` is what the user typed: a plain search query, a search
    engine results URL, or a public webpage. ``source_url`` is the older
    URL-only field and is still accepted so existing clients keep working.
    """

    input_value: str | None = Field(
        None,
        validation_alias=AliasChoices("input_value", "input", "query"),
        description="Search query, search-engine URL, or public webpage URL.",
    )
    input_type: InputType = "auto"
    source_url: str | None = Field(
        None, description="Deprecated alias for input_value; URL inputs only."
    )
    target_leads: int | None = Field(None, ge=1, le=100000)

    # Per-run overrides for the crawl budget. None => use the configured default.
    max_domains: int | None = Field(None, ge=1, le=1000)
    max_pages_per_domain: int | None = Field(None, ge=1, le=100)
    max_total_pages: int | None = Field(None, ge=1, le=10000)
    min_lead_score: int | None = Field(None, ge=0, le=100)
    keep_role_emails: bool | None = None
    follow_pagination: bool | None = None
    max_sources: int | None = Field(None, ge=1, le=100)
    label: str | None = Field(None, max_length=200)

    model_config = ConfigDict(populate_by_name=True)

    @field_validator("input_value", "source_url")
    @classmethod
    def _validate(cls, value: str | None) -> str | None:
        return None if value is None else _check_user_input(value)

    @model_validator(mode="after")
    def _require_one(self) -> "JobCreateRequest":
        if not (self.input_value or self.source_url):
            raise ValueError("Enter a search query or a public URL.")
        return self

    @property
    def user_input(self) -> str:
        """The value to route, preferring the new field over the legacy one."""
        return (self.input_value or self.source_url or "").strip()


class JobFunnel(BaseModel):
    # Source discovery. Zero on a direct-URL run, where the user supplied the
    # only source and nothing had to be discovered.
    queries_generated: int = 0
    sources_discovered: int = 0
    sources_scanned: int = 0
    source_pages_processed: int = 0
    businesses_discovered: int = 0
    profiles_discovered: int = 0
    profiles_fetched: int = 0
    profiles_resolved: int = 0
    profiles_failed: int = 0
    unique_companies: int = 0
    sources_blocked: int = 0
    # Link/domain discovery.
    raw_links_found: int = 0
    unique_urls: int = 0
    unique_domains: int = 0
    relevant_domains: int = 0
    domains_queued: int = 0
    domains_crawled: int = 0
    domains_failed: int = 0
    domains_blocked: int = 0
    pages_crawled: int = 0
    pages_failed: int = 0
    emails_found: int = 0
    contacts_found: int = 0
    role_emails: int = 0
    duplicates_removed: int = 0
    low_quality_removed: int = 0
    final_leads: int = 0


class JobResponse(BaseModel):
    job_id: str
    source_url: str
    #: Every page a direct-URL run was given. One entry for a single URL,
    #: empty for a search run that had no URL at all.
    source_urls: list[str] = Field(default_factory=list)
    source_domain: str = ""
    source_type: str
    input_kind: str = "DIRECT_WEBPAGE"
    input_value: str = ""
    search_query: str = ""
    search_engine: str = ""
    target_leads: int = 0
    discovery_report: dict[str, Any] = Field(default_factory=dict)
    status: JobStatus
    stage: str
    progress: int = 0
    status_message: str = ""
    error: str = ""
    error_code: str = ""
    search_intent: dict[str, Any] = Field(default_factory=dict)
    funnel: JobFunnel = Field(default_factory=JobFunnel)
    failure_breakdown: dict[str, int] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)
    settings_snapshot: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    runtime_seconds: float = 0.0


class LeadResponse(BaseModel):
    id: int
    email: str
    email_type: str
    first_name: str = ""
    last_name: str = ""
    full_name: str = ""
    job_title: str = ""
    company_name: str = ""
    company_domain: str = ""
    website: str = ""
    phone: str = ""
    mobile: str = ""
    linkedin_url: str = ""
    facebook_url: str = ""
    instagram_url: str = ""
    x_url: str = ""
    youtube_url: str = ""
    address: str = ""
    city: str = ""
    state: str = ""
    country: str = ""
    postal_code: str = ""
    industry: str = ""
    business_category: str = ""
    description: str = ""
    source_url: str = ""
    source_domain: str = ""
    source_type: str = ""
    source_name: str = ""
    discovery_sources: list[str] = Field(default_factory=list)
    directory_profile_url: str = ""
    company_website: str = ""
    discovered_at: str = ""
    discovered_from_url: str = ""
    contact_page_url: str = ""
    profile_page_url: str = ""
    page_kind: str = ""
    all_source_urls: list[str] = Field(default_factory=list)
    extraction_method: str = ""
    association: str = ""
    extraction_timestamp: str = ""
    lead_score: int = 0
    score_reasons: list[str] = Field(default_factory=list)
    relevance_score: int = 50
    relevance_reasons: list[str] = Field(default_factory=list)
    confidence: int = 0
    is_inferred_email: bool = False
    inferred_email: str = ""


class LeadPage(BaseModel):
    items: list[LeadResponse]
    total: int
    limit: int
    offset: int
    facets: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)


class DomainSummary(BaseModel):
    domain: str
    status: str
    company_name: str = ""
    relevance_score: int = 0
    pages_crawled: int = 0
    pages_failed: int = 0
    emails_found: int = 0
    leads_found: int = 0
    error: str = ""
    discovered_from_url: str = ""


class JobStats(BaseModel):
    job_id: str
    status: JobStatus
    funnel: JobFunnel
    failure_breakdown: dict[str, int] = Field(default_factory=dict)
    score_distribution: dict[str, int] = Field(default_factory=dict)
    email_type_breakdown: dict[str, int] = Field(default_factory=dict)
    top_domains: list[DomainSummary] = Field(default_factory=list)
    domains: list[DomainSummary] = Field(default_factory=list)
    runtime_seconds: float = 0.0
    notes: list[str] = Field(default_factory=list)


class ExportRequest(BaseModel):
    job_id: str
    format: Literal["csv", "xlsx", "json"] = "csv"
    lead_ids: list[int] | None = None
    min_score: int | None = Field(None, ge=0, le=100)
    email_types: list[str] | None = None
    has_name: bool | None = None
    has_phone: bool | None = None
    search: str | None = None


class AnalyzeUrlRequest(BaseModel):
    """Preflight for whatever the user typed.

    Accepts the same three input shapes as a job: a search query, a search
    engine URL, or a public webpage. ``url`` is kept as an alias so existing
    clients that only ever sent a URL keep working.
    """

    input_value: str = Field(
        ...,
        validation_alias=AliasChoices("input_value", "input", "url", "query"),
    )
    input_type: InputType = "auto"

    model_config = ConfigDict(populate_by_name=True)

    @field_validator("input_value")
    @classmethod
    def _validate(cls, value: str) -> str:
        return _check_user_input(value)


class SourcePlanEntry(BaseModel):
    """One public source the engine would scan for a search query."""

    name: str
    base_url: str = ""
    source_type: str = ""
    scraper_type: str = ""
    score: int = 0
    reasons: list[str] = Field(default_factory=list)


class SkippedSource(BaseModel):
    name: str
    reason: str
    detail: str = ""


class InputAnalysisResponse(BaseModel):
    """What the input is, and what would happen if it were run.

    For a search query or a search-engine URL this is answered entirely
    offline: the query is parsed, expanded and matched against the source
    registry without a single HTTP request. In particular, a Google URL is
    never fetched - only its ``q`` parameter is read.
    """

    input_value: str
    input_kind: str                       # SEARCH_QUERY | SEARCH_URL | DIRECT_WEBPAGE | INVALID
    source_label: str = ""
    engine: str = ""
    engine_label: str = ""
    search_query: str = ""
    search_intent: dict[str, Any] = Field(default_factory=dict)
    needs_discovery: bool = False
    fetched: bool = False                 # did this preflight make any request?
    status: str = ""                      # short, user-facing state
    message: str = ""
    warning: str = ""
    error: str = ""
    # Discovery plan (search inputs only).
    expanded_queries: list[str] = Field(default_factory=list)
    planned_sources: list[SourcePlanEntry] = Field(default_factory=list)
    skipped_sources: list[SkippedSource] = Field(default_factory=list)
    entry_urls: list[str] = Field(default_factory=list)
    # Page preflight (direct URL only).
    #: Every URL that would be crawled, in the order the user listed them.
    urls: list[str] = Field(default_factory=list)
    #: The first page, kept so existing clients keep working unchanged.
    page: AnalyzeUrlResponse | None = None
    #: Every page that would be crawled, preflighted in parallel. Holds the
    #: same single entry as ``page`` when only one URL was given.
    pages: list[AnalyzeUrlResponse] = Field(default_factory=list)
    #: URLs in the paste that will not be crawled, with the reason why.
    skipped_urls: list[SkippedSource] = Field(default_factory=list)


class AnalyzeUrlResponse(BaseModel):
    """Fast pre-flight so the UI can show what a URL looks like before a run."""

    url: str
    valid: bool
    reachable: bool = False
    source_type: str = "UNKNOWN"
    title: str = ""
    description: str = ""
    fetch_status: str = ""
    search_intent: dict[str, Any] = Field(default_factory=dict)
    candidate_links: int = 0
    candidate_domains: int = 0
    message: str = ""
    warning: str = ""


# AnalyzeUrlResponse is defined below InputAnalysisResponse, so the forward
# reference on its `page` field has to be resolved once the module is complete.
InputAnalysisResponse.model_rebuild()
