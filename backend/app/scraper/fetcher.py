"""Async HTTP fetching with politeness, safety limits and failure typing.

Design notes
------------
* One shared ``httpx.AsyncClient`` per fetcher instance gives us connection
  pooling and keep-alive.
* A global semaphore bounds total in-flight requests; a per-host semaphore plus
  a small per-host delay stops us hammering a single site.
* Responses stream so we can abort as soon as they exceed the size cap instead
  of buffering a 200 MB file.
* robots.txt is fetched once per host and cached. A site that disallows us is
  recorded as ROBOTS_BLOCKED and skipped - never worked around.
* Every failure is classified, never raised into the job. One dead site must
  not stop a run.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import ssl
import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field
from urllib.parse import urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import httpx

from ..config import Settings, settings as default_settings
from ..constants import FetchStatus
from ..crawler.config import BrowserLane
from .validators import UrlValidationError, validate_url_async

logger = logging.getLogger(__name__)

# The stage currently asking for pages. A ContextVar rather than an attribute
# on the Fetcher because stages run concurrently inside one Fetcher: a plain
# attribute set by profile resolution would leak into a company crawl running
# beside it. Tasks spawned inside a stage inherit the value automatically.
_BROWSER_LANE: contextvars.ContextVar[str] = contextvars.ContextVar(
    "browser_lane", default=BrowserLane.DEFAULT.value
)


@contextmanager
def browser_lane(lane: BrowserLane):
    """Charge browser pages fetched in this block to ``lane``'s budget."""
    token = _BROWSER_LANE.set(lane.value if isinstance(lane, BrowserLane) else str(lane))
    try:
        yield
    finally:
        _BROWSER_LANE.reset(token)


def current_browser_lane() -> str:
    return _BROWSER_LANE.get()

HTML_CONTENT_TYPES = ("text/html", "application/xhtml+xml", "text/plain", "application/xml", "text/xml")

# Text that indicates an anti-bot interstitial rather than real content. We use
# this only to report the situation honestly - never to work around it.
#
# Strong signals are unambiguous interstitial copy.
STRONG_BLOCK_SIGNATURES = (
    "unusual traffic from your computer network",
    "our systems have detected unusual traffic",
    "to continue, please type the characters",
    "enable javascript and cookies to continue",
    "checking your browser before accessing",
    "verify you are human",
    "verifying you are human",
    "please verify you are a human",
    "attention required! | cloudflare",
    "you have been blocked",
    "ddos protection by",
    "security check to access",
    "incapsula incident id",
    "px-captcha",
)

# Weak signals appear in ordinary page copy too (a Wikipedia article about
# CAPTCHAs, a site's "access denied" help page). They only mean "blocked" when
# the page has almost no other content, i.e. it really is an interstitial.
WEAK_BLOCK_SIGNATURES = (
    "captcha",
    "recaptcha",
    "hcaptcha",
    "access denied",
    "request blocked",
    "are you a robot",
    "bot detection",
    "perimeterx",
)
WEAK_BLOCK_MAX_TEXT = 1500

JS_REQUIRED_SIGNATURES = (
    "you need to enable javascript to run this app",
    "please enable javascript",
    "javascript is required",
    "this site requires javascript",
    "<noscript>you need to enable javascript",
)


@dataclass(slots=True)
class FetchResult:
    """Outcome of one HTTP fetch. Never raises - inspect ``status``."""

    url: str                       # URL we asked for
    final_url: str                 # after redirects
    status: FetchStatus
    http_status: int | None = None
    html: str = ""
    content_type: str = ""
    elapsed_ms: int = 0
    error: str = ""
    bytes_downloaded: int = 0
    from_robots_cache: bool = False
    #: Visible-text length of ``html``. -1 = not computed yet; use
    #: :meth:`visible_text_len` so each body is stripped at most once.
    text_len: int = -1

    @property
    def ok(self) -> bool:
        return self.status is FetchStatus.OK and bool(self.html)

    def visible_text_len(self) -> int:
        if self.text_len < 0:
            self.text_len = len(_rough_text(self.html))
        return self.text_len


