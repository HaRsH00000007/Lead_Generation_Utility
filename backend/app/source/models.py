"""Types produced by source/input analysis."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from ..discovery.models import InputKind, StructuredIntent


class SearchEngine(str, Enum):
    GOOGLE = "google"
    BING = "bing"
    DUCKDUCKGO = "duckduckgo"
    YAHOO = "yahoo"
    ECOSIA = "ecosia"
    BRAVE = "brave"
    STARTPAGE = "startpage"
    YANDEX = "yandex"
    BAIDU = "baidu"
    UNKNOWN = "unknown"

    @property
    def label(self) -> str:
        return {
            SearchEngine.GOOGLE: "Google",
            SearchEngine.BING: "Bing",
            SearchEngine.DUCKDUCKGO: "DuckDuckGo",
            SearchEngine.YAHOO: "Yahoo",
            SearchEngine.ECOSIA: "Ecosia",
            SearchEngine.BRAVE: "Brave Search",
            SearchEngine.STARTPAGE: "Startpage",
            SearchEngine.YANDEX: "Yandex",
            SearchEngine.BAIDU: "Baidu",
        }.get(self, "Search engine")


@dataclass(slots=True)
class ParsedSource:
    """The result of looking at the user's input, before anything is fetched."""

    url: str = ""
    kind: InputKind = InputKind.DIRECT_WEBPAGE
    engine: SearchEngine = SearchEngine.UNKNOWN
    query: str = ""
    intent: StructuredIntent = field(default_factory=StructuredIntent)
    error: str = ""
    #: Every page to crawl, in the order the user listed them. Empty for a
    #: single-URL input, where ``url`` is the whole answer; ``source_urls``
    #: hides that difference from callers.
    urls: list[str] = field(default_factory=list)
    #: Entries the user pasted that will not be crawled: ``{"url", "reason"}``.
    #: Kept rather than dropped so the run can say what it ignored.
    skipped: list[dict] = field(default_factory=list)

    @property
    def is_search_url(self) -> bool:
        return self.kind is InputKind.SEARCH_URL

    @property
    def source_urls(self) -> list[str]:
        """The pages this run will fetch. One entry for a single-URL input."""
        if self.urls:
            return list(self.urls)
        return [self.url] if self.url else []

    @property
    def is_multi_source(self) -> bool:
        return len(self.urls) > 1

    @property
    def needs_discovery(self) -> bool:
        """True when we must discover companies rather than crawl a given page."""
        return self.kind in (InputKind.SEARCH_QUERY, InputKind.SEARCH_URL)

    @property
    def source_label(self) -> str:
        if self.kind is InputKind.SEARCH_URL:
            return f"{self.engine.label} Search URL"
        if self.kind is InputKind.SEARCH_QUERY:
            return "Search Query"
        if self.kind is InputKind.DIRECT_WEBPAGE:
            count = len(self.urls)
            return f"{count} Public Webpages" if count > 1 else "Public Webpage"
        return "Invalid input"

    def as_dict(self) -> dict:
        return {
            "url": self.url,
            "kind": self.kind.value,
            "source_label": self.source_label,
            "engine": self.engine.value,
            "engine_label": self.engine.label if self.engine is not SearchEngine.UNKNOWN else "",
            "query": self.query,
            "search_intent": self.intent.as_dict(),
            "needs_discovery": self.needs_discovery,
            "error": self.error,
            "urls": self.source_urls,
            "skipped_urls": list(self.skipped),
        }
