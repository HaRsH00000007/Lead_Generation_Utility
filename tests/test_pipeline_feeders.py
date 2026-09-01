"""Feeders: availability gating and candidate emission with injected fakes."""

from __future__ import annotations

import json

import pytest

from conftest_pipeline import pipeline_db  # noqa: F401  (pytest fixture)


# --- fakes -----------------------------------------------------------------

class _FakeResult:
    def __init__(self, ok: bool, html: str):
        self.ok = ok
        self.html = html


class _FakeFetcher:
    """Stub with just the async ``fetch`` surface the feeders touch."""

    def __init__(self, html: str, ok: bool = True):
        self._html = html
        self._ok = ok
        self.calls = []

    async def fetch(self, url):
        self.calls.append(url)
        return _FakeResult(self._ok, self._html)


class _FakeBusiness:
    def __init__(self, domain="", website_url="", company_name="", city=""):
        self.domain = domain
        self.website_url = website_url
        self.company_name = company_name
        self.city = city


class _FakeOutcome:
    def __init__(self, businesses):
        self.businesses = businesses


class _FakeEngine:
    def __init__(self, businesses):
        self._businesses = businesses

    async def discover(self, intent):
        return _FakeOutcome(self._businesses)


async def _collect(feeder, query):
    out = []
    async for batch in feeder.candidates(query):
        out.extend(batch)
    return out


# --- SERP ------------------------------------------------------------------

def test_serp_feeder_unavailable_without_creds(pipeline_db):
    from pipeline.feeders.base import FeederUnavailable
    from pipeline.feeders.serp import SerpFeeder
    with pytest.raises(FeederUnavailable):
        SerpFeeder()


# --- Registry --------------------------------------------------------------

def test_registry_feeder_missing_file_unavailable(pipeline_db, tmp_path):
    from pipeline.feeders.base import FeederUnavailable
    from pipeline.feeders.registry import RegistryFeeder
    with pytest.raises(FeederUnavailable):
        RegistryFeeder(str(tmp_path / "nope.csv"), source_label="reg")


async def test_registry_feeder_yields_candidates(pipeline_db, tmp_path):
    from pipeline.feeders.registry import RegistryFeeder

    csv_file = tmp_path / "seed.csv"
    csv_file.write_text(
        "website,name,industry,city,country,phone\n"
        "https://acme-widgets.com,Acme Widgets,manufacturing,Leeds,UK,+441234\n"
        ",No Website Ltd,retail,London,UK,+445555\n"          # skipped (no website)
        "https://globex.io,Globex,software,,,\n",
        encoding="utf-8",
    )
    feeder = RegistryFeeder(str(csv_file), source_label="companies_house")
    assert feeder.available() is True
    assert feeder.name == "companies_house"

    cands = await _collect(feeder, {})
    urls = [c.url for c in cands]
    assert urls == ["https://acme-widgets.com", "https://globex.io"]  # blank-website row dropped
    acme = cands[0]
    assert acme.source == "companies_house"
    assert acme.name == "Acme Widgets"
    assert acme.industry == "manufacturing"
    assert acme.city == "Leeds"
    assert acme.phone == "+441234"


async def test_registry_query_defaults_fill_blanks(pipeline_db, tmp_path):
    from pipeline.feeders.registry import RegistryFeeder
    csv_file = tmp_path / "seed.csv"
    csv_file.write_text("website,name\nhttps://acme.com,Acme\n", encoding="utf-8")
    feeder = RegistryFeeder(str(csv_file), source_label="reg")
    cands = await _collect(feeder, {"industry": "legal", "country": "US"})
    assert cands[0].industry == "legal"
    assert cands[0].country == "US"


# --- Common Crawl ----------------------------------------------------------

def test_common_crawl_always_available(pipeline_db):
    from pipeline.feeders.common_crawl import CommonCrawlFeeder
    assert CommonCrawlFeeder().available() is True


