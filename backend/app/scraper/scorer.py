"""Transparent 0-100 lead scoring.

Every point is attributable: the reasons list is stored with the lead and shown
in the UI, so a marketer can see exactly why a lead ranked where it did.
"""

from __future__ import annotations

import re

from ..constants import JOB_TITLE_KEYWORDS, EmailType, ExtractionMethod
from .normalizer import NormalizedLead
from .validators import is_disposable, is_free_provider, is_valid_email, registrable_domain

# Weights are tuned so that signals shared by almost every lead in a good crawl
# (company info present, a phone on the page, an industry match) contribute
# little, while the signals that actually separate a great lead from a mediocre
# one (a named person, a senior title, a personal company address) dominate.
# A flawless lead lands near 100 without everything else clipping there too.
BASE_SCORE = 15

SENIOR_TITLE_RE = re.compile(
    r"\b(ceo|cfo|coo|cto|cmo|cio|chief|president|owner|founder|co-?founder|"
    r"partner|principal|director|managing|head of|vp|vice president|"
    r"executive|chair|proprietor)\b",
    re.I,
)
RELEVANT_TITLE_RE = re.compile(
    r"\b(" + "|".join(re.escape(t) for t in sorted(JOB_TITLE_KEYWORDS, key=len, reverse=True)) + r")\b",
    re.I,
)


def score_lead(
    lead: NormalizedLead,
    *,
    min_relevance_penalty: bool = True,
) -> tuple[int, list[str]]:
    """Return (0-100 score, reasons). Pure function - no side effects."""
    score = BASE_SCORE
    reasons: list[str] = []

    email = (lead.email or "").lower()
    domain = registrable_domain(email.split("@")[-1]) if "@" in email else ""

    # --- hard disqualifiers ------------------------------------------------
    if not email or not is_valid_email(email):
        return 0, ["malformed_address"]
    if is_disposable(email):
        return 0, ["disposable_address"]

    # --- email quality -----------------------------------------------------
    email_type = lead.email_type
    free = is_free_provider(email)

    if free:
        score -= 18
        reasons.append("free_email_provider")
    else:
        score += 8
        reasons.append("professional_business_domain")
        # The address sits on the company's own domain - but only when that is
        # independently corroborated. Directory leads have company_domain (and
        # website) derived FROM the email itself, so "the domains match" would
        # be a tautology worth +8; the tell is that the email was found on a
        # page that is NOT on the claimed domain.
        if lead.company_domain and domain == registrable_domain(lead.company_domain):
            site = lead.company_website or lead.website
            site_domain = registrable_domain(site) if site else ""
            contact_domain = (
                registrable_domain(lead.contact_page_url) if lead.contact_page_url else ""
            )
            mirrored = bool(contact_domain) and contact_domain != domain
            if site_domain == domain and not mirrored:
                score += 8
                reasons.append("company_domain")

    if email_type == EmailType.PERSONAL_BUSINESS.value:
        score += 12
        reasons.append("personal_business_address")
    elif email_type == EmailType.ROLE.value:
        score -= 10
        reasons.append("generic_role_account")

    # --- named contact -----------------------------------------------------
    if lead.full_name and lead.first_name:
        score += 14
        reasons.append("named_contact")
        if lead.last_name:
            score += 3
            reasons.append("full_name_known")
        # A weakly-associated name is worth less than a card-level one.
        if lead.confidence >= 85:
            score += 4
            reasons.append("strong_name_association")
        elif lead.confidence and lead.confidence < 55:
            score -= 5
            reasons.append("weak_name_association")

    # --- title -------------------------------------------------------------
    if lead.job_title:
        if SENIOR_TITLE_RE.search(lead.job_title):
            score += 12
            reasons.append("senior_decision_maker_title")
        elif RELEVANT_TITLE_RE.search(lead.job_title):
            score += 7
            reasons.append("relevant_title")
        else:
            score += 2
            reasons.append("title_present")

    # --- provenance quality ------------------------------------------------
    page_kind = lead.page_kind or ""
    if page_kind == "profile":
        score += 8
        reasons.append("email_found_on_profile_page")
    elif page_kind == "team":
        score += 7
        reasons.append("email_found_on_team_page")
    elif page_kind == "contact":
        score += 5
        reasons.append("email_found_on_contact_page")
    elif page_kind == "about":
        score += 2
        reasons.append("email_found_on_about_page")

    if lead.extraction_method in (ExtractionMethod.MAILTO.value, ExtractionMethod.JSON_LD.value, ExtractionMethod.MICRODATA.value):
        score += 3
        reasons.append("structured_extraction")
    elif lead.extraction_method == ExtractionMethod.INFERRED.value:
        score -= 30
        reasons.append("inferred_unverified_address")

    if lead.contact_page_url and lead.company_domain:
        if registrable_domain(lead.contact_page_url) == registrable_domain(lead.company_domain):
            score += 2
            reasons.append("email_found_on_company_website")

    # --- completeness ------------------------------------------------------
    completeness = sum(
        1
        for value in (lead.phone, lead.company_name, lead.website, lead.address or lead.city, lead.linkedin_url)
        if value
    )
    if completeness >= 4:
        score += 5
        reasons.append("complete_company_information")
    elif completeness >= 2:
        score += 2
        reasons.append("partial_company_information")

    if lead.phone:
        score += 2
        reasons.append("phone_present")
    if lead.city or lead.state:
        score += 1
        reasons.append("location_present")

    # --- relevance to the source intent ------------------------------------
    relevance = lead.relevance_score if lead.relevance_score is not None else 50
    if "industry_match" in (lead.relevance_reasons or []):
        score += 3
        reasons.append("industry_match")
    if "location_match" in (lead.relevance_reasons or []):
        score += 2
        reasons.append("location_match")
    if min_relevance_penalty and relevance < 35:
        score -= 12
        reasons.append("low_relevance_to_search_intent")

    # --- noise penalties ---------------------------------------------------
    local = email.split("@", 1)[0]
    if len(local) <= 2:
        score -= 6
        reasons.append("very_short_local_part")
    if re.search(r"(no-?reply|do-?not-?reply|postmaster|webmaster|abuse)", local):
        score -= 25
        reasons.append("non_contactable_mailbox")
    if lead.email_type == EmailType.UNKNOWN.value and not lead.full_name:
        score -= 4
        reasons.append("unclassified_address")

    return max(0, min(100, score)), reasons


def apply_score(lead: NormalizedLead) -> NormalizedLead:
    score, reasons = score_lead(lead)
    lead.lead_score = score
    lead.score_reasons = reasons
    return lead


def score_all(leads: list[NormalizedLead]) -> list[NormalizedLead]:
    for lead in leads:
        apply_score(lead)
    return leads


def is_low_quality(lead: NormalizedLead, minimum: int) -> bool:
    """Below the floor, or structurally unusable."""
    if lead.lead_score < minimum:
        return True
    if "non_contactable_mailbox" in lead.score_reasons:
        return True
    if "disposable_address" in lead.score_reasons:
        return True
    if "malformed_address" in lead.score_reasons:
        return True
    return False
