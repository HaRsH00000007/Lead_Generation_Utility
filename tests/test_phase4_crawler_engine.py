"""PHASE 4 - the crawler abstraction and the Crawl4AI engine.

Two things are under test here.

**The contract.** Nothing outside ``app/crawler/`` may depend on a crawling
library. The rest of the pipeline talks to ``BaseWebCrawler`` and receives a
``PageResult``, so the engine underneath can change without touching discovery,
the scrapers, the profile resolver or extraction.

**The safety properties.** ``Fetcher`` owns the SSRF guard, robots.txt and
per-host rate limiting, and it runs them *before* any engine sees a URL. The
tests below assert that a robots-disallowed or private-address URL never
reaches the browser at all - adding a browser must not become a way around the
checks that plain HTTP was subject to.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest
import respx

from app.constants import FetchStatus
from app.crawler import (
    BaseWebCrawler,
    CrawlOptions,
    PageResult,
    PageStatus,
    build_browser_crawler,
    engine_report,
)
from app.crawler.config import CrawlConfig, CrawlEngine, DispatcherKind
from app.crawler.crawl4ai_engine import CRAWL4AI_AVAILABLE, Crawl4AIWebCrawler
from app.crawler.httpx_engine import HttpxWebCrawler, to_page_result
from app.scraper.fetcher import Fetcher, FetchResult

RENDERED = "<html><head><title>Rendered</title></head><body>" + ("<p>content</p>" * 20) + "</body></html>"


# ---------------------------------------------------------------------------
# A stand-in browser, so escalation is testable without launching Chromium.
# ---------------------------------------------------------------------------

class FakeBrowser(BaseWebCrawler):
    """Records every URL it is asked for. Never opens a real browser."""

    name = "fake-browser"
    renders_javascript = True

    def __init__(self, html: str = RENDERED, status: PageStatus = PageStatus.OK):
        self.html = html
        self.status = status
        self.seen: list[str] = []
        self.closed = False

    async def crawl(self, url: str, options: CrawlOptions | None = None) -> PageResult:
        self.seen.append(url)
        return PageResult(
            url=url, final_url=url, status=self.status,
            html=self.html if self.status is PageStatus.OK else "",
            http_status=200, engine=self.name, rendered=True,
        )

    async def crawl_many(self, urls, options=None, *, on_result=None, should_stop=None):
        out = []
        for url in urls:
            if should_stop is not None and should_stop():
                break
            result = await self.crawl(url, options)
            out.append(result)
            if on_result is not None:
                outcome = on_result(result)
                if asyncio.iscoroutine(outcome):
                    await outcome
        return out

    async def close(self) -> None:
        self.closed = True


def auto_config(**overrides) -> CrawlConfig:
    """AUTO engine with escalation on - the shipped default."""
    return CrawlConfig(engine=CrawlEngine.AUTO, escalate_to_browser=True, **overrides)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

class TestCrawlConfig:
    def test_shipped_defaults_are_http_first(self):
        """The declared defaults, not the values this test session pins.

        conftest sets CRAWLER_ENGINE=httpx for the suite, so reading
        ``CrawlConfig().engine`` here would test the harness rather than the
        product.
        """
        defaults = CrawlConfig.model_fields
        assert defaults["engine"].default is CrawlEngine.AUTO
        assert defaults["escalate_to_browser"].default is True
        assert defaults["headless"].default is True
        assert defaults["respect_robots"].default is True
        assert defaults["stream_results"].default is True

        config = CrawlConfig(engine=CrawlEngine.AUTO)
        assert config.browser_available is True
        assert config.browser_only is False

    def test_the_test_suite_pins_the_http_engine(self):
        """A browser cannot be mocked by respx, so tests must never launch one."""
        assert CrawlConfig().engine is CrawlEngine.HTTPX
        assert CrawlConfig().browser_available is False

    def test_environment_overrides(self, monkeypatch):
        monkeypatch.setenv("CRAWLER_ENGINE", "crawl4ai")
        monkeypatch.setenv("CRAWLER_HEADLESS", "false")
        monkeypatch.setenv("CRAWLER_MAX_CONCURRENCY", "7")
        monkeypatch.setenv("CRAWLER_PAGE_TIMEOUT", "30000")
        monkeypatch.setenv("CRAWLER_MAX_PAGES_PER_DOMAIN", "5")

        config = CrawlConfig(_env_file=None)
        assert config.engine is CrawlEngine.CRAWL4AI
        assert config.headless is False
        assert config.page_timeout == 30_000
        assert config.max_pages_per_domain == 5
        assert config.browser_only is True

    def test_escalation_only_for_recoverable_failures(self):
        config = auto_config()
        assert config.should_escalate("JS_REQUIRED") is True
        assert config.should_escalate("BLOCKED") is True
        # A 404 is a 404 in any engine - re-rendering it wastes a browser page.
        assert config.should_escalate("HTTP_404") is False
        assert config.should_escalate("OK") is False

    def test_httpx_engine_never_escalates(self):
        config = CrawlConfig(engine=CrawlEngine.HTTPX)
        assert config.should_escalate("JS_REQUIRED") is False
        assert config.browser_available is False

    def test_invalid_browser_is_rejected(self):
        with pytest.raises(ValueError):
            CrawlConfig(browser_type="netscape")

    def test_dispatcher_is_configurable(self):
        assert CrawlConfig(dispatcher="semaphore").dispatcher is DispatcherKind.SEMAPHORE

    def test_public_dict_is_serialisable(self):
        import json

        json.dumps(CrawlConfig().as_public_dict())


# ---------------------------------------------------------------------------
# The abstraction
# ---------------------------------------------------------------------------

class TestAbstraction:
    def test_only_the_engine_module_imports_crawl4ai(self):
        """The whole point of the abstraction: one import site."""
        import pathlib

        root = pathlib.Path(__file__).resolve().parent.parent / "backend" / "app"
        offenders = []
        for path in root.rglob("*.py"):
            if path.parent.name == "crawler":
                continue
            text = path.read_text(encoding="utf-8")
            if "import crawl4ai" in text or "from crawl4ai" in text:
                offenders.append(str(path.relative_to(root)))
        assert offenders == [], f"crawl4ai imported outside app/crawler/: {offenders}"

    def test_engines_share_one_interface(self):
        for engine in (HttpxWebCrawler(), Crawl4AIWebCrawler(), FakeBrowser()):
            assert isinstance(engine, BaseWebCrawler)
            assert hasattr(engine, "crawl") and hasattr(engine, "crawl_many")
            assert hasattr(engine, "close")

    def test_only_the_browser_engine_claims_javascript(self):
        assert HttpxWebCrawler().renders_javascript is False
        assert Crawl4AIWebCrawler().renders_javascript is True

    def test_fetch_result_translates_to_page_result(self):
        page = to_page_result(FetchResult(
            url="https://x.example/", final_url="https://x.example/",
            status=FetchStatus.OK, http_status=200, html="<html>hi</html>",
        ))
        assert page.ok is True
        assert page.status is PageStatus.OK
        assert page.rendered is False
        assert page.engine == "httpx"

    def test_failure_statuses_translate(self):
        for fetch_status, expected in (
            (FetchStatus.JS_REQUIRED, PageStatus.JS_REQUIRED),
            (FetchStatus.BLOCKED, PageStatus.BLOCKED),
            (FetchStatus.HTTP_404, PageStatus.HTTP_ERROR),
            (FetchStatus.TIMEOUT, PageStatus.TIMEOUT),
        ):
            page = to_page_result(FetchResult(url="u", final_url="u", status=fetch_status))
            assert page.status is expected
            assert page.ok is False

    def test_page_result_reports_external_domains(self):
        page = PageResult(url="https://d.example/", links={
            "external": [{"href": "https://acme.example/about"}, {"href": "https://acme.example/x"}],
            "internal": [{"href": "https://d.example/a"}],
        })
        assert page.external_domains() == ["acme.example"]


# ---------------------------------------------------------------------------
# The Crawl4AI engine itself
# ---------------------------------------------------------------------------

class _Raw:
    """A stand-in for a crawl4ai CrawlResult."""

    def __init__(self, **kwargs):
        self.success = kwargs.get("success", True)
        self.url = kwargs.get("url", "https://x.example/")
        self.html = kwargs.get("html", RENDERED)
        self.cleaned_html = kwargs.get("cleaned_html", "")
        self.status_code = kwargs.get("status_code", 200)
        self.error_message = kwargs.get("error_message", "")
        self.links = kwargs.get("links", {})
        self.metadata = kwargs.get("metadata", {})
        self.redirected_url = kwargs.get("redirected_url", "")
        self.markdown = kwargs.get("markdown", "")


class TestCrawl4AIEngine:
    def test_it_reports_whether_it_is_usable(self):
        engine = Crawl4AIWebCrawler()
        assert engine.available is CRAWL4AI_AVAILABLE

    def test_a_successful_result_is_translated(self):
        engine = Crawl4AIWebCrawler()
        page = engine._to_page_result("https://x.example/", _Raw(
            metadata={"title": "Rendered", "canonical": "https://x.example/"},
            links={"external": [{"href": "https://acme.example/", "text": "Acme"}],
                   "internal": [{"href": "https://x.example/about"}]},
        ))
        assert page.ok is True
        assert page.rendered is True
        assert page.title == "Rendered"
        assert page.canonical_url == "https://x.example/"
        assert page.external_domains() == ["acme.example"]
        assert page.engine == "crawl4ai"

    def test_a_failed_result_keeps_its_error(self):
        page = Crawl4AIWebCrawler()._to_page_result("https://x.example/", _Raw(
            success=False, status_code=403, error_message="Forbidden", html="",
        ))
        assert page.ok is False
        assert page.status is PageStatus.HTTP_ERROR
        assert page.error == "Forbidden"

    def test_a_timeout_is_classified(self):
        page = Crawl4AIWebCrawler()._to_page_result("https://x.example/", _Raw(
            success=False, status_code=None, error_message="Page load Timeout", html="",
        ))
        assert page.status is PageStatus.TIMEOUT

    def test_an_empty_result_does_not_crash(self):
        page = Crawl4AIWebCrawler()._to_page_result("https://x.example/", None)
        assert page.status is PageStatus.ENGINE_ERROR

    def test_string_links_are_normalised(self):
        page = Crawl4AIWebCrawler()._to_page_result("https://x.example/", _Raw(
            links={"external": ["https://acme.example/"], "internal": []},
        ))
        assert page.links["external"] == [{"href": "https://acme.example/", "text": ""}]

    @pytest.mark.skipif(not CRAWL4AI_AVAILABLE, reason="crawl4ai not installed")
    def test_config_builders_accept_the_installed_api(self):
        """Guards against a Crawl4AI release renaming the options we pass."""
        engine = Crawl4AIWebCrawler(auto_config())
        browser = engine._browser_config()
        assert browser.headless is True
        run = engine._run_config(CrawlOptions(wait_for="css:.people", page_timeout=1234))
        assert run.page_timeout == 1234
        assert run.wait_for == "css:.people"
        assert engine._dispatcher() is not None

    @pytest.mark.skipif(not CRAWL4AI_AVAILABLE, reason="crawl4ai not installed")
    def test_javascript_is_never_sent_unless_asked_for(self):
        engine = Crawl4AIWebCrawler(auto_config())
        assert getattr(engine._run_config(CrawlOptions()), "js_code", None) is None
        explicit = engine._run_config(CrawlOptions(js_code="window.scrollTo(0,1)"))
        assert explicit.js_code

    @pytest.mark.skipif(not CRAWL4AI_AVAILABLE, reason="crawl4ai not installed")
    def test_robots_is_not_double_checked_by_the_engine(self):
        """Our Fetcher already enforced robots before the URL got here."""
        run = Crawl4AIWebCrawler(auto_config())._run_config(CrawlOptions())
        assert run.check_robots_txt is False


# ---------------------------------------------------------------------------
# Escalation, and the safety properties it must not break
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestBrowserEscalation:
    @respx.mock
    async def test_a_javascript_shell_escalates_to_the_browser(
        self, settings_for_tests, js_shell_html
    ):
        url = "https://spa-demo.org/team"
        respx.get(url).mock(return_value=httpx.Response(200, html=js_shell_html))
        browser = FakeBrowser()

        async with Fetcher(settings_for_tests, browser=browser,
                           crawl_config=auto_config()) as fetcher:
            result = await fetcher.fetch(url)

        assert browser.seen == [url], "the browser should have been asked for this page"
        assert result.ok is True
        assert "Rendered" in result.html
        assert fetcher.browser_pages == 1

    @respx.mock
    async def test_a_page_http_can_read_never_touches_the_browser(
        self, settings_for_tests, directory_html
    ):
        url = "https://legaldirectory-demo.org/search"
        respx.get(url).mock(return_value=httpx.Response(200, html=directory_html))
        browser = FakeBrowser()

        async with Fetcher(settings_for_tests, browser=browser,
                           crawl_config=auto_config()) as fetcher:
            result = await fetcher.fetch(url)

        assert result.ok is True
        assert browser.seen == [], "plain HTTP succeeded; a browser page would be waste"
        assert fetcher.browser_pages == 0

    @respx.mock
    async def test_a_404_is_not_re_rendered(self, settings_for_tests):
        url = "https://gone-demo.org/missing"
        respx.get(url).mock(return_value=httpx.Response(404))
        browser = FakeBrowser()

        async with Fetcher(settings_for_tests, browser=browser,
                           crawl_config=auto_config()) as fetcher:
            result = await fetcher.fetch(url)

        assert result.status is FetchStatus.HTTP_404
        assert browser.seen == []

    @respx.mock
    async def test_the_http_result_survives_a_failed_escalation(
        self, settings_for_tests, js_shell_html
    ):
        """When the browser cannot do better, report the original honest status."""
        url = "https://spa-demo.org/team"
        respx.get(url).mock(return_value=httpx.Response(200, html=js_shell_html))
        browser = FakeBrowser(status=PageStatus.TIMEOUT)

        async with Fetcher(settings_for_tests, browser=browser,
                           crawl_config=auto_config()) as fetcher:
            result = await fetcher.fetch(url)

        assert result.status is FetchStatus.JS_REQUIRED
        assert browser.seen == [url]

    @respx.mock
    async def test_the_browser_budget_is_enforced(self, settings_for_tests, js_shell_html):
        respx.get(url__startswith="https://spa-demo.org").mock(
            return_value=httpx.Response(200, html=js_shell_html))
        browser = FakeBrowser()

        async with Fetcher(settings_for_tests, browser=browser,
                           crawl_config=auto_config(max_browser_pages_per_run=2)) as fetcher:
            for index in range(5):
                await fetcher.fetch(f"https://spa-demo.org/page/{index}")

        assert len(browser.seen) == 2, "escalation must stop at the configured budget"

    @respx.mock
    async def test_engine_httpx_disables_escalation_entirely(
        self, settings_for_tests, js_shell_html
    ):
        url = "https://spa-demo.org/team"
        respx.get(url).mock(return_value=httpx.Response(200, html=js_shell_html))
        browser = FakeBrowser()

        async with Fetcher(settings_for_tests, browser=browser,
                           crawl_config=CrawlConfig(engine=CrawlEngine.HTTPX)) as fetcher:
            result = await fetcher.fetch(url)

        assert result.status is FetchStatus.JS_REQUIRED
        assert browser.seen == []

    @respx.mock
    async def test_engine_crawl4ai_renders_every_page(self, settings_for_tests, directory_html):
        url = "https://legaldirectory-demo.org/search"
        route = respx.get(url).mock(return_value=httpx.Response(200, html=directory_html))
        browser = FakeBrowser()

        async with Fetcher(settings_for_tests, browser=browser,
                           crawl_config=CrawlConfig(engine=CrawlEngine.CRAWL4AI)) as fetcher:
            result = await fetcher.fetch(url)

        assert browser.seen == [url]
        assert route.called is False, "browser-only mode should not also fetch over HTTP"
        assert "Rendered" in result.html

    async def test_a_missing_browser_degrades_rather_than_crashing(self, settings_for_tests):
        """CRAWLER_ENGINE=crawl4ai with no usable browser must not kill the run."""
        config = CrawlConfig(engine=CrawlEngine.CRAWL4AI)
        async with Fetcher(settings_for_tests, browser=None, crawl_config=config) as fetcher:
            fetcher._browser, fetcher._browser_built = None, True   # simulate unavailable
            result = await fetcher.fetch("https://legaldirectory-demo.org/search")

        assert result.ok is False
        assert result.status is FetchStatus.JS_REQUIRED
        assert "unavailable" in result.error.lower()


@pytest.mark.asyncio
class TestPolicyStillRunsFirst:
    """Adding a browser must not become a way around the existing checks."""

    async def test_a_private_address_never_reaches_the_browser(self, settings_for_tests):
        browser = FakeBrowser()
        async with Fetcher(settings_for_tests, browser=browser,
                           crawl_config=CrawlConfig(engine=CrawlEngine.CRAWL4AI)) as fetcher:
            result = await fetcher.fetch("http://127.0.0.1:8000/admin")

        assert result.status is FetchStatus.SSRF_BLOCKED
        assert browser.seen == [], "the SSRF guard must run before any engine"

    @respx.mock
    async def test_a_robots_disallowed_url_never_reaches_the_browser(self, settings_for_tests):
        from app.config import Settings

        respx.get("https://polite-demo.org/robots.txt").mock(
            return_value=httpx.Response(200, text="User-agent: *\nDisallow: /private"))
        browser = FakeBrowser()
        strict = Settings(**{**settings_for_tests.model_dump(), "respect_robots": True})

        async with Fetcher(strict, browser=browser,
                           crawl_config=CrawlConfig(engine=CrawlEngine.CRAWL4AI)) as fetcher:
            result = await fetcher.fetch("https://polite-demo.org/private/people")

        assert result.status is FetchStatus.ROBOTS_BLOCKED
        assert browser.seen == [], "robots must be enforced before the browser runs"

    @respx.mock
    async def test_browser_pages_are_counted_in_run_stats(
        self, settings_for_tests, js_shell_html
    ):
        url = "https://spa-demo.org/team"
        respx.get(url).mock(return_value=httpx.Response(200, html=js_shell_html))

        async with Fetcher(settings_for_tests, browser=FakeBrowser(),
                           crawl_config=auto_config()) as fetcher:
            await fetcher.fetch(url)
            fetcher.stats.browser_pages = fetcher.browser_pages

        assert fetcher.stats.as_dict()["browser_pages"] == 1


@pytest.mark.asyncio
class TestStreamingAndConcurrency:
    async def test_results_stream_as_they_complete(self):
        browser = FakeBrowser()
        seen: list[str] = []

        results = await browser.crawl_many(
            [f"https://d-demo.org/{i}" for i in range(5)],
            on_result=lambda page: seen.append(page.url),
        )

        assert len(results) == 5
        assert len(seen) == 5, "each page should be handed over as it lands"

    async def test_a_batch_can_be_stopped_early(self):
        browser = FakeBrowser()
        seen: list[str] = []

        await browser.crawl_many(
            [f"https://d-demo.org/{i}" for i in range(10)],
            on_result=lambda page: seen.append(page.url),
            should_stop=lambda: len(seen) >= 3,
        )

        assert len(seen) == 3

    @respx.mock
    async def test_the_http_engine_batches_without_unbounded_tasks(
        self, settings_for_tests, directory_html
    ):
        respx.get(url__startswith="https://legaldirectory-demo.org").mock(
            return_value=httpx.Response(200, html=directory_html))

        engine = HttpxWebCrawler(settings=settings_for_tests)
        try:
            streamed: list[PageResult] = []
            results = await engine.crawl_many(
                [f"https://legaldirectory-demo.org/p/{i}" for i in range(6)],
                on_result=streamed.append,
            )
        finally:
            await engine.close()

        assert len(results) == 6
        assert len(streamed) == 6
        assert all(r.engine == "httpx" for r in results)


class TestEngineReport:
    def test_the_report_describes_what_is_actually_usable(self):
        report = engine_report()
        assert report["engine"] in {"auto", "httpx", "crawl4ai"}
        assert report["crawl4ai_installed"] is CRAWL4AI_AVAILABLE
        assert isinstance(report["browser_usable"], bool)

    def test_httpx_engine_reports_no_browser(self):
        assert build_browser_crawler(CrawlConfig(engine=CrawlEngine.HTTPX)) is None


# ---------------------------------------------------------------------------
# Thin-render escalation: HTTP 200 with nothing readable in it
# ---------------------------------------------------------------------------

# A client-rendered page: large body, real markup, but the content arrives via
# JavaScript so there is almost nothing to extract. Modelled on
# quotes.toscrape.com/js, which returns 74 characters of visible text over HTTP
# and 1,495 once rendered.
CLIENT_RENDERED = (
    "<html><head><title>Team</title></head><body><div id='root'></div>"
    "<script>var data=[" + ("{'name':'placeholder padding to make the body large'}," * 60) + "];"
    "renderTeam(data);</script></body></html>"
)


@pytest.mark.asyncio
class TestThinRenderEscalation:
    @respx.mock
    async def test_a_200_with_no_readable_text_escalates(self, settings_for_tests):
        url = "https://client-rendered-demo.org/team"
        respx.get(url).mock(return_value=httpx.Response(200, html=CLIENT_RENDERED))
        browser = FakeBrowser()

        async with Fetcher(settings_for_tests, browser=browser,
                           crawl_config=auto_config()) as fetcher:
            result = await fetcher.fetch(url)

        assert browser.seen == [url], "a 200 with no text is still an unrendered page"
        assert "content" in result.html
        assert fetcher.browser_pages == 1

    @respx.mock
    async def test_a_content_rich_page_is_left_alone(self, settings_for_tests, directory_html):
        url = "https://legaldirectory-demo.org/search"
        respx.get(url).mock(return_value=httpx.Response(200, html=directory_html))
        browser = FakeBrowser()

        async with Fetcher(settings_for_tests, browser=browser,
                           crawl_config=auto_config()) as fetcher:
            await fetcher.fetch(url)

        assert browser.seen == []

    @respx.mock
    async def test_a_genuinely_short_page_is_not_escalated(self, settings_for_tests):
        """Short is not the same as unrendered - a browser would change nothing."""
        url = "https://tiny-demo.org/contact"
        respx.get(url).mock(return_value=httpx.Response(200, html=(
            "<html><body><h1>Contact us</h1>"
            "<p>Email us at hi@tiny-demo.org or call +1 212 555 0100. "
            "Our office is open Monday to Friday, nine until five.</p>"
            "</body></html>")))
        browser = FakeBrowser()

        async with Fetcher(settings_for_tests, browser=browser,
                           crawl_config=auto_config()) as fetcher:
            await fetcher.fetch(url)

        assert browser.seen == []

    @respx.mock
    async def test_the_browser_result_is_discarded_when_it_is_no_better(
        self, settings_for_tests
    ):
        """Escalation must not make the page worse than plain HTTP did."""
        url = "https://client-rendered-demo.org/team"
        respx.get(url).mock(return_value=httpx.Response(200, html=CLIENT_RENDERED))
        # The browser "succeeds" but returns an equally empty shell.
        browser = FakeBrowser(html="<html><body></body></html>")

        async with Fetcher(settings_for_tests, browser=browser,
                           crawl_config=auto_config()) as fetcher:
            result = await fetcher.fetch(url)

        assert browser.seen == [url]
        assert result.html == CLIENT_RENDERED, "keep the HTTP body when rendering adds nothing"


class TestThinRenderRule:
    def test_the_thin_rule_can_be_disabled(self):
        config = auto_config(escalate_thin_text_chars=0)
        assert config.should_escalate_thin(CLIENT_RENDERED, 10) is False

    def test_a_small_body_is_never_thin_escalated(self):
        """Short is not unrendered - a browser would return the same page."""
        assert auto_config().should_escalate_thin("<html>hi</html>", 2) is False
