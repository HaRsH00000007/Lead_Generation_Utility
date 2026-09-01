"""REST API for the lead generation utility."""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.orm import Session

from ..config import settings
from ..constants import JobStatus, SourceType
from ..discovery.engine import DiscoveryEngine
from ..discovery.models import InputKind
from ..discovery.source_registry import default_registry, source_to_dict
from ..models.job import LeadJob
from ..models.lead import Lead
from ..models.schemas import (
    AnalyzeUrlRequest,
    AnalyzeUrlResponse,
    DomainSummary,
    ExportRequest,
    InputAnalysisResponse,
    JobCreateRequest,
    JobFunnel,
    JobResponse,
    JobStats,
    LeadPage,
    LeadResponse,
    SkippedSource,
    SourcePlanEntry,
)
from ..source.analyzer import route_input
from ..source.models import SearchEngine
from ..db.session import get_session
from ..scraper.fetcher import Fetcher
from ..scraper.links import build_candidates, is_company_candidate
from ..scraper.parser import parse
from ..scraper.source_analyzer import classify_source
from ..scraper.validators import UrlValidationError, validate_url
from ..services import (
    admin_service,
    export_service,
    job_service,
    lead_service,
    master_export_service,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/leadgen", tags=["leadgen"])


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _job_or_404(session: Session, job_id: str) -> LeadJob:
    job = lead_service.job_by_public_id(session, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' was not found.")
    return job


def _to_job_response(job: LeadJob) -> JobResponse:
    return JobResponse(
        job_id=job.job_id,
        source_url=job.source_url,
        source_urls=job.source_url_list,
        source_domain=job.source_domain or "",
        source_type=job.source_type,
        input_kind=job.input_kind or InputKind.DIRECT_WEBPAGE.value,
        input_value=job.input_value or job.source_url,
        search_query=job.search_query or "",
        search_engine=job.search_engine or "",
        target_leads=job.target_leads or 0,
        discovery_report=job.discovery_report or {},
        status=JobStatus(job.status),
        stage=job.stage,
        progress=job.progress,
        status_message=job.status_message or "",
        error=job.error or "",
        error_code=job.error_code or "",
        search_intent=job.search_intent or {},
        funnel=JobFunnel(**job.funnel()),
        failure_breakdown=job.failure_breakdown or {},
        notes=job.notes or [],
        settings_snapshot=job.settings_snapshot or {},
        created_at=job.created_at,
        started_at=job.started_at,
        finished_at=job.finished_at,
        runtime_seconds=job.runtime_seconds or 0.0,
    )


def _to_lead_response(lead: Lead) -> LeadResponse:
    return LeadResponse(**lead.as_dict())


def _domain_summary(row) -> DomainSummary:
    return DomainSummary(
        domain=row.domain,
        status=row.status,
        company_name=row.company_name or "",
        relevance_score=row.relevance_score or 0,
        pages_crawled=row.pages_crawled or 0,
        pages_failed=row.pages_failed or 0,
        emails_found=row.emails_found or 0,
        leads_found=row.leads_found or 0,
        error=row.error or "",
        discovered_from_url=row.discovered_from_url or "",
    )


# ---------------------------------------------------------------------------
# config + preflight
# ---------------------------------------------------------------------------

@router.get("/config")
def get_config() -> dict:
    """Active crawl budget and crawling engine, so the UI shows real limits."""
    from ..crawler import engine_report

    return {
        "limits": settings.as_public_dict(),
        "crawler": engine_report(),
        "app_name": settings.app_name,
    }


@router.post("/analyze", response_model=InputAnalysisResponse)
async def analyze(request: AnalyzeUrlRequest) -> InputAnalysisResponse:
    """Preflight whatever the user typed, before any run starts.

    Routing happens first, and it decides whether anything is fetched at all:

    * **Search query** - parsed and planned entirely offline.
    * **Search-engine URL** - the ``q`` parameter is read and the URL is
      discarded. The engine is *not* requested, so there is no robots.txt to
      obey, no interstitial to defeat and nothing to bypass.
    * **Public webpage** - fetched once, exactly as before.
    """
    parsed = route_input(request.input_value, request.input_type)
    base = InputAnalysisResponse(
        input_value=request.input_value,
        input_kind=parsed.kind.value,
        source_label=parsed.source_label,
        engine=parsed.engine.value if parsed.engine is not SearchEngine.UNKNOWN else "",
        engine_label=parsed.engine.label if parsed.engine is not SearchEngine.UNKNOWN else "",
        search_query=parsed.query,
        search_intent=parsed.intent.as_dict(),
        needs_discovery=parsed.needs_discovery,
    )

    if parsed.kind is InputKind.INVALID:
        base.status = "Invalid input"
        base.error = parsed.error
        base.message = parsed.error
        return base

    if parsed.needs_discovery:
        return _plan_response(base, parsed)

    base.urls = parsed.source_urls
    base.skipped_urls = [
        SkippedSource(name=entry.get("url", ""), reason=entry.get("reason", ""),
                      detail=entry.get("reason", ""))
        for entry in parsed.skipped
    ]

    # Each page is independent, so preflight them together rather than in
    # series - ten URLs should cost one page's wait, not ten.
    base.pages = list(await asyncio.gather(*(_analyze_webpage(u) for u in parsed.source_urls)))
    base.fetched = True
    base.page = base.pages[0] if base.pages else None

    reachable = [page for page in base.pages if page.reachable]
    if len(base.pages) > 1:
        base.status = (
            f"{len(reachable)} of {len(base.pages)} pages readable"
            if reachable else "None of these pages could be read"
        )
        base.message = "; ".join(
            f"{page.url} - {page.message}" for page in base.pages if not page.reachable
        ) or f"{sum(p.candidate_domains for p in reachable)} company domains visible across these pages."
        unreadable = len(base.pages) - len(reachable)
        base.warning = (
            f"{unreadable} of these pages could not be read and will be skipped."
            if unreadable else ""
        )
    elif base.page is not None:
        base.status = "Public webpage" if base.page.reachable else "Could not read the page"
        base.message = base.page.message
        base.warning = base.page.warning

    if base.skipped_urls:
        skipped_note = f"{len(base.skipped_urls)} pasted entr" + (
            "y was" if len(base.skipped_urls) == 1 else "ies were"
        ) + " ignored."
        base.warning = f"{base.warning} {skipped_note}".strip()

    first_intent = next((page.search_intent for page in reachable if page.search_intent), None)
    base.search_intent = first_intent or base.search_intent
    return base


def _plan_response(base: InputAnalysisResponse, parsed) -> InputAnalysisResponse:
    """Fill in the discovery plan for a search input. Makes no HTTP request."""
    engine = DiscoveryEngine(config=settings)
    plan = engine.plan(parsed.intent)

    base.fetched = False
    base.expanded_queries = [v.query for v in plan.variations]
    base.planned_sources = [
        SourcePlanEntry(
            name=s.definition.name,
            base_url=s.definition.base_url,
            source_type=s.definition.source_type.value,
            scraper_type=s.definition.scraper_type.value,
            score=s.score,
            reasons=list(s.reasons),
        )
        for s in plan.sources
    ]
    base.skipped_sources = [SkippedSource(**entry) for entry in plan.skipped_sources]
    base.entry_urls = [task.url for task in plan.tasks]

    if parsed.kind is InputKind.SEARCH_URL:
        base.status = "Search intent extracted successfully."
        base.message = (
            f"Read the search phrase out of the {parsed.engine.label} URL. "
            f"{parsed.engine.label} itself is not fetched or crawled."
        )
    else:
        base.status = "Search query accepted."
        base.message = "Public sources will be discovered for this query."

    if not plan.sources:
        base.warning = (
            "No registered public source matches this query yet, so a run would find "
            "nothing. Add a directory you have verified is crawlable to "
            "backend/sources.json, or paste a directory URL directly."
        )
    elif plan.notes:
        base.warning = plan.notes[0]
    return base


async def _analyze_webpage(url: str) -> AnalyzeUrlResponse:
    """The original single-page preflight, unchanged in behaviour."""
    try:
        validate_url(url, allow_private=settings.allow_private_networks)
    except UrlValidationError as exc:
        return AnalyzeUrlResponse(url=url, valid=False, message=str(exc))

    async with Fetcher(settings) as fetcher:
        result = await fetcher.fetch(url)

    if not result.ok:
        return AnalyzeUrlResponse(
            url=url,
            valid=True,
            reachable=False,
            fetch_status=result.status.value,
            message=_fetch_message(result.status.value),
        )

    page = parse(result.html, result.final_url)
    analysis = classify_source(result.final_url, page)
    candidates = build_candidates(
        page.links(), result.final_url, intent_keywords=analysis.intent.keyword_tuple()
    )
    company_domains = {c.domain for c in candidates if c.is_external and is_company_candidate(c.url)}

    warning = ""
    if analysis.source_type is SourceType.SEARCH_RESULTS and not company_domains:
        warning = (
            "This search engine did not expose result links to the scraper. "
            "A directory or association listing page will work better."
        )
    elif not company_domains and analysis.source_type is not SourceType.COMPANY_WEBSITE:
        warning = "No external company domains were found on this page."

    return AnalyzeUrlResponse(
        url=result.final_url,
        valid=True,
        reachable=True,
        source_type=analysis.source_type.value,
        title=analysis.title,
        description=analysis.description,
        fetch_status=result.status.value,
        search_intent=analysis.intent.as_dict(),
        candidate_links=len(candidates),
        candidate_domains=len(company_domains),
        warning=warning,
    )


def _fetch_message(code: str) -> str:
    return {
        "BLOCKED": "The page returned an anti-bot or verification interstitial. This tool does not bypass those.",
        "JS_REQUIRED": "The page needs JavaScript to render its content, so nothing public was readable.",
        "ROBOTS_BLOCKED": "This site's robots.txt disallows automated access to that URL.",
        "HTTP_403": "The site refused the request (HTTP 403).",
        "HTTP_404": "That page was not found (HTTP 404).",
        "HTTP_429": "The site is rate-limiting requests (HTTP 429).",
        "TIMEOUT": "The site did not respond in time.",
        "DNS_ERROR": "That domain could not be resolved.",
        "SSRF_BLOCKED": "That URL points at a private or internal address and was refused.",
        "NON_HTML": "That URL is not an HTML page.",
    }.get(code, f"The page could not be fetched ({code}).")


# ---------------------------------------------------------------------------
# jobs
# ---------------------------------------------------------------------------

@router.post("/jobs", response_model=JobResponse, status_code=status.HTTP_202_ACCEPTED)
async def create_job(request: JobCreateRequest, session: Session = Depends(get_session)) -> JobResponse:
    """Route the input, create a job and start it in the background.

    Only a DIRECT_WEBPAGE input is URL-validated, because it is the only one
    that will be fetched. A search-engine URL never reaches the fetcher: its
    query is extracted here and the URL is kept purely as a record of what the
    user pasted.
    """
    parsed = route_input(request.user_input, request.input_type)

    if parsed.kind is InputKind.INVALID:
        raise HTTPException(status_code=400, detail=parsed.error or "That input cannot be processed.")

    if parsed.kind is InputKind.DIRECT_WEBPAGE:
        # Every URL is checked, not just the first: a list is only safe if all
        # of it is.
        for url in parsed.source_urls:
            try:
                validate_url(url, allow_private=settings.allow_private_networks)
            except UrlValidationError as exc:
                detail = f"{url}: {exc}" if parsed.is_multi_source else str(exc)
                raise HTTPException(status_code=400, detail=detail) from exc

    job = job_service.create_job(session, request, parsed)
    session.commit()
    session.refresh(job)

    await job_service.start_job(job.job_id, request, parsed)
    logger.info(
        "job.created job_id=%s kind=%s input=%r",
        job.job_id, parsed.kind.value, request.user_input[:200],
    )
    return _to_job_response(job)


@router.get("/sources")
def list_sources() -> dict:
    """The public sources the discovery engine can use.

    Includes the disabled ones and why, so an operator can see that a thin run
    is a coverage limit rather than a silent failure.
    """
    registry = default_registry()
    return {
        "enabled": [source_to_dict(s) for s in registry.enabled()],
        "disabled": [source_to_dict(s) for s in registry.disabled()],
        "total": len(registry),
    }


@router.get("/jobs", response_model=list[JobResponse])
def list_jobs(
    limit: int = Query(25, ge=1, le=200),
    offset: int = Query(0, ge=0),
    session: Session = Depends(get_session),
) -> list[JobResponse]:
    from sqlalchemy import select

    rows = session.execute(
        select(LeadJob).order_by(LeadJob.created_at.desc()).limit(limit).offset(offset)
    ).scalars().all()
    return [_to_job_response(job) for job in rows]


@router.get("/jobs/{job_id}", response_model=JobResponse)
def get_job(job_id: str, session: Session = Depends(get_session)) -> JobResponse:
    return _to_job_response(_job_or_404(session, job_id))


@router.post("/jobs/{job_id}/cancel", response_model=JobResponse)
async def cancel_job(job_id: str, session: Session = Depends(get_session)) -> JobResponse:
    job = _job_or_404(session, job_id)
    if job.status in (JobStatus.COMPLETED.value, JobStatus.FAILED.value, JobStatus.CANCELLED.value):
        raise HTTPException(status_code=409, detail=f"Job is already {job.status}.")
    await job_service.cancel_job(job_id)
    session.expire_all()
    return _to_job_response(_job_or_404(session, job_id))


@router.delete("/jobs/{job_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_job(job_id: str, session: Session = Depends(get_session)) -> Response:
    job = _job_or_404(session, job_id)
    if job.status in (JobStatus.PENDING.value, JobStatus.RUNNING.value):
        # Stop the pipeline and wait for it to unwind BEFORE the row goes:
        # deleting under a live run leaves it writing to a job that no longer
        # exists (and previously surfaced as a spurious PIPELINE_ERROR).
        await job_service.cancel_job(job_id)
        await job_service.stop_job(job_id)
        session.expire_all()
        job = _job_or_404(session, job_id)
    session.delete(job)
    session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/jobs/{job_id}/stats", response_model=JobStats)
def get_job_stats(job_id: str, session: Session = Depends(get_session)) -> JobStats:
    job = _job_or_404(session, job_id)
    domains = lead_service.domain_summaries(session, job.id)
    return JobStats(
        job_id=job.job_id,
        status=JobStatus(job.status),
        funnel=JobFunnel(**job.funnel()),
        failure_breakdown=job.failure_breakdown or {},
        score_distribution=lead_service.score_distribution(session, job.id),
        email_type_breakdown=lead_service.email_type_breakdown(session, job.id),
        top_domains=[_domain_summary(d) for d in domains[:10]],
        domains=[_domain_summary(d) for d in domains],
        runtime_seconds=job.runtime_seconds or 0.0,
        notes=job.notes or [],
    )


# ---------------------------------------------------------------------------
# leads
# ---------------------------------------------------------------------------

@router.get("/jobs/{job_id}/leads", response_model=LeadPage)
def list_leads(
    job_id: str,
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    search: str | None = None,
    min_score: int | None = Query(None, ge=0, le=100),
    max_score: int | None = Query(None, ge=0, le=100),
    email_type: list[str] | None = Query(None),
    industry: list[str] | None = Query(None),
    city: list[str] | None = Query(None),
    company: list[str] | None = Query(None),
    has_phone: bool | None = None,
    has_name: bool | None = None,
    has_title: bool | None = None,
    sort_by: str = "lead_score",
    sort_dir: str = "desc",
    include_facets: bool = True,
    session: Session = Depends(get_session),
) -> LeadPage:
    job = _job_or_404(session, job_id)
    query = lead_service.build_query(
        job.id,
        search=search,
        min_score=min_score,
        max_score=max_score,
        email_types=email_type,
        industries=industry,
        cities=city,
        companies=company,
        has_phone=has_phone,
        has_name=has_name,
        has_title=has_title,
    )
    total = lead_service.count_query(session, query)
    query = lead_service.apply_sort(query, sort_by, sort_dir).limit(limit).offset(offset)
    rows = session.execute(query).scalars().all()
    return LeadPage(
        items=[_to_lead_response(lead) for lead in rows],
        total=total,
        limit=limit,
        offset=offset,
        facets=lead_service.facets(session, job.id) if include_facets else {},
    )


@router.get("/leads/{lead_id}", response_model=LeadResponse)
def get_lead(lead_id: int, session: Session = Depends(get_session)) -> LeadResponse:
    lead = session.get(Lead, lead_id)
    if lead is None:
        raise HTTPException(status_code=404, detail=f"Lead {lead_id} was not found.")
    return _to_lead_response(lead)


# ---------------------------------------------------------------------------
# export
# ---------------------------------------------------------------------------

@router.post("/export")
def export_leads(request: ExportRequest, session: Session = Depends(get_session)) -> Response:
    job = _job_or_404(session, request.job_id)
    query = lead_service.build_query(
        job.id,
        search=request.search,
        min_score=request.min_score,
        email_types=request.email_types,
        has_name=request.has_name,
        has_phone=request.has_phone,
        lead_ids=request.lead_ids,
    )
    query = lead_service.apply_sort(query, "lead_score", "desc")
    leads = list(session.execute(query).scalars().all())

    content, media_type, filename = export_service.export(leads, request.format, job_id=job.job_id)
    logger.info("export job_id=%s format=%s rows=%d", job.job_id, request.format, len(leads))
    return Response(
        content=content,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Lead-Count": str(len(leads)),
            "Access-Control-Expose-Headers": "Content-Disposition, X-Lead-Count",
        },
    )


# ---------------------------------------------------------------------------
# persisted CSV exports
# ---------------------------------------------------------------------------

@router.post("/jobs/{job_id}/export-file")
def write_run_csv(job_id: str, session: Session = Depends(get_session)) -> dict:
    """Write this run's leads to a named CSV on disk and merge into the master.

    Persisting rather than streaming means the file survives the run: RPO can
    be processed over several sessions and every one adds to the same master
    dataset instead of producing a throwaway download.
    """
    job = _job_or_404(session, job_id)
    run = master_export_service.export_run(session, job)
    master = master_export_service.merge_into_master(session, job)
    return {
        "run": {"filename": run.filename, "rows": run.rows, "path": str(run.path)},
        "master": {
            "filename": master.filename, "rows": master.rows,
            "added": master.added, "skipped": master.skipped, "path": str(master.path),
        },
    }


@router.get("/jobs/{job_id}/download")
def download_run_csv(job_id: str, session: Session = Depends(get_session)) -> Response:
    """Download this run's leads as a named CSV."""
    job = _job_or_404(session, job_id)
    result = master_export_service.export_run(session, job)
    return Response(
        content=result.path.read_bytes(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{result.filename}"',
            "X-Lead-Count": str(result.rows),
            "Access-Control-Expose-Headers": "Content-Disposition, X-Lead-Count",
        },
    )


@router.get("/master")
def get_master_stats() -> dict:
    """Size and identity of the accumulated master lead file."""
    return master_export_service.master_stats()


@router.post("/master/rebuild")
def rebuild_master(session: Session = Depends(get_session)) -> dict:
    """Reconcile every stored lead into the master CSV."""
    result = master_export_service.merge_into_master(session, None)
    return {"filename": result.filename, "rows": result.rows,
            "added": result.added, "skipped": result.skipped, "path": str(result.path)}


@router.get("/master/download")
def download_master() -> Response:
    """Download the accumulated master CSV."""
    content, filename = master_export_service.master_csv_bytes()
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Access-Control-Expose-Headers": "Content-Disposition",
        },
    )


