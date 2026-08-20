"""Database engine and session management.

SQLite by default; the same code runs on PostgreSQL by changing DATABASE_URL.
Nothing SQLite-specific leaks into the models - JSON columns use the portable
``sqlalchemy.JSON`` type and all ids are plain integers.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Iterator

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from ..config import settings
from .base import Base

logger = logging.getLogger(__name__)


def _engine_kwargs(url: str) -> dict:
    if url.startswith("sqlite"):
        return {
            # The background job runs on a different thread than the request
            # handlers, so SQLite must allow cross-thread use.
            "connect_args": {"check_same_thread": False, "timeout": 30},
            "pool_pre_ping": True,
        }
    return {"pool_pre_ping": True, "pool_size": 10, "max_overflow": 20}


engine = create_engine(settings.database_url, future=True, **_engine_kwargs(settings.database_url))

if settings.database_url.startswith("sqlite"):

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_connection, _record):  # pragma: no cover - driver level
        cursor = dbapi_connection.cursor()
        # WAL lets the API read while the crawl job writes.
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)


def init_db() -> None:
    """Create tables and add any columns a previous version did not have.

    ``create_all`` only creates missing *tables*, so a database written by an
    earlier build keeps its old column set and every query against a new field
    fails. Real deployments would use Alembic; this keeps a local SQLite file
    usable across upgrades without asking anyone to delete their leads.
    """
    from ..models import job, lead, profile_cache  # noqa: F401  (register mappers)

    Base.metadata.create_all(bind=engine)
    added = _add_missing_columns()
    if added:
        logger.info("Added %d new column(s) to existing tables: %s", len(added), ", ".join(added))
    logger.info("Database ready at %s", _safe_url(settings.database_url))


def _add_missing_columns() -> list[str]:
    """ALTER TABLE ADD COLUMN for every mapped column the database lacks.

    Additive only - nothing is dropped, renamed or retyped, so it cannot lose
    data. Columns that are part of a primary key or carry a constraint SQLite
    refuses to add after the fact are skipped and logged rather than raised.
    """
    from sqlalchemy import inspect, text

    inspector = inspect(engine)
    existing_tables = set(inspector.get_table_names())
    added: list[str] = []

    with engine.begin() as connection:
        for table in Base.metadata.sorted_tables:
            if table.name not in existing_tables:
                continue
            present = {col["name"] for col in inspector.get_columns(table.name)}
            for column in table.columns:
                if column.name in present or column.primary_key:
                    continue
                ddl = f'ALTER TABLE {table.name} ADD COLUMN "{column.name}" {_column_sql_type(column)}'
                default = _column_default_sql(column)
                if default is not None:
                    ddl += f" DEFAULT {default}"
                try:
                    connection.execute(text(ddl))
                    added.append(f"{table.name}.{column.name}")
                except Exception as exc:  # pragma: no cover - dialect specific
                    logger.warning("Could not add %s.%s: %s", table.name, column.name, exc)
    return added


def _column_sql_type(column) -> str:
    try:
        return column.type.compile(dialect=engine.dialect)
    except Exception:  # pragma: no cover - exotic types
        return "TEXT"


def _column_default_sql(column) -> str | None:
    """A literal DEFAULT for the new column, matching the model's default.

    Without this, rows written before the upgrade would read back NULL where
    the code expects '' or 0.
    """
    default = getattr(column.default, "arg", None) if column.default is not None else None
    if callable(default):
        return None
    if isinstance(default, bool):
        return "1" if default else "0"
    if isinstance(default, (int, float)):
        return str(default)
    if isinstance(default, str):
        escaped = default.replace("'", "''")
        return f"'{escaped}'"
    # JSON/list columns default to an empty container at the ORM layer.
    python_type = getattr(column.type, "python_type", None)
    try:
        if python_type in (dict, list):
            return "'{}'" if python_type is dict else "'[]'"
    except (NotImplementedError, AttributeError):
        pass
    return None


@contextmanager
def session_scope() -> Iterator[Session]:
    """Transactional scope. Commits on success, rolls back on error."""
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_session() -> Iterator[Session]:
    """FastAPI dependency."""
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def _safe_url(url: str) -> str:
    if "@" in url:
        scheme, _, rest = url.partition("://")
        return f"{scheme}://***@{rest.rsplit('@', 1)[-1]}"
    return url
