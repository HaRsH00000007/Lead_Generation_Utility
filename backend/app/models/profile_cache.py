"""Persistent record of every directory profile we have already opened.

Why this exists
---------------
Directories cap how much one client session may read. The Manifest answers
roughly 150 requests and then returns 403 for the rest of that session, so a
single run can only resolve a slice of what discovery found. Without a record,
the next run starts from the same first page and re-requests the same profiles
it already resolved - burning the budget on work already done and never
reaching the tail.

This table makes profile resolution *resumable*: a profile that resolved once
is never fetched again, and one that failed is retried on a later run when the
budget is fresh. It also reduces load on the directory, which is the polite
outcome as well as the useful one.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from ..db.base import Base, TimestampMixin


class ProfileCacheStatus(str):
    """Plain string constants - kept simple so the column stays portable."""

    RESOLVED = "RESOLVED"       # profile opened, company website found
    NO_WEBSITE = "NO_WEBSITE"   # profile opened, but it published no website
    BLOCKED = "BLOCKED"         # directory refused (403 / interstitial)
    FAILED = "FAILED"           # network/parse failure worth retrying


#: Statuses that must not be re-fetched: the answer will not change.
TERMINAL_STATUSES = frozenset({ProfileCacheStatus.RESOLVED, ProfileCacheStatus.NO_WEBSITE})


class ProfileCache(Base, TimestampMixin):
    """One row per directory profile URL ever attempted."""

    __tablename__ = "profile_cache"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)

    profile_url: Mapped[str] = mapped_column(String(600), unique=True, index=True, nullable=False)
    source_domain: Mapped[str] = mapped_column(String(255), default="", index=True)
    source_name: Mapped[str] = mapped_column(String(160), default="")

    status: Mapped[str] = mapped_column(String(16), default=ProfileCacheStatus.FAILED, index=True)
    company_name: Mapped[str] = mapped_column(String(255), default="")
    company_domain: Mapped[str] = mapped_column(String(255), default="", index=True)
    website_url: Mapped[str] = mapped_column(Text, default="")
    phone: Mapped[str] = mapped_column(String(64), default="")
    city: Mapped[str] = mapped_column(String(120), default="")
    country: Mapped[str] = mapped_column(String(120), default="")

    attempts: Mapped[int] = mapped_column(Integer, default=1)
    last_error: Mapped[str] = mapped_column(String(300), default="")
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_profile_cache_domain_status", "source_domain", "status"),
    )

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES
