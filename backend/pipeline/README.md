# The Pipeline — scaling toward 1M unique companies/day

This package is Phases 1–3 of the scaling plan. It replaces the legacy tool's
"run" (one bounded, all-or-nothing job that holds everything in RAM) with a
**queue-connected pipeline** whose unit of work is a single company. Nothing is
lost on a crash, uniqueness is a database constraint, and every stage scales
horizontally.

The legacy FastAPI app under `app/` is untouched and still works; this package
lives beside it and imports its extraction layer (`app.scraper`) as a library.

```
 feeders ──▶ frontier ──▶ [crawl queue] ──▶ crawl workers ──▶ [quality queue] ──▶ quality workers ──▶ companies + contacts
 (Phase 2)   (Phase 1)                       (Phase 3)                             (Phase 3)            (globally unique)
```

## The four stages

| Stage | File | Job |
|---|---|---|
| **Feeders** | `feeders/` | Turn external sources into candidate companies. Common Crawl (free, web-scale), SERP (bought, precise), the legacy directory engine, and bulk registries. |
| **Frontier** | `frontier.py` | The one door into the universe. PSL-canonicalizes the domain, rejects platforms/social/unsafe, upserts the `companies` row, and queues a crawl only for a new or refresh-due company. Uniqueness = the `companies.domain` constraint. |
| **Crawl** | `crawler_worker.py` | Claim a domain, run the existing polite crawler + extractor, enqueue the leads. Retry-safe: it never touches uniqueness. |
| **Quality** | `quality.py` | Fold leads into `contacts` under the unique-email constraint — enrich on re-sighting, never duplicate. Optional MX verification. Low scores are flagged, never dropped. |

The **durable queue** (`queue.py`, the `tasks` table) is what makes a crash
lose nothing: a claim is a lease with a visibility timeout, a dead worker's work
is reclaimed, and a task that keeps failing dead-letters instead of looping.

## Quick start (dev, free feeders, SQLite)

```bash
cd backend
python -m pipeline.cli init

# Discover from whatever feeders are configured (see queries.example.json)
python -m pipeline.cli discover --queries pipeline/queries.example.json

# Crawl + quality everything currently queued, then stop (deterministic)
python -m pipeline.cli drain

# Or run a long-lived worker fleet for N seconds (0 = until Ctrl-C)
python -m pipeline.cli work --seconds 600 --crawl-workers 8 --quality-workers 2

python -m pipeline.cli status
python -m pipeline.cli export --companies companies.csv --contacts contacts.csv
```

## Production (Postgres, full feeders, a fleet)

1. **Point at Postgres** — set `PIPELINE_DATABASE_URL=postgresql+psycopg://…`.
   Nothing else changes: all uniqueness is in constraints, so the engine swap is
   transparent. The single-writer SQLite ceiling disappears and many worker
   processes can claim concurrently (the claim is a guarded conditional update,
   which upgrades to `FOR UPDATE SKIP LOCKED` on Postgres).
2. **Turn on the paid feeders** — set `PIPELINE_DATAFORSEO_LOGIN` /
   `PIPELINE_DATAFORSEO_PASSWORD` for SERP discovery; drop normalized registry
   dumps where `queries.json` points its `RegistryFeeder`. Free feeders keep
   running whether or not these are set.
3. **Run the fleet** — start `pipeline.cli work` on as many machines as you
   need; they all claim from the same queue. 10–20 worker processes reach
   60–100 pages/sec. Run `pipeline.cli discover` on a schedule to keep the
   frontier fed.
4. **Enable MX verification** — set `PIPELINE_VERIFY_MX=true` (install
   `dnspython` for true MX lookups; without it, an implicit A-record check is
   used).

## Every setting (env, `PIPELINE_` prefix)

| Variable | Default | Meaning |
|---|---|---|
| `PIPELINE_DATABASE_URL` | `sqlite:///…/pipeline.db` | its own DB, separate from the legacy tool |
| `PIPELINE_CRAWL_WORKERS` | 8 | concurrent per-domain crawls per process |
| `PIPELINE_QUALITY_WORKERS` | 2 | concurrent quality consumers |
| `PIPELINE_PAGES_PER_DOMAIN` | 6 | crawl budget per company (breadth over depth at fleet scale) |
| `PIPELINE_RECRAWL_AFTER_DAYS` | 90 | refresh window; fresher companies aren't re-queued |
| `PIPELINE_CLAIM_TIMEOUT_SECONDS` | 600 | lease length before a claim is reclaimable |
| `PIPELINE_MAX_TASK_ATTEMPTS` | 3 | claims before a task dead-letters |
| `PIPELINE_VERIFY_MX` | false | MX-check every contact domain |
| `PIPELINE_MIN_CONTACT_SCORE` | 0 | below this a contact is stored flagged, never dropped |
| `PIPELINE_DATAFORSEO_LOGIN` / `_PASSWORD` | "" | enables the SERP feeder |
| `PIPELINE_COMMON_CRAWL_INDEX` | `CC-MAIN-2026-26` | which monthly index to mine |

