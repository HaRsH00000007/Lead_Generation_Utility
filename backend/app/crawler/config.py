"""Centralised crawler configuration.

Every knob for the crawling engines lives here, so Crawl4AI settings are never
scattered through the codebase. Values come from the environment with the
``CRAWLER_`` prefix:

    CRAWLER_ENGINE=auto
    CRAWLER_HEADLESS=true
    CRAWLER_MAX_CONCURRENCY=10
    CRAWLER_PAGE_TIMEOUT=60000
    CRAWLER_MAX_PAGES_PER_DOMAIN=12

The defaults are deliberately conservative: the browser engine is *available*
but only used where it earns its cost (see ``engine``).
"""

from __future__ import annotations

from enum import Enum
from functools import lru_cache

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class CrawlEngine(str, Enum):
    """Which engine performs the actual page fetch."""

    #: Plain async HTTP only. The behaviour this project shipped with.
    HTTPX = "httpx"
    #: Browser for every page. Correct for JS-heavy sources, ~100x the cost.
    CRAWL4AI = "crawl4ai"
    #: HTTP first; escalate to the browser only when HTTP returns nothing
    #: usable (JS shell, interstitial, empty body). The default.
    AUTO = "auto"


class WaitUntil(str, Enum):
    """Playwright load state to wait for before reading the DOM."""

    DOMCONTENTLOADED = "domcontentloaded"
    LOAD = "load"
    NETWORKIDLE = "networkidle"
    COMMIT = "commit"


class DispatcherKind(str, Enum):
    #: Scales concurrency down when the machine is under memory pressure.
    MEMORY_ADAPTIVE = "memory_adaptive"
    #: Fixed concurrency ceiling.
    SEMAPHORE = "semaphore"