@dataclass
class FetchStats:
    attempted: int = 0
    succeeded: int = 0
    failed: int = 0
    browser_pages: int = 0
    bytes_downloaded: int = 0
    by_status: dict[str, int] = field(default_factory=lambda: defaultdict(int))

    def record(self, result: FetchResult) -> None:
        self.attempted += 1
        self.bytes_downloaded += result.bytes_downloaded
        self.by_status[result.status.value] += 1
        if result.ok:
            self.succeeded += 1
        else:
            self.failed += 1

    def as_dict(self) -> dict:
        return {
            "attempted": self.attempted,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "browser_pages": self.browser_pages,
            "bytes_downloaded": self.bytes_downloaded,
            "by_status": dict(self.by_status),
        }


#: Engine-neutral page status -> our typed transport status. Defined lazily
#: inside a function-free dict so importing this module never imports crawl4ai.
_PAGE_STATUS_TO_FETCH = {
    "OK": FetchStatus.OK,
    "TIMEOUT": FetchStatus.TIMEOUT,
    "HTTP_ERROR": FetchStatus.HTTP_4XX,
    "BLOCKED": FetchStatus.BLOCKED,
    "JS_REQUIRED": FetchStatus.JS_REQUIRED,
    "NON_HTML": FetchStatus.NON_HTML,
    "ENGINE_ERROR": FetchStatus.UNKNOWN,
    "UNAVAILABLE": FetchStatus.JS_REQUIRED,
}