## What this fixes from the audit

* **No more total loss on a crash** — work is durable per task, contacts are
  stored per company, not in one end-of-run transaction.
* **"Unique company" is now a real, enforced unit** — `companies.domain`
  (PSL-canonical) is globally unique; re-discovery is an upsert. The headline
  metric `pipeline.cli status → unique_companies` is countable and honest.
* **Discovery is a portfolio, not a 25-directory registry** — Common Crawl
  alone can surface tens of millions of candidate domains for the crawler to
  verify; that is the lever that makes 1M/day reachable during backfill.
* **Enrichment beats skipping** — a richer re-crawl improves the stored
  contact instead of being dropped by a CSV merge.

## Discovery at volume: the two Common Crawl feeders

There are two ways to mine Common Crawl, and the difference decides your ceiling:

* **`common_crawl`** — the public HTTP index (`index.commoncrawl.org`). Zero
  setup, but it **rate-limits one IP**: fine for targeted lookups and small
  pulls, useless for bulk. Use it to sample, not to harvest.
* **`common_crawl_columnar`** — the same crawl as a columnar Parquet index on
  `data.commoncrawl.org`, queried with DuckDB. The table is sorted by
  `url_surtkey` (reversed host), so a query for an industry gTLD becomes a
  surt-range scan that DuckDB prunes to just the relevant parts — one pass
  returns *every* `.cpa` / `.tax` / `.accountant` domain in the crawl. A single
  query works and is fast (~30 s); **the public data host also throttles an IP
  that runs many concurrent scans**, so the feeder keeps concurrency low, backs
  off on 403/5xx, and serialises its own queries. That is enough for thousands
  from a fresh IP.

### The Google-query path (SERP by parameters)

To drive discovery by Google searches — millions of `<service> <place>` queries,
each returning its listed sites — you do **not** scrape Google (it blocks that;
we never fetch it). You buy the results from a SERP API and feed them to
`SerpFeeder` (set `PIPELINE_DATAFORSEO_LOGIN` / `PIPELINE_DATAFORSEO_PASSWORD`).

A single Google query caps at ~100 results, so breadth comes from the *number*
of queries. `pipeline.query_matrix` builds them from parameters — the cartesian
product of service terms × places × modifiers:

```bash
# tens of thousands of queries from the starter US cities
python -m pipeline.query_matrix --out serp_queries.json
# millions: pass the full US ZIP/city list (one per line)
python -m pipeline.query_matrix --places-file us_zips.txt --out serp_queries.json
python -m pipeline.cli discover --queries serp_queries.json   # needs a SERP key
```

Each query costs one SERP search (~$0.50–$3 per 1,000). The results dedupe to
unique domains, which the crawl/quality half turns into contacts unchanged.
Common Crawl (below) returns similar domains for free; use SERP when you
specifically want Google's ranked results for each query.

### The lakhs/day path: run the same query in-AWS

The per-IP throttle disappears inside AWS. The columnar index is a Glue/Athena
table, so lakhs/day is one SQL statement with no throttle, ~minutes, ~$5–20:

```sql
-- AWS Athena. One pass returns every accounting-gTLD domain in the crawl.
SELECT DISTINCT url_host_registered_domain
FROM   "ccindex"."ccindex"
WHERE  crawl = 'CC-MAIN-2026-34'
  AND  subset = 'warc'
  AND  fetch_status = 200
  AND  url_host_tld IN ('cpa','tax','accountant','accountants');
```

Export that to a CSV and feed it through `RegistryFeeder` (`seed_file`), or point
the columnar feeder at S3 from an in-region box (no egress throttle). Either way
the crawl/quality/uniqueness half of the pipeline is unchanged — only the
discovery input gets bigger.

## Honest scale note

1M *unique* companies/day is a **backfill** throughput for building the company
universe fast (Common Crawl + registries + SERP), after which the steady state
is new-domain feeds plus refresh of the stock — see the plan artifact. The
architecture here is built for exactly that shape: bounded, resumable,
horizontally scalable, and uniqueness-enforcing at any size.

**Measured:** the columnar feeder returned real US CPA firms from the live index
in ~30 s; an end-to-end free run banked 341 unique companies and 125 contacts
(97 named) with no credentials. Thousands/day come from a fresh-IP columnar pull;
lakhs/day come from the in-AWS query above.