async def test_common_crawl_dedupes_by_host(pipeline_db):
    from pipeline.feeders.common_crawl import CommonCrawlFeeder

    html = "\n".join([
        json.dumps({"url": "https://acme-widgets.com/page1"}),
        json.dumps({"url": "https://acme-widgets.com/page2"}),  # same host -> deduped
        json.dumps({"url": "https://globex.io/home"}),
        "",                                                     # blank line skipped
        "not-json",                                            # unparsable line skipped
    ])
    fetcher = _FakeFetcher(html)
    feeder = CommonCrawlFeeder(fetcher=fetcher)
    cands = await _collect(feeder, {"pattern": "*.com/*", "industry": "widgets",
                                    "country": "UK"})
    hosts = sorted(c.url for c in cands)
    assert hosts == ["https://acme-widgets.com/page1", "https://globex.io/home"]
    assert all(c.source == "common_crawl" for c in cands)
    assert cands[0].industry == "widgets"
    assert fetcher.calls  # the feeder actually queried the index


async def test_common_crawl_empty_on_fetch_failure(pipeline_db):
    from pipeline.feeders.common_crawl import CommonCrawlFeeder
    feeder = CommonCrawlFeeder(fetcher=_FakeFetcher("", ok=False))
    assert await _collect(feeder, {"pattern": "*.com/*"}) == []


# --- Directory -------------------------------------------------------------

async def test_directory_feeder_emits_from_fake_engine(pipeline_db):
    from pipeline.feeders.directory import DirectoryFeeder

    businesses = [
        _FakeBusiness(domain="acme-law.com", website_url="https://acme-law.com",
                      company_name="Acme Law", city="Chicago"),
        _FakeBusiness(domain="", website_url="", company_name="No Domain", city="X"),  # skipped
        _FakeBusiness(domain="globex-legal.com", website_url="",
                      company_name="Globex Legal", city="Chicago"),
    ]

    def factory(fetcher, intent):
        return _FakeEngine(businesses)

    # A dummy fetcher (owns=False path) avoids constructing a real Fetcher.
    feeder = DirectoryFeeder(fetcher=object(), engine_factory=factory)
    assert feeder.available() is True

    cands = await _collect(feeder, {"term": "law firms in chicago"})
    domains = sorted(c.url for c in cands)
    assert domains == ["https://acme-law.com", "https://globex-legal.com"]
    acme = next(c for c in cands if "acme-law" in c.url)
    assert acme.source == "directory"
    assert acme.name == "Acme Law"
    assert acme.city == "Chicago"
    # A business missing a domain never becomes a candidate.
    assert all(c.name != "No Domain" for c in cands)


async def test_directory_feeder_empty_query_yields_nothing(pipeline_db):
    from pipeline.feeders.directory import DirectoryFeeder
    feeder = DirectoryFeeder(fetcher=object(), engine_factory=lambda f, i: _FakeEngine([]))
    assert await _collect(feeder, {}) == []


# --- Query routing (handles) ----------------------------------------------

def test_handles_routes_by_query_shape(pipeline_db):
    """A feeder must decline queries shaped for another feeder."""
    from pipeline.feeders.common_crawl import CommonCrawlFeeder
    from pipeline.feeders.directory import DirectoryFeeder

    cc = CommonCrawlFeeder()
    directory = DirectoryFeeder(fetcher=object())

    pattern_q = {"pattern": "*.cpa/", "industry": "accounting"}
    term_q = {"term": "accounting firms", "location": "Chicago"}

    assert cc.handles(pattern_q) is True
    assert cc.handles(term_q) is False            # a term cell is not for the index
    assert directory.handles(term_q) is True
    assert directory.handles(pattern_q) is False  # a URL pattern is not for the engine


def test_common_crawl_url_carries_limit(pipeline_db):
    from pipeline.feeders.common_crawl import CommonCrawlFeeder
    feeder = CommonCrawlFeeder()
    assert "&limit=500" in feeder._index_url("*.cpa/", 500)
    assert "limit=" not in feeder._index_url("*.cpa/", None)


async def test_common_crawl_honours_query_limit(pipeline_db):
    from pipeline.feeders.common_crawl import CommonCrawlFeeder
    fetcher = _FakeFetcher(json.dumps({"url": "https://a-firm.cpa/x"}))
    feeder = CommonCrawlFeeder(fetcher=fetcher)
    await _collect(feeder, {"pattern": "*.cpa/", "limit": 250})
    assert any("limit=250" in u for u in fetcher.calls)


