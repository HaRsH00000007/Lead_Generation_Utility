"""Registry feeder - bulk official company registries.

Government and standards bodies publish tens to hundreds of millions of legal
entities: GLEIF (global LEIs), UK Companies House bulk, India MCA, US state
Secretary-of-State files, OpenCorporates. Many include a website or enough
identity (name + address) to match one. These are free or cheap, enormous, and
authoritative for the *existence* of a company.

This feeder reads a normalized CSV/JSONL seed file (whatever an ingestion
script produced from a given registry dump) and emits candidates. A registry
row without a website is still useful: it becomes a company shell the crawler
and matchers can later attach a domain to. Here we only emit rows that carry a
website, since the crawl stage needs a domain to fetch.
"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import AsyncIterator

from ..frontier import Candidate
from .base import Feeder, FeederUnavailable


class RegistryFeeder(Feeder):
    name = "registry"

    def __init__(self, seed_file: str, source_label: str = "", batch_size: int = 1000):
        self._path = Path(seed_file)
        self._batch = batch_size
        self._streamed = False
        if source_label:
            self.name = source_label
        if not self._path.exists():
            raise FeederUnavailable(f"registry seed file not found: {seed_file}")

    def available(self) -> bool:
        return self._path.exists()

    def handles(self, query: dict) -> bool:
        # The seed file is a whole dataset, not a per-query result: stream it
        # once per run no matter how many queries are configured.
        return not self._streamed

    async def candidates(self, query: dict) -> AsyncIterator[list[Candidate]]:
        """Stream the seed file. ``query`` may carry {"industry", "country"}.

        Expected columns (case-insensitive, extras ignored): website (or url),
        name, industry, city, country, phone.
        """
        self._streamed = True
        industry = query.get("industry", "")
        country = query.get("country", "")
        batch: list[Candidate] = []
        with self._path.open(encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            lower = {name: (name or "").lower() for name in (reader.fieldnames or [])}
            for row in reader:
                low = {lower.get(k, k): v for k, v in row.items()}
                website = (low.get("website") or low.get("url") or "").strip()
                if not website:
                    continue
                batch.append(Candidate(
                    url=website,
                    source=self.name,
                    name=(low.get("name") or "").strip(),
                    industry=(low.get("industry") or industry).strip(),
                    city=(low.get("city") or "").strip(),
                    country=(low.get("country") or country).strip(),
                    phone=(low.get("phone") or "").strip(),
                ))
                if len(batch) >= self._batch:
                    yield batch
                    batch = []
        if batch:
            yield batch
