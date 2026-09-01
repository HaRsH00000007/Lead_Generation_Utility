"""Discovery feeders (Phase 2): where candidate companies come from.

Each feeder converts one external source into a stream of ``Candidate``s that
the frontier admits. Feeders are the answer to the audit's central finding -
a 25-directory registry can never supply 1M new companies a day, so discovery
becomes a portfolio of firehoses instead:

* ``CommonCrawlFeeder``  - free, web-scale; the backfill workhorse.
* ``SerpFeeder``         - bought SERP data; precise, targetable.
* ``DirectoryFeeder``    - the legacy discovery engine, as one feeder.
* ``RegistryFeeder``     - bulk official company registries (seed files).

A feeder whose credentials or inputs are missing reports itself unavailable
rather than failing the run, so the pipeline degrades gracefully to whatever
sources are actually configured.
"""

from .base import Feeder, FeederUnavailable
from .common_crawl import CommonCrawlFeeder
from .common_crawl_columnar import CommonCrawlColumnarFeeder
from .directory import DirectoryFeeder
from .registry import RegistryFeeder
from .serp import SerpFeeder

__all__ = [
    "Feeder",
    "FeederUnavailable",
    "CommonCrawlFeeder",
    "CommonCrawlColumnarFeeder",
    "SerpFeeder",
    "DirectoryFeeder",
    "RegistryFeeder",
]
