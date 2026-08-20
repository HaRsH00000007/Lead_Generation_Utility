"""Crawl4AI-backed implementation of :class:`BaseWebCrawler`.

This is the only module in the project that imports Crawl4AI. Written against
the API of crawl4ai 0.9.2, verified by introspecting the installed package:

    AsyncWebCrawler(config=BrowserConfig).arun(url, config=CrawlerRunConfig)
    AsyncWebCrawler.arun_many(urls, config=..., dispatcher=...)
    MemoryAdaptiveDispatcher / SemaphoreDispatcher
    CrawlResult(success, html, cleaned_html, links, metadata, status_code, ...)

The import is optional: if Crawl4AI or its browser binaries are absent, the
class still constructs and reports ``available = False``, so the application
runs exactly as before rather than failing at import time.

On JavaScript
-------------
``js_code`` is only ever sent when a caller explicitly asks for it. Running
arbitrary script on every page is slow and changes what the page reports, so
the default is a plain render: load, settle, read the DOM.
"""

from __future__ import annotations

import asyncio
import logging
import time

from .base import BaseWebCrawler, CrawlOptions, PageResult, PageStatus, emit
from .config import CrawlConfig, DispatcherKind, crawl_config as default_crawl_config

logger = logging.getLogger(__name__)

try:  # pragma: no cover - exercised by the availability test
    from crawl4ai import (
        AsyncWebCrawler,
        BrowserConfig,
        CacheMode,
        CrawlerRunConfig,
        MemoryAdaptiveDispatcher,
        SemaphoreDispatcher,
    )

    CRAWL4AI_AVAILABLE = True
    CRAWL4AI_IMPORT_ERROR = ""
except Exception as exc:  # pragma: no cover
    AsyncWebCrawler = BrowserConfig = CrawlerRunConfig = None  # type: ignore[assignment]
    CacheMode = MemoryAdaptiveDispatcher = SemaphoreDispatcher = None  # type: ignore[assignment]
    CRAWL4AI_AVAILABLE = False
    CRAWL4AI_IMPORT_ERROR = f"{type(exc).__name__}: {exc}"


def crawl4ai_version() -> str:
    if not CRAWL4AI_AVAILABLE:
        return ""
    try:
        from crawl4ai.__version__ import __version__

        return __version__
    except Exception:  # pragma: no cover
        return "unknown"