class Fetcher:
    """Bounded-concurrency HTTP client used by every stage of the pipeline.

    This class owns *policy*, and it runs that policy before any engine sees a
    URL: the SSRF guard, robots.txt, per-host concurrency and delay, and
    retry/backoff. Engines underneath it (plain HTTP, or a real browser via
    Crawl4AI) only ever receive URLs that have already been cleared, so no
    engine can opt out of those checks by construction.

    When the configured engine allows it, a page that plain HTTP could not read
    - a JavaScript shell, an interstitial - is retried once through the browser
    engine. That escalation is bounded per run and recorded in ``stats``.
    """

    def __init__(
        self,
        config: Settings | None = None,
        client: httpx.AsyncClient | None = None,
        *,
        crawl_config=None,
        browser=None,
        allow_escalation: bool = True,
    ):
        from ..crawler.config import crawl_config as default_crawl_config

        self.settings = config or default_settings
        self.crawl_config = crawl_config or default_crawl_config
        self._client = client
        self._owns_client = client is None
        self._global_sem = asyncio.Semaphore(self.settings.crawl_concurrency)
        self._host_sems: dict[str, asyncio.Semaphore] = {}
        self._host_last_hit: dict[str, float] = {}
        self._robots: dict[str, RobotFileParser | None] = {}
        self._robots_locks: dict[str, asyncio.Lock] = {}
        self._lock = asyncio.Lock()
        self.stats = FetchStats()

        # Browser engine. Built lazily on first need so an HTTP-only run never
        # launches a browser, and never pays for importing one.
        self._browser = browser
        self._browser_built = browser is not None
        self._browser_lock = asyncio.Lock()
        self._allow_escalation = allow_escalation
        self._browser_pages = 0
        #: Browser pages spent per stage, so one stage cannot quietly consume
        #: another's allowance and so a run can report where the budget went.
        self._browser_pages_by_lane: Counter[str] = Counter()

    # -- lifecycle ---------------------------------------------------------
    async def __aenter__(self) -> "Fetcher":
        await self.start()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.close()

    async def start(self) -> None:
        if self._client is None:
            limits = httpx.Limits(
                max_connections=self.settings.crawl_concurrency * 2,
                max_keepalive_connections=self.settings.crawl_concurrency,
            )
            self._client = httpx.AsyncClient(
                headers=self._default_headers(),
                # The connect phase gets its own, shorter budget: a host that
                # cannot open a socket in connect_timeout never will.
                timeout=httpx.Timeout(
                    connect=self.settings.connect_timeout,
                    read=self.settings.request_timeout,
                    write=self.settings.request_timeout,
                    pool=self.settings.request_timeout,
                ),
                follow_redirects=self.settings.follow_redirects,
                max_redirects=self.settings.max_redirects,
                limits=limits,
                verify=True,
            )
            self._owns_client = True

    async def close(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None
        if self._browser is not None:
            await self._browser.close()
            self._browser = None
            self._browser_built = False

    def _default_headers(self) -> dict[str, str]:
        # An honest, identifiable UA. We do not impersonate a browser to evade
        # bot detection; sites that refuse this UA are simply recorded BLOCKED.
        return {
            "User-Agent": self.settings.user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip, deflate",
            "Connection": "keep-alive",
        }

    # -- public API --------------------------------------------------------
    async def fetch(self, url: str, *, check_robots: bool | None = None) -> FetchResult:
        """Fetch one URL. Always returns a FetchResult; never raises."""
        started = time.perf_counter()

        blocked, target = await self._apply_policy(url, check_robots, started)
        if blocked is not None:
            self.stats.record(blocked)
            return blocked

        if self.crawl_config.browser_only:
            result = await self._fetch_via_browser(url, target, started)
        else:
            result = await self._fetch_with_retries(target, started)
            if self._wants_browser(result):
                result = await self._escalate(url, target, result, started)

        self.stats.record(result)
        return result

    async def fetch_batch(
        self,
        urls: list[str],
        *,
        check_robots: bool | None = None,
        on_result=None,
    ) -> list[FetchResult]:
        """Fetch several URLs together, grouping any browser work into one pass.

        Results come back in the order the URLs were given, so a caller that
        popped them in priority order keeps that order.

        The win over calling :meth:`fetch` N times is the second phase: pages
        that plain HTTP could not read are collected and rendered in a *single*
        dispatched browser batch, rather than one browser round-trip each. On a
        domain where nothing needs rendering this costs exactly what the
        per-page path costs.

        Policy is unchanged and still per URL: every URL goes through the SSRF
        guard and robots before any engine sees it, so batching cannot widen
        what we are allowed to fetch.
        """
        if not urls:
            return []

        started = time.perf_counter()
        results: list[FetchResult | None] = [None] * len(urls)
        targets: list[str] = [""] * len(urls)

        # --- phase 1: policy + HTTP, concurrently -------------------------
        async def http_pass(index: int, url: str) -> None:
            blocked, target = await self._apply_policy(url, check_robots, started)
            targets[index] = target
            if blocked is not None:
                results[index] = blocked
                return
            if self.crawl_config.browser_only:
                results[index] = None            # phase 2 handles it
                return
            results[index] = await self._fetch_with_retries(target, started)

        await asyncio.gather(*(http_pass(i, u) for i, u in enumerate(urls)))

        # --- phase 2: one browser pass for everything that needs it -------
        pending = [
            index for index, result in enumerate(results)
            if targets[index] and (
                result is None or (result.status is not FetchStatus.SSRF_BLOCKED
                                   and result.status is not FetchStatus.ROBOTS_BLOCKED
                                   and self._wants_browser(result))
            )
        ]
        if pending:
            await self._render_batch(urls, targets, results, pending, started)

        final: list[FetchResult] = []
        for index, result in enumerate(results):
            if result is None:
                result = FetchResult(
                    url=urls[index], final_url=targets[index] or urls[index],
                    status=FetchStatus.JS_REQUIRED,
                    error="Browser engine unavailable.",
                )
            self.stats.record(result)
            final.append(result)
            if on_result is not None:
                outcome = on_result(result)
                if asyncio.iscoroutine(outcome):
                    await outcome
        return final

    async def _render_batch(
        self,
        urls: list[str],
        targets: list[str],
        results: list,
        pending: list[int],
        started: float,
    ) -> None:
        """Render several pages in one dispatched browser batch, in place.

        Every URL in a batch belongs to the same company domain (the caller is
        crawling one domain at a time), so a shared browser context cannot leak
        cookies or session state between unrelated companies.
        """
        if not self._allow_escalation:
            return
        engine = await self._browser_engine()
        if engine is None:
            return

        lane = current_browser_lane()
        allowed: list[int] = []
        for index in pending:
            if not self._browser_budget_left(len(allowed), lane=lane):
                break
            allowed.append(index)
        if not allowed:
            return
        if len(allowed) < len(pending):
            logger.info(
                "fetch.escalation_budget_spent lane=%s rendered=%d skipped=%d",
                lane, len(allowed), len(pending) - len(allowed),
            )

        from ..crawler.base import CrawlOptions, PageStatus

        batch_urls = [targets[i] for i in allowed]
        self._claim_browser_pages(len(batch_urls), lane)
        pages = await engine.crawl_many(batch_urls, CrawlOptions())
        by_url = {}
        for page in pages:
            for key in (page.url, page.final_url):
                if key:
                    by_url.setdefault(key, page)

        for index in allowed:
            page = by_url.get(targets[index])
            if page is None:
                continue
            rendered = self._page_to_fetch_result(urls[index], targets[index], page, started)
            http_result = results[index]
            if http_result is None:
                results[index] = rendered
                continue
            if not rendered.ok:
                continue
            # Same rule as the single-page path: keep the render only when it
            # actually carries more readable text.
            if rendered.visible_text_len() > http_result.visible_text_len():
                results[index] = rendered

    def _wants_browser(self, result: FetchResult) -> bool:
        """Would this HTTP result be worth a second attempt in a browser?"""
        if self.crawl_config.should_escalate(result.status.value):
            return True
        return bool(result.ok) and self.crawl_config.should_escalate_thin(
            result.html, result.visible_text_len()
        )

    async def _apply_policy(
        self, url: str, check_robots: bool | None, started: float
    ) -> tuple[FetchResult | None, str]:
        """Run the SSRF guard and robots. Returns (blocking_result, target_url).

        This is the gate every engine sits behind. It runs before any transport
        and is shared by the single-page and batch paths, so neither can drift
        from the other.
        """
        respect_robots = self.settings.respect_robots if check_robots is None else check_robots

        try:
            # Async DNS: resolution goes through the event loop's resolver
            # (cached per host) so a slow lookup never stalls other fetches.
            validated = await validate_url_async(
                url,
                allow_private=self.settings.allow_private_networks,
                resolve_dns=True,
                dns_cache_ttl=self.settings.dns_cache_ttl_seconds,
            )
        except UrlValidationError as exc:
            return FetchResult(
                url=url, final_url=url, status=FetchStatus.SSRF_BLOCKED, error=str(exc)
            ), ""

        target = validated.url
        if respect_robots and not await self.robots_allows(target):
            return FetchResult(
                url=url,
                final_url=target,
                status=FetchStatus.ROBOTS_BLOCKED,
                error="Disallowed by robots.txt",
                elapsed_ms=int((time.perf_counter() - started) * 1000),
            ), target
        return None, target

    # -- browser engine ----------------------------------------------------
    async def _browser_engine(self):
        """The browser crawler, built once. None when unavailable."""
        if self._browser_built:
            return self._browser
        async with self._browser_lock:
            if self._browser_built:
                return self._browser
            from ..crawler import build_browser_crawler

            self._browser = build_browser_crawler(self.crawl_config)
            self._browser_built = True
        return self._browser

    def _browser_budget_left(self, already_claimed: int = 0, lane: str | None = None) -> bool:
        """Is there budget for one more browser page in this stage?

        Both limits apply: the stage's own allowance and the run-wide ceiling.
        Whichever runs out first stops the escalation, and the page is returned
        with its honest HTTP status rather than being retried forever.
        """
        if (self._browser_pages + already_claimed) >= self.crawl_config.max_browser_pages_per_run:
            return False
        lane = lane or current_browser_lane()
        spent = self._browser_pages_by_lane.get(lane, 0) + already_claimed
        return spent < self.crawl_config.browser_pages_for(lane)

    def _claim_browser_pages(self, count: int, lane: str) -> None:
        self._browser_pages += count
        self._browser_pages_by_lane[lane] += count

    async def _escalate(
        self, url: str, target: str, http_result: FetchResult, started: float
    ) -> FetchResult:
        """Retry one page in a browser after HTTP came back unusable.

        The HTTP result is kept when the browser cannot do better, so a page
        that fails both ways is still reported with its original, honest
        status rather than a vaguer engine error.
        """
        lane = current_browser_lane()
        if not self._allow_escalation or not self._browser_budget_left(lane=lane):
            if self._allow_escalation:
                logger.debug(
                    "fetch.escalation_budget_spent lane=%s url=%s status=%s",
                    lane, target, http_result.status.value,
                )
            return http_result

        rendered = await self._fetch_via_browser(url, target, started)
        if not rendered.ok:
            # The browser could not read it either. Worth saying so: silence
            # here is indistinguishable from "we never tried", which is what
            # made the profile-resolution bottleneck so hard to see.
            logger.info(
                "fetch.escalation_failed lane=%s url=%s http=%s browser=%s",
                lane, target, http_result.status.value, rendered.status.value,
            )
            return http_result

        # Keep the rendered page only when it actually carries more readable
        # text. A browser that "succeeds" but returns the same empty shell has
        # bought nothing, and the original status (JS_REQUIRED, BLOCKED) is the
        # more honest thing to report than a 200 with no content in it.
        if rendered.visible_text_len() <= http_result.visible_text_len():
            logger.info(
                "fetch.escalation_added_nothing url=%s status=%s",
                target, http_result.status.value,
            )
            return http_result

        logger.info(
            "fetch.escalated url=%s http=%s -> browser OK",
            target, http_result.status.value,
        )
        return rendered

    async def _fetch_via_browser(self, url: str, target: str, started: float) -> FetchResult:
        """Fetch through the browser engine and adapt the result.

        Robots and the SSRF guard have already run in :meth:`fetch`; this is
        transport only.
        """
        engine = await self._browser_engine()
        if engine is None:
            return FetchResult(
                url=url, final_url=target, status=FetchStatus.JS_REQUIRED,
                error="Browser engine unavailable.",
                elapsed_ms=int((time.perf_counter() - started) * 1000),
            )

        from ..crawler.base import CrawlOptions

        self._claim_browser_pages(1, current_browser_lane())
        page = await engine.crawl(target, CrawlOptions())
        return self._page_to_fetch_result(url, target, page, started)

    def _page_to_fetch_result(self, url: str, target: str, page, started: float) -> FetchResult:
        """Adapt an engine-neutral PageResult back to our typed FetchResult."""
        from ..crawler.base import PageStatus

        elapsed = page.elapsed_ms or int((time.perf_counter() - started) * 1000)
        if page.status is PageStatus.OK and page.html:
            return FetchResult(
                url=url,
                final_url=page.final_url or target,
                status=FetchStatus.OK,
                http_status=page.http_status,
                html=page.html,
                content_type="text/html",
                elapsed_ms=elapsed,
                bytes_downloaded=page.bytes_downloaded,
            )
        return FetchResult(
            url=url,
            final_url=page.final_url or target,
            status=_PAGE_STATUS_TO_FETCH.get(page.status.value, FetchStatus.UNKNOWN),
            http_status=page.http_status,
            html=page.html,
            error=page.error,
            elapsed_ms=elapsed,
        )

    @property
    def browser_pages(self) -> int:
        """How many pages this run rendered in a browser."""
        return self._browser_pages

    @property
    def browser_pages_by_lane(self) -> dict[str, int]:
        """Browser pages rendered per stage: where the budget actually went."""
        return dict(self._browser_pages_by_lane)

    async def fetch_many(self, urls: list[str], *, check_robots: bool | None = None) -> list[FetchResult]:
        tasks = [self.fetch(u, check_robots=check_robots) for u in urls]
        return list(await asyncio.gather(*tasks))

    # -- internals ---------------------------------------------------------
    async def _fetch_with_retries(self, url: str, started: float) -> FetchResult:
        attempts = max(1, self.settings.max_retries + 1)
        # Timeouts get a smaller allowance: each timed-out attempt has already
        # held a concurrency slot for the full read timeout, and rarely
        # recovers after a backoff measured in seconds.
        timeout_attempts = max(1, self.settings.max_timeout_retries + 1)
        last: FetchResult | None = None
        for attempt in range(attempts):
            last = await self._fetch_once(url, started)
            if last.status is FetchStatus.OK or not _is_transient(last.status):
                return last
            allowed = timeout_attempts if last.status is FetchStatus.TIMEOUT else attempts
            if attempt + 1 >= allowed:
                return last
            delay = self.settings.retry_backoff_seconds * (2**attempt)
            if last.status is FetchStatus.HTTP_429:
                delay = max(delay, 3.0)
            await asyncio.sleep(delay)
        return last  # type: ignore[return-value]

    async def _fetch_once(self, url: str, started: float) -> FetchResult:
        assert self._client is not None, "Fetcher.start() was not awaited"
        host = urlsplit(url).netloc.lower()

        # Acquisition order is host -> delay -> global everywhere, so the two
        # semaphores cannot deadlock and a host-politeness sleep never parks a
        # run-wide concurrency slot.
        host_sem = await self._host_semaphore(host)
        async with host_sem:
            await self._respect_host_delay(host)
            async with self._global_sem:
                try:
                    return await self._stream(url, started)
                except httpx.TooManyRedirects as exc:
                    return self._fail(url, FetchStatus.TOO_MANY_REDIRECTS, exc, started)
                except httpx.ConnectTimeout as exc:
                    return self._fail(url, FetchStatus.TIMEOUT, exc, started)
                except httpx.ReadTimeout as exc:
                    return self._fail(url, FetchStatus.TIMEOUT, exc, started)
                except httpx.TimeoutException as exc:
                    return self._fail(url, FetchStatus.TIMEOUT, exc, started)
                except httpx.ConnectError as exc:
                    # httpx wraps both DNS and TLS problems in ConnectError, so
                    # the message is the only discriminator available.
                    message = str(exc)
                    if _looks_like_tls(message):
                        status = FetchStatus.TLS_ERROR
                    elif _looks_like_dns(message):
                        status = FetchStatus.DNS_ERROR
                    else:
                        status = FetchStatus.CONNECTION_ERROR
                    return self._fail(url, status, exc, started)
                except ssl.SSLError as exc:
                    return self._fail(url, FetchStatus.TLS_ERROR, exc, started)
                except (httpx.ProtocolError, httpx.RemoteProtocolError) as exc:
                    return self._fail(url, FetchStatus.CONNECTION_ERROR, exc, started)
                except httpx.HTTPError as exc:
                    return self._fail(url, FetchStatus.UNKNOWN, exc, started)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # pragma: no cover - defensive
                    logger.warning("Unexpected fetch error for %s: %s", url, exc)
                    return self._fail(url, FetchStatus.UNKNOWN, exc, started)

    async def _stream(self, url: str, started: float) -> FetchResult:
        assert self._client is not None
        max_bytes = self.settings.max_response_size
        async with self._client.stream("GET", url) as response:
            final_url = str(response.url)
            content_type = (response.headers.get("content-type") or "").lower()
            http_status = response.status_code

            if http_status >= 400:
                await response.aclose()
                return FetchResult(
                    url=url,
                    final_url=final_url,
                    status=_http_status_to_failure(http_status),
                    http_status=http_status,
                    content_type=content_type,
                    elapsed_ms=_ms(started),
                    error=f"HTTP {http_status}",
                )

            if content_type and not any(ct in content_type for ct in HTML_CONTENT_TYPES):
                await response.aclose()
                return FetchResult(
                    url=url,
                    final_url=final_url,
                    status=FetchStatus.NON_HTML,
                    http_status=http_status,
                    content_type=content_type,
                    elapsed_ms=_ms(started),
                    error=f"Unsupported content type: {content_type}",
                )

            declared = response.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                await response.aclose()
                return FetchResult(
                    url=url,
                    final_url=final_url,
                    status=FetchStatus.CONTENT_TOO_LARGE,
                    http_status=http_status,
                    content_type=content_type,
                    elapsed_ms=_ms(started),
                    error=f"Content-Length {declared} exceeds {max_bytes}",
                )

            chunks: list[bytes] = []
            total = 0
            too_large = False
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    too_large = True
                    break
                chunks.append(chunk)

            if too_large:
                return FetchResult(
                    url=url,
                    final_url=final_url,
                    status=FetchStatus.CONTENT_TOO_LARGE,
                    http_status=http_status,
                    content_type=content_type,
                    elapsed_ms=_ms(started),
                    bytes_downloaded=total,
                    error=f"Response exceeded {max_bytes} bytes",
                )

            body = b"".join(chunks)
            encoding = response.encoding or "utf-8"
            try:
                html = body.decode(encoding, errors="replace")
            except (LookupError, UnicodeDecodeError):
                html = body.decode("utf-8", errors="replace")

            # Visible text is stripped once here; classification, thin-page
            # escalation and render comparison all reuse the same length.
            text_len = len(_rough_text(html))
            status = classify_body(html, text_len=text_len)
            return FetchResult(
                url=url,
                final_url=final_url,
                status=status,
                http_status=http_status,
                html=html if status is FetchStatus.OK else html,
                content_type=content_type,
                elapsed_ms=_ms(started),
                bytes_downloaded=total,
                error="" if status is FetchStatus.OK else status.value,
                text_len=text_len,
            )

    def _fail(self, url: str, status: FetchStatus, exc: Exception, started: float) -> FetchResult:
        return FetchResult(
            url=url,
            final_url=url,
            status=status,
            elapsed_ms=_ms(started),
            error=f"{type(exc).__name__}: {exc}"[:500],
        )

    async def _host_semaphore(self, host: str) -> asyncio.Semaphore:
        async with self._lock:
            sem = self._host_sems.get(host)
            if sem is None:
                sem = asyncio.Semaphore(self.settings.per_host_concurrency)
                self._host_sems[host] = sem
            return sem

    async def _respect_host_delay(self, host: str) -> None:
        delay = self.settings.per_host_delay_seconds
        if delay <= 0:
            return
        async with self._lock:
            last = self._host_last_hit.get(host, 0.0)
            now = time.monotonic()
            wait = last + delay - now
            self._host_last_hit[host] = now + max(0.0, wait)
        if wait > 0:
            await asyncio.sleep(wait)

    # -- robots ------------------------------------------------------------
    async def robots_allows(self, url: str) -> bool:
        """True when robots.txt permits our UA. Fail-open on fetch errors,
        because an unreachable robots.txt is not a disallow signal."""
        parts = urlsplit(url)
        parser = await self._get_robots(parts.scheme, parts.netloc)
        if parser is None:
            return True
        try:
            return parser.can_fetch(self.settings.user_agent, url) or parser.can_fetch("*", url)
        except Exception:  # pragma: no cover - robotparser edge cases
            return True

    async def _get_robots(self, scheme: str, netloc: str) -> RobotFileParser | None:
        # Keyed by netloc, not scheme+netloc: a site reached over both http
        # and https serves one robots policy, so it is fetched once per host.
        key = netloc.lower()
        if key in self._robots:
            return self._robots[key]
        async with self._lock:
            lock = self._robots_locks.setdefault(key, asyncio.Lock())
        async with lock:
            if key in self._robots:
                return self._robots[key]
            parser = await self._load_robots(f"{scheme}://{netloc}")
            self._robots[key] = parser
            return parser

    async def _load_robots(self, origin: str) -> RobotFileParser | None:
        assert self._client is not None
        robots_url = origin.rstrip("/") + "/robots.txt"
        try:
            response = await self._client.get(
                robots_url, timeout=httpx.Timeout(min(10.0, self.settings.request_timeout))
            )
        except Exception:
            return None
        if response.status_code >= 400:
            # 404 => no restrictions. 401/403 on robots.txt is treated as
            # "unknown", and we fail open only for the non-auth range.
            return None
        parser = RobotFileParser()
        try:
            parser.parse(response.text.splitlines())
        except Exception:  # pragma: no cover
            return None
        return parser

    def crawl_delay_for(self, url: str) -> float | None:
        parts = urlsplit(url)
        parser = self._robots.get(parts.netloc.lower())
        if parser is None:
            return None
        try:
            value = parser.crawl_delay(self.settings.user_agent) or parser.crawl_delay("*")
            return float(value) if value else None
        except Exception:
            return None


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


def _http_status_to_failure(code: int) -> FetchStatus:
    if code == 403:
        return FetchStatus.HTTP_403
    if code == 404:
        return FetchStatus.HTTP_404
    if code == 429:
        return FetchStatus.HTTP_429
    if 500 <= code <= 599:
        return FetchStatus.HTTP_5XX
    if 400 <= code <= 499:
        return FetchStatus.HTTP_4XX
    return FetchStatus.UNKNOWN


def _is_transient(status: FetchStatus) -> bool:
    return status in {
        FetchStatus.TIMEOUT,
        FetchStatus.HTTP_429,
        FetchStatus.HTTP_5XX,
        FetchStatus.CONNECTION_ERROR,
    }


def _looks_like_dns(message: str) -> bool:
    lowered = message.lower()
    return any(
        token in lowered
        for token in ("name or service not known", "nodename nor servname", "getaddrinfo", "temporary failure in name resolution", "no address associated")
    )


def _looks_like_tls(message: str) -> bool:
    lowered = message.lower()
    return any(
        token in lowered
        for token in (
            "ssl", "certificate", "certificate_verify_failed", "tlsv1",
            "handshake", "self signed", "hostname mismatch",
        )
    )


def classify_body(html: str, *, text_len: int | None = None) -> FetchStatus:
    """Detect anti-bot interstitials and JS-only shells.

    We never try to defeat these - we label them so the run reports honestly.
    ``text_len`` lets a caller that already stripped the body pass the visible
    text length instead of paying for a second strip.
    """
    if not html or not html.strip():
        return FetchStatus.JS_REQUIRED
    lowered = html[:20000].lower()

    for signature in STRONG_BLOCK_SIGNATURES:
        if signature in lowered:
            return FetchStatus.BLOCKED

    if text_len is None:
        text_len = len(_rough_text(html))

    # Weak signals only count on a page with essentially no other content.
    if text_len <= WEAK_BLOCK_MAX_TEXT:
        for signature in WEAK_BLOCK_SIGNATURES:
            if signature in lowered:
                return FetchStatus.BLOCKED

    for signature in JS_REQUIRED_SIGNATURES:
        if signature in lowered:
            return FetchStatus.JS_REQUIRED

    # An SPA shell: almost no text, a root div and a bundle script.
    if text_len < 200 and ("<script" in lowered):
        spa_markers = ('id="root"', "id='root'", 'id="app"', 'id="__next"', "ng-app")
        if any(marker in lowered for marker in spa_markers):
            return FetchStatus.JS_REQUIRED
    # An essentially empty body. A merely *short* page is still real content,
    # so we only flag the near-empty case here.
    if text_len < 30:
        return FetchStatus.JS_REQUIRED
    return FetchStatus.OK


def _rough_text(html: str) -> str:
    import re as _re

    body = _re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", html)
    body = _re.sub(r"(?s)<[^>]+>", " ", body)
    return " ".join(body.split())


def canonicalize(url: str) -> str:
    """Lower-case scheme/host, drop fragment. Used for dedupe keys."""
    parts = urlsplit(url)
    return urlunsplit(
        (parts.scheme.lower(), parts.netloc.lower(), parts.path or "/", parts.query, "")
    )
