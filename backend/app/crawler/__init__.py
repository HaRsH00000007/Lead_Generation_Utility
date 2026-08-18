"""Custom asynchronous web crawler.

The engine layer. Everything above this package - discovery, the scrapers, the
profile resolver, extraction, the pipeline - talks to :class:`BaseWebCrawler`
and never imports a crawling library directly, so the engine can be swapped
without touching them.

    Fetcher  (policy: SSRF, robots, per-host limits, retries)
        |
        v
    BaseWebCrawler          <- what the rest of the app depends on
        |
        +-- HttpxWebCrawler      plain async HTTP, the default
        +-- Crawl4AIWebCrawler   real browser, renders JavaScript

Selection is configured once, in :mod:`app.crawler.config`:

* ``CRAWLER_ENGINE=httpx``    - HTTP only.
* ``CRAWLER_ENGINE=crawl4ai`` - browser for every page.
* ``CRAWLER_ENGINE=auto``     - HTTP first, browser only when HTTP comes back
  with a JavaScript shell or an interstitial. The default, and the reason a
  full run does not pay browser cost for pages that never needed it.
"""

from __future__ import annotations

import logging

from .base import BaseWebCrawler, CrawlOptions, PageResult, PageStatus
from .config import CrawlConfig, CrawlEngine, crawl_config, get_crawl_config
from .crawl4ai_engine import CRAWL4AI_AVAILABLE, Crawl4AIWebCrawler, crawl4ai_version
from .httpx_engine import HttpxWebCrawler, to_page_result

logger = logging.getLogger(__name__)


def build_browser_crawler(config: CrawlConfig | None = None) -> BaseWebCrawler | None:
    """The browser engine, or None when it is not usable here.

    Returning None rather than raising keeps a missing browser a degradation:
    the run continues over plain HTTP and says so, instead of failing.
    """
    config = config or crawl_config
    if not config.browser_available:
        return None
    crawler = Crawl4AIWebCrawler(config)
    if not crawler.available:
        logger.warning(
            "Browser engine requested (CRAWLER_ENGINE=%s) but crawl4ai is unavailable; "
            "falling back to HTTP only.", config.engine.value,
        )
        return None
    return crawler


def engine_report(config: CrawlConfig | None = None) -> dict:
    """What the crawling layer is actually able to do, for /config and logs."""
    config = config or crawl_config
    return {
        **config.as_public_dict(),
        "crawl4ai_installed": CRAWL4AI_AVAILABLE,
        "crawl4ai_version": crawl4ai_version(),
        "browser_usable": build_browser_crawler(config) is not None,
    }


__all__ = [
    "BaseWebCrawler",
    "CRAWL4AI_AVAILABLE",
    "Crawl4AIWebCrawler",
    "CrawlConfig",
    "CrawlEngine",
    "CrawlOptions",
    "HttpxWebCrawler",
    "PageResult",
    "PageStatus",
    "build_browser_crawler",
    "crawl4ai_version",
    "crawl_config",
    "engine_report",
    "get_crawl_config",
    "to_page_result",
]
