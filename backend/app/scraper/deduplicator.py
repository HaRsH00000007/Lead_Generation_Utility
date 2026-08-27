"""Multi-level deduplication.

Levels, in order:

1. **Email** - the same address is always one lead; provenance is merged.
2. **Person** - the same human reached at two addresses on one company domain
   collapses to one canonical lead (the better-scoring address wins).
3. **Domain** - www/non-www and host variants already resolved upstream.

Explicitly *not* collapsed: multiple different people at one company. Three
partners at one firm are three leads, which is the whole point of the tool.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .normalizer import NormalizedLead, merge_leads
from .validators import registrable_domain


@dataclass
class DedupeResult:
    leads: list[NormalizedLead] = field(default_factory=list)
    duplicates_removed: int = 0
    email_duplicates: int = 0
    person_duplicates: int = 0

    def as_dict(self) -> dict:
        return {
            "duplicates_removed": self.duplicates_removed,
            "email_duplicates": self.email_duplicates,
            "person_duplicates": self.person_duplicates,
            "unique_leads": len(self.leads),
        }


def person_key(lead: NormalizedLead) -> str:
    """Identity key for a named person at a company. '' when not identifiable."""
    if not lead.first_name or not lead.last_name:
        return ""
    domain = registrable_domain(lead.company_domain or lead.email.split("@")[-1])
    if not domain:
        return ""
    first = re.sub(r"[^a-z]", "", lead.first_name.lower())
    last = re.sub(r"[^a-z]", "", lead.last_name.lower())
    if len(first) < 2 or len(last) < 2:
        return ""
    return f"{first}|{last}|{domain}"


def deduplicate(leads: list[NormalizedLead]) -> DedupeResult:
    """Collapse duplicate emails, then duplicate people."""
    result = DedupeResult()

    # --- level 1: email ----------------------------------------------------
    by_email: dict[str, NormalizedLead] = {}
    for lead in leads:
        key = lead.key()
        if not key:
            continue
        existing = by_email.get(key)
        if existing is None:
            by_email[key] = lead
        else:
            merge_leads(existing, lead)
            result.email_duplicates += 1

    # --- level 2: person ---------------------------------------------------
    # person-key -> index into survivors, so replacing a beaten lead is a
    # dict lookup rather than a linear scan over dataclass equality.
    person_index: dict[str, int] = {}
    survivors: list[NormalizedLead] = []
    for lead in by_email.values():
        key = person_key(lead)
        if not key:
            survivors.append(lead)
            continue
        index = person_index.get(key)
        if index is None:
            person_index[key] = len(survivors)
            survivors.append(lead)
            continue

        # Same human, two addresses. Keep the stronger, remember the other.
        existing = survivors[index]
        winner, loser = (existing, lead)
        if _person_rank(lead) > _person_rank(existing):
            winner, loser = lead, existing
            survivors[index] = lead
        merge_leads(winner, loser)
        if loser.email and loser.email != winner.email:
            note = f"also:{loser.email}"
            if note not in winner.all_source_urls:
                winner.all_source_urls.append(note)
        result.person_duplicates += 1

    result.leads = survivors
    result.duplicates_removed = result.email_duplicates + result.person_duplicates
    return result


def _person_rank(lead: NormalizedLead) -> tuple:
    """Preference order when one person has two addresses."""
    from ..constants import EmailType

    return (
        lead.lead_score,
        1 if lead.email_type == EmailType.PERSONAL_BUSINESS.value else 0,
        1 if lead.job_title else 0,
        lead.confidence,
        -len(lead.email),
    )


def dedupe_urls(urls: list[str]) -> list[str]:
    """Order-preserving URL dedupe."""
    seen: set[str] = set()
    out: list[str] = []
    for url in urls:
        key = url.rstrip("/").lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(url)
    return out


def unique_domains(urls: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for url in urls:
        domain = registrable_domain(url)
        if not domain or domain in seen:
            continue
        seen.add(domain)
        out.append(domain)
    return out
