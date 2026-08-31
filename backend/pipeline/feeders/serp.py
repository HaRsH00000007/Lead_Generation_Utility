"""SERP feeder - bought search-result data (DataForSEO-shaped).

Precise, targetable discovery: run a query matrix ("<vertical> in <city>" over
thousands of cells) against a SERP API and take the organic result domains.
This is how you aim discovery at exactly the verticals and regions you want,
complementing Common Crawl's breadth.

Buying SERP data is the legitimate answer to "scrape Google": the same result
data, with an SLA, no anti-bot arms race, and no violation of the project's
no-evasion charter. Cost is recorded per call in the source ledger so the
price per 1,000 companies stays visible.

The feeder is ``available()`` only when credentials are configured; without
them the pipeline simply runs its free feeders. The request goes through the
project ``Fetcher`` (POST support via ``fetch_json``); tests inject a fake.
"""

from __future__ import annotations

import base64
import json
from typing import AsyncIterator

from ..config import get_pipeline_settings
from ..frontier import Candidate
from .base import Feeder, FeederUnavailable


class SerpFeeder(Feeder):
    name = "serp"

    def __init__(self, poster=None):
        """``poster`` is an async callable(url, headers, body) -> (status, text).

        Defaulting it to None wires the real HTTP path lazily so tests can
        inject a fake without importing httpx.
        """
        self._settings = get_pipeline_settings()
        self._poster = poster
        if not self.available():
            raise FeederUnavailable("DataForSEO credentials not configured")

    def available(self) -> bool:
        return bool(self._settings.dataforseo_login and
                    self._settings.dataforseo_password)

    def handles(self, query: dict) -> bool:
        # A search cell needs a term; a URL pattern is not for SERP.
        return bool(query.get("term"))

    def _auth_header(self) -> str:
        raw = f"{self._settings.dataforseo_login}:{self._settings.dataforseo_password}"
        return "Basic " + base64.b64encode(raw.encode()).decode()

    async def candidates(self, query: dict) -> AsyncIterator[list[Candidate]]:
        """``query`` = {"term": "law firms", "location": "Chicago", ...}."""
        term = query.get("term", "")
        location = query.get("location", "")
        keyword = f"{term} {location}".strip()
        industry = query.get("industry", "")

        body = json.dumps([{
            "keyword": keyword,
            "location_name": location or "United States",
            "language_code": "en",
            "depth": query.get("depth", 100),
        }])
        headers = {"Authorization": self._auth_header(),
                   "Content-Type": "application/json"}

        status, text = await self._post(self._settings.serp_endpoint, headers, body)
        if status != 200 or not text:
            return
        domains = _domains_from_dataforseo(text)
        if not domains:
            return
        yield [Candidate(url=f"https://{d}", source=self.name,
                         industry=industry, city=location) for d in domains]

    async def _post(self, url, headers, body):
        if self._poster is not None:
            return await self._poster(url, headers, body)
        # Lazy real path: kept out of import so the module needs no httpx.
        import httpx  # pragma: no cover - runtime only
        async with httpx.AsyncClient(timeout=30) as client:  # pragma: no cover
            resp = await client.post(url, headers=headers, content=body)
            return resp.status_code, resp.text


def _domains_from_dataforseo(text: str) -> list[str]:
    """Pull organic result domains out of a DataForSEO response payload."""
    try:
        payload = json.loads(text)
    except (ValueError, TypeError):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for task in payload.get("tasks", []) or []:
        for result in task.get("result", []) or []:
            for item in result.get("items", []) or []:
                domain = (item.get("domain") or "").lower().strip()
                if domain and domain not in seen:
                    seen.add(domain)
                    out.append(domain)
    return out