def test_registry_streams_once_per_run(pipeline_db, tmp_path):
    """A seed-file feeder handles one query per run, not one per query."""
    from pipeline.feeders.registry import RegistryFeeder
    csv_file = tmp_path / "seed.csv"
    csv_file.write_text("website,name\nhttps://x.com,X\n", encoding="utf-8")
    feeder = RegistryFeeder(str(csv_file), source_label="reg")
    assert feeder.handles({"industry": "a"}) is True   # first query: yes


# --- Common Crawl columnar -------------------------------------------------

def test_columnar_surt_range_isolates_tld(pipeline_db):
    from pipeline.feeders.common_crawl_columnar import _surt_range
    lo, hi = _surt_range("cpa")
    assert lo == "cpa," and hi == "cpa-"
    # Every ".cpa" surtkey falls inside [lo, hi); a ".com" or ".cpb" does not.
    assert lo <= "cpa,firm)/index.html" < hi
    assert not (lo <= "com,firm)" < hi)
    assert not (lo <= "cpb,firm)" < hi)


def test_columnar_handles_only_tld_queries(pipeline_db):
    from pipeline.feeders.common_crawl_columnar import CommonCrawlColumnarFeeder
    f = CommonCrawlColumnarFeeder(query_runner=lambda lo, hi, lim: [])
    assert f.handles({"cc_tld": "cpa"}) is True
    assert f.handles({"surt_lo": "cpa,", "surt_hi": "cpa-"}) is True
    assert f.handles({"pattern": "*.cpa/"}) is False
    assert f.handles({"term": "cpa firms"}) is False


def test_columnar_available_with_injected_runner(pipeline_db):
    from pipeline.feeders.common_crawl_columnar import CommonCrawlColumnarFeeder
    assert CommonCrawlColumnarFeeder(query_runner=lambda *_: []).available() is True


async def test_columnar_emits_distinct_domains(pipeline_db):
    from pipeline.feeders.common_crawl_columnar import CommonCrawlColumnarFeeder

    captured = {}

    def runner(lo, hi, limit):
        captured["range"] = (lo, hi)
        captured["limit"] = limit
        return [("bowers.cpa",), ("hhm.cpa",), ("bowers.cpa",)]  # dup collapses

    feeder = CommonCrawlColumnarFeeder(query_runner=runner)
    cands = await _collect(feeder, {"cc_tld": "cpa", "industry": "accounting",
                                    "country": "US", "limit": 500})
    assert captured["range"] == ("cpa,", "cpa-")
    assert captured["limit"] == 500
    assert sorted(c.url for c in cands) == ["https://bowers.cpa/", "https://hhm.cpa/"]
    assert all(c.source == "common_crawl_columnar" and c.country == "US"
               for c in cands)


def test_columnar_unions_multiple_indexes(pipeline_db, monkeypatch):
    """With several crawls configured, the feeder scans all their parts."""
    from pipeline.config import get_pipeline_settings
    from pipeline.feeders.common_crawl_columnar import CommonCrawlColumnarFeeder

    get_pipeline_settings.cache_clear()
    monkeypatch.setenv("PIPELINE_COMMON_CRAWL_INDEXES", "CC-MAIN-A,CC-MAIN-B")
    get_pipeline_settings.cache_clear()

    feeder = CommonCrawlColumnarFeeder(query_runner=lambda *_: [])
    assert feeder._indexes() == ["CC-MAIN-A", "CC-MAIN-B"]

    seen = []
    feeder._fetch_paths = lambda idx: (
        f"cc-index/table/cc-main/warc/crawl={idx}/subset=warc/part-0.parquet\n"
    )
    parts = feeder._warc_parts()
    assert len(parts) == 2  # one part fetched per configured index
    assert any("CC-MAIN-A" in p for p in parts)
    assert any("CC-MAIN-B" in p for p in parts)
    get_pipeline_settings.cache_clear()
