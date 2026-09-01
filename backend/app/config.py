"""Application configuration.

Every tunable lives here so the crawl breadth can be changed from the
environment without touching code. Defaults are deliberately generous: the
KPI is "how many unique, relevant, high quality public leads come out of one
source URL", so we do not ship crippled limits like 2 pages per domain.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(BACKEND_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Lead Generation URL Scraper"
    environment: str = "development"
    log_level: str = "INFO"

    database_url: str = f"sqlite:///{(BACKEND_ROOT / 'leadgen.db').as_posix()}"
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"

    # Crawl breadth
    max_source_links: int = 400
    max_domains_per_run: int = 120
    max_pages_per_domain: int = 12
    max_total_pages: int = 900

    # Networking
    crawl_concurrency: int = 48
    per_host_concurrency: int = 2
    request_timeout: float = 20.0
    #: Separate, shorter connect timeout: a host that cannot even open a
    #: socket in this window will not do so given the full read timeout.
    connect_timeout: float = 8.0
    max_response_size: int = 3_000_000
    max_retries: int = 2
    #: Timeouts get at most this many retries (a 20s timeout rarely recovers
    #: after a 1.5s backoff, and each retry holds a concurrency slot).
    max_timeout_retries: int = 1
    retry_backoff_seconds: float = 1.5
    per_host_delay_seconds: float = 0.35
    #: Seconds a resolved hostname is trusted before the SSRF guard resolves
    #: it again. Resolution is async and cached; 0 disables the cache.
    dns_cache_ttl_seconds: float = 300.0
    #: Company domains crawled in parallel. Politeness is enforced per host,
    #: so distinct domains can safely crawl side by side.
    max_parallel_domains: int = 24
    #: Hard wall-clock ceiling for geo-probing one company (all paths).
    geo_probe_company_timeout: float = 45.0
    user_agent: str = (
        "LeadGenBot/1.0 (+https://example.com/bot; contact=ops@example.com)"
    )

    # Politeness / safety
    respect_robots: bool = True
    allow_private_networks: bool = False
    follow_redirects: bool = True
    max_redirects: int = 5

    # Discovery
    min_domain_relevance: int = 15
    crawl_source_pagination: bool = True
    max_source_pagination_pages: int = 5

    # Custom source-discovery engine (used when the input is a search query or
    # a search-engine URL, never for direct-URL runs).
    discovery_max_sources: int = 12          # registered sources scanned per run
    discovery_max_queries: int = 48          # expanded query variations
    discovery_max_entry_urls: int = 4        # entry pages opened per source
    discovery_max_pages_per_source: int = 10  # incl. pagination
    discovery_target_businesses: int = 400   # stop discovering past this many
    #: Directory profile pages opened per run. This is the ceiling on how
    #: many company domains a run can resolve, so it is the main volume
    #: lever - but it stays a bounded, configurable number rather than an
    #: unlimited crawl. Override with DISCOVERY_MAX_PROFILE_FETCHES.
    discovery_max_profile_fetches: int = 600
    discovery_min_source_score: int = 25     # below this a source is not scanned
    #: Open a directory's internal profile pages to find the company's own
    #: website. This is where most crawlable domains come from on directories
    #: that link listings internally; turn it off to restore link-only discovery.
    resolve_directory_profiles: bool = True
    #: Remember every directory profile already opened, so repeat runs skip
    #: them. Directories cap requests per session, so not re-fetching what we
    #: already answered is what lets successive runs reach deeper pages.
    profile_cache_enabled: bool = True
    #: Optional JSON file of extra/override sources. Blank = backend/sources.json.
    sources_file: str = ""

    # Lead quality
    min_lead_score: int = 20
    keep_role_emails: bool = True
    enable_inferred_emails: bool = False

    # Jobs
    max_concurrent_jobs: int = 2
    job_timeout_seconds: int = 1800

    @field_validator("log_level")
    @classmethod
    def _upper(cls, v: str) -> str:
        return v.upper()

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    def as_public_dict(self) -> dict:
        """Limits surfaced to the UI so operators can see the active budget."""
        return {
            "max_source_links": self.max_source_links,
            "max_domains_per_run": self.max_domains_per_run,
            "max_pages_per_domain": self.max_pages_per_domain,
            "max_total_pages": self.max_total_pages,
            "crawl_concurrency": self.crawl_concurrency,
            "request_timeout": self.request_timeout,
            "respect_robots": self.respect_robots,
            "min_lead_score": self.min_lead_score,
            "discovery_max_sources": self.discovery_max_sources,
            "discovery_max_pages_per_source": self.discovery_max_pages_per_source,
            "discovery_target_businesses": self.discovery_target_businesses,
        }


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
