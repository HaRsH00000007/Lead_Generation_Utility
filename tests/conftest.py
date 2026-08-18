"""Shared test fixtures.

Tests never touch the live internet: HTTP is mocked with respx and every HTML
input comes from tests/fixtures.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TESTS_DIR.parent
BACKEND = PROJECT_ROOT / "backend"
FIXTURES = TESTS_DIR / "fixtures"

sys.path.insert(0, str(BACKEND))

# Point the app at a throwaway database before app.config is imported.
os.environ.setdefault("DATABASE_URL", f"sqlite:///{(TESTS_DIR / 'test_leadgen.db').as_posix()}")
os.environ.setdefault("RESPECT_ROBOTS", "false")
# Pin the HTTP engine for the whole suite. respx mocks httpx, and a browser
# does not go through httpx - so leaving escalation on would let a unit test
# silently launch Chromium and hit the live internet. Tests that exercise the
# browser path construct their own CrawlConfig explicitly.
os.environ.setdefault("CRAWLER_ENGINE", "httpx")
os.environ.setdefault("PER_HOST_DELAY_SECONDS", "0")
os.environ.setdefault("MAX_RETRIES", "0")
os.environ.setdefault("RETRY_BACKOFF_SECONDS", "0")


def fixture_html(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.fixture
def html() -> callable:
    return fixture_html


@pytest.fixture
def directory_html() -> str:
    return fixture_html("directory_page.html")


@pytest.fixture
def team_html() -> str:
    return fixture_html("company_team.html")


@pytest.fixture
def contact_html() -> str:
    return fixture_html("company_contact.html")


@pytest.fixture
def home_html() -> str:
    return fixture_html("company_home.html")


@pytest.fixture
def blocked_html() -> str:
    return fixture_html("blocked_search.html")


@pytest.fixture
def js_shell_html() -> str:
    return fixture_html("js_shell.html")


@pytest.fixture
def settings_for_tests():
    """Settings tuned for fast, deterministic tests."""
    from app.config import Settings

    return Settings(
        respect_robots=False,
        per_host_delay_seconds=0.0,
        max_retries=0,
        retry_backoff_seconds=0.0,
        request_timeout=5.0,
        crawl_concurrency=4,
        per_host_concurrency=2,
        max_pages_per_domain=6,
        max_total_pages=60,
        max_domains_per_run=10,
        allow_private_networks=False,
    )


@pytest.fixture
def db_session():
    """A clean database for a single test."""
    from app.db.base import Base
    from app.db.session import SessionLocal, engine
    from app.models import job, lead  # noqa: F401  register mappers before create_all

    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine)


@pytest.fixture
def api_client():
    """FastAPI TestClient against a clean database."""
    from fastapi.testclient import TestClient

    from app.db.base import Base
    from app.db.session import engine
    from app.main import app
    from app.models import job, lead  # noqa: F401  register mappers before create_all

    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with TestClient(app) as client:
        yield client
    Base.metadata.drop_all(bind=engine)