# ---------------------------------------------------------------------------
# admin dashboard
# ---------------------------------------------------------------------------
# Read-only views over what the pipeline already stored. These never start,
# alter or cancel anything - the dashboard observes the system, it does not
# drive it.

@router.get("/admin/stats")
def admin_stats(session: Session = Depends(get_session)) -> dict:
    """Headline numbers for the whole installation."""
    return admin_service.system_stats(session)


@router.get("/admin/divisions")
def admin_divisions(session: Session = Depends(get_session)) -> dict:
    """One card per Headfield division, with what has been harvested for it.

    Every division is returned, including those with nothing yet: a zero says
    no work has been done there, which is a fact worth showing.
    """
    return admin_service.division_cards(session)


@router.get("/admin/domains")
def admin_domains(
    limit: int = Query(24, ge=1, le=admin_service.MAX_CARDS),
    offset: int = Query(0, ge=0),
    search: str = Query("", max_length=200),
    industry: str = Query("", max_length=80),
    sort: str = Query("leads"),
    job_id: str = Query("", max_length=64),
    session: Session = Depends(get_session),
) -> dict:
    """One card per company domain, with the addresses harvested from it.

    Cards are the live part of the dashboard: while a crawl runs, a domain's
    ``leads`` count and ``emails`` preview grow on each poll.
    """
    if sort not in admin_service.SORTS:
        raise HTTPException(
            status_code=400,
            detail=f"sort must be one of: {', '.join(sorted(admin_service.SORTS))}",
        )
    return admin_service.domain_cards(
        session,
        limit=limit,
        offset=offset,
        search=search,
        industry=industry,
        sort=sort,
        job_id=job_id,
    )


@router.get("/admin/industries")
def admin_industries(session: Session = Depends(get_session)) -> dict:
    """Industries that have leads, for the dashboard filter."""
    return {"industries": admin_service.industries(session)}
