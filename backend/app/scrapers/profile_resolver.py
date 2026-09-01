"""Directory profile page -> the company's own website.

This is the layer that turns a listing into something crawlable. A directory
page usually links each business to *its own profile on that directory*, not to
the business's website:

    /law-firms/new-yorks-top-law-firms      (listing)
      -> /king-spalding/true-picture/3635/1 (profile, still the directory)
        -> https://www.kslaw.com            (the firm - what we actually want)

Without the middle hop the crawler sees two external domains on a page of sixty
firms. With it, each profile is opened once and the firm's real domain is read
out of it.

Choosing the website
--------------------
A profile page links to many external things: the firm's site, its recruitment
microsite, third-party tools, the directory's own sister publications, social
profiles. :func:`select_company_website` scores the candidates rather than
taking the first one, weighting:

* explicit labels ("Learn more about the firm", "Official website")
* a link to the domain *root* rather than a deep page
* how many times the profile links to that domain at all
* similarity between the domain and the company's name

and excluding the directory's own family of domains, social networks and the
platform/aggregator list. Nothing is guessed: if no external link survives, the
profile resolves with no website and is reported as such.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import urlsplit

from ..config import Settings, settings as default_settings
from ..constants import NON_COMPANY_DOMAINS, SOCIAL_DOMAINS
from ..discovery.models import BusinessCandidate, SourceType, StructuredIntent
from ..discovery.url_classifier import UrlKind, classify_url
from ..scraper.extractor import PHONE_RE, PageExtraction, extract_page, normalize_phone
from ..scraper.fetcher import Fetcher
from ..scraper.links import domain_of, normalize_url, unwrap_redirect
from ..scraper.parser import ParsedPage, collapse_whitespace, node_text, parse
from ..scraper.validators import registrable_domain
from ..services import profile_cache_service as profile_cache
from .directory import _business_entities, _first_url

logger = logging.getLogger(__name__)

# Anchor/label text that explicitly announces the company's own site.
STRONG_WEBSITE_LABELS: tuple[str, ...] = (
    "official website", "company website", "firm website", "practice website",
    "visit website", "visit our website", "visit the website", "view website",
    "go to website", "website", "web site", "homepage", "home page",
    "learn more about the firm", "learn more about the company",
    "more about the firm", "about the firm", "firm profile", "official site",
    "visit site", "their website", "our website",
)

# Weaker, but still firm-owned: a careers or recruitment microsite.
CAREER_LABELS: tuple[str, ...] = (
    "careers", "career", "recruitment", "graduate", "join us", "work with us",
    "jobs", "vacancies", "apply",
)

# Labelled plain-text URLs: "Recruitment website: www.kslaw.com/careers".
LABELLED_URL_RE = re.compile(
    r"(?i)(?:official|company|firm|recruitment|graduate|main)?\s*"
    r"(?:web\s?site|website|url)\s*[:\-]\s*"
    r"((?:https?://)?(?:www\.)?[a-z0-9][a-z0-9\-]*(?:\.[a-z0-9][a-z0-9\-]*)+"
    r"(?:/[^\s<>\"')]*)?)"
)

#: Minimum evidence before a domain is accepted as the company's website.
#: A single unlabelled body link scores 8 and is rejected; two or more, or one
#: with any label at all, clears the bar. Set from measurement: at 15 this
#: dropped Vinson & Elkins, whose profile links velaw.com only through career
#: paths that the irrelevant-path filter already removes.
MIN_WEBSITE_SCORE = 10

# Third-party services that appear on profile pages but are never the business.
PROFILE_NOISE_DOMAINS: frozenset[str] = frozenset({
    "theforage.com", "preparationplus.com", "vault.com", "chambers.com",
    "chambersstudent.co.uk", "legal500.com", "lawcareers.net",
    "prospects.ac.uk", "targetjobs.co.uk", "ratemyprofessors.com",
    "glassdoor.co.uk", "handshake.com", "symplicity.com", "12twenty.com",
    "eepurl.com", "list-manage.com", "mailchi.mp", "typeform.com",
    "surveymonkey.com", "google.com", "maps.google.com", "goo.gl",
    "flipsnack.com", "issuu.com", "calendly.com", "eventbrite.com",

    # Applicant tracking systems and recruiting platforms. A profile's "Apply
    # here" link points at the ATS, not at the company - measured against
    # Chambers, this is what put lawcruit.micronapps.com forward as a law firm.
    "micronapps.com", "myworkdayjobs.com", "workday.com", "taleo.net",
    "icims.com", "greenhouse.io", "lever.co", "jobvite.com", "workable.com",
    "smartrecruiters.com", "brassring.com", "silkroad.com", "ultipro.com",
    "successfactors.com", "avature.net", "recruitday.com", "bullhorn.com",
    "paycom.com", "paylocity.com", "bamboohr.com", "adp.com", "gr8people.com",
    "cvmailuk.com", "cvmail.com", "apply.tmpwebeng.com", "viglobal.com",

    # Content, design and marketing platforms that build firm microsites.
    "ceros.com", "readymag.com", "wixsite.com", "squarespace.com",
    "instapage.com", "unbounce.com", "hubspotpagebuilder.com", "webflow.io",
})


@dataclass
class ResolvedProfile:
    """Everything a directory profile page told us about one business."""

    profile_url: str = ""
    company_name: str = ""
    website_url: str = ""
    domain: str = ""
    description: str = ""
    category: str = ""
    phone: str = ""
    address: str = ""
    city: str = ""
    state: str = ""
    country: str = ""
    postal_code: str = ""
    linkedin_url: str = ""
    facebook_url: str = ""
    x_url: str = ""
    instagram_url: str = ""
    source_name: str = ""
    source_url: str = ""
    #: Contacts published on the profile page itself, if any.
    extraction: PageExtraction | None = None
    website_reasons: list[str] = field(default_factory=list)
    resolved: bool = False        # did we get an external website out of it?
    fetched: bool = False         # did the page load at all?
    from_cache: bool = False      # answered from a previous run, not fetched now
    error: str = ""
    resolved_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def as_dict(self) -> dict:
        return {
            "profile_url": self.profile_url,
            "company_name": self.company_name,
            "website_url": self.website_url,
            "domain": self.domain,
            "resolved": self.resolved,
            "fetched": self.fetched,
            "error": self.error,
            "website_reasons": list(self.website_reasons),
        }


class ProfileResolver:
    """Fetch directory profile pages and read the company's website out of them.

    Generic by construction: it keys off URL shape, link labels and structured
    data, never off a particular directory. Any source whose shape is
    ``directory -> internal profile -> external website`` is handled, and a
    source that does not have that shape simply resolves nothing.
    """

    def __init__(
        self,
        fetcher: Fetcher,
        *,
        config: Settings | None = None,
        intent: StructuredIntent | None = None,
        use_cache: bool | None = None,
    ):
        self.fetcher = fetcher
        self.config = config or default_settings
        self.intent = intent or StructuredIntent()
        # Cache lookups are skipped in tests and for one-off resolutions.
        self.use_cache = (
            self.config.profile_cache_enabled if use_cache is None else use_cache
        )
        #: Profiles answered from a previous run rather than re-fetched.
        self.cache_hits = 0

    # -- one profile -------------------------------------------------------
    async def resolve_profile(
        self,
        url: str,
        *,
        company_name: str = "",
        source_name: str = "",
        source_url: str = "",
    ) -> ResolvedProfile:
        """Fetch one profile page and extract the business it describes.

        Never raises: an unreachable or blocked profile comes back with
        ``fetched=False`` and an error code, so one bad page cannot stop the
        rest of the run.
        """
        result = ResolvedProfile(
            profile_url=url,
            company_name=company_name,
            source_name=source_name,
            source_url=source_url,
        )

        fetch = await self.fetcher.fetch(url)
        if not fetch.ok:
            result.error = fetch.status.value
            logger.info("profile.fetch_failed url=%s status=%s", url, result.error)
            return result

        result.fetched = True
        page = parse(fetch.html, fetch.final_url)
        self._read_page(result, page, fetch.final_url)
        return result

    def _read_page(self, result: ResolvedProfile, page: ParsedPage, url: str) -> None:
        directory_domain = registrable_domain(url)

        # Structured data first - when a profile publishes it, it is definitive.
        structured = self._structured(page)
        if structured.get("name") and not result.company_name:
            result.company_name = structured["name"]
        if not result.company_name:
            result.company_name = _name_from_page(page)

        website, reasons = select_company_website(
            page,
            url,
            company_name=result.company_name,
            structured_website=structured.get("website", ""),
        )
        if website:
            domain = registrable_domain(website)
            if domain and domain != directory_domain:
                result.website_url = website
                result.domain = domain
                result.resolved = True
        result.website_reasons = reasons

        result.description = (structured.get("description")
                              or page.meta.description
                              or collapse_whitespace(page.text[:400]))[:500]
        result.category = structured.get("category", "")[:120]
        result.phone = structured.get("phone", "") or _phone_near_company(page, result.domain)
        result.address = structured.get("address", "")
        # Only what this profile published. The searched city must never become
        # the company's city - that is how every candidate ended up looking like
        # an exact match for the query.
        result.city = structured.get("city", "")
        result.state = structured.get("state", "")
        result.country = structured.get("country", "")
        result.postal_code = structured.get("postal", "")

        for attribute, social_domain in (
            ("linkedin_url", "linkedin.com"),
            ("facebook_url", "facebook.com"),
            ("x_url", "twitter.com"),
            ("instagram_url", "instagram.com"),
        ):
            found = _social_link(page, url, social_domain, result.company_name)
            if found:
                setattr(result, attribute, found)

        # Contacts printed on the profile itself. The page is already parsed,
        # so this is free; whether any of them are usable is decided later,
        # once we know the company's real domain.
        try:
            result.extraction = extract_page(page, url)
        except Exception as exc:
            logger.warning("profile.extract_failed url=%s: %s", url, exc)

    def _structured(self, page: ParsedPage) -> dict[str, str]:
        for block in page.json_ld:
            for entity in _business_entities(block):
                address = entity.get("address")
                street = city = state = postal = country = ""
                if isinstance(address, dict):
                    street = collapse_whitespace(str(address.get("streetAddress") or ""))
                    city = collapse_whitespace(str(address.get("addressLocality") or ""))
                    state = collapse_whitespace(str(address.get("addressRegion") or ""))
                    postal = collapse_whitespace(str(address.get("postalCode") or ""))
                    country = collapse_whitespace(str(address.get("addressCountry") or ""))
                elif isinstance(address, str):
                    street = collapse_whitespace(address)
                types = entity.get("@type") or ""
                return {
                    "name": collapse_whitespace(str(entity.get("name") or ""))[:200],
                    "website": _first_url(entity.get("url") or entity.get("sameAs")),
                    "phone": collapse_whitespace(str(entity.get("telephone") or ""))[:64],
                    "address": street[:200],
                    "city": city[:120],
                    "state": state[:120],
                    "country": country[:120],
                    "postal": postal[:32],
                    "category": collapse_whitespace(
                        str(types[0] if isinstance(types, list) and types else types)
                    ),
                    "description": collapse_whitespace(str(entity.get("description") or ""))[:500],
                }
        return {}

    # -- many profiles -----------------------------------------------------
    async def resolve_many(
        self,
        candidates: list[BusinessCandidate],
        *,
        limit: int | None = None,
        should_stop=None,
        on_resolved=None,
    ) -> list[ResolvedProfile]:
        """Resolve a batch of profiles concurrently, best candidates first.

        Only candidates that actually need it are fetched: one that already
        carries a company website is left alone rather than re-derived.
        """
        pending = [c for c in candidates if c.profile_url and not c.domain]
        if not pending:
            return []

        pending.sort(key=lambda c: -c.relevance)

        # Resumability: a profile answered on an earlier run is applied from
        # the cache instead of being fetched again. Directories cap how much
        # one session may read, so spending that budget on work already done
        # is the difference between reaching the tail of a directory and
        # looping over its first pages forever.
        results: list[ResolvedProfile] = []
        self.cache_hits = 0
        if self.use_cache:
            try:
                settled, fresh_urls = await asyncio.to_thread(
                    profile_cache.partition, [c.profile_url for c in pending]
                )
            except Exception as exc:  # never let cache trouble stop a run
                logger.warning("profile cache unavailable: %s", exc)
                settled, fresh_urls = {}, [c.profile_url for c in pending]

            if settled:
                fresh_set = set(fresh_urls)
                still: list[BusinessCandidate] = []
                for candidate in pending:
                    row = settled.get(candidate.profile_url)
                    if row is None or candidate.profile_url in fresh_set:
                        still.append(candidate)
                        continue
                    cached = ResolvedProfile(
                        profile_url=row.profile_url,
                        company_name=row.company_name or candidate.company_name,
                        website_url=row.website_url,
                        domain=row.company_domain,
                        phone=row.phone,
                        city=row.city,
                        country=row.country,
                        # Without this the cached domain is silently dropped:
                        # apply_to_candidate only copies a website across when
                        # the profile is marked resolved, so a second run over
                        # the same directory produced zero company domains.
                        resolved=bool(row.company_domain),
                        from_cache=True,
                    )
                    apply_to_candidate(candidate, cached)
                    results.append(cached)
                    self.cache_hits += 1
                pending = still

        budget = limit if limit is not None else self.config.discovery_max_profile_fetches
        pending = pending[: max(0, budget)]
        if not pending:
            return results

        # Profiles mostly live on one directory host, so the per-host limits
        # are the real bound; this slot count only spreads multi-source runs.
        slots = asyncio.Semaphore(max(1, min(self.config.max_parallel_domains, 16)))
        lock = asyncio.Lock()
        to_cache: list[dict] = []

        async def run(candidate: BusinessCandidate) -> None:
            async with slots:
                if should_stop is not None and should_stop():
                    return
                try:
                    resolved = await self.resolve_profile(
                        candidate.profile_url,
                        company_name=candidate.company_name,
                        source_name=candidate.source_name,
                        source_url=candidate.source_url,
                    )
                    apply_to_candidate(candidate, resolved)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    # A crashing worker must surface as a FAILED profile, not
                    # vanish from the accounting.
                    logger.warning(
                        "profile.resolve_crashed url=%s error=%s: %s",
                        candidate.profile_url, type(exc).__name__, exc,
                    )
                    resolved = ResolvedProfile(
                        profile_url=candidate.profile_url,
                        company_name=candidate.company_name,
                        source_name=candidate.source_name,
                        source_url=candidate.source_url,
                        error="RESOLVER_ERROR",
                    )
                async with lock:
                    results.append(resolved)
                    if self.use_cache:
                        to_cache.append(_cache_entry(candidate, resolved))
                if on_resolved is not None:
                    outcome = on_resolved(candidate, resolved)
                    if asyncio.iscoroutine(outcome):
                        await outcome

        await asyncio.gather(*(run(c) for c in pending), return_exceptions=True)

        if self.use_cache and to_cache:
            try:
                await asyncio.to_thread(profile_cache.record_many, to_cache)
            except Exception as exc:  # pragma: no cover
                logger.warning("profile cache write failed: %s", exc)
        return results



def _cache_entry(candidate: BusinessCandidate, resolved: ResolvedProfile) -> dict:
    """Map one resolution outcome onto a profile-cache row.

    The status decides whether a later run retries this profile: a resolved or
    website-less profile is settled, a blocked or failed one is not.
    """
    from ..models.profile_cache import ProfileCacheStatus

    error = (getattr(resolved, "error", "") or "")
    if resolved.domain:
        status = ProfileCacheStatus.RESOLVED
    elif getattr(resolved, "blocked", False) or "403" in error or "BLOCKED" in error.upper():
        status = ProfileCacheStatus.BLOCKED
    elif getattr(resolved, "fetched", True) and not error:
        # The page was read and simply did not publish a website.
        status = ProfileCacheStatus.NO_WEBSITE
    else:
        status = ProfileCacheStatus.FAILED

    return {
        "profile_url": resolved.profile_url or candidate.profile_url,
        "status": status,
        "company_name": resolved.company_name or candidate.company_name,
        "company_domain": resolved.domain,
        "website_url": resolved.website_url,
        "phone": resolved.phone,
        "city": resolved.city,
        "country": resolved.country,
        "source_name": candidate.source_name,
        "error": error,
    }


def apply_to_candidate(candidate: BusinessCandidate, resolved: ResolvedProfile) -> None:
    """Copy what the profile told us onto the candidate, filling gaps only."""
    if resolved.resolved and resolved.domain:
        candidate.website_url = resolved.website_url
        candidate.domain = resolved.domain
        if "profile_resolved" not in candidate.relevance_reasons:
            candidate.relevance_reasons.append("profile_resolved")
        # A confirmed website is real evidence the listing is a live business.
        candidate.relevance = min(100, candidate.relevance + 8)

    for name in ("company_name", "phone", "address", "city", "state",
                 "country", "postal_code", "category", "description"):
        if not getattr(candidate, name) and getattr(resolved, name):
            setattr(candidate, name, getattr(resolved, name))


# ---------------------------------------------------------------------------
# Website selection
# ---------------------------------------------------------------------------

def select_company_website(
    page: ParsedPage,
    profile_url: str,
    *,
    company_name: str = "",
    structured_website: str = "",
) -> tuple[str, list[str]]:
    """Pick the business's own website from a profile page.

    Returns ``("", reasons)`` when nothing on the page qualifies - the caller
    must not fall back to the directory's URL.
    """
    directory_domain = registrable_domain(profile_url)
    family_tokens = _directory_family_tokens(directory_domain)
    name_tokens = _name_tokens(company_name)

    # domain -> best single piece of evidence, plus how often it was linked.
    # Scoring on the *strongest* link rather than the sum matters: a firm's
    # recruitment microsite is typically linked three or four times from a
    # profile while the main site is linked once, so summing picks the wrong
    # one (lwcareers.com over lw.com).
    scores: dict[str, int] = {}
    counts: dict[str, int] = {}
    reasons: dict[str, list[str]] = {}
    best_url: dict[str, str] = {}

    def add(url: str, points: int, reason: str) -> None:
        # Directories routinely wrap the company's own URL in a tracking
        # redirect on their own domain:
        #     r.themanifest.com/redirect?...&u=https%3A%2F%2Fonhires.com
        # Unwrapping has to happen before any domain test, otherwise the
        # wrapper's domain reads as the directory's own and the real company
        # site is discarded here. Generic on purpose - unwrap_redirect knows
        # the common destination parameters, so any source using this pattern
        # is handled without a source-specific branch.
        unwrapped = unwrap_redirect(url)
        if unwrapped != url:
            normalized = normalize_url(unwrapped, url)
            if normalized:
                url = normalized

        domain = registrable_domain(url)
        if not domain or domain == directory_domain:
            return
        if domain in PROFILE_NOISE_DOMAINS or _is_directory_family(domain, family_tokens):
            return
        if domain in SOCIAL_DOMAINS or domain in NON_COMPANY_DOMAINS:
            return
        if classify_url(url, source_domain=directory_domain) is not UrlKind.COMPANY_WEBSITE:
            return
        counts[domain] = counts.get(domain, 0) + 1
        if points > scores.get(domain, -1):
            scores[domain] = points
            reasons[domain] = [reason]
        # Prefer the shallowest URL seen for this domain.
        current = best_url.get(domain, "")
        if not current or _depth(url) < _depth(current):
            best_url[domain] = url

    if structured_website:
        add(structured_website, 60, "structured_data")

    for raw in page.links():
        url = normalize_url(raw.href, profile_url)
        if not url:
            continue

        label = collapse_whitespace(raw.anchor_text)[:90].lower()
        blob = f"{label} {(raw.title_attr or '').lower()}".strip()

        points, why = 8, "outbound_link"
        if any(token == blob or token in blob for token in STRONG_WEBSITE_LABELS):
            points, why = 45, "website_label"
        elif any(token in blob for token in CAREER_LABELS):
            points, why = 18, "careers_label"
        elif blob.startswith(("www.", "http")):
            points, why = 30, "url_as_label"

        if _depth(url) == 0:
            points += 14
            why = f"{why}+root"

        # A footer link is site furniture: the "site built by <agency>" credit,
        # the CMS vendor, the accessibility widget. Measured against Chambers
        # this was the only thing putting web-design agencies (ceros.com,
        # micronapps.com) forward as law firms.
        if raw.in_footer:
            points -= 30
            why = f"{why}+footer"
        elif raw.in_nav:
            points -= 15
            why = f"{why}+nav"

        add(url, points, why)

    # "Recruitment website: www.kslaw.com/careers" - a labelled bare URL.
    for match in LABELLED_URL_RE.finditer(page.text[:20000]):
        candidate = match.group(1)
        if not candidate.startswith(("http://", "https://")):
            candidate = f"https://{candidate}"
        add(candidate, 22, "labelled_text_url")

    if not scores:
        return "", ["no_external_website_on_profile"]

    for domain in list(scores):
        # A domain whose name echoes the company's is very likely to be it.
        if name_tokens and _domain_matches_name(domain, name_tokens):
            scores[domain] += 35
            reasons[domain].append("name_match")
        # Being linked more than once is mild corroboration, capped so it can
        # never outweigh an explicit label.
        if counts[domain] > 1:
            scores[domain] += min(6, 2 * (counts[domain] - 1))
        # A recruitment microsite belongs to the firm but is the wrong site to
        # crawl: it has no /people or /contact for the practice itself.
        if _is_careers_domain(domain):
            scores[domain] -= 20
            reasons[domain].append("careers_microsite")

    winner = max(scores, key=lambda d: (scores[d], -_depth(best_url[d])))
    if scores[winner] < MIN_WEBSITE_SCORE:
        # Only weak, unlabelled evidence. Saying "no website found" is more
        # useful than crawling whatever happened to be linked.
        return "", [f"below_confidence_threshold:{scores[winner]}"]
    return best_url[winner], reasons[winner]


def _directory_family_tokens(directory_domain: str) -> frozenset[str]:
    """Distinctive words in the directory's own domain name.

    A directory's sister publications - chambers-associate.com links
    chambers.com and chambersstudent.co.uk from every single profile - would
    otherwise win on link count alone. Matching on the shared token catches
    them without needing each sibling listed by hand.
    """
    label = (directory_domain or "").split(".")[0]
    return frozenset(
        token for token in re.split(r"[-_]", label)
        if len(token) >= 5 and token not in _GENERIC_DOMAIN_WORDS
    )


# Words too common to identify a directory family: excluding on "legal" would
# throw away every law firm whose domain contains it.
_GENERIC_DOMAIN_WORDS = frozenset({
    "legal", "lawyer", "lawyers", "attorney", "attorneys", "directory",
    "business", "companies", "company", "group", "online", "world",
    "national", "american", "global", "united", "servicesmedical", "health",
})


# Domain labels that mark a recruitment microsite rather than the main site.
_CAREERS_DOMAIN_TOKENS = ("careers", "career", "recruit", "graduate", "grads",
                          "jobs", "joinus", "hiring", "trainee")


def _is_careers_domain(domain: str) -> bool:
    label = domain.split(".")[0].replace("-", "")
    return any(token in label for token in _CAREERS_DOMAIN_TOKENS)


def _is_directory_family(domain: str, family_tokens: frozenset[str]) -> bool:
    if not family_tokens:
        return False
    label = domain.split(".")[0].replace("-", "")
    return any(token in label for token in family_tokens)


def _depth(url: str) -> int:
    path = (urlsplit(url).path or "/").strip("/")
    return len([segment for segment in path.split("/") if segment])


def _name_tokens(company_name: str) -> set[str]:
    """Meaningful lower-case tokens from a company name."""
    cleaned = re.sub(r"[^a-z0-9\s]", " ", (company_name or "").lower())
    stop = {"the", "and", "llp", "llc", "ltd", "limited", "inc", "plc", "pc",
            "pa", "co", "company", "group", "law", "firm", "firms", "legal",
            "associates", "partners", "solicitors", "attorneys", "lawyers",
            "of", "for", "at"}
    return {t for t in cleaned.split() if len(t) >= 3 and t not in stop}


def _domain_matches_name(domain: str, name_tokens: set[str]) -> bool:
    label = domain.split(".")[0].replace("-", "")
    return any(token in label or label in token for token in name_tokens if len(token) >= 4)


def _name_from_page(page: ParsedPage) -> str:
    for heading in page.meta.h1[:2]:
        value = collapse_whitespace(heading)
        if 2 < len(value) <= 160:
            return _strip_suffix(value)
    title = collapse_whitespace(page.meta.title)
    if title:
        return _strip_suffix(re.split(r"\s+[|\-–—:]\s+", title)[0].strip())[:200]
    return ""


def _strip_suffix(value: str) -> str:
    """Drop the directory's editorial suffix: 'X LLP - The Inside View' -> 'X LLP'."""
    return re.sub(
        r"(?i)\s*[-–—|:]\s*(the\s+)?(inside view|true picture|profile|overview|"
        r"firm profile|company profile|member profile|review|reviews)\s*$",
        "",
        value,
    ).strip()


def _phone_near_company(page: ParsedPage, company_domain: str) -> str:
    """A phone number from the profile, ignoring the directory's own block.

    Without the domain guard this happily returns the directory's switchboard
    for every firm it lists.
    """
    if not company_domain:
        return ""
    match = PHONE_RE.search(page.text[:6000])
    return normalize_phone(match.group(0)) if match else ""


def _social_link(page: ParsedPage, base_url: str, social_domain: str, company_name: str) -> str:
    """The company's social profile, not the directory's own.

    Every Chambers page links Chambers' own Twitter and Facebook, so a link is
    only accepted when its URL echoes the company's name.
    """
    tokens = _name_tokens(company_name)
    if not tokens:
        return ""
    for anchor in page.css("a"):
        url = normalize_url(anchor.attributes.get("href") or "", base_url)
        if not url or domain_of(url) != social_domain:
            continue
        slug = re.sub(r"[^a-z0-9]", "", (urlsplit(url).path or "").lower())
        if any(token in slug for token in tokens if len(token) >= 4):
            return url
    return ""


__all__ = [
    "ProfileResolver",
    "ResolvedProfile",
    "apply_to_candidate",
    "select_company_website",
]
