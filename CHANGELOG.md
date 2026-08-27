# Changelog

## Scaling work — audit fixes + the queue-based pipeline

A full code-level audit of the crawler drove two bodies of work: hardening the
existing interactive tool (Phase 0), and building a new horizontally-scalable
pipeline for high-volume harvesting (Phases 1–3). The interactive tool and the
pipeline share the extraction layer and nothing else.

### Phase 0 — hardened the interactive tool

Correctness and latency fixes in `backend/app/`, each pinned by a regression
test:

**Reliability**
- **Per-domain streaming persistence.** Leads are now checkpointed to the DB as
  each company finishes, deduped and scored, in their own transaction. A run
  that is killed or times out keeps everything its finished domains found
  (previously a mid-run failure persisted nothing).
- **Geo-verification no longer wedges large runs.** Each company's geo probe is
  bounded by `GEO_PROBE_COMPANY_TIMEOUT`, reports live progress, checks
  cancellation between paths, and runs at higher concurrency.
- **Timed-out jobs end `FAILED / JOB_TIMEOUT`**, not mislabelled as "cancelled
  by user".
- **Deleting a running job** waits for the pipeline to unwind before removing
  the row, instead of corrupting it.

**Latency**
- **Async, cached DNS** in the SSRF guard (was a blocking `getaddrinfo` on the
  event loop, per URL). Same security semantics.
- Split connect/read timeouts (`CONNECT_TIMEOUT`), fewer retries for timeouts
  (`MAX_TIMEOUT_RETRIES`), robots.txt cached once per host, politeness sleep no
  longer holds the global slot, page text measured once instead of 2–3×.
- **Domain parallelism** raised from a hardcoded 8 to `MAX_PARALLEL_DOMAINS`
  (24); global concurrency 12 → 48. Per-host politeness unchanged.
- Page budget is now a race-free reservation; runs can't overshoot the total.

**Data quality**
- Unicode and ALL-CAPS names extract correctly.
- Phone numbers no longer smeared across every lead on a page; ISO dates and
  ZIP+4 codes are no longer mistaken for phones.
- A single geography classifier (was two that disagreed); substring
  false-positives fixed ("Arlington Street, London" ≠ an Arlington search).
- `"New Delhi IN"` no longer becomes Indiana, USA; `"St. Louis"` is a city, not
  a street.
- Domain canonicalization uses the real Public Suffix List (`publicsuffix2`).
- The tautological company-domain score bonus now requires independent
  corroboration.

**Discovery**
- Pagination fills the missing middle pages when a "last page" link is known
  (was fabricating pages past the end); offset steps inferred from real links;
  later pages' links extend the walk.
- Six dead-but-enabled directory sources (Manifest/Clutch, bot-protected)
  disabled with dated notes.
- Same-name companies from different cities no longer merge; crashed discovery/
  profile tasks are logged and counted instead of vanishing.

### Phases 1–3 — the queue-based pipeline (`backend/pipeline/`)

A new package built beside the interactive tool. See its own
[README](backend/pipeline/README.md) for operations.

- **Phase 1 — pipeline, not runs.** A durable task queue (`tasks` table:
  leases, reclaim, dead-letter), a frontier that PSL-canonicalizes and admits
  each company exactly once, and crawl + quality worker stages connected by
  queues. `companies.domain` and `contacts.email` are globally unique
  constraints — uniqueness is enforced by the database. SQLite in dev, Postgres
  in prod by changing one env var.
- **Phase 2 — discovery at web scale.** Pluggable feeders: Common Crawl (free
  index mining), SERP (DataForSEO, key-gated), the legacy directory engine
  wrapped as a feeder, and bulk-registry CSVs. Missing-credential feeders skip
  themselves; a per-source yield ledger records what each is worth.
- **Phase 3 — the fleet.** Horizontally-scalable crawl and quality workers, a
  lease reclaimer, MX verification (contacts flagged, never dropped), streaming
  CSV export bounded by disk not RAM, live metrics, and an operator CLI
  (`init / discover / work / drain / status / export`).

### Tests

The suite grew from 748 to 892 passing (+144 regression tests: Phase 0 fixes
plus full pipeline coverage — queue semantics, frontier dedup, quality
uniqueness, feeders, and a mocked end-to-end pass). All offline.

```bash
cd backend && python -m pip install -r requirements.txt
python -m pytest        # from the repo root
```

### Not included (provisioned, not coded)

Paid infrastructure: SERP/Places API keys, a Postgres instance, and the worker
VMs. The pipeline runs on free feeders and SQLite until those are configured.
