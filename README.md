# Lead Generation URL Scraper

A standalone **Lead Discovery & Extraction Engine**.

You give it either a **search query** or one or more **public webpage URLs**. It
works out which you meant, finds the companies, crawls their public pages,
extracts B2B contact information, then cleans, deduplicates, scores and presents
the results for email marketing.

```
                          INPUT DETECTOR
                                |
        +-----------------------+-----------------------+
        |                       |                       |
   Search Query          Search-engine URL         Public URL
        |                       |                       |
        |               Extract the query               |
        |               (the engine is                  |
        |                never fetched)                 |
        +-----------+-----------+                       |
                    |                                   |
          CUSTOM SOURCE DISCOVERY                        |
      query expansion → source registry                  |
      → source selection → directory                     |
      scrapers (paginated) → profile pages               |
                    |                                   |
                    +------------+----------------------+
                                 |
                          COMPANY DOMAINS
                                 |
                    Website Crawler (/team, /contact, …)
                                 |
                        Contact Extraction
                                 |
                Normalize → Score → Deduplicate → Store
                                 |
                         Filter → Export
```

This project is entirely self-contained and shares no code or database with any
other lead generation application.

---

## Two ways to run it

This repository now contains **two front ends over one extraction engine**:

1. **The interactive tool** (`backend/app/`, `frontend/`) — the FastAPI app and
   UI described in the rest of this document. You paste a query or URLs, watch a
   run, and work its leads. Best for targeted, human-in-the-loop discovery.

2. **The pipeline** (`backend/pipeline/`) — a queue-based, horizontally
   scalable system built for **high-volume harvesting toward ~1M unique
   companies/day**. It replaces the "run" with a durable work queue, enforces
   company/contact uniqueness with database constraints (not a CSV merge), and
   pulls candidates from a portfolio of discovery *feeders* (Common Crawl, SERP
   APIs, the directory engine, bulk registries) instead of a fixed source
   registry. It imports this project's extraction layer as a library and shares
   no state with the interactive tool. **See [`backend/pipeline/README.md`](backend/pipeline/README.md).**

   ```bash
   cd backend
   python -m pipeline.cli init
   python -m pipeline.cli discover --queries pipeline/queries.example.json
   python -m pipeline.cli drain          # or: work --seconds 600
   python -m pipeline.cli status
   python -m pipeline.cli export --contacts contacts.csv
   ```

The rest of this document describes the interactive tool.

---

## What it does and does not do

**In scope:** discovery, extraction, cleaning, scoring, staging, export.

**Out of scope:** sending email. This utility never contacts a lead.

**Never implemented, by design:**

- CAPTCHA solving or anti-bot circumvention
- Login, authentication or paywall bypass
- Stealth/browser-impersonation techniques
- Private-data extraction or credential harvesting
- Request flooding

The crawler identifies itself honestly, respects `robots.txt`, rate-limits per
host, and stays inside the domains it is given. When a site blocks it, the run
records `BLOCKED` and moves on — it never pretends a blocked page succeeded.

---

## Quick start

Requires Python 3.10+ and Node 18+.

```bash
# 1. Backend
cd backend
python -m pip install -r requirements.txt
cp .env.example .env          # optional; sensible defaults are built in
python -m uvicorn app.main:app --reload --port 8000

# 2. Frontend (separate terminal)
cd frontend
npm install
npm run dev                   # http://localhost:5173
```

The Vite dev server proxies `/api` to `http://127.0.0.1:8000`.

**Single-process deployment.** Build the UI and FastAPI will serve it directly:

```bash
cd frontend && npm run build
cd ../backend && python -m uvicorn app.main:app --port 8000
# the whole tool is now at http://127.0.0.1:8000
```

### Tests

```bash
python -m pytest            # from the project root; 751 tests, no network access
```

Every measured defect in this README is pinned by a regression test: the
asset-filename false positives, the per-stage browser budgets, the geography
fields, the profile-cache hit path, and multi-URL input routing.

---

## How to use it

Type what you want and press **Start Discovery**. Three kinds of input are
accepted, and the type is detected automatically (you can override it with the
**Input type** control):

| You type | Detected as | What happens |
|---|---|---|
| `Law firms in New York City` | `SEARCH_QUERY` | The query is expanded and matched against the source registry; the selected public directories are scraped. |
| `https://www.google.com/search?q=Law+firms+in+New+York+City` | `SEARCH_URL` | The `q` parameter is read and used as the query. **Google is not fetched.** |
| `https://www.chambers-associate.com/law-firms/...` | `PUBLIC_WEBPAGE` | The page is fetched and crawled directly, exactly as before. |
| Several URLs, one per line | `PUBLIC_WEBPAGE` | Every page is crawled in one run — see *Several URLs at once* below. |

