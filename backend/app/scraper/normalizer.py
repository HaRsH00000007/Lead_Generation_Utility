"""Turn raw page extractions into clean, uniform lead records."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone

from ..constants import EmailType, ExtractionMethod
from .extractor import PageExtraction, PersonCandidate, split_name
from .parser import collapse_whitespace
from .validators import classify_email_type, is_valid_email, registrable_domain

LEGAL_SUFFIX_RE = re.compile(
    r"[,\s]+(?:llc|l\.l\.c\.|llp|l\.l\.p\.|pllc|plc|ltd|limited|inc|inc\.|"
    r"incorporated|corp|corp\.|corporation|co\.|gmbh|bv|nv|pty|pte|sa|srl|"
    r"ag|ab|as|oy|kk|pc|p\.c\.|pa|p\.a\.)\.?$",
    re.I,
)

TITLE_CLEAN_RE = re.compile(r"^\s*[\-–—•·|,]+\s*|\s*[\-–—•·|,]+\s*$")


@dataclass
class NormalizedLead:
    """One lead, ready for scoring and storage."""

    email: str = ""
    email_type: str = EmailType.UNKNOWN.value
    first_name: str = ""
    last_name: str = ""
    full_name: str = ""
    job_title: str = ""
    company_name: str = ""
    company_domain: str = ""
    phone: str = ""
    mobile: str = ""
    website: str = ""
    linkedin_url: str = ""
    facebook_url: str = ""
    instagram_url: str = ""
    x_url: str = ""
    youtube_url: str = ""
    address: str = ""
    city: str = ""
    state: str = ""
    country: str = ""
    postal_code: str = ""
    industry: str = ""
    business_category: str = ""
    description: str = ""

    # Provenance
    source_url: str = ""             # the URL the user pasted, or the source page
    source_domain: str = ""
    source_type: str = ""            # SourceType of the page it was found via
    source_name: str = ""            # registry name of the source, when known
    discovery_sources: list[str] = field(default_factory=list)   # every source
    directory_profile_url: str = ""  # the directory's page for this company
    company_website: str = ""        # the company's own site, as discovered
    discovered_at: str = ""          # ISO-8601 UTC, when discovery saw it
    discovered_from_url: str = ""    # page that linked to this company
    contact_page_url: str = ""       # page the email was actually found on
    profile_page_url: str = ""
    page_kind: str = ""
    extraction_method: str = ExtractionMethod.TEXT.value
    association: str = ""
    extraction_timestamp: str = ""
    all_source_urls: list[str] = field(default_factory=list)

    # Quality
    lead_score: int = 0
    score_reasons: list[str] = field(default_factory=list)
    relevance_score: int = 50
    relevance_reasons: list[str] = field(default_factory=list)
    confidence: int = 0
    is_inferred_email: bool = False
    inferred_email: str = ""

    def key(self) -> str:
        return self.email.lower().strip()

    def as_dict(self) -> dict:
        return asdict(self)


def normalize_company_name(value: str) -> str:
    """Collapse whitespace, strip trailing legal suffixes for comparison."""
    value = collapse_whitespace(value or "")
    value = value.strip(" -–—|,·•")
    if len(value) > 200:
        value = value[:200]
    return value


def company_name_key(value: str) -> str:
    """Comparison key for company identity.

    Strips a leading article and any trailing legal suffix so that
    "The Chicago Bar Association" and "Chicago Bar Association, Inc." match.
    """
    value = normalize_company_name(value).lower()
    value = re.sub(r"^(?:the|le|la|el)\s+", "", value)
    value = LEGAL_SUFFIX_RE.sub("", value)
    value = re.sub(r"[^a-z0-9]+", "", value)
    return value


def normalize_title(value: str) -> str:
    value = collapse_whitespace(value or "")
    value = TITLE_CLEAN_RE.sub("", value)
    if len(value) > 120:
        value = value[:120].rsplit(" ", 1)[0]
    # Reject sentences masquerading as titles.
    if len(value.split()) > 12:
        return ""
    return value


def normalize_person_name(value: str) -> str:
    value = collapse_whitespace(value or "")
    value = re.sub(r"\s*,\s*(?:esq|esquire|jr|sr|ii|iii|iv|phd|md|jd|cpa|mba)\.?$", "", value, flags=re.I)
    if not value:
        return ""
    # Fix ALL CAPS and all-lowercase renderings.
    if value.isupper() or value.islower():
        value = " ".join(part.capitalize() for part in value.split())
    return value[:120]


def normalize_url_field(value: str) -> str:
    value = (value or "").strip()
    if not value:
        return ""
    if value.startswith("//"):
        value = "https:" + value
    if not value.lower().startswith(("http://", "https://")):
        if re.match(r"^[a-z0-9\-.]+\.[a-z]{2,}", value, re.I):
            value = "https://" + value
        else:
            return ""
    return value[:500]


def build_leads(
    extraction: PageExtraction,
    *,
    source_url: str,
    discovered_from_url: str = "",
    company_name: str = "",
    company_domain: str = "",
    industry: str = "",
    relevance: int = 50,
    relevance_reasons: list[str] | None = None,
    keep_role_emails: bool = True,
    intent_city: str = "",
    intent_state: str = "",
) -> list[NormalizedLead]:
    """Convert one page's extraction into zero or more normalized leads.

    Every discovered email becomes a lead. People found on the page enrich the
    matching email; emails with no person attached still become company-level
    leads (they are real, publicly published addresses).
    """
    timestamp = datetime.now(timezone.utc).isoformat()
    domain = company_domain or extraction.company_domain or registrable_domain(extraction.url)
    resolved_company = normalize_company_name(company_name or extraction.company_name)
    social = extraction.social

    people_by_email: dict[str, PersonCandidate] = {}
    for person in extraction.people:
        if person.email:
            existing = people_by_email.get(person.email)
            if existing is None or person.confidence > existing.confidence:
                people_by_email[person.email] = person

    leads: list[NormalizedLead] = []
    for hit in extraction.emails:
        email = hit.email.lower().strip()
        if not is_valid_email(email):
            continue
        email_type = hit.email_type or classify_email_type(email)
        if email_type is EmailType.ROLE and not keep_role_emails:
            continue

        person = people_by_email.get(email)
        lead = NormalizedLead(
            email=email,
            email_type=email_type.value,
            company_name=resolved_company,
            company_domain=domain,
            website=normalize_url_field(extraction.website or (f"https://{domain}" if domain else "")),
            phone=extraction.phones[0] if extraction.phones else "",
            address=extraction.address,
            city=extraction.city or intent_city.title(),
            state=extraction.state or intent_state,
            country=extraction.country,
            postal_code=extraction.postal_code,
            industry=industry or extraction.industry,
            business_category=extraction.industry,
            description=extraction.description[:600],
            source_url=source_url,
            source_domain=registrable_domain(source_url),
            discovered_from_url=discovered_from_url,
            contact_page_url=extraction.url,
            page_kind=extraction.page_kind,
            extraction_method=hit.method.value,
            extraction_timestamp=timestamp,
            all_source_urls=[extraction.url],
            relevance_score=relevance,
            relevance_reasons=list(relevance_reasons or []),
            linkedin_url=normalize_url_field(social.get("linkedin_url", "")),
            facebook_url=normalize_url_field(social.get("facebook_url", "")),
            instagram_url=normalize_url_field(social.get("instagram_url", "")),
            x_url=normalize_url_field(social.get("x_url", "")),
            youtube_url=normalize_url_field(social.get("youtube_url", "")),
        )

        if person is not None:
            lead.full_name = normalize_person_name(person.full_name)
            first, last = split_name(lead.full_name)
            lead.first_name = person.first_name or first
            lead.last_name = person.last_name or last
            lead.job_title = normalize_title(person.job_title)
            lead.profile_page_url = normalize_url_field(person.profile_url)
            lead.confidence = person.confidence
            lead.association = person.association
            if person.phone:
                lead.phone = person.phone
            if person.linkedin_url:
                lead.linkedin_url = normalize_url_field(person.linkedin_url)
            if person.description and not lead.description:
                lead.description = person.description[:600]

        leads.append(lead)

    return leads


def merge_leads(primary: NormalizedLead, other: NormalizedLead) -> NormalizedLead:
    """Fold ``other`` into ``primary``, preferring the richer value.

    Provenance is additive: every URL the lead was seen on is retained.
    """
    # Prefer the record that actually names a person.
    if not primary.full_name and other.full_name:
        primary.full_name = other.full_name
        primary.first_name = other.first_name
        primary.last_name = other.last_name
        primary.confidence = max(primary.confidence, other.confidence)
        primary.association = other.association

    for attribute in (
        "job_title", "company_name", "company_domain", "phone", "mobile",
        "website", "linkedin_url", "facebook_url", "instagram_url", "x_url",
        "youtube_url", "address", "city", "state", "country", "postal_code",
        "industry", "business_category", "description", "profile_page_url",
        "discovered_from_url",
    ):
        if not getattr(primary, attribute) and getattr(other, attribute):
            setattr(primary, attribute, getattr(other, attribute))

    # A team/profile page is better provenance than a random footer.
    if _page_kind_rank(other.page_kind) > _page_kind_rank(primary.page_kind):
        primary.page_kind = other.page_kind
        primary.contact_page_url = other.contact_page_url

    for url in other.all_source_urls:
        if url and url not in primary.all_source_urls:
            primary.all_source_urls.append(url)

    primary.relevance_score = max(primary.relevance_score, other.relevance_score)
    if other.relevance_score >= primary.relevance_score and other.relevance_reasons:
        primary.relevance_reasons = other.relevance_reasons
    primary.confidence = max(primary.confidence, other.confidence)
    return primary


def _page_kind_rank(kind: str) -> int:
    return {"profile": 5, "team": 4, "contact": 3, "about": 2, "locations": 1}.get(kind or "", 0)
