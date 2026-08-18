"""The crawler abstraction the rest of the application talks to.

Nothing outside ``app/crawler/`` imports Crawl4AI. Every stage of the pipeline
asks a :class:`BaseWebCrawler` for a page and gets a :class:`PageResult` back,
so the engine underneath can be swapped without touching discovery, the
scrapers, the profile resolver, extraction or the pipeline.

What this abstraction deliberately does *not* own
-------------------------------------------------
Policy. The SSRF guard, robots.txt, per-host rate limiting and retry/backoff
live in :class:`app.scraper.fetcher.Fetcher`, which runs them *before* handing
a URL to an engine. An engine receives only URLs that have already been cleared,
and can never opt out of those checks by construction.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum


class PageStatus(str, Enum):
    """Engine-neutral outcome of one page fetch."""

    OK = "OK"
    TIMEOUT = "TIMEOUT"
    HTTP_ERROR = "HTTP_ERROR"
    BLOCKED = "BLOCKED"
    JS_REQUIRED = "JS_REQUIRED"
    NON_HTML = "NON_HTML"
    ENGINE_ERROR = "ENGINE_ERROR"
    UNAVAILABLE = "UNAVAILABLE"      # engine not installed/usable


@dataclass(slots=True)
class CrawlOptions:
    """Per-request overrides. All optional; the engine falls back to config.

    ``wait_for``, ``js_code`` and ``scan_full_page`` are the browser-only
    knobs. They are ignored by the HTTP engine rather than being an error, so
    a caller can ask for them without first checking which engine is active.
    """

    #: CSS selector or JS predicate to wait for before reading the DOM.
    wait_for: str = ""
    #: JavaScript to run after load. Only set this when a page genuinely needs
    #: it - see the class docstring on Crawl4AIWebCrawler.
    js_code: str | list[str] | None = None
    #: Auto-scroll the page to trigger lazy-loaded content.
    scan_full_page: bool | None = None
    #: Milliseconds. None = engine default.
    page_timeout: int | None = None
    wait_until: str = ""
    #: Ask the engine for a cheap pass: links and metadata, no deep processing.
    fast: bool = False
    #: Hint that this page is worth the browser even if HTTP might work.
    prefer_browser: bool = False

    def merged_timeout(self, default_ms: int) -> int:
        return self.page_timeout if self.page_timeout is not None else default_ms


@dataclass(slots=True)
class PageResult:
    """One fetched page, in a shape both engines can produce.

    ``html`` is always the *rendered* DOM when a browser engine produced it,
    and the raw response body otherwise.
    """

    url: str
    final_url: str = ""
    status: PageStatus = PageStatus.ENGINE_ERROR
    http_status: int | None = None
    html: str = ""
    markdown: str = ""
    text: str = ""
    title: str = ""
    canonical_url: str = ""
    #: {"internal": [...], "external": [...]} of {"href","text"} dicts.
    links: dict[str, list[dict]] = field(default_factory=dict)
    metadata: dict = field(default_factory=dict)
    error: str = ""
    elapsed_ms: int = 0
    bytes_downloaded: int = 0
    engine: str = ""
    #: True when a real browser rendered this page.
    rendered: bool = False

    @property
    def ok(self) -> bool:
        return self.status is PageStatus.OK and bool(self.html)

    def external_domains(self) -> list[str]:
        from ..scraper.validators import registrable_domain

        seen: list[str] = []
        for entry in self.links.get("external", []):
            domain = registrable_domain(entry.get("href", ""))
            if domain and domain not in seen:
                seen.append(domain)
        return seen


class BaseWebCrawler(ABC):
    """Fetch pages. Implementations must never raise from ``crawl``."""

    #: Short identifier recorded on every PageResult.
    name: str = "base"
    #: True when this engine executes JavaScript.
    renders_javascript: bool = False

    @abstractmethod
    async def crawl(self, url: str, options: CrawlOptions | None = None) -> PageResult:
        """Fetch one page. Returns a PageResult; never raises."""

    @abstractmethod
    async def crawl_many(
        self,
        urls: list[str],
        options: CrawlOptions | None = None,
        *,
        on_result=None,
        should_stop=None,
    ) -> list[PageResult]:
        """Fetch many pages with bounded concurrency.

        ``on_result(PageResult)`` is invoked as each page completes, so callers
        can update progress live rather than waiting for the whole batch. It
        may be a coroutine function.
        """

    async def start(self) -> None:
        """Acquire engine resources. Safe to call more than once."""

    async def close(self) -> None:
        """Release engine resources. Safe to call more than once."""

    async def __aenter__(self) -> "BaseWebCrawler":
        await self.start()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.close()

    @property
    def available(self) -> bool:
        """False when the engine cannot run here (missing dependency)."""
        return True


async def emit(callback, result: PageResult) -> None:
    """Invoke a result callback that may or may not be a coroutine function."""
    if callback is None:
        return
    import asyncio

    outcome = callback(result)
    if asyncio.iscoroutine(outcome):
        await outcome


__all__ = [
    "BaseWebCrawler",
    "CrawlOptions",
    "PageResult",
    "PageStatus",
    "emit",
]