**Check input** previews what will happen. For the two search inputs it answers
entirely offline — no HTTP request is made at all — and shows the parsed intent,
the expanded queries, the sources that would be scanned, and the ones that would
be skipped and why.

**Target leads** widens discovery (more sources, more domains). It is a budget,
not a promise: see *No guarantees about volume* below.

### Several URLs at once

**Public URL** mode takes a list, not one address. Paste one URL per line (or
separate them with commas or semicolons); list decoration like `1.` or `-` is
stripped, and the same URL twice is crawled once.

```
https://clutch.co/hr/recruiting
https://themanifest.com/hr/recruiting
https://www.goodfirms.co/directory/hr
```

The whole list is one run, and it behaves as one run rather than three:

* **Companies are merged.** A firm listed by all three directories is crawled
  once, not three times, and produces one set of leads.
* **The budgets are shared.** `max_domains`, the page budget and the directory
  profile budget belong to the run, so ten directories cannot cost ten times a
  single directory's crawl. Pages are read in the order you listed them, so the
  budget is spent on your first choices.
* **One bad page costs only itself.** A URL that is blocked, 404s or times out
  is recorded in the run notes and the failure breakdown, and the rest of the
  list still runs. A single-URL run that cannot be read still fails, because
  there would be nothing left to do.
* **Non-URLs and search engines are reported, not run.** A line that is not a
  URL, or a Google/Bing results URL pasted among the directories, is listed
  under *Not crawled* with the reason. Search engines are still never fetched.

**Check input** preflights every URL in parallel and shows, per URL, whether it
could be read and how many company domains are visible on it — before the run
starts.

Auto Detect handles a pasted list too, as long as every line is a URL. Anything
less certain is read as a search query, as before.

### Which source pages work best

| Source type | Typical yield |
|---|---|
| A single company website | **Best per-lead quality** — the firm's own site is crawled (`/team`, `/attorneys`, `/contact`), usually giving named people with titles |
| "Find a professional" and member listings | **Best volume** — many companies, often with profile pages |
| Business / association / industry directories | Good — many companies, each with its own website |
| Category and location pages | Good |
| A search query, or a search-engine URL | Depends entirely on registry coverage — see *Source discovery* below |

When the pasted page represents a **single organisation**, that organisation's
own domain is crawled first, at top priority. When it lists **many**
organisations, the source site is not crawled (only its pagination is followed),
because its own addresses are not prospects.

**Aggregators and site infrastructure are never followed as prospects.** Links to
Avvo, Martindale, Best Lawyers, Yelp, and to accessibility widgets, booking
tools, analytics and web-design agencies are excluded — following them produces
large volumes of off-target records. If you want one of those directories, paste
it as the source yourself.

Note that most commercial legal directories (Justia, FindLaw, SuperLawyers,
Lawyers.com) return HTTP 403 to non-browser clients, so they cannot be used as
sources. Bar associations, chambers of commerce and individual firm websites
work reliably.

### About Google URLs

Pasting a Google search URL used to fail with `ROBOTS_BLOCKED`, because the tool
tried to fetch the results page. It no longer does.

A search-engine URL is now treated purely as a **statement of intent**. The `q`
parameter is read out of the address, the URL is discarded, and the query is
handed to the source-discovery engine. **No request is ever sent to the search
engine**, so there is no robots.txt to obey, no interstitial to meet and nothing
to bypass. `https://www.google.com/search?q=Law+firms+in+New+York+City` and
typing `Law firms in New York City` produce byte-identical intent.

A search-engine URL that carries no query (`https://www.google.com/`) is rejected
with an explanation rather than fetched.

This behaviour is enforced by tests that assert at the HTTP layer: `respx`
records every outbound request, and the suite fails if any of them reaches a
search engine.

---

## Source discovery

For a search input, the sources are found by the engine rather than supplied by
you:

```
StructuredIntent
  → query_expander    synonyms, sub-areas, "<type> directory <city>" terms
  → source_registry   the public sources we know how to mine
  → source_selector   ranked for this industry + country
  → source_discovery  concrete entry URLs from each source's own templates
  → scrapers/         DirectoryScraper, ListingScraper, GenericPublicPageScraper
  → BusinessCandidate list → company domains
```

`Law firms in New York City` expands to ~48 variations, including `law offices
New York City`, `attorneys Manhattan`, `law firms Brooklyn`, `lawyer directory
New York City`. The expansion is generic: `dentists in Boston` produces `dental
practices Boston`, `orthodontists Cambridge`, `dentist directory Boston`.

### Coverage is the honest limit

**The registry is the ceiling on what a search query can find.** The built-in
list is a small, verified-by-shape seed, not comprehensive coverage of the web.
Sources that disallow automated access — Yelp, Yellow Pages, Avvo and similar —
ship **disabled with a note explaining why**, and are reported as skipped rather
than being worked around.

