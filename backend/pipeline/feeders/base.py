"""Feeder contract.

A feeder is an async iterator of ``Candidate`` batches. Batching lets the
frontier admit thousands at a time (one transaction envelope, one set of
dedup checks) instead of row-by-row.
"""

from __future__ import annotations

import abc
from typing import AsyncIterator

from ..frontier import Candidate


class FeederUnavailable(Exception):
    """Raised at construction when a feeder lacks its credentials/inputs."""


class Feeder(abc.ABC):
    #: Stable identifier recorded on every company this feeder discovers, and
    #: the key in the per-source yield ledger.
    name: str = "feeder"

    @abc.abstractmethod
    def available(self) -> bool:
        """Whether this feeder can actually run right now."""

    def handles(self, query: dict) -> bool:
        """Whether this query is shaped for this feeder.

        Discovery runs every feeder over every query, so a feeder must decline
        queries meant for another kind - a URL ``pattern`` belongs to an index
        feeder, a ``term``/``location`` cell to a search/directory feeder.
        Feeding the wrong shape wastes a request (an empty Common Crawl pattern
        fetches the whole index) or hangs. The default accepts everything.
        """
        return True

    @abc.abstractmethod
    async def candidates(self, query: dict) -> AsyncIterator[list[Candidate]]:
        """Yield batches of candidates for one discovery request.

        ``query`` is feeder-specific: a vertical+geo cell for SERP, a URL
        prefix for Common Crawl, a source URL for the directory engine.
        """
        raise NotImplementedError
        yield  # pragma: no cover - makes this an async generator