class CrawlConfig(BaseSettings):
    """Configuration for the crawling engines."""

    model_config = SettingsConfigDict(
        env_prefix="CRAWLER_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- engine selection -------------------------------------------------
    engine: CrawlEngine = CrawlEngine.AUTO
    #: Escalate a failed HTTP fetch to the browser (AUTO mode only).
    escalate_to_browser: bool = True
    #: Fetch statuses worth retrying in a browser. A 404 is still a 404.
    escalate_on: tuple[str, ...] = ("JS_REQUIRED", "BLOCKED", "HTTP_403")
    #: Hard ceiling on browser escalations per run, so one JS-heavy source
    #: cannot consume the whole time budget.
    max_browser_pages_per_run: int = 150
    #: A page can return HTTP 200 and still be useless: client-rendered sites
    #: ship their content inside <script> and leave almost no visible text.
    #: Measured on quotes.toscrape.com/js: 74 characters over HTTP, 1,495 once
    #: rendered. Below this many visible characters, a sizeable HTML body is
    #: treated as unrendered and retried in the browser. 0 disables the check.
    escalate_thin_text_chars: int = 250
    #: Only apply the thin-text rule to bodies at least this large - a
    #: genuinely short page is short in any engine.
    escalate_thin_html_min: int = 1500

    # --- browser ----------------------------------------------------------
    headless: bool = True
    browser_type: str = "chromium"          # chromium | firefox | webkit
    javascript_enabled: bool = True
    #: Skip images/fonts/styling. Much faster, and we only ever read text.
    text_mode: bool = True
    light_mode: bool = True
    enable_stealth: bool = True
    viewport_width: int = 1280
    viewport_height: int = 800
    #: Blank keeps Crawl4AI's own UA. Set to our identifying UA to be honest
    #: about who is crawling; some sites serve less to unknown agents.
    user_agent: str = ""

    # --- per-page ---------------------------------------------------------
    page_timeout: int = Field(60_000, ge=1_000, le=300_000)   # milliseconds
    wait_until: WaitUntil = WaitUntil.DOMCONTENTLOADED
    #: Seconds to settle after load before reading the DOM.
    delay_before_return_html: float = Field(0.3, ge=0.0, le=30.0)
    #: Auto-scroll to trigger lazy-loaded content. Off by default: it is slow
    #: and only helps infinite-scroll listings.
    scan_full_page: bool = False
    scroll_delay: float = Field(0.2, ge=0.0, le=10.0)
    #: Minimum words before Crawl4AI considers a block worth keeping.
    word_count_threshold: int = 1

    # --- concurrency ------------------------------------------------------
    concurrency: int = Field(10, ge=1, le=64)
    dispatcher: DispatcherKind = DispatcherKind.MEMORY_ADAPTIVE
    #: Back off when the machine passes this % memory use.
    memory_threshold: float = Field(80.0, ge=10.0, le=99.0)
    #: Concurrent browser sessions. Each is real memory; keep it modest.
    max_sessions: int = Field(8, ge=1, le=64)
    #: Process results as they arrive rather than after the whole batch.
    stream_results: bool = True
    #: URLs popped from a domain's priority queue per round on the HTTP path.
    #:
    #: Measured, not guessed: 1 is the default because batching HTTP *loses*.
    #: A domain's queue is seeded with speculative paths (/contact, /contactus,
    #: /our-team, ...) and most of them 404. Crawled one at a time, the first
    #: real page's own links immediately outrank the remaining guesses, so they
    #: are never fetched. A batch pops several guesses before any result comes
    #: back, spending the page budget on 404s.
    #:
    #: Over 20 real law-firm domains: batch=1 gave 79 pages / 245 emails with
    #: 28 failures; batch=5 gave 40 pages / 46 emails with 60 failures - 81%
    #: fewer emails for no speed gain (0.99x). The adaptivity of the queue is
    #: the thing that makes speculative seeding work at all.
    batch_size: int = Field(1, ge=1, le=50)
    #: Round size once a domain has *demonstrated* it needs browser rendering.
    #:
    #: This is where batching pays: the cost there is a browser round-trip per
    #: page, and grouping them into one dispatched pass removes that per-page
    #: overhead. It is applied only after a page on the domain actually came
    #: back JS_REQUIRED or was rendered, never speculatively.
    browser_batch_size: int = Field(4, ge=1, le=50)

    # --- politeness -------------------------------------------------------
    #: Robots is enforced by our own Fetcher before a URL ever reaches an
    #: engine, so Crawl4AI's own check stays off to avoid double-fetching
    #: robots.txt. Turning this off here does NOT disable robots.
    respect_robots: bool = True
    request_delay: float = Field(0.35, ge=0.0, le=60.0)
    max_pages_per_domain: int = Field(12, ge=1, le=200)

    # --- caching ----------------------------------------------------------
    cache_enabled: bool = False

    @field_validator("browser_type")
    @classmethod
    def _known_browser(cls, value: str) -> str:
        value = (value or "chromium").strip().lower()
        if value not in ("chromium", "firefox", "webkit"):
            raise ValueError("browser_type must be chromium, firefox or webkit")
        return value

    @field_validator("escalate_on", mode="before")
    @classmethod
    def _split_statuses(cls, value):
        if isinstance(value, str):
            return tuple(v.strip().upper() for v in value.split(",") if v.strip())
        return value

    # -- derived -----------------------------------------------------------
    @property
    def browser_available(self) -> bool:
        """True when a browser engine could be used at all."""
        return self.engine in (CrawlEngine.CRAWL4AI, CrawlEngine.AUTO)

    @property
    def browser_only(self) -> bool:
        return self.engine is CrawlEngine.CRAWL4AI

    def should_escalate(self, status: str) -> bool:
        """Is this HTTP failure worth a second attempt in a browser?"""
        if not self._escalation_enabled:
            return False
        return status in self.escalate_on

    def should_escalate_thin(self, html: str, visible_text_length: int) -> bool:
        """True when a 200 OK carried almost no readable text.

        This is the common client-rendered case, and it is invisible to status
        codes: the fetch succeeded, the body is large, and there is nothing in
        it to extract because the content arrives via JavaScript.
        """
        if not self._escalation_enabled or self.escalate_thin_text_chars <= 0:
            return False
        return (
            len(html) >= self.escalate_thin_html_min
            and visible_text_length < self.escalate_thin_text_chars
        )

    @property
    def _escalation_enabled(self) -> bool:
        return self.escalate_to_browser and self.engine is CrawlEngine.AUTO

    def as_public_dict(self) -> dict:
        """Surfaced to the UI/API so operators can see the active engine."""
        return {
            "engine": self.engine.value,
            "headless": self.headless,
            "browser_type": self.browser_type,
            "page_timeout": self.page_timeout,
            "wait_until": self.wait_until.value,
            "concurrency": self.concurrency,
            "dispatcher": self.dispatcher.value,
            "max_sessions": self.max_sessions,
            "stream_results": self.stream_results,
            "batch_size": self.batch_size,
            "browser_batch_size": self.browser_batch_size,
            "max_pages_per_domain": self.max_pages_per_domain,
            "escalate_to_browser": self.escalate_to_browser,
            "max_browser_pages_per_run": self.max_browser_pages_per_run,
        }


@lru_cache
def get_crawl_config() -> CrawlConfig:
    return CrawlConfig()


crawl_config = get_crawl_config()


__all__ = [
    "CrawlConfig",
    "CrawlEngine",
    "DispatcherKind",
    "WaitUntil",
    "crawl_config",
    "get_crawl_config",
]