Grow coverage by adding directories you have checked yourself:

```bash
cp backend/sources.example.json backend/sources.json
# edit, then restart the backend
```

Entries are merged over the built-ins, matched by `name`, so the same file also
corrects or disables a built-in source. `GET /api/leadgen/sources` lists what is
currently loaded, enabled and disabled.

### Directory profile resolution

Most directories do not link a business to its website. They link it to *its own
profile page on the directory*:

```
/law-firms/new-yorks-top-law-firms        listing
  -> /king-spalding/true-picture/3635/1   profile - still the directory
    -> https://www.kslaw.com              the firm
```

Treating that middle URL as the company's website is wrong twice over: the
firm's real site never gets crawled, and every contact scraped from the
directory is attributed to the wrong organisation. So every link is classified
first:

| Kind | Meaning | Crawled? |
|---|---|---|
| `DIRECTORY_LISTING` | many businesses on one page | paginated |
| `DIRECTORY_PROFILE` | one business, on the directory | opened, then resolved |
| `COMPANY_WEBSITE` | the business's own domain | yes |
| `SOCIAL_PROFILE` | LinkedIn, Facebook, X | stored as a field |
| `IRRELEVANT` | login, privacy, assets | never |

`ProfileResolver` then opens each profile and picks the company's website by
scoring the external links on it — explicit labels ("Learn more about the
firm"), a link to the domain root, name similarity, corroborating link count —
while excluding the directory's own family of domains, social networks,
applicant-tracking systems and footer "site built by" credits. If nothing
qualifies, the profile resolves to **no website** and is reported as such
rather than falling back to whatever happened to be linked.

It is generic by construction: it keys off URL shape, link labels and
structured data, never off a particular directory. Any source shaped
`directory → internal profile → external website` is handled.

Contacts printed on a profile page are kept too, but only addresses on the
**company's own domain**. A Chambers profile prints the directory's editorial
contact on every firm's page; attributing that to each firm would manufacture
dozens of wrong leads.

### The profile cache

A profile that has already been resolved is answered from `profile_cache`
instead of being fetched again. Directories cap how much one session may read,
so spending that budget on work already done is the difference between reaching
the tail of a directory and looping over its first pages forever.

Only settled answers are cached as final: `RESOLVED` (a company website was
found) and `NO_WEBSITE` (the profile opened and published none). `BLOCKED` and
`FAILED` are offered back for retry, because a later run has a fresh budget.

A cache hit must be marked resolved, or it is silently discarded downstream —
`apply_to_candidate` only copies a website onto a candidate for a resolved
profile. That bug made every rerun over a known directory read back hundreds of
cached domains and queue **zero** of them, and it is covered by regression tests
now. Cache hits are also excluded from the "profiles failed" counter, where they
used to be reported as failures.

### Pagination

Listing pages are followed past page 1 — `?page=2`, `/page/2`, `rel="next"`,
"Next" buttons and numbered links. Once a paginated URL shape is proven by a
real link, further pages are generated arithmetically to fill the budget. A URL
that shows no sign of pagination is never given a fabricated `?page=2`.

---

## Crawling engines

Fetching is a swappable layer. Everything above it — discovery, the scrapers,
the profile resolver, extraction — talks to `BaseWebCrawler` and never imports a
crawling library, so the engine can change without touching them.

```
Fetcher        policy: SSRF guard, robots.txt, per-host limits, retries
   |
   v
BaseWebCrawler                 <- what the rest of the app depends on
   |
   +-- HttpxWebCrawler         plain async HTTP
   +-- Crawl4AIWebCrawler      real browser (Crawl4AI + Playwright)
```

**Policy runs before any engine.** The SSRF guard and robots.txt live in
`Fetcher` and are applied to a URL *before* it reaches an engine, so adding a
browser cannot become a way around the checks plain HTTP was subject to. Tests
assert this directly: a robots-disallowed or private-address URL never reaches
the browser at all.

### Choosing an engine

| `CRAWLER_ENGINE` | Behaviour |
|---|---|
| `auto` *(default)* | HTTP first; render in a browser only when HTTP returns nothing usable |
| `httpx` | HTTP only — the behaviour this project shipped with |
| `crawl4ai` | Browser for every page. Correct for JS-heavy sources, far slower |

`auto` exists because most pages do not need a browser and a browser page costs
roughly a hundred times an HTTP GET. A page is escalated when it comes back
`JS_REQUIRED`, `BLOCKED` or `HTTP_403` — or when it returns **200 with almost no
readable text**, which is the ordinary client-rendered case and is invisible to
status codes.

Measured on `quotes.toscrape.com/js`, whose content is injected by JavaScript:

| Engine | Visible text extracted | Browser pages |
|---|---|---|
| `httpx` | 74 characters | 0 |
| `auto` | **1,495 characters** | 1 |
| `auto` on the server-rendered page | 1,664 characters | **0** |

Escalation is bounded (`CRAWLER_MAX_BROWSER_PAGES_PER_RUN`, default 150), and if
the rendered page carries no more text than HTTP did, the original result is
kept — a browser that adds nothing should not also hide the honest status.

### Batching, and why HTTP is not batched

The per-domain crawl takes a *round* of URLs off the priority queue rather than
one at a time, so any browser work in that round can be grouped into a single
dispatched `arun_many()` pass. How large a round is depends on what the domain
has shown it needs:

| Path | Round size | Why |
|---|---|---|
| HTTP | `CRAWLER_BATCH_SIZE`, default **1** | batching measurably loses — see below |
| Browser | `CRAWLER_BROWSER_BATCH_SIZE`, default **4** | 3.5× faster, flat memory |

**Browser batching pays.** Eight pages on one domain, browser-rendered:

| | Time | Throughput | RSS |
|---|---|---|---|
| sequential `crawl()` | 11.0s | 44 pages/min | 97 → 99 MB |
| `crawl_many()`, 4 sessions | 3.1s | 153 pages/min | 101 → 102 MB |
| `crawl_many()`, 8 sessions | 2.1s | 224 pages/min | 103 → 103 MB |

**HTTP batching does not.** Measured over 20 real law-firm domains:

| batch | time | pages | emails | failures |
|---|---|---|---|---|
| 1 | 169.8s | 79 | 245 | 28 |
| 3 | 158.9s | 70 | 208 | 37 |
| 5 | 172.4s | 40 | **46** | 60 |
| 10 | 174.4s | 34 | 47 | 66 |

81% of the emails gone, for a 0.99× "speedup". The cause was not rate limiting:
`HTTP_404` rose from 3 to 17 on a six-domain probe. A domain's queue is seeded
with *speculative* paths — `/contact`, `/contactus`, `/our-team` — and most do
not exist. Fetched one at a time, the first real page's own links immediately
outrank the remaining guesses, so they are never fetched. A batch pops five
guesses before any result returns and spends the page budget on 404s.

The fix is not to give up on batching but to stop clustering guesses: **a round
takes at most one speculative URL**, and defers the rest at their original
priority. That brought batch=5 back from 16 pages / 17 404s to 27 pages / 5
404s, level with sequential.

Even so, HTTP rounds stay at 1, because after the fix batching still bought no
time at all (53.6s / 53.7s / 55.1s at batch 1 / 3 / 5). Per-host concurrency and
the per-host delay bound same-host requests by design, so there is nothing for a
bigger round to win — and a slightly stale queue still costs a little yield.
The browser path has no such bound, which is exactly why it gains 3.5×.

### Configuration

All crawler settings live in `app/crawler/config.py` and read from the
environment with a `CRAWLER_` prefix:

```bash
CRAWLER_ENGINE=auto
CRAWLER_HEADLESS=true
CRAWLER_MAX_CONCURRENCY=10
CRAWLER_PAGE_TIMEOUT=60000
CRAWLER_MAX_PAGES_PER_DOMAIN=12
CRAWLER_DISPATCHER=memory_adaptive     # or: semaphore
CRAWLER_MEMORY_THRESHOLD=80
CRAWLER_MAX_SESSIONS=8
CRAWLER_STREAM_RESULTS=true
CRAWLER_BATCH_SIZE=1                   # HTTP round size
CRAWLER_BROWSER_BATCH_SIZE=4           # round size once a domain needs rendering

# Per-stage browser budgets. See "Browser budgets are per stage" below.
CRAWLER_DIRECTORY_BROWSER_PAGES=120    # directory listing/search pages
CRAWLER_PROFILE_BROWSER_PAGES=700      # directory profile pages
CRAWLER_COMPANY_BROWSER_PAGES=180      # the companies' own sites
CRAWLER_MAX_BROWSER_PAGES_PER_RUN=1000 # run-wide backstop across all three
```

### Browser budgets are per stage

Browser pages are the expensive resource, so each stage of a run gets its own
allowance rather than drawing on one shared pool.

This is not a tuning preference; it was a measured bug. With a single global
ceiling of 150, directory listing pages spent the entire budget before profile
resolution began, and profile pages — the stage that actually yields company
websites — fell back to plain HTTP and collected 403s:

```
2,512 unique companies -> 2,524 profiles discovered -> 65 fetched -> 47 domains
```

97.4% of discovered companies never became a crawlable domain. With the budgets
split, the same query resolves 723 profiles and queues 150-300 domains.

Budgets are enforced per stage *and* against the run-wide ceiling, whichever
runs out first. A stage that exhausts its allowance logs
`fetch.escalation_budget_spent` and the page keeps its honest HTTP status; a
blocked source is recorded and skipped, never bypassed.

`discovery_report.browser_pages` on each job records where the budget actually
went, per stage.

Batch crawling goes through Crawl4AI's `arun_many()` with a
`MemoryAdaptiveDispatcher`, which reduces concurrency under memory pressure
rather than opening unbounded browser contexts. Results stream: each page is
handed to the caller as it completes, so progress is live.

`GET /api/leadgen/config` reports the active engine, whether Crawl4AI is
installed and whether a browser is actually usable.

### Installing the browser

Crawl4AI is optional at runtime. Without it — or without its browser binaries —
the application runs exactly as before over plain HTTP and says so.

```bash
pip install -r backend/requirements.txt
crawl4ai-setup            # downloads the browser and initialises Crawl4AI
crawl4ai-doctor           # verification
```

Extraction is unchanged: Crawl4AI supplies the page, and the existing
deterministic parser reads it. There is no LLM in the extraction path, and no
address is ever generated from a name.

---

## Architecture

```
backend/app/
├── main.py                  FastAPI app, SPA hosting, lifespan
├── config.py                every tunable, env-driven
├── constants.py             enums + keyword vocabularies
├── logging_config.py        structured JSON logging
├── api/routes.py            REST API
├── crawler/                 the swappable fetch engine
│   ├── base.py              BaseWebCrawler, PageResult, CrawlOptions
│   ├── config.py            CrawlConfig - every CRAWLER_* setting
│   ├── httpx_engine.py      HttpxWebCrawler (plain async HTTP)
│   └── crawl4ai_engine.py   Crawl4AIWebCrawler (browser; only import site)
├── db/                      engine, session, additive column migration
├── source/
│   ├── analyzer.py          input routing: query vs search URL vs webpage
│   ├── search_url.py        recognise a results URL, read its query
│   └── models.py            ParsedSource, SearchEngine
├── discovery/
│   ├── models.py            InputKind, StructuredIntent, SourceDefinition, …
│   ├── url_classifier.py    listing vs profile vs company vs social
│   ├── query_parser.py      phrase → StructuredIntent
│   ├── query_expander.py    synonyms, sub-areas, source-oriented terms
│   ├── source_registry.py   the public sources, + sources.json overrides
│   ├── source_selector.py   rank sources for one intent
│   ├── source_discovery.py  templates → concrete entry URLs
│   └── engine.py            orchestrates the whole discovery pass
├── scrapers/
│   ├── base.py              fetch/parse/paginate loop, shared helpers
│   ├── pagination.py        rel=next, ?page=, /page/N, synthesis
│   ├── directory.py         DirectoryScraper (many businesses per page)
│   ├── listing.py           ListingScraper (one profile page)
│   ├── company.py           CompanyWebsiteScraper
│   ├── profile_resolver.py  profile page -> the company's own website
│   └── generic.py           GenericPublicPageScraper
├── models/
│   ├── job.py               LeadJob, SourcePage, DiscoveredDomain, CrawlPage
│   ├── lead.py              Lead
│   └── schemas.py           Pydantic request/response models
├── scraper/
│   ├── validators.py        URL validation + SSRF guard, email validation
│   ├── fetcher.py           policy: SSRF, robots, rate limits, escalation
│   ├── parser.py            selectolax: text, meta, JSON-LD, cards, links
│   ├── source_analyzer.py   page-type classification + search-intent inference
│   ├── links.py             URL/domain normalisation, link scoring
│   ├── crawler.py           per-domain priority-queue crawl
│   ├── extractor.py         emails, phones, people, addresses, company
│   ├── normalizer.py        clean, uniform lead records
│   ├── deduplicator.py      email / person / domain level dedupe
│   └── scorer.py            transparent 0-100 scoring
└── services/
    ├── crawl_service.py     source analysis, domain discovery, orchestration
    ├── extraction_service.py the end-to-end pipeline
    ├── job_service.py       background jobs, cancellation, recovery
    ├── lead_service.py      filtering, sorting, facets
    └── export_service.py    CSV / Excel / JSON
```

**Database.** SQLAlchemy 2.0, SQLite by default, PostgreSQL-compatible — swap
`DATABASE_URL` and nothing else changes. JSON columns use the portable
`sqlalchemy.JSON` type; indexes cover every query the API makes.

**Schema upgrades.** `init_db()` adds any mapped column the database is missing
(`ALTER TABLE ADD COLUMN`, additive only), so an existing `leadgen.db` survives an
upgrade without losing leads. A real deployment would use Alembic.

**Jobs.** A crawl never runs inside an HTTP request. `POST /jobs` writes a row,
starts a background task and returns a `job_id`; the UI polls for live progress.
Jobs can be cancelled, time out, and are marked failed if the server restarts
mid-run.

---

## Extraction

Emails are read from every surface a public address can occupy:

- `mailto:` links, visible text, HTML attributes (`data-email`, `content`, …)
- JSON-LD and microdata
- HTML-entity encoded addresses (`&#64;`)
- Human-readable obfuscation: `john [at] example [dot] com`

**Nothing is ever fabricated.** A pattern-guessed address (`John Smith` +
`example.com` → `john.smith@example.com`) is *not* produced for the main table.
The `inferred_email` field exists and is clearly flagged, and it stays disabled
unless `ENABLE_INFERRED_EMAILS=true`.

**Asset filenames are not emails.** Responsive-image plugins produce strings
that satisfy every syntactic rule for an address:

```
logos-all@2x-1.png                 asset-3@300x-1-1024x951.webp
logos-mobile@2x-300x135.png        group-574@2x-1-<hash>.png.bv
```

In a benchmark run these were **12-38% of stored leads**. Three independent
rules reject them, so a new variant has to defeat all three: an asset extension
anywhere in the domain, a first label that is a pixel-density marker
(`2x-1`, `300x-1-1024x951`, or a density prefix followed by a cache-busting
hash), and a local part that is itself a filename. The rules are deliberately
narrow — `info@2xtechnology.com`, `png@designstudio.com`, `hello@js.example.com`
and `svg@svgator.com` all still validate — and every measured false positive is
pinned by a regression test.

**Name/email association** uses DOM proximity, strongest evidence first:

1. JSON-LD `Person` objects with an email
2. A profile/team card containing exactly one email
3. The email's own container — but only with a job title in the same block
4. The local part spelling the name out, corroborated elsewhere on the page

A name is never borrowed from an unrelated part of the page, and role addresses
(`info@`, `insurance@`) are never given a person's name.

Cloudflare-style protected addresses are detected and reported
(`has_protected_emails`), not decoded.

---

## Scoring

Every lead carries a 0-100 score and the list of reasons that produced it, shown
in the detail drawer. Weights are tuned so the signals shared by nearly every
lead (company info present, industry match) count for little, while the ones that
actually separate a great lead from a mediocre one dominate.

Positive: named contact, senior/relevant title, company-domain address, personal
rather than role mailbox, found on a team or profile page, structured extraction,
complete company information, industry and location match.

Negative: free email provider, generic role account, weak name association,
low relevance to the inferred intent, non-contactable mailbox (`noreply@`),
malformed or disposable address.

Role addresses are kept, not discarded — filtering them is the user's choice.

---

## Deduplication

- **Email** — one lead per address; provenance from every page is merged.
- **Person** — the same human at two addresses on one domain collapses to the
  better-scoring address, keeping the other on the record.
- **Domain** — `www.example.com`, `example.com/about` and `blog.example.com`
  all resolve to `example.com`.
- **Company** — deliberately *not* collapsed. Three partners at one firm are
  three leads.

---

## Provenance

Every lead records where it came from: `source_url`, `source_domain`,
`source_type`, `source_name`, `company_website`, `discovered_at`,
`discovered_from_url`, `contact_page_url`, `profile_page_url`, `page_kind`,
`discovery_sources`, `directory_profile_url`, `extraction_method`,
`association` and `extraction_timestamp`, plus every URL it was seen on. On a discovery run `source_name` names the registry source that
listed the company, so any lead traces back to the exact directory it came from.
The table links straight to the page each address was found on.

---

## Lead geography

A lead's location is the **company's own published address**, never the search
query's. The two are kept in separate fields so they can be compared instead of
one silently standing in for the other:

| Field | Meaning |
|---|---|
| `city` / `state` / `country` | what the company published about itself |
| `search_city` / `search_state` / `search_country` | what was searched for |
| `area_match` | `IN_AREA` / `OUT_OF_AREA` / `UNKNOWN` |

Backfilling the searched city into the company's city produced rows reading
`New York City, GB` for a firm in Harrow, and made a run look locally relevant
when it was not. A blank cell is honest; that was not.

`classify_area()` is generous about what counts as a match — a firm in Brooklyn
answers a New York City search, a city implies its state (NYC → NY), and a
state match is enough when the city does not line up. It is strict about one
thing: **`UNKNOWN` means the company published no location we could read**, not
that it is out of area. A lead is never dropped or flagged out-of-area on
silence alone, and no location is ever invented.

Exports carry `Searched City`, `Area Match` and the geo-verification columns
beside the company's own `Location`, so filtering to a region is the reader's
decision rather than a hidden one.

Worth knowing: on the bundled accounting sources, most results are genuinely
out of area — those directories are global. The columns make that visible; they
do not fix it. Narrowing geography means adding regional sources.

---

## Admin dashboard

The UI has two views, switched from the top bar: **Discovery** (start a run,
watch it, work its leads) and **Admin**.

The dashboard is a window onto the whole installation rather than one run:

* **Stat tiles** - unique addresses, companies, named contacts, addresses with a
  phone, pages crawled, runs and time spent crawling.
* **Breakdowns** - leads by vertical, leads by source, and the geography split
  (in area / out of area / no location published).
* **Division cards** - one card per Headfield service line (Accounting, RPO,
  LPO), showing how many addresses have been scraped for it, how many are
  distinct, the companies and named contacts behind them, the runs it took, the
  directories they came from, and the newest addresses as they land.
* **Company cards** - one card per company domain that has actually produced an
  address, carrying that domain's addresses, who they belong to, how many pages
  were crawled and when it was last seen. Search by domain, company or address;
  filter by vertical; sort by count, recency, score or name.

A lead is attributed to a division by **what the run searched for**, not by
which directory happened to list the company: a general accounting run scans
the forensic and bookkeeping directories too, so its leads carry those source
names while the work was Accounting. Where a run has no query - a direct URL -
the source directory decides, and the coarse industry is the last resort.
Divisions are defined in `backend/app/services/divisions.py`; the accounting
sub-lines (bookkeeping, tax, forensic, outsourced, virtual) currently fold into
Accounting, and splitting one out is a single entry in that tuple.

Cards are the live part: while a crawl is running the counts and the address
previews grow on each poll (every 4s). Polling pauses when the browser tab is
hidden and can be paused by hand, because there is no point asking the server
questions nobody is reading.

A **division** with no work yet still gets a card: zero is a real answer, and
omitting it would hide a gap in coverage. A **company domain** with no addresses
is deliberately not a card - that one would imply we know something about a
company when we do not.

Three read-only endpoints back it, and none of them can start, alter or cancel
anything:

```
GET /api/leadgen/admin/stats
GET /api/leadgen/admin/divisions
GET /api/leadgen/admin/domains?limit&offset&search&industry&sort&job_id
GET /api/leadgen/admin/industries
```

---

## Exports

| File | Contents |
|---|---|
| `exports/<Vertical>_<Place>_<date>.csv` | one run's leads |
| `exports/master_leads.csv` | every unique lead across all runs |

Both are written with a UTF-8 BOM so Excel on Windows reads accented names
correctly, and spreadsheet formula injection is neutralised on write.

Deduplication follows a fixed priority: normalised email, then email + company
domain, then contact name + company domain. Company name and domain alone are
deliberately *not* identity keys — two people at one firm must survive as two
leads, which is the entire point of the tool.

`POST /jobs/{id}/export-file` writes the run CSV and merges it into the master;
`GET /jobs/{id}/download` streams it with `Content-Disposition` and an
`X-Lead-Count` header. The UI's **Download CSV** button uses the latter.

---

## Discovery funnel

Every run reports exactly where leads were gained and lost:

```
[search inputs only]
Query variations → Sources discovered → Sources scanned
→ Source pages processed → Businesses discovered → Unique companies
→ Sources blocked

[any directory source]
→ Directory profiles found → Profiles opened → Profiles unreachable
→ Company websites extracted

[every run]
→ URLs discovered → Unique URLs → Unique domains → Relevant domains
→ Domains queued → Domains crawled → Pages crawled → Emails discovered
→ Named contacts → Role accounts → Duplicates removed
→ Low-quality removed → Final leads
```

The first block is zero on a direct-URL run: you supplied the only source, so
nothing had to be discovered.

Failures are classified and counted: `DNS_ERROR`, `TLS_ERROR`, `TIMEOUT`,
`HTTP_403/404/429/5XX`, `ROBOTS_BLOCKED`, `NON_HTML`, `CONTENT_TOO_LARGE`,
`JS_REQUIRED`, `BLOCKED`, `PARSING_ERROR`, `SSRF_BLOCKED`. One dead site never
stops a run.

---

## Configuration

All limits live in `backend/.env` (see `.env.example`). Defaults are deliberately
generous, because the goal is maximum legitimate yield per source URL:

| Variable | Default | Meaning |
|---|---|---|
| `MAX_SOURCE_LINKS` | 400 | candidate links kept from the source page |
| `MAX_DOMAINS_PER_RUN` | 120 | company domains crawled per run |
| `MAX_PAGES_PER_DOMAIN` | 12 | pages fetched per company site |
| `MAX_TOTAL_PAGES` | 900 | whole-run fetch budget |
| `CRAWL_CONCURRENCY` | 48 | global in-flight requests |
| `MAX_PARALLEL_DOMAINS` | 24 | company domains crawled side by side |
| `PER_HOST_CONCURRENCY` | 2 | in-flight requests per host |
| `REQUEST_TIMEOUT` | 20 | seconds (read) |
| `CONNECT_TIMEOUT` | 8 | seconds to open a socket |
| `MAX_TIMEOUT_RETRIES` | 1 | retries for a timed-out request (other transient failures use `MAX_RETRIES`) |
| `DNS_CACHE_TTL_SECONDS` | 300 | how long the SSRF guard trusts a resolved host |
| `GEO_PROBE_COMPANY_TIMEOUT` | 45 | wall-clock ceiling for geo-probing one company |
| `MAX_RESPONSE_SIZE` | 3000000 | bytes; larger responses are aborted |
| `RESPECT_ROBOTS` | true | honour robots.txt |
| `MIN_LEAD_SCORE` | 20 | leads below this are dropped (and counted) |
| `MAX_CONCURRENT_JOBS` | 2 | runs executing at once |
| `JOB_TIMEOUT_SECONDS` | 1800 | a run is stopped past this |

Any of these can be overridden per run from the UI's **Crawl settings**.

Two operational notes learned from large runs:

* **Leads are checkpointed per domain.** As each company site finishes, its
  leads are deduplicated against the run so far, scored and stored in their own
  transaction, so a run that is killed or times out keeps everything its
  finished domains found. The end of the run only reconciles the stored rows
  against the final merge. The geo-verification stage that used to wedge large
  runs is bounded per company (`GEO_PROBE_COMPANY_TIMEOUT`) and reports live
  progress.
* **`target_leads` widens discovery**, not just the lead target: it scales
  `discovery_target_businesses` (x3) and the domain cap. A very large value
  pushes the geo stage into thousands of companies and slows a run sharply.

---

## Security

- Only `http://` and `https://` are accepted. `file://`, `javascript:`, `data:`
  and every other scheme are rejected.
- SSRF guard: hostnames are resolved and refused if they land on loopback,
  private, link-local, reserved or metadata addresses — including a public
  hostname that resolves to `127.0.0.1`. Non-standard ports are blocked.
- Response size caps, redirect caps and timeouts bound every fetch.
- CSV/Excel exports neutralise spreadsheet formula injection.
- Logs record identifiers and counters, never page bodies.

---

## API

```
GET    /api/leadgen/config              active crawl limits
GET    /api/leadgen/sources             registered public sources, enabled + disabled
POST   /api/leadgen/analyze             preflight any input; offline for search inputs
POST   /api/leadgen/jobs                create a job, returns job_id (202)
GET    /api/leadgen/jobs                recent runs
GET    /api/leadgen/jobs/{job_id}       status, progress, funnel
GET    /api/leadgen/jobs/{job_id}/stats funnel, failures, per-domain breakdown
GET    /api/leadgen/jobs/{job_id}/leads filter, sort, paginate, facets
POST   /api/leadgen/jobs/{job_id}/cancel
DELETE /api/leadgen/jobs/{job_id}
GET    /api/leadgen/leads/{lead_id}
POST   /api/leadgen/export              csv | xlsx | json
GET    /health
```

`POST /analyze` and `POST /jobs` both take `{"input": "...", "input_type":
"auto|query|url"}`. The older `{"url": ...}` / `{"source_url": ...}` fields are
still accepted for URL inputs, so existing clients keep working.

### Benchmarking a source

`backend/benchmark_chambers.py` measures what one real listing page yields,
before and after profile resolution — no assertions, just the numbers:

```bash
cd backend
python benchmark_chambers.py --discovery-only     # stop before crawling firms
python benchmark_chambers.py --url <any-listing>  # any directory
```

Interactive docs at `/docs`.

---

## No guarantees about volume

The KPI is *how many unique, relevant, high-quality public leads come out of one
input*, and the limits ship generous: 400 source links, 120 domains, 12 pages per
domain, 900 pages per run. The lead target in the UI raises the discovery and
domain budgets to match.

But the number of leads is decided by the public web, not by this tool:

- **For a search query, the source registry is the ceiling.** The built-in list is
  a seed. Reaching thousands of leads means adding directories you have verified
  are crawlable to `backend/sources.json`. Without that, a search query returns
  whatever the handful of built-in sources happen to expose.
- Many directories disallow automated access. Those are skipped and reported,
  never bypassed, and each one narrows what a run can find.
- Many listings publish no company website, and many company sites publish no
  address at all — both are counted and shown in the funnel.
- Nothing is inferred. An address is stored only if it was actually published on
  a page that was actually fetched.

Every run shows exactly where the numbers went, from query variations and sources
scanned through to final stored leads, so a thin result is explainable rather
than mysterious.

## 