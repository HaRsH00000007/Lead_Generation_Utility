"""The plain-HTTP engine: the behaviour this project shipped with.

Wrapping the existing :class:`Fetcher` internals behind the same interface as
the browser engine means the two are interchangeable, and that the default path
through the application is byte-for-byte what it was before Crawl4AI existed.

This engine performs the transport only. Policy - SSRF, robots, per-host rate
limiting, retries - stays in ``Fetcher``, which calls this.
"""

from __future__ import annotations

import asyncio
import logging

from ..config import Settings, settings as app_settings
from ..constants import FetchStatus
from .base import BaseWebCrawler, CrawlOptions, PageResult, PageStatus, emit
from .config import CrawlConfig, crawl_config as default_crawl_config

logger = logging.getLogger(__name__)

#: How a transport-level FetchStatus maps onto the engine-neutral status.
_STATUS_MAP: dict[FetchStatus, PageStatus] = {
    FetchStatus.OK: PageStatus.OK,
    FetchStatus.TIMEOUT: PageStatus.TIMEOUT,
    FetchStatus.BLOCKED: PageStatus.BLOCKED,
    FetchStatus.JS_REQUIRED: PageStatus.JS_REQUIRED,
    FetchStatus.NON_HTML: PageStatus.NON_HTML,
    FetchStatus.HTTP_403: PageStatus.HTTP_ERROR,
    FetchStatus.HTTP_404: PageStatus.HTTP_ERROR,
    FetchStatus.HTTP_429: PageStatus.HTTP_ERROR,
    FetchStatus.HTTP_4XX: PageStatus.HTTP_ERROR,
    FetchStatus.HTTP_5XX: PageStatus.HTTP_ERROR,
}


class HttpxWebCrawler(BaseWebCrawler):
    """Async HTTP transport. No JavaScript, ~1/100th the cost of a browser."""

    name = "httpx"
    renders_javascript = False

    def __init__(
        self,
        fetcher=None,
        *,
        settings: Settings | None = None,
        config: CrawlConfig | None = None,
    ):
        # Imported lazily: fetcher imports this module's package at runtime.
        self._fetcher = fetcher
        self.settings = settings or app_settings
        self.config = config or default_crawl_config

    def _ensure_fetcher(self):
        if self._fetcher is None:
            from ..scraper.fetcher import Fetcher

            # Escalation is off on this inner fetcher: this class *is* the HTTP
            # engine, so escalating here would put a browser behind the
            # "no browser" engine.
            self._fetcher = Fetcher(
                self.settings, crawl_config=self.config, allow_escalation=False
            )
        return self._fetcher

    async def start(self) -> None:
        await self._ensure_fetcher().start()

    async def close(self) -> None:
        if self._fetcher is not None:
            await self._fetcher.close()

    async def crawl(self, url: str, options: CrawlOptions | None = None) -> PageResult:
        fetcher = self._ensure_fetcher()
        result = await fetcher.fetch(url)
        return to_page_result(result, engine=self.name)

    async def crawl_many(
        self,
        urls: list[str],
        options: CrawlOptions | None = None,
        *,
        on_result=None,
        should_stop=None,
    ) -> list[PageResult]:
        """Fetch a batch, emitting each result the moment it lands.

        Concurrency is already bounded by the fetcher's global and per-host
        semaphores, so tasks are created freely here - they queue on those
        semaphores rather than opening unbounded connections.
        """
        if not urls:
            return []
        results: list[PageResult] = []

        async def one(url: str) -> None:
            if should_stop is not None and should_stop():
                return
            try:
                result = await self.crawl(url, options)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Never silently drop a URL from the batch: report it failed.
                logger.warning("httpx engine failed for %s: %s", url, exc)
                result = PageResult(
                    url=url, final_url=url, status=PageStatus.ENGINE_ERROR,
                    engine=self.name, error=f"{type(exc).__name__}: {exc}"[:300],
                )
            results.append(result)
            await emit(on_result, result)

        await asyncio.gather(*(one(u) for u in urls))
        return results


def to_page_result(result, *, engine: str = "httpx") -> PageResult:
    """Adapt a transport-level FetchResult to the engine-neutral PageResult."""
    return PageResult(
        url=result.url,
        final_url=result.final_url or result.url,
        status=_STATUS_MAP.get(result.status, PageStatus.ENGINE_ERROR),
        http_status=result.http_status,
        html=result.html,
        error=result.error,
        elapsed_ms=result.elapsed_ms,
        bytes_downloaded=result.bytes_downloaded,
        engine=engine,
        rendered=False,
    )


__all__ = ["HttpxWebCrawler", "to_page_result"]
