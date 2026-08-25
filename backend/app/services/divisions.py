"""Headfield's business divisions, and how a stored lead maps onto one.

The pipeline records a coarse ``industry`` ("accounting") and the directory a
company was listed in ("The Manifest - Bookkeeping"). Neither is the division
the work was *done for*: a run for "Accounting firms in New York City" scans
every accounting directory, so its leads carry forensic and bookkeeping source
names even though the run was general accounting.

So attribution reads, in order:

1. **the run's search query** - what the division actually asked for;
2. **the source directory** - for direct-URL runs, which have no query;
3. **the coarse industry** - a last resort.

Every division is listed whether or not it has leads yet. A division with
nothing in it is a real answer - it says no work has been done there - and
hiding it would make the dashboard silently incomplete.
"""

from __future__ import annotations

from dataclasses import dataclass, field

UNCLASSIFIED = "unclassified"


@dataclass(frozen=True)
class Division:
    """One of Headfield's service lines."""

    key: str
    name: str
    short: str
    blurb: str
    #: Substrings of the run's search query that mean this division.
    query_terms: tuple[str, ...] = ()
    #: Substrings of the source directory's name that mean this division.
    source_terms: tuple[str, ...] = ()
    #: Coarse industries that fall here when nothing more specific matched.
    industries: tuple[str, ...] = ()


#: Order is priority: the first division whose terms match wins.
#:
#: Three service lines are live. The finer accounting sub-lines Headfield runs
#: - bookkeeping, tax preparation, forensic, outsourced and virtual accounting
#: - fold into Accounting here rather than standing alone, so no lead is
#: orphaned while those cards are still to come. Adding one back is a single
#: entry in this tuple plus its terms lifted out of Accounting's list.
DIVISIONS: tuple[Division, ...] = (
    Division(
        key="accounting", name="Accounting", short="Accounting",
        blurb="Accounting, bookkeeping, tax, forensic and outsourced finance",
        query_terms=(
            "accounting", "accountant", "cpa", "chartered accountant", "audit",
            "bookkeep", "tax preparation", "tax preparer", "tax advisor",
            "tax adviser", "tax services", "tax firm", "tax consultant",
            "forensic", "outsourced accounting", "virtual accounting",
        ),
        source_terms=(
            "accounting", "bookkeeping", "tax", "forensic", "cpa", "icaew",
            "aicpa", "financial advisory", "finance",
        ),
        industries=("accounting", "finance"),
    ),
    Division(
        key="rpo", name="Recruitment Process Outsourcing", short="RPO",
        blurb="RPO, staffing and recruitment",
        query_terms=(
            "rpo", "recruitment process outsourcing", "talent acquisition",
            "staffing", "recruitment agenc", "recruiting firm", "recruitment firm",
            "headhunter", "employment agenc", "executive search", "recruitment",
            "recruiting",
        ),
        source_terms=("recruiting", "recruitment", "staffing", "hr &", "hr services"),
        industries=("recruitment", "staffing"),
    ),
    Division(
        key="lpo", name="Legal Process Outsourcing", short="LPO",
        blurb="Law firms and legal process outsourcing",
        query_terms=(
            "lpo", "legal process outsourcing", "law firm", "legal practice",
            "attorney", "solicitor", "barrister", "legal",
        ),
        source_terms=("bar association", "chambers", "law society", "legal"),
        industries=("legal",),
    ),
)

DIVISION_BY_KEY = {division.key: division for division in DIVISIONS}


def classify(*, query: str = "", source_name: str = "", industry: str = "") -> str:
    """Which division a lead belongs to. Returns a division key, or UNCLASSIFIED.

    Signals are tried in the order documented at the top of this module: what
    was searched for, then where the company was listed, then the coarse
    industry. Within each signal the division order above decides ties.
    """
    q = (query or "").strip().lower()
    src = (source_name or "").strip().lower()
    ind = (industry or "").strip().lower()

    if q:
        for division in DIVISIONS:
            if any(term in q for term in division.query_terms):
                return division.key
    if src:
        for division in DIVISIONS:
            if any(term in src for term in division.source_terms):
                return division.key
    if ind:
        for division in DIVISIONS:
            if ind in division.industries:
                return division.key
    return UNCLASSIFIED


def as_dict(division: Division) -> dict:
    return {
        "key": division.key,
        "name": division.name,
        "short": division.short,
        "blurb": division.blurb,
    }
