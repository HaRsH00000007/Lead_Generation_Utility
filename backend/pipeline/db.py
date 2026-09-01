"""Engine and session factory for the pipeline's own database.

Kept apart from the legacy app's ``app.db`` on purpose: the pipeline can run
against PostgreSQL while the old tool keeps its SQLite file, and neither
knows about the other's schema.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from .config import get_pipeline_settings
from .models import Base

_engine: Engine | None = None
_session_factory: sessionmaker | None = None


def get_engine(database_url: str | None = None) -> Engine:
    global _engine, _session_factory
    if _engine is None:
        url = database_url or get_pipeline_settings().database_url
        kwargs: dict = {"future": True}
        if url.startswith("sqlite"):
            kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
        _engine = create_engine(url, **kwargs)
        if url.startswith("sqlite"):
            @event.listens_for(_engine, "connect")
            def _pragmas(dbapi_conn, _record):  # pragma: no cover - passthrough
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA journal_mode=WAL")
                cur.execute("PRAGMA synchronous=NORMAL")
                cur.execute("PRAGMA foreign_keys=ON")
                cur.close()
        _session_factory = sessionmaker(bind=_engine, expire_on_commit=False, future=True)
    return _engine


def init_db(database_url: str | None = None) -> None:
    Base.metadata.create_all(get_engine(database_url))


def reset_engine() -> None:
    """Tests point the pipeline at a fresh database."""
    global _engine, _session_factory
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _session_factory = None


@contextmanager
def session_scope() -> Iterator[Session]:
    get_engine()
    assert _session_factory is not None
    session = _session_factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
