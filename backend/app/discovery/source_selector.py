"""Choose which registered sources are worth scanning for a given intent.

Selection is a ranking problem, not a filter: a generalist business directory
is still useful for "law firms in New York City", it is simply worth less than
a legal directory that covers the US. Scoring keeps both, in the right order,
and the engine spends its budget from the top.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .models import AccessMode, SourceDefinition, SourceType, StructuredIntent
from .source_registry import SourceRegistry, default_registry

# Source types that exist to list many businesses score above ones that
# usually describe a single organisation.
_TYPE_BONUS: dict[SourceType, int] = {
    SourceType.INDUSTRY_DIRECTORY: 18,
    SourceType.PROFESSIONAL_DIRECTORY: 16,
    SourceType.ASSOCIATION_DIRECTORY: 15,
    SourceType.BUSINESS_DIRECTORY: 12,
    SourceType.CHAMBER_OF_COMMERCE: 12,
    SourceType.GOVERNMENT_REGISTRY: 10,
    SourceType.CATEGORY_PAGE: 8,
    SourceType.LOCATION_PAGE: 8,
    SourceType.USER_SUPPLIED: 20,
    SourceType.COMPANY_WEBSITE: 0,
    SourceType.UNKNOWN: 0,
}


@dataclass(slots=True)
class ScoredSource:
    """A source with its fitness for this particular intent.

    ``score`` is an open-ended ranking number, not a percentage: it is only
    ever compared against other sources scored for the same intent, and against
    ``min_score``. A score of 0 means the source was gated out entirely.
    """

    definition: SourceDefinition
    score: int = 0
    reasons: list[str] = field(default_factory=list)

    @property
    def name(self) -> str:
        return self.definition.name

    def as_dict(self) -> dict:
        return {
            "name": self.definition.name,
            "base_url": self.definition.base_url,
            "source_type": self.definition.source_type.value,
            "scraper_type": self.definition.scraper_type.value,
            "score": self.score,
            "reasons": list(self.reasons),
        }


def score_source(source: SourceDefinition, intent: StructuredIntent) -> ScoredSource:
    """Fitness of one source for one intent.

    Two disqualifications are absolute rather than a penalty, because no amount
    of pagination support rescues them:

    * a source that only covers another country, when we know the country;
    * a source specialised in another industry, when we know the industry.

    A UK solicitor directory genuinely cannot answer "law firms in New York
    City", and a dental directory genuinely cannot answer a legal query. Scoring
    them low would still let them consume budget on a thin run, so they are
    gated to 0 and reported as skipped instead.
    """
    scored = ScoredSource(definition=source)
    reasons = scored.reasons

    # --- hard gates -------------------------------------------------------
    country = (intent.country or "").upper()
    if source.regions and country and country not in {r.upper() for r in source.regions}:
        reasons.append("region_mismatch")
        scored.score = 0
        return scored

    industry = (intent.industry or "").lower()
    if source.categories and industry and industry not in {c.lower() for c in source.categories}:
        reasons.append("industry_mismatch")
        scored.score = 0
        return scored

    # --- ranking ----------------------------------------------------------
    score = source.priority
    score += _TYPE_BONUS.get(source.source_type, 0)

    if source.categories and industry:
        score += 25
        reasons.append("industry_match")
    elif not source.categories:
        reasons.append("generalist")

    if source.regions and country:
        score += 15
        reasons.append("region_match")

    # Capabilities that let us aim the source at the query rather than
    # crawling it blind.
    if source.supports_search and source.search_url_template:
        score += 12
        reasons.append("searchable")
    if source.supports_location and (intent.city or intent.state):
        score += 8
        reasons.append("location_aware")
    if source.supports_pagination:
        score += 5
        reasons.append("paginated")
    if not (source.search_url_template or source.category_url_template):
        # We can still crawl its front page, but we cannot target it.
        score -= 20
        reasons.append("no_entry_template")

    scored.score = max(0, score)
    return scored


def select_sources(
    intent: StructuredIntent,
    *,
    registry: SourceRegistry | None = None,
    limit: int = 12,
    min_score: int = 25,
) -> list[ScoredSource]:
    """Rank the enabled sources for this intent, best first.

    Sources scoring below ``min_score`` are dropped: scanning a specialist
    directory for the wrong industry burns budget and returns noise.
    """
    registry = registry or default_registry()
    scored = [score_source(source, intent) for source in registry.enabled()]
    scored.sort(key=lambda s: (-s.score, s.definition.name))
    return [s for s in scored if s.score >= min_score][:limit]


def excluded_sources(
    intent: StructuredIntent,
    *,
    registry: SourceRegistry | None = None,
    min_score: int = 25,
) -> list[dict]:
    """Sources we deliberately did not scan, with the reason.

    Surfaced to the UI so a thin run is explainable rather than mysterious:
    an operator can see whether coverage was limited by relevance or because a
    directory refuses automated access.
    """
    registry = registry or default_registry()
    out: list[dict] = []

    for source in registry.disabled():
        out.append({
            "name": source.name,
            "reason": "unavailable" if source.access_mode is AccessMode.UNAVAILABLE else "disabled",
            "detail": source.notes or "Disabled in the source registry.",
        })

    for scored in (score_source(s, intent) for s in registry.enabled()):
        if scored.score < min_score:
            out.append({
                "name": scored.definition.name,
                "reason": "not_relevant",
                "detail": f"Scored {scored.score} against this query ({', '.join(scored.reasons)}).",
            })

    return out


__all__ = ["ScoredSource", "excluded_sources", "score_source", "select_sources"]
