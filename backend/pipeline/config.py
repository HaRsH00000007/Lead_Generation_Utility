"""Pipeline configuration, separate from the legacy app's Settings.

Everything reads from the environment with a ``PIPELINE_`` prefix so the
pipeline can point at its own database and tune its own fleet without
touching the legacy tool's knobs.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_ROOT = Path(__file__).resolve().parent.parent


class PipelineSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="PIPELINE_",
        env_file=(BACKEND_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    #: SQLite for dev; swap for postgresql+psycopg:// in production. All
    #: uniqueness lives in constraints, so the engine choice changes nothing
    #: about semantics - only about how many writers it survives.
    database_url: str = f"sqlite:///{(BACKEND_ROOT / 'pipeline.db').as_posix()}"

    # Fleet shape
    crawl_workers: int = 8            #: concurrent per-domain crawls per process
    quality_workers: int = 2          #: concurrent quality-stage consumers
    frontier_batch: int = 200         #: discovery items claimed per frontier pass

    # Per-domain crawl budget. Deliberately leaner than the legacy tool:
    # at fleet scale the win is breadth, and 6 pages captures the contact
    # surface of most company sites (home, contact, about, team + 2 slack).
    pages_per_domain: int = 6
    #: Refresh window: a company crawled more recently than this is not
    #: re-queued by the frontier.
    recrawl_after_days: int = 90

    # Queue mechanics
    claim_timeout_seconds: float = 600.0   #: visibility timeout before a claim is reclaimable
    max_task_attempts: int = 3             #: after this many claims a task is dead-lettered

    # Quality gates
    verify_mx: bool = False           #: DNS MX check per contact domain (network at runtime)
    mx_cache_ttl_seconds: float = 86400.0
    min_contact_score: int = 0        #: contacts below are stored flagged, never dropped

    #: US-only precision mode. When true the frontier refuses companies on
    #: clearly-foreign country-code TLDs (a cheap pre-filter, not a guarantee)
    #: and exports default to US-published companies. When false, behaviour is
    #: unchanged. Authoritative geography still comes from the crawled address.
    us_only: bool = False

    # Feeder credentials / endpoints (all optional; a feeder without its
    # credentials reports itself unavailable rather than failing).
    dataforseo_login: str = ""
    dataforseo_password: str = ""
    serp_endpoint: str = "https://api.dataforseo.com/v3/serp/google/organic/live/advanced"
    common_crawl_index: str = "CC-MAIN-2026-34"
    common_crawl_base: str = "https://index.commoncrawl.org"
    #: Optional comma-separated list of monthly crawls the columnar feeder
    #: unions over. Each month is a fresh snapshot, so a firm missing from one
    #: often appears in another; the frontier dedups by domain across them.
    #: Blank = just `common_crawl_index`.
    common_crawl_indexes: str = ""

    #: Domains never worth crawling as companies (platforms, social, CDNs).
    #: Extends the extraction layer's own aggregator lists.
    frontier_blocklist_file: str = ""


@lru_cache
def get_pipeline_settings() -> PipelineSettings:
    return PipelineSettings()
