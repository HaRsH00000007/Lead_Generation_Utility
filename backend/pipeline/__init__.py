"""Queue-based lead pipeline (Phases 1-3 of the scaling plan).

This package replaces the "run" as the unit of work. Four stages connected by
durable queues, each independently scalable:

    feeders    -> discovery queue   candidate domains from many sources
    frontier   -> crawl queue       canonicalize, dedupe, schedule
    crawler    -> quality queue     bounded per-domain crawl + extraction
    quality    -> companies/contacts tables (globally unique)

The extraction layer under ``app.scraper`` is imported as a library; nothing
in this package re-implements fetching policy, extraction or scoring. The
legacy FastAPI application keeps working unchanged beside it.
"""
