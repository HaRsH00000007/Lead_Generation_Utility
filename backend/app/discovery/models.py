"""Core contracts for the custom discovery engine.

These types are the seam between every stage: query parsing, expansion, source
selection, scraping and crawling. Nothing here depends on a paid search API -
discovery is performed by our own scrapers against public sources.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum


class InputKind(str, Enum):
    """What the user typed into the box."""

    SEARCH_QUERY = "SEARCH_QUERY"        # plain text: "immigration law firms in NYC"
    SEARCH_URL = "SEARCH_URL"            # a search-engine results URL
    DIRECT_WEBPAGE = "DIRECT_WEBPAGE"    # a directory/company page to crawl
    INVALID = "INVALID"


class SourceType(str, Enum):
    """The kind of public source a SourceDefinition represents."""

    BUSINESS_DIRECTORY = "BUSINESS_DIRECTORY"
    PROFESSIONAL_DIRECTORY = "PROFESSIONAL_DIRECTORY"
    INDUSTRY_DIRECTORY = "INDUSTRY_DIRECTORY"
    ASSOCIATION_DIRECTORY = "ASSOCIATION_DIRECTORY"
    CHAMBER_OF_COMMERCE = "CHAMBER_OF_COMMERCE"
    GOVERNMENT_REGISTRY = "GOVERNMENT_REGISTRY"
    CATEGORY_PAGE = "CATEGORY_PAGE"
    LOCATION_PAGE = "LOCATION_PAGE"
    COMPANY_WEBSITE = "COMPANY_WEBSITE"
    USER_SUPPLIED = "USER_SUPPLIED"
    UNKNOWN = "UNKNOWN"


class ScraperType(str, Enum):
    """Which scraper implementation handles a source."""

    DIRECTORY = "directory"
    LISTING = "listing"
    COMPANY = "company"
    GENERIC = "generic"


class AccessMode(str, Enum):
    """How a page must be fetched."""

    HTTP = "http"            # plain async HTTP is enough
    BROWSER = "browser"      # needs real rendering (Playwright), public pages only
    UNAVAILABLE = "unavailable"


@dataclass(slots=True)
class StructuredIntent:
    """What the user is looking for, parsed out of a query or search URL."""

    raw_query: str = ""
    industry: str = ""
    business_type: str = ""          # "law firm", "dentist", ...
    service: str = ""                # "immigration", "personal injury", ...
    location: str = ""               # human-readable, e.g. "New York City, NY"
    city: str = ""
    state: str = ""
    country: str = ""
    keywords: list[str] = field(default_factory=list)
    modifiers: list[str] = field(default_factory=list)   # "best", "top", "near me"
    confidence: int = 0

    @property
    def is_empty(self) -> bool:
        return not (self.keywords or self.industry or self.city or self.state)

    def keyword_tuple(self) -> tuple[str, ...]:
        seen: list[str] = []
        for value in (*self.keywords, self.industry, self.business_type,
                      self.service, self.city, self.state):
            value = (value or "").strip().lower()
            if value and value not in seen:
                seen.append(value)
        return tuple(seen)

    def as_dict(self) -> dict:
        return {
            "raw_query": self.raw_query,
            "industry": self.industry,
            "business_type": self.business_type,
            "service": self.service,
            "location": self.location,
            "city": self.city,
            "state": self.state,
            "country": self.country,
            "keywords": list(self.keywords),
            "modifiers": list(self.modifiers),
            "confidence": self.confidence,
        }


@dataclass(slots=True)
class QueryVariation:
    """One expanded query used to widen discovery."""

    query: str
    kind: str = "synonym"        # synonym | geo | service | base
    weight: int = 50             # scheduling priority, 0-100
    city: str = ""
    business_type: str = ""

    def __hash__(self) -> int:
        return hash(self.query.lower())


@dataclass(slots=True)
class SourceDefinition:
    """A public source the engine knows how to discover businesses from."""

    name: str
    base_url: str
    source_type: SourceType = SourceType.BUSINESS_DIRECTORY
    scraper_type: ScraperType = ScraperType.GENERIC
    categories: tuple[str, ...] = ()          # industries it covers; () = any
    regions: tuple[str, ...] = ()             # country/state codes; () = any
    supports_search: bool = False
    supports_pagination: bool = True
    supports_location: bool = False
    search_url_template: str = ""             # e.g. "{base}/search?q={query}&l={city}"
    category_url_template: str = ""
    access_mode: AccessMode = AccessMode.HTTP
    priority: int = 50                        # initial scheduling weight
    enabled: bool = True
    notes: str = ""

    def matches_industry(self, industry: str) -> bool:
        if not self.categories:
            return True
        return (industry or "").lower() in {c.lower() for c in self.categories}


@dataclass(slots=True)
class BusinessCandidate:
    """A business discovered from a public source, before crawling its site."""

    company_name: str = ""
    profile_url: str = ""
    website_url: str = ""
    domain: str = ""
    phone: str = ""
    address: str = ""
    city: str = ""
    state: str = ""
    country: str = ""
    postal_code: str = ""
    category: str = ""
    description: str = ""
    source_url: str = ""
    source_name: str = ""
    source_type: SourceType = SourceType.UNKNOWN
    #: Every source that listed this business. One company found in Chambers,
    #: the ABA and NABE is crawled once but keeps all three attributions.
    source_names: list[str] = field(default_factory=list)
    source_urls: list[str] = field(default_factory=list)
    profile_urls: list[str] = field(default_factory=list)
    relevance: int = 50
    relevance_reasons: list[str] = field(default_factory=list)
    discovered_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def key(self) -> str:
        """Identity for dedupe: the domain when known, else the profile URL.

        Before a profile is resolved the domain is unknown, so two directories
        listing the same firm look like two businesses. They are merged on
        domain once resolution has run - see ``merge_by_domain``.

        The last-resort name key is scoped by city (or, failing that, by
        source): "Smith & Associates" in Boston and "Smith & Associates" in
        Denver are different firms, and a bare-name key would silently merge
        them into one.
        """
        if self.domain:
            return self.domain.lower().strip()
        if self.profile_url:
            return self.profile_url.lower().strip()
        name = (self.company_name or "").lower().strip()
        scope = (self.city or self.source_name or "").lower().strip()
        return f"{name}|{scope}" if name and scope else name

    def record_source(self, name: str = "", url: str = "", profile_url: str = "") -> None:
        """Remember one place this business was found, without duplicates."""
        for value, bucket in ((name, self.source_names),
                              (url, self.source_urls),
                              (profile_url, self.profile_urls)):
            value = (value or "").strip()
            if value and value not in bucket:
                bucket.append(value)


def merge_by_domain(businesses: list[BusinessCandidate]) -> list[BusinessCandidate]:
    """Collapse candidates that resolved to the same company domain.

    Section 8: crawl ``example.com`` once, but keep every directory that
    listed it. Candidates with no domain are passed through untouched - they
    are still distinct listings, just not yet crawlable.
    """
    merged: dict[str, BusinessCandidate] = {}
    passthrough: list[BusinessCandidate] = []

    for business in businesses:
        business.record_source(business.source_name, business.source_url, business.profile_url)
        if not business.domain:
            passthrough.append(business)
            continue

        existing = merged.get(business.domain)
        if existing is None:
            merged[business.domain] = business
            continue

        for name in ("company_name", "website_url", "phone", "address", "city",
                     "state", "country", "postal_code", "category", "description",
                     "profile_url"):
            if not getattr(existing, name) and getattr(business, name):
                setattr(existing, name, getattr(business, name))

        for name in business.source_names:
            existing.record_source(name=name)
        for url in business.source_urls:
            existing.record_source(url=url)
        for url in business.profile_urls:
            existing.record_source(profile_url=url)

        # Corroboration by an independent source is real evidence.
        if len(existing.source_names) > 1:
            existing.relevance = min(100, max(existing.relevance, business.relevance) + 5)
            reason = f"listed_by_{len(existing.source_names)}_sources"
            if reason not in existing.relevance_reasons:
                existing.relevance_reasons.append(reason)
        else:
            existing.relevance = max(existing.relevance, business.relevance)

    return list(merged.values()) + passthrough


@dataclass
class DiscoveryResult:
    """What one scraper run against one source produced."""

    source_name: str = ""
    source_url: str = ""
    businesses: list[BusinessCandidate] = field(default_factory=list)
    next_urls: list[str] = field(default_factory=list)   # pagination / deeper pages
    #: Contacts published on the listing pages themselves. Directories often
    #: print an email beside each entry; the page is already fetched, so
    #: ignoring those would discard free, high-quality leads.
    #: Typed loosely to keep this module free of scraper imports.
    extractions: list = field(default_factory=list)      # list[PageExtraction]
    pages_processed: int = 0
    blocked: bool = False
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.blocked and not self.error


@dataclass
class DiscoveryStats:
    """Per-source and per-query yield, used for adaptive budgeting."""

    queries_generated: int = 0
    sources_selected: int = 0
    sources_scanned: int = 0
    pages_processed: int = 0
    businesses_discovered: int = 0
    profiles_discovered: int = 0
    profiles_fetched: int = 0
    profiles_resolved: int = 0
    profiles_failed: int = 0
    unique_businesses: int = 0
    unique_domains: int = 0
    relevant_domains: int = 0
    blocked_sources: int = 0
    failed_sources: int = 0
    by_source: dict[str, int] = field(default_factory=dict)
    by_query: dict[str, int] = field(default_factory=dict)

    def record(self, key: str, bucket: dict[str, int], count: int) -> None:
        bucket[key] = bucket.get(key, 0) + count

    def as_dict(self) -> dict:
        return {
            "queries_generated": self.queries_generated,
            "sources_selected": self.sources_selected,
            "sources_scanned": self.sources_scanned,
            "pages_processed": self.pages_processed,
            "businesses_discovered": self.businesses_discovered,
            "profiles_discovered": self.profiles_discovered,
            "profiles_fetched": self.profiles_fetched,
            "profiles_resolved": self.profiles_resolved,
            "profiles_failed": self.profiles_failed,
            "unique_businesses": self.unique_businesses,
            "unique_domains": self.unique_domains,
            "relevant_domains": self.relevant_domains,
            "blocked_sources": self.blocked_sources,
            "failed_sources": self.failed_sources,
            "by_source": dict(self.by_source),
            "by_query": dict(self.by_query),
        }
