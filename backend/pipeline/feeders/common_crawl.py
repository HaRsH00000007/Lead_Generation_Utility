"""Common Crawl feeder - the free, web-scale backfill workhorse.

Common Crawl publishes a monthly index of ~3B pages. Its CDX/columnar index
can be queried by URL pattern and returns, among other fields, every host it
has seen. We do not download page bodies here - we mine the *index* for
business-shaped domains and hand them to the frontier, which queues our own
polite crawler to verify each one and extract contacts.

This is the single biggest lever toward 1M/day: one index pass surfaces tens
of millions of distinct domains, filtered to the geographies and TLDs you
care about, at no per-request cost.

The HTTP call goes through the project's own ``Fetcher`` so it inherits the
same timeout/retry policy; the CDX endpoint is public and needs no key, so
this feeder is always ``available()``. Network access is required only at
runtime - tests drive it with a fake fetcher.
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

    def _index_url(self, pattern: str) -> str:
        base = self._settings.common_crawl_base.rstrip("/")
        index = self._settings.common_crawl_index
        return f"{base}/{index}-index?url={pattern}&output=json"

    async def candidates(self, query: dict) -> AsyncIterator[list[Candidate]]:
        """``query`` = {"pattern": "*.co.uk/*", "industry": "...", ...}.

        Streams the index response, one JSON object per line, and emits the
        distinct registrable domains as candidates.
        """
        fetcher = self._fetcher or Fetcher()
        owns = self._fetcher is None
        if owns:
            await fetcher.start()
        pattern = query.get("pattern", "")
        industry = query.get("industry", "")
        country = query.get("country", "")
        try:
            result = await fetcher.fetch(self._index_url(pattern))
            if not result.ok:
                return
            batch: list[Candidate] = []
            seen: set[str] = set()
            for line in (result.html or "").splitlines():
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
        finally:
            if owns:
                await fetcher.close()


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