class Crawl4AIWebCrawler(BaseWebCrawler):
    """Browser-rendered crawling through Crawl4AI."""

    name = "crawl4ai"
    renders_javascript = True

    def __init__(self, config: CrawlConfig | None = None):
        self.config = config or default_crawl_config
        self._crawler = None
        self._start_lock = asyncio.Lock()
        self._started = False
        self.pages_rendered = 0

    # -- availability ------------------------------------------------------
    @property
    def available(self) -> bool:
        return CRAWL4AI_AVAILABLE

    # -- lifecycle ---------------------------------------------------------
    async def start(self) -> None:
        """Launch the browser. Idempotent and safe under concurrency."""
        if self._started or not self.available:
            return
        async with self._start_lock:
            if self._started:
                return
            try:
                self._crawler = AsyncWebCrawler(config=self._browser_config())
                await self._crawler.start()
                self._started = True
                logger.info(
                    "crawl4ai.started version=%s browser=%s headless=%s",
                    crawl4ai_version(), self.config.browser_type, self.config.headless,
                )
            except Exception as exc:
                # A missing browser binary must degrade, not crash the run.
                self._crawler = None
                self._started = False
                logger.warning("crawl4ai.start_failed: %s: %s", type(exc).__name__, exc)

    async def close(self) -> None:
        if self._crawler is not None:
            try:
                await self._crawler.close()
            except Exception as exc:  # pragma: no cover - shutdown noise
                logger.debug("crawl4ai.close_failed: %s", exc)
            finally:
                self._crawler = None
                self._started = False

    # -- configuration -----------------------------------------------------
    def _browser_config(self):
        kwargs = dict(
            headless=self.config.headless,
            browser_type=self.config.browser_type,
            viewport_width=self.config.viewport_width,
            viewport_height=self.config.viewport_height,
            java_script_enabled=self.config.javascript_enabled,
            text_mode=self.config.text_mode,
            light_mode=self.config.light_mode,
            enable_stealth=self.config.enable_stealth,
            verbose=False,
        )
        if self.config.user_agent:
            kwargs["user_agent"] = self.config.user_agent
        return _build(BrowserConfig, kwargs)

    def _run_config(self, options: CrawlOptions | None, *, stream: bool = False):
        options = options or CrawlOptions()
        kwargs = dict(
            page_timeout=options.merged_timeout(self.config.page_timeout),
            wait_until=options.wait_until or self.config.wait_until.value,
            delay_before_return_html=self.config.delay_before_return_html,
            word_count_threshold=self.config.word_count_threshold,
            scan_full_page=(
                self.config.scan_full_page if options.scan_full_page is None
                else options.scan_full_page
            ),
            scroll_delay=self.config.scroll_delay,
            stream=stream,
            verbose=False,
            # Our Fetcher already checked robots.txt before this URL got here;
            # letting Crawl4AI check again would fetch robots.txt twice.
            check_robots_txt=False,
            cache_mode=(CacheMode.ENABLED if self.config.cache_enabled else CacheMode.BYPASS),
        )
        if options.wait_for:
            kwargs["wait_for"] = options.wait_for
        # Only ever when explicitly requested - never blanket-executed.
        if options.js_code:
            kwargs["js_code"] = options.js_code
        if options.fast:
            # Discovery pass: we want links and metadata, not deep processing.
            kwargs["scan_full_page"] = False
            kwargs["delay_before_return_html"] = 0.0
        return _build(CrawlerRunConfig, kwargs)

    def _dispatcher(self):
        if self.config.dispatcher is DispatcherKind.SEMAPHORE:
            return _build(SemaphoreDispatcher, dict(
                semaphore_count=self.config.concurrency,
                max_session_permit=self.config.max_sessions,
            ))
        return _build(MemoryAdaptiveDispatcher, dict(
            memory_threshold_percent=self.config.memory_threshold,
            check_interval=1.0,
            max_session_permit=self.config.max_sessions,
        ))

    # -- crawling ----------------------------------------------------------
    async def crawl(self, url: str, options: CrawlOptions | None = None) -> PageResult:
        started = time.perf_counter()
        if not self.available:
            return PageResult(url=url, final_url=url, status=PageStatus.UNAVAILABLE,
                              engine=self.name,
                              error=CRAWL4AI_IMPORT_ERROR or "crawl4ai is not installed")
        await self.start()
        if self._crawler is None:
            return PageResult(url=url, final_url=url, status=PageStatus.UNAVAILABLE,
                              engine=self.name, error="browser could not be launched")

        try:
            raw = await self._crawler.arun(url=url, config=self._run_config(options))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("crawl4ai.arun_failed url=%s: %s", url, exc)
            return PageResult(url=url, final_url=url, status=PageStatus.ENGINE_ERROR,
                              engine=self.name, error=f"{type(exc).__name__}: {exc}"[:300],
                              elapsed_ms=_ms(started))

        result = self._to_page_result(url, _unwrap(raw))
        result.elapsed_ms = _ms(started)
        if result.ok:
            self.pages_rendered += 1
        return result

    async def crawl_many(
        self,
        urls: list[str],
        options: CrawlOptions | None = None,
        *,
        on_result=None,
        should_stop=None,
    ) -> list[PageResult]:
        """Crawl a batch through ``arun_many`` with a bounded dispatcher.

        Streams by default: each page is handed to ``on_result`` the moment it
        finishes, instead of the caller waiting for the slowest URL in the set.
        """
        if not urls:
            return []
        if not self.available:
            return [PageResult(url=u, final_url=u, status=PageStatus.UNAVAILABLE,
                               engine=self.name, error="crawl4ai is not installed")
                    for u in urls]
        await self.start()
        if self._crawler is None:
            return [PageResult(url=u, final_url=u, status=PageStatus.UNAVAILABLE,
                               engine=self.name, error="browser could not be launched")
                    for u in urls]

        stream = self.config.stream_results
        started = time.perf_counter()
        results: list[PageResult] = []

        try:
            outcome = await self._crawler.arun_many(
                urls=list(urls),
                config=self._run_config(options, stream=stream),
                dispatcher=self._dispatcher(),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("crawl4ai.arun_many_failed (%d urls): %s", len(urls), exc)
            return [PageResult(url=u, final_url=u, status=PageStatus.ENGINE_ERROR,
                               engine=self.name, error=f"{type(exc).__name__}: {exc}"[:300])
                    for u in urls]

        async def handle(raw) -> None:
            result = self._to_page_result(getattr(raw, "url", ""), _unwrap(raw))
            result.elapsed_ms = _ms(started)
            if result.ok:
                self.pages_rendered += 1
            results.append(result)
            await emit(on_result, result)

        if stream and hasattr(outcome, "__aiter__"):
            async for raw in outcome:
                if should_stop is not None and should_stop():
                    break
                await handle(raw)
        else:
            for raw in list(outcome or []):
                if should_stop is not None and should_stop():
                    break
                await handle(raw)

        return results

    # -- translation -------------------------------------------------------
    def _to_page_result(self, requested_url: str, raw) -> PageResult:
        """Map a Crawl4AI CrawlResult onto our engine-neutral PageResult."""
        if raw is None:
            return PageResult(url=requested_url, final_url=requested_url,
                              status=PageStatus.ENGINE_ERROR, engine=self.name,
                              error="empty result")

        url = getattr(raw, "url", "") or requested_url
        http_status = getattr(raw, "status_code", None)
        success = bool(getattr(raw, "success", False))
        error = str(getattr(raw, "error_message", "") or "")[:300]

        # Prefer the rendered DOM; cleaned_html is Crawl4AI's stripped variant
        # and loses the mailto/attribute surfaces our extractor reads.
        html = getattr(raw, "html", "") or getattr(raw, "cleaned_html", "") or ""

        if not success:
            status = PageStatus.HTTP_ERROR if http_status and http_status >= 400 \
                else (PageStatus.TIMEOUT if "timeout" in error.lower() else PageStatus.ENGINE_ERROR)
            return PageResult(url=requested_url, final_url=url, status=status,
                              http_status=http_status, html=html, error=error,
                              engine=self.name, rendered=True)

        metadata = _as_dict(getattr(raw, "metadata", None))
        result = PageResult(
            url=requested_url,
            final_url=getattr(raw, "redirected_url", "") or url,
            status=PageStatus.OK if html else PageStatus.NON_HTML,
            http_status=http_status,
            html=html,
            markdown=_markdown(raw),
            title=str(metadata.get("title", "") or "")[:300],
            canonical_url=str(metadata.get("canonical", "") or ""),
            links=_links(getattr(raw, "links", None)),
            metadata=metadata,
            bytes_downloaded=len(html.encode("utf-8", "ignore")),
            engine=self.name,
            rendered=True,
            error=error,
        )
        return result


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _build(cls, kwargs: dict):
    """Construct a Crawl4AI config, dropping keys this version does not accept.

    Crawl4AI's config classes carry 40-100 parameters and they move between
    releases. Filtering by the real signature means a renamed or removed
    parameter degrades to a default instead of raising TypeError at runtime.
    """
    import inspect

    try:
        accepted = set(inspect.signature(cls.__init__).parameters)
    except (TypeError, ValueError):  # pragma: no cover
        accepted = set(kwargs)
    unknown = [k for k in kwargs if k not in accepted]
    if unknown:
        logger.debug("%s: ignoring unsupported options %s", cls.__name__, unknown)
    return cls(**{k: v for k, v in kwargs.items() if k in accepted})


def _unwrap(raw):
    """arun() returns a container that may wrap a single CrawlResult."""
    if raw is None:
        return None
    if hasattr(raw, "success") or hasattr(raw, "html"):
        return raw
    try:
        items = list(raw)
    except TypeError:
        return raw
    return items[0] if items else None


def _markdown(raw) -> str:
    value = getattr(raw, "markdown", None)
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    for attribute in ("raw_markdown", "fit_markdown", "markdown_with_citations"):
        text = getattr(value, attribute, None)
        if isinstance(text, str) and text:
            return text
    return str(value)


def _as_dict(value) -> dict:
    if isinstance(value, dict):
        return value
    if value is None:
        return {}
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        try:
            return dump()
        except Exception:  # pragma: no cover
            return {}
    return {}


def _links(value) -> dict[str, list[dict]]:
    """Normalise Crawl4AI's links payload to {"internal": [...], "external": [...]}."""
    data = value if isinstance(value, dict) else _as_dict(value)
    out: dict[str, list[dict]] = {"internal": [], "external": []}
    for bucket in ("internal", "external"):
        for entry in data.get(bucket, []) or []:
            if isinstance(entry, str):
                out[bucket].append({"href": entry, "text": ""})
            elif isinstance(entry, dict):
                href = entry.get("href") or entry.get("url") or ""
                if href:
                    out[bucket].append({
                        "href": href,
                        "text": str(entry.get("text") or entry.get("title") or "")[:200],
                    })
    return out


def _ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


__all__ = ["CRAWL4AI_AVAILABLE", "Crawl4AIWebCrawler", "crawl4ai_version"]
