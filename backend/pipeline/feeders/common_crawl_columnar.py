"""Common Crawl *columnar* feeder - the throttle-free volume workhorse.

The public HTTP index (``CommonCrawlFeeder``) rate-limits one IP, so it cannot
sustain bulk pulls. The same crawl is also published as a columnar Parquet
index on ``data.commoncrawl.org`` with no auth and no throttle. This feeder
queries it with DuckDB over HTTPS and streams distinct registered domains.

The table is sorted by ``url_surtkey`` (reversed host, e.g. ``cpa,firm)/path``),
and every Parquet part carries min/max stats on that column. So a query for an
industry gTLD becomes a *surt-range* predicate - ``url_surtkey >= 'cpa,' AND
< 'cpb'`` - which DuckDB uses to prune to just the parts covering that range,
reading a few GB instead of the whole ~300 GB index. One such pass returns
every ``.cpa`` (or ``.tax`` / ``.accountant`` / ...) domain in the crawl -
tens of thousands - which is the honest path to lakhs/day that the throttled
HTTP endpoint cannot provide.

DuckDB is an optional dependency: without it the feeder reports itself
unavailable and the pipeline runs on its other feeders. For the very largest
pulls, the same query runs server-side on AWS Athena over the identical table.
"""

from __future__ import annotations

import asyncio
import gzip
import time
import urllib.error
import urllib.request
from typing import AsyncIterator

from ..config import get_pipeline_settings
from ..frontier import Candidate
from .base import Feeder

#: One scan at a time across all this feeder's queries in a run: the public
#: endpoint throttles an IP that runs several bulk scans concurrently.
_SCAN_LOCK = asyncio.Lock()

_PATHS_URL = ("https://data.commoncrawl.org/crawl-data/"
              "{index}/cc-index-table.paths.gz")
_DATA_BASE = "https://data.commoncrawl.org/"


def _surt_range(tld: str) -> tuple[str, str]:
    """[lo, hi) over ``url_surtkey`` covering exactly one TLD.

    A surtkey for ``firm.cpa`` is ``cpa,firm)...``; every such key is
    ``>= 'cpa,'`` and ``< 'cpa-'`` (``-`` = 0x2D is the byte after ``,`` =
    0x2C), so the half-open range isolates the TLD for part pruning.
    """
    lo = f"{tld},"
    hi = f"{tld}-"
    return lo, hi


class CommonCrawlColumnarFeeder(Feeder):
    name = "common_crawl_columnar"

    def __init__(self, query_runner=None, batch_size: int = 1000):
        # query_runner(sql, params) -> list[tuple]; injected in tests so the
        # feeder logic is exercised without DuckDB or the network.
        self._runner = query_runner
        self._batch = batch_size
        self._settings = get_pipeline_settings()
        self._parts: list[str] | None = None

    def available(self) -> bool:
        if self._runner is not None:
            return True
        try:
            import duckdb  # noqa: F401
        except Exception:
            return False
        return True

    def handles(self, query: dict) -> bool:
        # Driven by an industry gTLD (or explicit surt range), not a URL pattern
        # or a search term.
        return bool(query.get("cc_tld") or query.get("surt_lo"))

    def _indexes(self) -> list[str]:
        raw = self._settings.common_crawl_indexes.strip()
        if raw:
            return [i.strip() for i in raw.split(",") if i.strip()]
        return [self._settings.common_crawl_index]

    def _fetch_paths(self, index: str) -> str:
        url = _PATHS_URL.format(index=index)
        delay = 2.0
        for attempt in range(4):
            try:
                with urllib.request.urlopen(url, timeout=60) as resp:
                    return gzip.decompress(resp.read()).decode()
            except urllib.error.HTTPError as exc:
                if exc.code in (403, 429, 500, 503) and attempt < 3:
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise
        return ""

    def _warc_parts(self) -> list[str]:
        if self._parts is not None:
            return self._parts
        # Union the warc parts across every configured monthly crawl. The
        # surt-range predicate prunes each month's parts, so unioning months
        # widens coverage (a firm missing one month, present another) without
        # scanning whole crawls.
        parts: list[str] = []
        for index in self._indexes():
            listing = self._fetch_paths(index)
            parts.extend(
                _DATA_BASE + line.strip()
                for line in listing.splitlines()
                if "subset=warc" in line and line.strip().endswith(".parquet")
            )
        self._parts = parts
        return self._parts

    def _run(self, lo: str, hi: str, limit: int | None) -> list[str]:
        if self._runner is not None:
            return [r[0] for r in self._runner(lo, hi, limit)]
        import duckdb
        con = duckdb.connect()
        con.execute("INSTALL httpfs; LOAD httpfs;")
        con.execute("SET http_timeout=180000;")
        # The public endpoint rate-limits an IP that opens too many range
        # requests at once, so keep concurrency low and retry transient 403/5xx
        # rather than firing hundreds of parallel GETs. For unthrottled bulk,
        # run this query in-AWS (Athena over the same table, or S3 same-region).
        con.execute("SET threads=4;")
        con.execute("SET http_retries=5;")
        con.execute("SET http_retry_wait_ms=1000;")
        parts = self._warc_parts()
        file_list = "[" + ",".join(f"'{p}'" for p in parts) + "]"
        sql = (
            "SELECT DISTINCT url_host_registered_domain "
            f"FROM read_parquet({file_list}) "
            "WHERE url_surtkey >= ? AND url_surtkey < ? "
            "AND fetch_status = 200"
        )
        if limit:
            sql += f" LIMIT {int(limit)}"
        return [r[0] for r in con.execute(sql, [lo, hi]).fetchall()]

    async def candidates(self, query: dict) -> AsyncIterator[list[Candidate]]:
        """``query`` = {"cc_tld": "cpa", "industry": "...", "country": "US"}.

        Or an explicit ``surt_lo``/``surt_hi`` for a non-TLD range. Emits the
        distinct registered domains the columnar index holds for that range.
        """
        import asyncio

        tld = query.get("cc_tld", "")
        if tld:
            lo, hi = _surt_range(tld)
        else:
            lo, hi = query.get("surt_lo", ""), query.get("surt_hi", "")
        if not lo or not hi:
            return
        industry = query.get("industry", "")
        country = query.get("country", "")
        limit = query.get("limit")

        # DuckDB is blocking; keep the event loop free. One scan at a time
        # (the lock) so several TLD queries in a run don't trip the IP throttle.
        async with _SCAN_LOCK:
            domains = await asyncio.to_thread(self._run, lo, hi, limit)

        batch: list[Candidate] = []
        seen: set[str] = set()
        for domain in domains:
            domain = (domain or "").strip().lower()
            if not domain or domain in seen:
                continue
            seen.add(domain)
            batch.append(Candidate(url=f"https://{domain}/", source=self.name,
                                   industry=industry, country=country))
            if len(batch) >= self._batch:
                yield batch
                batch = []
        if batch:
            yield batch
