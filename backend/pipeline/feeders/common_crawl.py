"""Common Crawl feeder - the free, web-scale backfill workhorse.

Common Crawl publishes a monthly index of ~3B pages. Its CDX/columnar index
can be queried by URL pattern and returns, among other fields, every host it
has seen. We do not download page bodies here - we mine the *index* for
business-shaped domains and hand them to the frontier, which queues our own
polite crawler to verify each one and extract contacts.

This is the single biggest lever toward 1M/day: one index pass surfaces tens
of millions of distinct domains, filtered to the geographies and TLDs you
care about, at no per-request cost.

The CDX endpoint is a public JSON data API (not a crawlable page), so the real
path fetches it with a plain httpx client rather than the HTML ``Fetcher``; it
needs no key, so this feeder is always ``available()``. Network access is
required only at runtime - tests drive it with an injected fake fetcher.
"""

from __future__ import annotations

import json
from typing import AsyncIterator

from app.scraper.fetcher import Fetcher

from ..config import get_pipeline_settings
from ..frontier import Candidate
from .base import Feeder


class CommonCrawlFeeder(Feeder):
    name = "common_crawl"

    def __init__(self, fetcher: Fetcher | None = None, batch_size: int = 500):
        self._fetcher = fetcher
        self._batch = batch_size
        self._settings = get_pipeline_settings()

    def available(self) -> bool:
        return True  # public index, no credentials

    def handles(self, query: dict) -> bool:
        # Needs a URL pattern; a term/location cell is not for the index.
        return bool(query.get("pattern"))

    def _index_url(self, pattern: str, limit: int | None = None) -> str:
        base = self._settings.common_crawl_base.rstrip("/")
        index = self._settings.common_crawl_index
        url = f"{base}/{index}-index?url={pattern}&output=json"
        # A bare TLD pattern (``*.cpa/``) can return far more than the fetcher's
        # response cap allows in one GET, which would abort the whole query and
        # yield nothing. A per-query ``limit`` keeps each pass bounded; raise it
        # (or paginate) once a run is proven.
        if limit:
            url += f"&limit={int(limit)}"
        return url

    async def _fetch_index(self, url: str) -> tuple[bool, str]:
        """Return ``(ok, body)`` for the CDX index.

        The CDX endpoint is a JSON data API, not a crawlable page, so the real
        path uses a plain httpx client rather than the project's HTML ``Fetcher``
        - that fetcher rejects ``application/json`` as NON_HTML, applies page
        robots.txt to an API, and its bot UA is reset by the index CDN. Tests
        inject a fake fetcher exposing ``.fetch(url) -> result(.ok/.html)``,
        which is honoured here unchanged.
        """
        if self._fetcher is not None:
            result = await self._fetcher.fetch(url)
            return bool(getattr(result, "ok", False)), (getattr(result, "html", "") or "")
        import asyncio

        import httpx
        headers = {"User-Agent": "Mozilla/5.0 (compatible; LeadGenPipeline/1.0)",
                   "Accept": "application/json, text/plain, */*"}
        # The public HTTP index rate-limits: it answers a burst, then closes the
        # connection or returns 503. Back off and retry a few times. For real
        # volume, mine the columnar index on S3 (cc-index Parquet via Athena/
        # DuckDB) instead of this endpoint - it has no such throttle.
        delay = 2.0
        async with httpx.AsyncClient(timeout=90.0, follow_redirects=True,
                                     headers=headers) as client:
            for attempt in range(4):
                try:
                    resp = await client.get(url)
                except httpx.HTTPError:
                    if attempt == 3:
                        return False, ""
                    await asyncio.sleep(delay)
                    delay *= 2
                    continue
                if resp.status_code == 200:
                    return True, resp.text
                if resp.status_code in (429, 503) and attempt < 3:
                    await asyncio.sleep(delay)
                    delay *= 2
                    continue
                return False, ""
        return False, ""

    async def candidates(self, query: dict) -> AsyncIterator[list[Candidate]]:
        """``query`` = {"pattern": "*.co.uk/*", "industry": "...", ...}.

        Streams the index response, one JSON object per line, and emits the
        distinct registrable domains as candidates.
        """
        pattern = query.get("pattern", "")
        industry = query.get("industry", "")
        country = query.get("country", "")
        limit = query.get("limit")
        try:
            ok, body = await self._fetch_index(self._index_url(pattern, limit))
            if not ok:
                return
            batch: list[Candidate] = []
            seen: set[str] = set()
            for line in body.splitlines():
                line = line.strip()
                if not line:
                    continue
                url = _url_from_cdx(line)
                if not url:
                    continue
                host = _host(url)
                if host in seen:
                    continue
                seen.add(host)
                batch.append(Candidate(url=url, source=self.name,
                                       industry=industry, country=country))
                if len(batch) >= self._batch:
                    yield batch
                    batch = []
            if batch:
                yield batch
        except Exception:  # pragma: no cover - network error path
            return


def _url_from_cdx(line: str) -> str:
    try:
        obj = json.loads(line)
        return obj.get("url", "")
    except (ValueError, TypeError):
        return ""


def _host(url: str) -> str:
    from urllib.parse import urlsplit
    try:
        return urlsplit(url).netloc.lower()
    except ValueError:
        return ""
