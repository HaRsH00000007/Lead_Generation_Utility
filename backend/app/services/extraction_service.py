"""The end-to-end lead generation pipeline.

    URL validation -> fetch source -> detect page type -> parse -> extract
    candidate links -> discover domains -> build crawl queue -> crawl -> extract
    contacts -> normalize -> deduplicate -> score -> store -> display

Progress is written to the database as the run proceeds so the UI can poll and
show a live funnel. Every stage is failure-tolerant: one bad domain, or a
hundred, cannot abort the run.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ..config import Settings, settings as default_settings
from ..constants import DomainStatus, EmailType, JobStage, JobStatus, SourceType
from ..models.job import CrawlPage, DiscoveredDomain, LeadJob, SourcePage
from ..models.lead import Lead
from ..scraper.crawler import DomainCrawlResult
from ..scraper.deduplicator import _person_rank, deduplicate, person_key
from ..scraper.extractor import PageExtraction
from ..crawler.config import BrowserLane
from ..scraper.fetcher import Fetcher, browser_lane
from ..scraper.normalizer import NormalizedLead, build_leads, company_name_key, merge_leads
from ..scraper.scorer import apply_score, is_low_quality, score_all
from ..scraper.source_analyzer import SearchIntent, relevance_for
from ..scraper.validators import registrable_domain
from ..discovery.engine import DiscoveryEngine, DiscoveryOutcome
from ..discovery.geo_probe import (
    GeoProbe,
    GeoProbeStats,
    apply_probe,
    deep_crawl_allowed,
)
from ..discovery.geography import (
    GeoConfidence,
    GeoTier,
    classify_geography,
    rank_candidates,
    tier_counts,
)
from ..discovery.models import BusinessCandidate, InputKind, merge_by_domain
from ..discovery.url_classifier import UrlKind
from ..scrapers.profile_resolver import ProfileResolver
from ..scraper.links import Candidate
from ..source.models import ParsedSource
from ..db.session import session_scope
from .crawl_service import (
    CrawlProgress,
    DomainTarget,
    SourceResult,
    SourceUnavailableError,
    analyze_source,
    crawl_domains,
    profile_candidates,
    resolve_domains,
    targets_from_businesses,
)

logger = logging.getLogger(__name__)

#: Leads persisted per transaction, so one bad row can be isolated without
#: rolling back a whole run's worth of inserts.
LEAD_STORE_CHUNK = 200


class JobDeletedError(RuntimeError):
    """The job row disappeared mid-run (e.g. deleted through the API).

    There is nothing left to report to, so the pipeline aborts quietly
    instead of surfacing a PIPELINE_ERROR nobody can see.
    """


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _to_search_intent(structured) -> SearchIntent:
    """Adapt the discovery engine's StructuredIntent to the crawler's SearchIntent.

    The two describe the same thing at different levels of detail; the crawler
    predates the discovery engine and only needs the narrower view.
    """
    return SearchIntent(
        raw_query=structured.raw_query,
        keywords=list(structured.keywords),
        industry=structured.industry,
        business_type=structured.business_type,
        location=structured.location,
        city=structured.city,
        state=structured.state,
        category=structured.business_type or structured.service,
        confidence=structured.confidence,
    )


def _readable_name_from_domain(domain: str) -> str:
    """acmelaw-group.com -> 'Acmelaw Group'. A last-resort company label."""
    if not domain:
        return ""
    return domain.split(".")[0].replace("-", " ").replace("_", " ").title()[:200]


@dataclass
class RunOverrides:
    """Per-run budget overrides supplied with the job request."""

    max_domains: int | None = None
    max_pages_per_domain: int | None = None
    max_total_pages: int | None = None
    min_lead_score: int | None = None
    keep_role_emails: bool | None = None
    follow_pagination: bool | None = None
    max_sources: int | None = None
    target_leads: int | None = None

    def apply(self, base: Settings) -> Settings:
        data = base.model_dump()
        if self.max_domains is not None:
            data["max_domains_per_run"] = self.max_domains
        if self.max_pages_per_domain is not None:
            data["max_pages_per_domain"] = self.max_pages_per_domain
        if self.max_total_pages is not None:
            data["max_total_pages"] = self.max_total_pages
        if self.min_lead_score is not None:
            data["min_lead_score"] = self.min_lead_score
        if self.keep_role_emails is not None:
            data["keep_role_emails"] = self.keep_role_emails
        if self.follow_pagination is not None:
            data["crawl_source_pagination"] = self.follow_pagination
        if self.max_sources is not None:
            data["discovery_max_sources"] = self.max_sources
        if self.target_leads is not None:
            # A lead target implies how wide discovery has to cast: roughly one
            # crawlable business per lead, with headroom for the many that
            # publish no contact details at all.
            data["discovery_target_businesses"] = max(
                base.discovery_target_businesses, self.target_leads * 3
            )
            data["max_domains_per_run"] = max(
                data["max_domains_per_run"], min(1000, self.target_leads * 2)
            )
        return Settings(**data)


@dataclass
class RunCounters:
    # Source discovery (search-query runs only).
    queries_generated: int = 0
    sources_discovered: int = 0
    sources_scanned: int = 0
    source_pages_processed: int = 0
    businesses_discovered: int = 0
    profiles_discovered: int = 0
    profiles_fetched: int = 0
    profiles_resolved: int = 0
    profiles_failed: int = 0
    unique_companies: int = 0
    sources_blocked: int = 0
    # Link/domain discovery.
    raw_links_found: int = 0
    unique_urls: int = 0
    unique_domains: int = 0
    relevant_domains: int = 0
    domains_queued: int = 0
    domains_crawled: int = 0
    domains_failed: int = 0
    domains_blocked: int = 0
    pages_crawled: int = 0
    pages_failed: int = 0
    emails_found: int = 0
    contacts_found: int = 0
    role_emails: int = 0
    duplicates_removed: int = 0
    low_quality_removed: int = 0
    final_leads: int = 0
    failure_breakdown: dict[str, int] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "queries_generated": self.queries_generated,
            "sources_discovered": self.sources_discovered,
            "sources_scanned": self.sources_scanned,
            "source_pages_processed": self.source_pages_processed,
            "businesses_discovered": self.businesses_discovered,
            "profiles_discovered": self.profiles_discovered,
            "profiles_fetched": self.profiles_fetched,
            "profiles_resolved": self.profiles_resolved,
            "profiles_failed": self.profiles_failed,
            "unique_companies": self.unique_companies,
            "sources_blocked": self.sources_blocked,
            "raw_links_found": self.raw_links_found,
            "unique_urls": self.unique_urls,
            "unique_domains": self.unique_domains,
            "relevant_domains": self.relevant_domains,
            "domains_queued": self.domains_queued,
            "domains_crawled": self.domains_crawled,
            "domains_failed": self.domains_failed,
            "domains_blocked": self.domains_blocked,
            "pages_crawled": self.pages_crawled,
            "pages_failed": self.pages_failed,
            "emails_found": self.emails_found,
            "contacts_found": self.contacts_found,
            "role_emails": self.role_emails,
            "duplicates_removed": self.duplicates_removed,
            "low_quality_removed": self.low_quality_removed,
            "final_leads": self.final_leads,
        }


class ExtractionPipeline:
    """Runs one job from pasted URL to stored leads."""

    def __init__(
        self,
        job_id: str,
        source_url: str = "",
        *,
        parsed: ParsedSource | None = None,
        config: Settings | None = None,
        overrides: RunOverrides | None = None,
        cancel_event: asyncio.Event | None = None,
    ):
        # A bare source_url still works, so existing callers and tests that
        # only ever ran direct-URL jobs need no change.
        if parsed is None:
            parsed = ParsedSource(url=source_url, kind=InputKind.DIRECT_WEBPAGE)
        self.job_id = job_id
        self.parsed = parsed
        self.source_url = parsed.url or source_url
        self.overrides = overrides or RunOverrides()
        self.settings = self.overrides.apply(config or default_settings)
        self.cancel_event = cancel_event or asyncio.Event()
        self.counters = RunCounters()
        self._discovery_report: dict = {}
        #: {GeoTier: count} over everything discovery found, before the budget
        #: was applied - so a run can show what it chose not to crawl.
        # Crawler-engine settings: the geo probe's page budget and the
        # deep-crawl gating policy live here, not in Settings.
        from ..crawler.config import crawl_config as _crawl_config
        self.crawl_config = _crawl_config
        self._geo_plan: dict = {}
        #: {domain: GeoProbeResult} from the cheap pre-crawl geo pass.
        self._geo_results: dict = {}
        self._geo_stats = None
        #: Pages fetched before the crawl stage, so the funnel counts them once.
        self._pages_already_fetched = 0
        #: Name of the organisation that owns the source page, when the source
        #: is a single company - used to stop crawled sites inheriting it.
        self._source_company_name = ""
        self._db_job_pk: int | None = None
        #: Run-level dedupe index mirroring :func:`deduplicate`, so each
        #: domain's leads can be persisted the moment the domain completes
        #: (see _checkpoint_leads) instead of only at the end of the run.
        self._ckpt_by_email: dict[str, NormalizedLead] = {}
        #: person-key -> email-key of the currently winning address.
        self._ckpt_by_person: dict[str, str] = {}
        #: Email keys already written to the leads table by a checkpoint.
        self._stored_emails: set[str] = set()
        self._started = time.perf_counter()

    # -- cancellation ------------------------------------------------------
    def cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def _raise_if_cancelled(self) -> None:
        if self.cancelled():
            raise asyncio.CancelledError()

    # -- main entry point --------------------------------------------------
    async def run(self) -> None:
        log = logging.LoggerAdapter(logger, {"job_id": self.job_id})
        log.info(
            "job.start job_id=%s source_url=%s limits=%s",
            self.job_id, self.source_url, self.settings.as_public_dict(),
        )
        try:
            await self._set_status(
                JobStatus.RUNNING, JobStage.VALIDATING, 2, "Validating source URL..."
            )
            async with Fetcher(self.settings) as fetcher:
                await self._run_pipeline(fetcher)
        except asyncio.CancelledError:
            await self._finish_cancelled()
            raise
        except JobDeletedError:
            log.info("job.row_missing job_id=%s - aborting quietly", self.job_id)
        except SourceUnavailableError as exc:
            await self._finish_failed(str(exc), exc.code, hint=exc.hint)
        except Exception as exc:  # pragma: no cover - defensive
            log.exception("job.failed job_id=%s", self.job_id)
            await self._finish_failed(f"{type(exc).__name__}: {exc}"[:500], "PIPELINE_ERROR")

    async def _run_pipeline(self, fetcher: Fetcher) -> None:
        """Route the input, then run the shared crawl-and-extract half.

        The two front halves differ entirely - one fetches a page the user
        chose, the other discovers pages itself - but from the moment we hold a
        list of company domains, both runs are identical.
        """
        if self.parsed.needs_discovery:
            targets, source_leads, intent = await self._front_half_discovery(fetcher)
        else:
            targets, source_leads, intent = await self._front_half_direct_url(fetcher)

        await self._back_half(fetcher, targets, source_leads, intent)

    def _record_browser_spend(self, fetcher: Fetcher) -> None:
        """Note where the browser budget actually went, per stage.

        Without this the only evidence is a log line per page, which is no use
        for answering "did listing pages starve profile resolution again?".
        """
        by_lane = fetcher.browser_pages_by_lane
        if not by_lane and not fetcher.browser_pages:
            return
        self._discovery_report = dict(self._discovery_report or {})
        self._discovery_report["browser_pages"] = {
            "total": fetcher.browser_pages,
            "by_stage": by_lane,
            "budgets": {
                "directory": fetcher.crawl_config.directory_browser_pages,
                "profile": fetcher.crawl_config.profile_browser_pages,
                "company": fetcher.crawl_config.company_browser_pages,
                "run_ceiling": fetcher.crawl_config.max_browser_pages_per_run,
            },
        }
        self.counters.notes.append(
            "Browser pages: "
            + ", ".join(f"{stage} {count}" for stage, count in sorted(by_lane.items()))
            + f" (total {fetcher.browser_pages})."
        )

    # -- front half A: the user gave us the pages -----------------------------
    async def _front_half_direct_url(
        self, fetcher: Fetcher
    ) -> tuple[list[DomainTarget], list[NormalizedLead], SearchIntent]:
        """Fetch every page the user pasted and merge what they point at.

        Pages are read in the order they were given, so the domain budget is
        spent on the first-listed sources rather than by luck of scheduling.
        A page that cannot be read costs only itself: the run continues and
        records which one failed. That mercy does not apply to a single-page
        run - there would be nothing left to do, so it still fails honestly.

        Company domains are de-duplicated across pages, so three directories
        that all list the same firm crawl it once.
        """
        urls = self.parsed.source_urls or ([self.source_url] if self.source_url else [])
        total = len(urls)

        targets: list[DomainTarget] = []
        seen_domains: set[str] = set()
        source_leads: list[NormalizedLead] = []
        intent = SearchIntent()
        read = 0
        first_error: SourceUnavailableError | None = None

        for position, url in enumerate(urls, start=1):
            self._raise_if_cancelled()
            label = f" ({position}/{total})" if total > 1 else ""
            await self._set_status(
                JobStatus.RUNNING,
                JobStage.FETCHING_SOURCE,
                self._source_progress(position - 1, total),
                f"Fetching source page{label}...",
            )
            try:
                with browser_lane(BrowserLane.DIRECTORY):
                    source = await analyze_source(fetcher, url, self.settings)
            except SourceUnavailableError as exc:
                if total == 1:
                    raise
                first_error = first_error or exc
                self.counters.failure_breakdown[exc.code] = (
                    self.counters.failure_breakdown.get(exc.code, 0) + 1
                )
                self.counters.notes.append(f"Source page skipped - {url}: {exc}")
                continue

            read += 1
            if read == 1:
                intent = source.intent
            new_leads, new_targets = await self._ingest_source(
                fetcher, source, seen_domains=seen_domains, position=position, total=total
            )
            source_leads.extend(new_leads)
            targets.extend(new_targets)
            seen_domains.update(t.domain for t in new_targets)

        if not read:
            raise first_error or SourceUnavailableError(
                "None of the pasted pages could be read.", code="SOURCE_UNAVAILABLE"
            )

        self.counters.domains_queued = len(targets)
        if total > 1:
            # Only meaningful for a multi-page run. A single-page run leaves
            # these at zero, where they have always been.
            self.counters.sources_scanned = read
            self.counters.source_pages_processed = self._pages_already_fetched
            self.counters.notes.insert(
                0,
                f"{read} of {total} pasted pages were read; {len(targets)} unique company "
                f"domain(s) queued across them.",
            )

        await self._set_status(
            JobStatus.RUNNING,
            JobStage.RESOLVING_DOMAINS,
            25,
            f"{len(targets)} company domains queued for crawling.",
        )
        self._raise_if_cancelled()

        if not targets and not source_leads:
            self.counters.notes.append(
                "No external company domains were found on "
                + ("these pages." if total > 1 else "this page.")
                + " They may be single company websites rather than directories, or the "
                "links may be rendered by JavaScript."
            )

        return targets, source_leads, intent

    def _source_progress(self, done: int, total: int) -> int:
        """Progress percentage while working through the pasted pages.

        The source stage owns 5-25%; each page gets an equal slice of it so a
        twenty-URL run does not sit at 5% until the crawl starts.
        """
        return 5 + int(20 * done / max(1, total))

    async def _ingest_source(
        self,
        fetcher: Fetcher,
        source: SourceResult,
        *,
        seen_domains: set[str],
        position: int,
        total: int,
    ) -> tuple[list[NormalizedLead], list[DomainTarget]]:
        """Everything one pasted page contributes to the run.

        That is three things: contacts printed on the page itself, the company
        domains it links to, and the domains hidden behind its profile pages.
        Domains already queued by an earlier page are dropped here, so the
        caller only ever receives new ones.
        """
        analysis = source.analysis
        assert analysis is not None
        await self._save_source_page(source)

        label = f" ({position}/{total})" if total > 1 else ""
        await self._set_status(
            JobStatus.RUNNING,
            JobStage.ANALYZING_SOURCE,
            self._source_progress(position - 1, total) + 2,
            f"Source{label} detected as {analysis.source_type.value.replace('_', ' ').title()}.",
            source_type=analysis.source_type.value,
            search_intent=analysis.intent.as_dict(),
        )

        # ---- 1. leads present on the source page itself -------------------
        leads: list[NormalizedLead] = []
        if source.extraction is not None:
            leads.extend(self._leads_from_source_page(source, source.extraction))
        for extra_page in source.pagination_pages:
            from ..scraper.extractor import extract_page

            extra_extraction = extract_page(extra_page, extra_page.url)
            leads.extend(self._leads_from_source_page(source, extra_extraction))
        if leads:
            where = f" on {source.url}" if total > 1 else " on the source page"
            self.counters.notes.append(
                f"{len(leads)} contact(s) were published directly{where}."
            )

        # This page and its pagination were fetched, whatever comes next.
        self._pages_already_fetched += 1 + len(source.pagination_pages)
        if total == 1:
            self._source_company_name = (
                source.extraction.company_name if source.extraction else ""
            )

        # ---- 2. domain discovery ------------------------------------------
        await self._set_status(
            JobStatus.RUNNING,
            JobStage.DISCOVERING_LINKS,
            self._source_progress(position - 1, total) + 4,
            f"Discovering candidate links{label}...",
        )
        budget = self.overrides.max_domains or self.settings.max_domains_per_run
        remaining = max(0, budget - len(seen_domains))
        found, funnel = resolve_domains(source, self.settings, max_domains=remaining)

        # Counters add up across pages; a single-page run is the same
        # arithmetic with one term.
        self.counters.raw_links_found += funnel["raw_links_found"]
        self.counters.unique_urls += funnel["unique_urls"]
        self.counters.unique_domains += funnel["unique_domains"]
        self.counters.relevant_domains += funnel["relevant_domains"]
        if funnel["domains_over_budget"]:
            self.counters.notes.append(
                f"{funnel['domains_over_budget']} relevant domain(s) from {source.url} exceeded "
                f"the {budget}-domain budget for this run."
            )
        if funnel["domains_discarded_irrelevant"]:
            self.counters.notes.append(
                f"{funnel['domains_discarded_irrelevant']} domain(s) from {source.url} scored "
                f"below the relevance threshold ({self.settings.min_domain_relevance}) and were skipped."
            )

        targets = [t for t in found if t.domain not in seen_domains]
        if targets:
            await self._save_domains(targets)
        queued = set(seen_domains) | {t.domain for t in targets}
        self.counters.domains_queued = len(queued)

        # ---- 3. directory profile resolution ------------------------------
        # A listing that links each business to its own profile page on the
        # directory exposes almost no external domains to link-based discovery.
        # Opening those profiles is where the company websites actually come
        # from. Costs nothing on a page that has no profile links.
        extra_targets, profile_leads = await self._resolve_source_profiles(
            fetcher, source, existing=sorted(queued)
        )
        if extra_targets:
            extra_targets = [t for t in extra_targets if t.domain not in queued]
            targets.extend(extra_targets)
            if extra_targets:
                await self._save_domains(extra_targets)
        leads.extend(profile_leads)

        return leads, targets

    async def _resolve_source_profiles(
        self, fetcher: Fetcher, source: SourceResult, *, existing: list[str]
    ) -> tuple[list[DomainTarget], list[NormalizedLead]]:
        """Open the directory profile pages linked from the pasted listing."""
        if not self.settings.resolve_directory_profiles:
            return [], []

        candidates = profile_candidates(source, self.settings)
        if not candidates:
            return [], []

        self.counters.profiles_discovered += len(candidates)
        # The budget belongs to the run, not to each pasted page: ten
        # directories must not open ten times as many profiles as one.
        budget = max(
            0, self.settings.discovery_max_profile_fetches - self.counters.profiles_fetched
        )
        if not budget:
            self.counters.notes.append(
                f"{len(candidates)} directory profile(s) on {source.url} were left unopened - "
                f"the {self.settings.discovery_max_profile_fetches}-profile budget for this run "
                "was already spent."
            )
            return [], []

        await self._set_status(
            JobStatus.RUNNING,
            JobStage.RESOLVING_PROFILES,
            20,
            f"Opening {min(len(candidates), budget)} directory profile page(s) to find company websites...",
            counters={"profiles_discovered": self.counters.profiles_discovered},
        )

        resolver = ProfileResolver(fetcher, config=self.settings, intent=source.intent)
        # This is the stage that turns a directory listing into company
        # websites, so it gets its own, much larger browser allowance.
        with browser_lane(BrowserLane.PROFILE):
            resolved = await resolver.resolve_many(
                candidates, limit=budget, should_stop=self.cancelled
            )
        self._raise_if_cancelled()

        fetched = sum(1 for r in resolved if r.fetched)
        self.counters.profiles_fetched += fetched
        self.counters.profiles_resolved += sum(1 for r in resolved if r.resolved)
        self.counters.profiles_failed += sum(1 for r in resolved if not r.fetched)
        self._pages_already_fetched += fetched

        if len(candidates) > budget:
            self.counters.notes.append(
                f"{len(candidates) - budget} directory profile(s) were left unopened by the "
                f"{budget}-profile budget for this run."
            )
        resolved_here = sum(1 for r in resolved if r.resolved)
        if fetched and not resolved_here:
            self.counters.notes.append(
                f"{fetched} profile page(s) on {source.url} were read but published no "
                "external company website, so no domain could be crawled from them."
            )

        merged = merge_by_domain(candidates)
        source_domain = registrable_domain(source.final_url)
        remaining = max(0, (self.overrides.max_domains or self.settings.max_domains_per_run)
                        - len(existing))
        targets = targets_from_businesses(
            merged,
            self.settings,
            exclude_domains={source_domain, *existing},
            limit=remaining,
        )
        self.counters.businesses_discovered += len(candidates)
        self.counters.unique_companies += len({b.domain for b in merged if b.domain})

        # Contacts printed on the profile pages themselves.
        leads: list[NormalizedLead] = []
        for entry in resolved:
            if entry.extraction is None or not entry.domain:
                continue
            leads.extend(self._leads_from_profile(entry, source.intent))

        return targets, leads

    def _leads_from_profile(self, profile, intent: SearchIntent) -> list[NormalizedLead]:
        """Contacts published on a directory profile page.

        Only addresses on the company's *own* domain are accepted. A Chambers
        profile prints the directory's editorial contact
        (``cait.evans@chambers.com``) on every firm's page; attributing that to
        each firm would manufacture dozens of wrong leads.
        """
        built = build_leads(
            profile.extraction,
            source_url=profile.source_url or self.source_url,
            discovered_from_url=profile.profile_url,
            company_name=profile.company_name,
            company_domain=profile.domain,
            industry=intent.industry,
            relevance=60,
            relevance_reasons=["directory_profile"],
            keep_role_emails=self.settings.keep_role_emails,
            intent_city=intent.city,
            intent_state=intent.state,
            intent_country=getattr(intent, "country", ""),
        )
        out: list[NormalizedLead] = []
        for lead in built:
            email_domain = registrable_domain(lead.email.split("@")[-1])
            if email_domain != profile.domain:
                continue
            lead.page_kind = "directory_profile"
            lead.profile_page_url = profile.profile_url
            self._stamp_provenance(
                lead,
                source_type=UrlKind.DIRECTORY_PROFILE.value,
                source_name=profile.source_name,
                directory_profile_url=profile.profile_url,
                company_website=profile.website_url,
                discovered_at=profile.resolved_at,
            )
            out.append(lead)
        return out

    # -- front half B: we discover the sources ourselves ----------------------
    async def _front_half_discovery(
        self, fetcher: Fetcher
    ) -> tuple[list[DomainTarget], list[NormalizedLead], SearchIntent]:
        """Find public sources for the query, mine them, and queue the companies.

        Nothing here touches a search engine. For a SEARCH_URL input the query
        was already lifted out of the URL before the job was created, so the
        engine is never requested and there is nothing to bypass.
        """
        structured = self.parsed.intent
        intent = _to_search_intent(structured)

        await self._set_status(
            JobStatus.RUNNING,
            JobStage.PARSING_INTENT,
            4,
            f'Search intent: "{self.parsed.query}".',
            source_type=self.parsed.kind.value,
            search_intent=structured.as_dict(),
        )

        engine = DiscoveryEngine(fetcher, config=self.settings, intent=structured)
        plan = engine.plan(structured)
        self.counters.queries_generated = len(plan.variations)
        self.counters.sources_discovered = len(plan.sources)

        await self._set_status(
            JobStatus.RUNNING,
            JobStage.SELECTING_SOURCES,
            10,
            f"{len(plan.variations)} query variations across {len(plan.sources)} public source(s).",
        )
        self._raise_if_cancelled()

        if not plan.sources:
            self.counters.notes.extend(plan.notes)
            self._discovery_report = plan.as_dict()
            return [], [], intent

        async def on_progress(stats) -> None:
            self.counters.sources_scanned = stats.sources_scanned
            self.counters.source_pages_processed = stats.pages_processed
            self.counters.businesses_discovered = stats.businesses_discovered
            self.counters.unique_companies = stats.unique_businesses
            self.counters.sources_blocked = stats.blocked_sources
            scanned, total = stats.sources_scanned, max(1, len(plan.tasks))
            await self._set_status(
                JobStatus.RUNNING,
                JobStage.SCANNING_SOURCES,
                min(24, 12 + int(12 * scanned / total)),
                f"Scanning public sources... {scanned}/{total} pages, "
                f"{stats.unique_businesses} businesses found.",
                counters={
                    "sources_scanned": stats.sources_scanned,
                    "source_pages_processed": stats.pages_processed,
                    "businesses_discovered": stats.businesses_discovered,
                    "unique_companies": stats.unique_businesses,
                    "sources_blocked": stats.blocked_sources,
                },
            )

        # Listing pages are charged to the directory budget. Capping this
        # stage is the point: before it had one, it spent the whole run's
        # browser allowance and left profile resolution nothing to work with.
        with browser_lane(BrowserLane.DIRECTORY):
            outcome = await engine.discover(
                structured,
                target_businesses=self.settings.discovery_target_businesses,
                on_progress=on_progress,
                should_stop=self.cancelled,
            )
        self._raise_if_cancelled()

        self.counters.queries_generated = outcome.stats.queries_generated
        self.counters.sources_discovered = outcome.stats.sources_selected
        self.counters.sources_scanned = outcome.stats.sources_scanned
        self.counters.source_pages_processed = outcome.stats.pages_processed
        self.counters.businesses_discovered = outcome.stats.businesses_discovered
        self.counters.unique_companies = outcome.stats.unique_businesses
        self.counters.sources_blocked = outcome.stats.blocked_sources
        self.counters.profiles_discovered = outcome.stats.profiles_discovered
        self.counters.profiles_fetched = outcome.stats.profiles_fetched
        self.counters.profiles_resolved = outcome.stats.profiles_resolved
        self.counters.profiles_failed = outcome.stats.profiles_failed
        self.counters.unique_domains = outcome.stats.unique_domains
        self.counters.relevant_domains = outcome.stats.relevant_domains
        self.counters.notes.extend(outcome.notes)
        self._discovery_report = outcome.as_dict()
        self._discovery_report["geo_plan"] = dict(self._geo_plan)
        if self._geo_stats is not None:
            self._discovery_report["geo_probe"] = self._geo_stats.as_dict()
        self._pages_already_fetched = outcome.stats.pages_processed + outcome.stats.profiles_fetched

        await self._save_discovery_sources(outcome)

        # Contacts printed on the listing pages themselves.
        source_leads = self._leads_from_discovery(outcome, structured)
        if source_leads:
            self.counters.notes.append(
                f"{len(source_leads)} contact(s) were published directly on the "
                "source listing pages."
            )

        # ---- geo discovery, before the expensive crawl -------------------
        await self._geo_probe(fetcher, outcome, structured)

        targets = self._targets_from_businesses(outcome)
        self.counters.domains_queued = len(targets)
        await self._save_domains(targets)

        await self._set_status(
            JobStatus.RUNNING,
            JobStage.RESOLVING_DOMAINS,
            25,
            f"{len(targets)} company websites queued from {outcome.stats.sources_scanned} source page(s).",
        )

        if not targets and not source_leads:
            self.counters.notes.append(
                "The discovered sources listed no company websites that could be crawled."
            )
        return targets, source_leads, intent

    async def _geo_probe(self, fetcher: Fetcher, outcome: DiscoveryOutcome, structured) -> None:
        """Read each company's own location off its own site, cheaply.

        This is the stage that makes geographic gating possible at all. The
        directories publish no company address, so before this existed every
        candidate reached the crawl as UNKNOWN and the budget went on companies
        that could never qualify - measured at 5 in-area leads from 97 deep
        crawls.
        """
        self._geo_stats = GeoProbeStats()
        self._geo_stats.companies_discovered = len(outcome.businesses)
        self._geo_results = {}
        if not self.crawl_config.geo_probe_enabled:
            return

        crawlable = [b for b in outcome.businesses if b.domain]
        if not crawlable:
            return

        await self._set_status(
            JobStatus.RUNNING, JobStage.RESOLVING_PROFILES, 27,
            f"Checking where {len(crawlable)} companies are, before crawling them...",
        )

        probe = GeoProbe(fetcher, config=self.settings,
                         crawl_config=self.crawl_config, intent=structured)

        # A wide probe can run for minutes; without a heartbeat the job sits
        # frozen at the same message and looks wedged. Writes are throttled so
        # hundreds of fast companies do not each cost a DB write.
        probed = 0
        last_beat = 0.0

        async def on_probe_result(_candidate, _result) -> None:
            nonlocal probed, last_beat
            probed += 1
            now = time.monotonic()
            if probed < len(crawlable) and now - last_beat < 2.0:
                return
            last_beat = now
            await self._set_status(
                JobStatus.RUNNING, JobStage.RESOLVING_PROFILES,
                min(29, 27 + int(2 * probed / max(1, len(crawlable)))),
                f"Checking company locations... {probed}/{len(crawlable)} probed.",
            )

        results = await probe.probe_many(
            crawlable, should_stop=self.cancelled, on_result=on_probe_result
        )
        self._geo_results = results
        self._raise_if_cancelled()

        for business in crawlable:
            result = results.get(business.domain)
            if result is None:
                continue
            apply_probe(business, result)
            eligible = deep_crawl_allowed(result.verdict.tier, self.crawl_config)
            self._geo_stats.record(result, eligible=eligible)

        stats = self._geo_stats
        self.counters.notes.append(
            f"Geo probe: {stats.geo_probe_attempted} companies checked "
            f"({stats.geo_probe_http} over HTTP, {stats.geo_probe_browser} needed a browser); "
            f"{stats.deep_crawl_eligible} eligible for the deep crawl, "
            f"{stats.deep_crawl_skipped_out_of_area} skipped as out of area."
        )
        await self._set_status(
            JobStatus.RUNNING, JobStage.RESOLVING_DOMAINS, 30,
            f"{stats.deep_crawl_eligible} of {stats.geo_probe_attempted} companies "
            f"are in or near the target area.",
        )

    def _targets_from_businesses(self, outcome: DiscoveryOutcome) -> list[DomainTarget]:
        """Turn discovered businesses into crawl targets, most qualified first.

        Ordering is geographic before it is anything else. The sources are
        global - The Manifest's accounting listing has no location filter - so
        taking the first N discovered companies spends the budget on whoever
        the directory happened to list first. Ranking by published location
        first spends the same budget on companies that can actually answer the
        query. Out-of-area candidates are kept, at the back, not discarded.
        """
        limit = self.overrides.max_domains or self.settings.max_domains_per_run
        targets: list[DomainTarget] = []
        seen: set[str] = set()

        ranked = rank_candidates(outcome.businesses, self.parsed.intent)
        self._geo_plan = tier_counts([verdict for _, verdict in ranked])
        probed = getattr(self, "_geo_results", {}) or {}
        for business, verdict in ranked:
            # The probe looked at the company's own site, so its verdict
            # supersedes anything inferred from the listing.
            probe = probed.get(business.domain)
            if probe is not None:
                verdict = probe.verdict
                if not deep_crawl_allowed(verdict.tier, self.crawl_config):
                    continue
            if not business.domain or business.domain in seen:
                continue
            if business.relevance < self.settings.min_domain_relevance:
                continue
            seen.add(business.domain)
            seeds = [business.website_url] if business.website_url else []
            targets.append(
                DomainTarget(
                    geo_tier=verdict.tier.value,
                    geo_confidence=verdict.confidence.value,
                    geo_matched_on=verdict.matched_on[:200],
                    geo_source_url=(probe.source_url if probe is not None else ""),
                    domain=business.domain,
                    candidates=[
                        Candidate(url=url, domain=business.domain, host=business.domain,
                                  anchor_text=business.company_name, relevance=business.relevance,
                                  source_url=business.source_url, is_external=True)
                        for url in seeds
                    ],
                    relevance=business.relevance,
                    relevance_reasons=list(business.relevance_reasons),
                    anchor_text=business.company_name,
                    discovered_from_url=business.profile_url or business.source_url,
                    link_relevance=business.relevance,
                    source_type=business.source_type.value,
                    source_name=business.source_name,
                    source_names=list(business.source_names) or (
                        [business.source_name] if business.source_name else []
                    ),
                    discovered_at=business.discovered_at,
                    profile_url=business.profile_url,
                )
            )
            if len(targets) >= limit:
                over = sum(
                    1 for b in outcome.businesses
                    if b.domain and b.domain not in seen
                    and b.relevance >= self.settings.min_domain_relevance
                )
                if over:
                    self.counters.notes.append(
                        f"{over} further company domain(s) were discovered but exceeded "
                        f"the {limit}-domain budget for this run."
                    )
                break
        return targets

    def _leads_from_discovery(
        self, outcome: DiscoveryOutcome, structured
    ) -> list[NormalizedLead]:
        """Contacts published on the discovered listing pages themselves."""
        leads: list[NormalizedLead] = []
        for source_url, source_name, source_type, extraction in outcome.page_extractions:
            source_domain = registrable_domain(source_url)
            built = build_leads(
                extraction,
                source_url=source_url,
                discovered_from_url=source_url,
                company_name="",
                company_domain="",
                industry=structured.industry,
                relevance=55,
                relevance_reasons=["source_listing_page"],
                keep_role_emails=self.settings.keep_role_emails,
                intent_city=structured.city,
                intent_state=structured.state,
                intent_country=getattr(structured, "country", ""),
            )
            for lead in built:
                email_domain = registrable_domain(lead.email.split("@")[-1])
                # The directory's own address is not a prospect.
                if email_domain and email_domain == source_domain:
                    continue
                lead.company_domain = email_domain
                lead.website = f"https://{email_domain}" if email_domain else ""
                lead.page_kind = "directory_listing"
                self._stamp_provenance(
                    lead,
                    source_type=getattr(source_type, "value", str(source_type)),
                    source_name=source_name,
                    company_website=lead.website,
                )
                leads.append(lead)
        return leads

    async def _save_discovery_sources(self, outcome: DiscoveryOutcome) -> None:
        """Record every source page we opened, for provenance and debugging."""
        def write() -> None:
            with session_scope() as session:
                pk = self._job_pk(session)
                for task in outcome.tasks[:200]:
                    session.add(
                        SourcePage(
                            job_id=pk,
                            url=task.url,
                            final_url=task.url,
                            domain=registrable_domain(task.url),
                            source_type=task.source_type.value,
                            title=task.source_name,
                            description=task.query,
                            fetch_status="",
                        )
                    )

        await asyncio.to_thread(write)

    # -- the shared half ------------------------------------------------------
    async def _back_half(
        self,
        fetcher: Fetcher,
        targets: list[DomainTarget],
        source_leads: list[NormalizedLead],
        intent: SearchIntent,
    ) -> None:
        # ---- 4. crawl ------------------------------------------------------
        collected: list[NormalizedLead] = list(source_leads)
        progress = CrawlProgress()

        # Leads printed on the source pages exist before any domain completes;
        # checkpoint them first so a run killed mid-crawl keeps them too.
        await self._checkpoint_leads(source_leads)

        async def on_domain_done(target: DomainTarget, result: DomainCrawlResult, prog: CrawlProgress) -> None:
            leads = self._leads_from_domain(intent, target, result)
            collected.extend(leads)
            # Persist this domain's leads now, in their own transaction: a run
            # killed mid-crawl must keep what its finished domains found.
            await self._checkpoint_leads(leads)
            await self._persist_domain_result(target, result, len(leads))
            done, total = prog.domains_done, max(1, prog.domains_total)
            pct = 25 + int(60 * done / total)
            await self._set_status(
                JobStatus.RUNNING,
                JobStage.CRAWLING,
                min(85, pct),
                f"Crawling websites... {done}/{total} domains, {prog.pages_crawled} pages, {prog.emails_found} emails found.",
                counters={
                    "domains_crawled": prog.domains_crawled,
                    "domains_failed": prog.domains_failed,
                    "domains_blocked": prog.domains_blocked,
                    "pages_crawled": prog.pages_crawled,
                    "pages_failed": prog.pages_failed,
                    "emails_found": prog.emails_found,
                },
                failure_breakdown=dict(prog.failures),
            )

        if targets:
            await self._set_status(
                JobStatus.RUNNING, JobStage.CRAWLING, 26, f"Crawling {len(targets)} company websites..."
            )
            with browser_lane(BrowserLane.COMPANY):
                await crawl_domains(
                    fetcher,
                    targets,
                    self.settings,
                    intent=intent,
                    max_pages_per_domain=self.settings.max_pages_per_domain,
                    total_page_budget=self.settings.max_total_pages,
                    on_domain_done=on_domain_done,
                    should_stop=self.cancelled,
                    progress=progress,
                )

        self.counters.domains_crawled = progress.domains_crawled
        self.counters.domains_failed = progress.domains_failed
        self.counters.domains_blocked = progress.domains_blocked
        self.counters.pages_crawled = progress.pages_crawled + self._pages_already_fetched
        self.counters.pages_failed = progress.pages_failed
        # Merged, not replaced: a pasted page that could not be read was
        # already counted here before the crawl stage began.
        for code, count in progress.failures.items():
            self.counters.failure_breakdown[code] = (
                self.counters.failure_breakdown.get(code, 0) + count
            )
        self.counters.emails_found = len(collected)
        self.counters.role_emails = sum(
            1 for lead in collected if lead.email_type == EmailType.ROLE.value
        )
        self.counters.contacts_found = sum(1 for lead in collected if lead.full_name)

        self._raise_if_cancelled()

        # ---- 5. normalize / dedupe / score --------------------------------
        await self._set_status(
            JobStatus.RUNNING, JobStage.NORMALIZING, 88,
            f"Cleaning and deduplicating {len(collected)} records...",
        )
        dedupe_result = deduplicate(collected)
        self.counters.duplicates_removed = dedupe_result.duplicates_removed

        await self._set_status(JobStatus.RUNNING, JobStage.SCORING, 92, "Scoring leads...")
        scored = score_all(dedupe_result.leads)

        minimum = self.settings.min_lead_score
        kept = [lead for lead in scored if not is_low_quality(lead, minimum)]
        self.counters.low_quality_removed = len(scored) - len(kept)
        kept.sort(key=lambda l: (-l.lead_score, -l.relevance_score, l.company_domain, l.email))
        self.counters.final_leads = len(kept)

        # ---- 6. store ------------------------------------------------------
        await self._set_status(
            JobStatus.RUNNING, JobStage.STORING, 96, f"Storing {len(kept)} leads..."
        )
        await asyncio.to_thread(self._store_leads, kept)

        # Must precede the finalize: _finish_completed writes the row.
        self._record_browser_spend(fetcher)
        await self._finish_completed()

    # -- lead construction --------------------------------------------------
    def _leads_from_source_page(self, source: SourceResult, extraction: PageExtraction) -> list[NormalizedLead]:
        """Contacts published directly on the pasted page.

        Directories frequently list emails inline; ignoring them would throw
        away some of the best leads in the run.
        """
        intent = source.intent
        relevance, reasons = relevance_for(
            intent,
            company_name=extraction.company_name,
            domain=extraction.company_domain,
            text=extraction.description,
        )
        # A source-page email belongs to the listed business, not to the
        # directory, so we take the company identity from the email domain.
        # When the pasted page IS a company (not a directory listing many), its
        # own addresses are the prospects, so they must not be filtered out.
        source_type = source.analysis.source_type if source.analysis else SourceType.UNKNOWN
        single_org = source_type in (
            SourceType.COMPANY_WEBSITE,
            SourceType.COMPANY_LISTING,
            SourceType.PROFESSIONAL_LISTING,
            SourceType.UNKNOWN,
        )

        leads: list[NormalizedLead] = []
        for lead in build_leads(
            extraction,
            source_url=self.source_url,
            discovered_from_url=source.final_url,
            company_name="",
            company_domain="",
            industry=intent.industry,
            relevance=relevance,
            relevance_reasons=reasons,
            keep_role_emails=self.settings.keep_role_emails,
            intent_city=intent.city,
            intent_state=intent.state,
            intent_country=getattr(intent, "country", ""),
        ):
            email_domain = registrable_domain(lead.email.split("@")[-1])
            source_domain = registrable_domain(source.final_url)
            if email_domain and email_domain == source_domain and not single_org:
                # A directory's own address is not a prospect.
                continue
            lead.company_domain = email_domain
            lead.website = f"https://{email_domain}" if email_domain else ""
            lead.page_kind = "other" if single_org else "directory_listing"
            self._stamp_provenance(
                lead,
                source_type=source_type.value,
                source_name=registrable_domain(source.final_url),
                company_website=lead.website,
            )
            leads.append(lead)
        return leads

    def _leads_from_domain(
        self, intent: SearchIntent, target: DomainTarget, result: DomainCrawlResult
    ) -> list[NormalizedLead]:
        leads: list[NormalizedLead] = []
        company_name = result.company_name or target.anchor_text

        # A crawled company must never inherit the directory's own name. Partner
        # or member-benefit landing pages often echo it in their title, and an
        # anchor on the source page can too.
        owner = self._source_company_name
        if company_name and owner and company_name_key(company_name) == company_name_key(owner):
            company_name = ""
        if not company_name:
            company_name = _readable_name_from_domain(target.domain)

        website = f"https://{target.domain}" if target.domain else ""
        for extraction in result.extractions:
            built = build_leads(
                extraction,
                source_url=self.source_url or target.discovered_from_url,
                discovered_from_url=target.discovered_from_url,
                company_name=company_name,
                company_domain=target.domain,
                industry=intent.industry,
                relevance=result.relevance,
                relevance_reasons=result.relevance_reasons,
                keep_role_emails=self.settings.keep_role_emails,
                intent_city=intent.city,
                intent_state=intent.state,
                intent_country=getattr(intent, "country", ""),
            )
            for lead in built:
                # The listing gave us a tier before the crawl; the company's
                # own site is better evidence, so re-read it when the pages we
                # fetched published an address. Only ever an upgrade in
                # evidence quality - never a relabelling of a known location.
                lead.geo_tier = target.geo_tier or "UNKNOWN"
                lead.geo_confidence = target.geo_confidence or "unknown"
                lead.geo_matched_on = target.geo_matched_on or ""
                lead.geo_source_url = target.geo_source_url or ""
                if lead.city or lead.address:
                    own = classify_geography(
                        company_city=lead.city,
                        company_state=lead.state,
                        company_country=lead.country,
                        company_address=lead.address,
                        company_postal_code=lead.postal_code,
                        search_city=intent.city,
                        search_state=intent.state,
                        search_country=getattr(intent, "country", ""),
                        confidence=GeoConfidence.COMPANY_WEBSITE,
                    )
                    # The company's own site is authoritative: it replaces the
                    # directory's weaker evidence in either direction. Treating
                    # it as an upgrade-only would leave an offshore firm sitting
                    # at UNKNOWN because OUT_OF_AREA "ranks worse".
                    if own.tier is not GeoTier.UNKNOWN:
                        lead.geo_tier = own.tier.value
                        lead.geo_confidence = own.confidence.value
                        lead.geo_matched_on = own.matched_on[:200]
                        lead.geo_source_url = lead.contact_page_url or lead.geo_source_url
                self._stamp_provenance(
                    lead,
                    source_type=target.source_type,
                    source_name=target.source_name,
                    source_names=target.source_names,
                    directory_profile_url=target.profile_url,
                    company_website=lead.website or website,
                    discovered_at=target.discovered_at,
                )
            leads.extend(built)
        return leads

    @staticmethod
    def _stamp_provenance(
        lead: NormalizedLead,
        *,
        source_type: str = "",
        source_name: str = "",
        source_names: list[str] | None = None,
        directory_profile_url: str = "",
        company_website: str = "",
        discovered_at: str = "",
    ) -> None:
        """Record how this lead was found. Never overwrites a value already set."""
        if source_type and not lead.source_type:
            lead.source_type = source_type
        if source_name and not lead.source_name:
            lead.source_name = source_name
        if directory_profile_url and not lead.directory_profile_url:
            lead.directory_profile_url = directory_profile_url
        if company_website and not lead.company_website:
            lead.company_website = company_website
        for name in (source_names or ([source_name] if source_name else [])):
            if name and name not in lead.discovery_sources:
                lead.discovery_sources.append(name)
        lead.discovered_at = lead.discovered_at or discovered_at or _utc_now_iso()

    # -- persistence --------------------------------------------------------
    def _job_pk(self, session) -> int:
        if self._db_job_pk is None:
            row = session.execute(
                select(LeadJob.id).where(LeadJob.job_id == self.job_id)
            ).scalar_one_or_none()
            if row is None:
                # The row was deleted under us - abort quietly, not with a
                # PIPELINE_ERROR written to a job that no longer exists.
                raise JobDeletedError(self.job_id)
            self._db_job_pk = row
        return self._db_job_pk

    async def _set_status(
        self,
        status: JobStatus,
        stage: JobStage,
        progress: int,
        message: str,
        *,
        source_type: str | None = None,
        search_intent: dict | None = None,
        counters: dict | None = None,
        failure_breakdown: dict | None = None,
    ) -> None:
        def write() -> None:
            with session_scope() as session:
                job = session.execute(
                    select(LeadJob).where(LeadJob.job_id == self.job_id)
                ).scalar_one_or_none()
                if job is None:
                    return
                job.status = status.value
                job.stage = stage.value
                job.progress = max(0, min(100, progress))
                job.status_message = message
                if source_type is not None:
                    job.source_type = source_type
                if search_intent is not None:
                    job.search_intent = search_intent
                if failure_breakdown is not None:
                    job.failure_breakdown = failure_breakdown
                for key, value in (counters or {}).items():
                    setattr(job, key, value)
                # Keep the funnel fields that the pipeline owns in sync.
                for key in ("raw_links_found", "unique_urls", "unique_domains", "relevant_domains", "domains_queued"):
                    setattr(job, key, getattr(self.counters, key))
                job.notes = list(self.counters.notes)

        await asyncio.to_thread(write)

    async def _save_source_page(self, source: SourceResult) -> None:
        def write() -> None:
            with session_scope() as session:
                pk = self._job_pk(session)
                analysis = source.analysis
                fetch = source.fetch
                session.add(
                    SourcePage(
                        job_id=pk,
                        url=source.url,
                        final_url=source.final_url,
                        domain=registrable_domain(source.final_url),
                        source_type=analysis.source_type.value if analysis else SourceType.UNKNOWN.value,
                        fetch_status=fetch.status.value if fetch else "",
                        http_status=fetch.http_status if fetch else None,
                        title=analysis.title if analysis else "",
                        description=analysis.description if analysis else "",
                        links_found=source.raw_link_count,
                        domains_found=len({c.domain for c in source.candidates}),
                        signals=list(analysis.detected_signals) if analysis else [],
                    )
                )
                for extra in source.pagination_pages:
                    session.add(
                        SourcePage(
                            job_id=pk,
                            url=extra.url,
                            final_url=extra.url,
                            domain=registrable_domain(extra.url),
                            source_type=analysis.source_type.value if analysis else SourceType.UNKNOWN.value,
                            fetch_status="OK",
                            is_pagination=True,
                        )
                    )
                job = session.get(LeadJob, pk)
                if job is not None and not job.source_domain:
                    # First page wins. Later pages in a multi-URL run have
                    # their own domains; the job keeps the one it started from.
                    job.source_domain = registrable_domain(source.final_url)

        await asyncio.to_thread(write)

    async def _save_domains(self, targets: list[DomainTarget]) -> None:
        def write() -> None:
            with session_scope() as session:
                pk = self._job_pk(session)
                session.add_all(
                    [
                        DiscoveredDomain(
                            job_id=pk,
                            domain=target.domain,
                            status=DomainStatus.QUEUED.value,
                            company_name=target.anchor_text[:255],
                            discovered_from_url=target.discovered_from_url,
                            anchor_text=target.anchor_text[:500],
                            link_relevance=target.link_relevance,
                            relevance_score=target.relevance,
                            relevance_reasons=list(target.relevance_reasons),
                            candidate_urls=[c.url for c in target.candidates[:8]],
                        )
                        for target in targets
                    ]
                )

        await asyncio.to_thread(write)

    async def _persist_domain_result(
        self, target: DomainTarget, result: DomainCrawlResult, leads_found: int
    ) -> None:
        def write() -> None:
            with session_scope() as session:
                pk = self._job_pk(session)
                row = session.execute(
                    select(DiscoveredDomain).where(
                        DiscoveredDomain.job_id == pk, DiscoveredDomain.domain == target.domain
                    )
                ).scalar_one_or_none()
                if row is not None:
                    row.status = result.status.value
                    row.pages_crawled = result.pages_fetched
                    row.pages_failed = result.pages_failed
                    row.emails_found = result.emails_found
                    row.leads_found = leads_found
                    row.failure_breakdown = dict(result.failures)
                    row.error = result.error[:500]
                    if result.company_name:
                        row.company_name = result.company_name[:255]
                    if result.relevance:
                        row.relevance_score = result.relevance

                session.add_all(
                    [
                        CrawlPage(
                            job_id=pk,
                            domain_id=row.id if row is not None else None,
                            url=extraction.url,
                            domain=target.domain,
                            page_kind=extraction.page_kind,
                            status="OK",
                            emails_found=len(extraction.emails),
                            people_found=len(extraction.people),
                        )
                        for extraction in result.extractions
                    ]
                )

        await asyncio.to_thread(write)

    # -- incremental checkpointing ------------------------------------------
    async def _checkpoint_leads(self, new_leads: list[NormalizedLead]) -> None:
        """Persist one batch of leads the moment its domain completes.

        Before this existed, every lead lived only in memory until the final
        store: a run killed mid-crawl lost everything its finished domains had
        found. Each batch now runs through a run-level index that mirrors the
        end-of-run :func:`deduplicate` - email merges are applied identically
        (merge_leads is idempotent, so the final pass repeating them changes
        nothing) and person-duplicates are skipped - then the survivors are
        written in their own transaction. The final store reconciles anything
        this snapshot got approximately right (see _store_leads).
        """
        fresh: list[NormalizedLead] = []
        for lead in new_leads:
            key = lead.key()
            if not key:
                continue
            existing = self._ckpt_by_email.get(key)
            if existing is not None:
                # Exactly the email level of deduplicate(), applied early.
                merge_leads(existing, lead)
                continue
            self._ckpt_by_email[key] = lead
            pkey = person_key(lead)
            if pkey:
                winner = self._ckpt_by_person.get(pkey)
                if winner is None:
                    self._ckpt_by_person[pkey] = key
                elif _person_rank(lead) > _person_rank(self._ckpt_by_email[winner]):
                    self._ckpt_by_person[pkey] = key
                else:
                    # Same human, weaker address: the final dedupe will merge
                    # this into the winner, so storing it now would be churn.
                    continue
            fresh.append(lead)

        rows: list[dict] = []
        for lead in fresh:
            if lead.key() in self._stored_emails:
                continue
            # Score a shallow copy: the shared object must stay unscored so
            # the final pass ranks person-duplicates exactly as it does today
            # (scoring there happens only after deduplication).
            probe = copy.copy(lead)
            apply_score(probe)
            if is_low_quality(probe, self.settings.min_lead_score):
                continue
            rows.append(self._lead_row_values(probe))
            self._stored_emails.add(lead.key())
        if rows:
            await asyncio.to_thread(self._persist_lead_rows, rows)
            # A best-effort count for a run that never reaches the finish
            # line; a completed run overwrites it with the canonical figure.
            self.counters.final_leads = len(self._stored_emails)

    @staticmethod
    def _lead_row_values(lead: NormalizedLead) -> dict:
        """Column values for one stored lead; ``job_id`` is added at write time.

        List fields are copied because other domains keep merging into the
        shared objects while a checkpoint write is in flight.
        """
        return {
            "email": lead.email,
            "email_type": lead.email_type,
            "first_name": lead.first_name[:120],
            "last_name": lead.last_name[:120],
            "full_name": lead.full_name[:200],
            "job_title": lead.job_title[:200],
            "company_name": lead.company_name[:255],
            "company_domain": lead.company_domain[:255],
            "website": lead.website,
            "phone": lead.phone[:64],
            "mobile": lead.mobile[:64],
            "linkedin_url": lead.linkedin_url,
            "facebook_url": lead.facebook_url,
            "instagram_url": lead.instagram_url,
            "x_url": lead.x_url,
            "youtube_url": lead.youtube_url,
            "address": lead.address,
            "city": lead.city[:120],
            "state": lead.state[:120],
            "country": lead.country[:120],
            "search_city": lead.search_city[:120],
            "search_state": lead.search_state[:120],
            "search_country": lead.search_country[:120],
            "area_match": lead.area_match[:16],
            "postal_code": lead.postal_code[:32],
            "industry": lead.industry[:120],
            "business_category": lead.business_category[:120],
            "description": lead.description,
            "source_url": lead.source_url,
            "source_domain": lead.source_domain[:255],
            "source_type": lead.source_type[:32],
            "source_name": lead.source_name[:160],
            "geo_tier": lead.geo_tier[:16],
            "geo_confidence": lead.geo_confidence[:24],
            "geo_matched_on": lead.geo_matched_on[:200],
            "geo_source_url": lead.geo_source_url,
            "discovery_sources": list(lead.discovery_sources[:20]),
            "directory_profile_url": lead.directory_profile_url,
            "company_website": lead.company_website,
            "discovered_at": lead.discovered_at[:40],
            "discovered_from_url": lead.discovered_from_url,
            "contact_page_url": lead.contact_page_url,
            "profile_page_url": lead.profile_page_url,
            "page_kind": lead.page_kind[:32],
            "all_source_urls": list(lead.all_source_urls[:20]),
            "extraction_method": lead.extraction_method[:32],
            "association": lead.association[:48],
            "extraction_timestamp": lead.extraction_timestamp[:40],
            "lead_score": lead.lead_score,
            "score_reasons": list(lead.score_reasons),
            "relevance_score": lead.relevance_score,
            "relevance_reasons": list(lead.relevance_reasons),
            "confidence": lead.confidence,
            "is_inferred_email": lead.is_inferred_email,
            "inferred_email": lead.inferred_email[:320],
        }

    def _persist_lead_rows(self, rows: list[dict]) -> None:
        """Insert lead rows in small transactions, isolating any bad row.

        A chunk that trips the (job_id, email) unique index - or anything
        else the database refuses - is retried row by row, so one bad row
        costs only itself instead of rolling back the whole batch.
        """
        for start in range(0, len(rows), LEAD_STORE_CHUNK):
            chunk = rows[start:start + LEAD_STORE_CHUNK]
            try:
                with session_scope() as session:
                    pk = self._job_pk(session)
                    session.add_all([Lead(job_id=pk, **values) for values in chunk])
            except IntegrityError:
                for values in chunk:
                    try:
                        with session_scope() as session:
                            pk = self._job_pk(session)
                            session.add(Lead(job_id=pk, **values))
                    except IntegrityError as exc:
                        logger.warning(
                            "lead.store_skipped job_id=%s email=%s: %s",
                            self.job_id, values.get("email", ""), exc.orig,
                        )

    def _store_leads(self, leads: list[NormalizedLead]) -> None:
        """Persist the final lead set, reconciling with the checkpointed rows.

        Domains checkpoint their leads as they complete, so most rows already
        exist by now. This pass makes the stored set exactly what the
        end-of-run dedupe/score/filter decided: checkpoint rows the final
        dedupe merged away are removed, survivors are refreshed with their
        fully merged field values, and anything not yet stored is inserted.
        """
        if not leads and not self._stored_emails:
            return
        keep: dict[str, NormalizedLead] = {}
        for lead in leads:
            key = lead.key()
            if key and key not in keep:
                keep[key] = lead

        to_insert: list[dict] = []
        with session_scope() as session:
            pk = self._job_pk(session)
            existing = {
                row.email.lower().strip(): row
                for row in session.execute(
                    select(Lead).where(Lead.job_id == pk)
                ).scalars()
            }
            for key, row in existing.items():
                if key not in keep:
                    session.delete(row)
            for key, lead in keep.items():
                values = self._lead_row_values(lead)
                row = existing.get(key)
                if row is None:
                    to_insert.append(values)
                else:
                    for name, value in values.items():
                        setattr(row, name, value)
        self._persist_lead_rows(to_insert)

    # -- terminal states ----------------------------------------------------
    async def _finalize(self, status: JobStatus, message: str, error: str = "", error_code: str = "") -> None:
        runtime = time.perf_counter() - self._started

        def write() -> None:
            with session_scope() as session:
                job = session.execute(
                    select(LeadJob).where(LeadJob.job_id == self.job_id)
                ).scalar_one_or_none()
                if job is None:
                    return
                job.status = status.value
                job.stage = JobStage.DONE.value
                job.progress = 100 if status is JobStatus.COMPLETED else job.progress
                job.status_message = message
                job.error = error
                job.error_code = error_code
                job.finished_at = datetime.now(timezone.utc)
                job.runtime_seconds = round(runtime, 2)
                job.failure_breakdown = dict(self.counters.failure_breakdown)
                job.notes = list(self.counters.notes)
                if self._discovery_report:
                    job.discovery_report = self._discovery_report
                for key, value in self.counters.as_dict().items():
                    setattr(job, key, value)

        await asyncio.to_thread(write)
        logger.info(
            "job.finish job_id=%s status=%s runtime=%.1fs funnel=%s",
            self.job_id, status.value, runtime, self.counters.as_dict(),
        )

    async def _finish_completed(self) -> None:
        count = self.counters.final_leads
        message = (
            f"Completed. {count} lead{'s' if count != 1 else ''} extracted from "
            f"{self.counters.domains_crawled} domain(s)."
        )
        if count == 0:
            message = (
                "Completed, but no public contact details were found on the pages that "
                "could be crawled."
            )
        await self._finalize(JobStatus.COMPLETED, message)

    async def _finish_failed(self, error: str, code: str, hint: str = "") -> None:
        if hint:
            self.counters.notes.append(hint)
        await self._finalize(JobStatus.FAILED, error, error=error, error_code=code)

    async def _finish_cancelled(self) -> None:
        await self._finalize(JobStatus.CANCELLED, "Job cancelled by user.")
