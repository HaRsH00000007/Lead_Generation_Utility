"""Isolation fixture for the queue-based lead pipeline package.

The pipeline caches its SQLAlchemy engine in a module global and its settings in
an ``lru_cache``. To keep every test hermetic we point ``PIPELINE_DATABASE_URL``
at a unique temp sqlite file, then rebuild all caches so nothing leaks between
tests or into the legacy suite.

Import ``pipeline_db`` into a test module to get a clean pipeline database per
test.
"""

from __future__ import annotations

import os

import pytest


@pytest.fixture
def pipeline_db(tmp_path):
    """A fresh, isolated pipeline database for a single test.

    Yields the ``pipeline.db`` module so a test can open a raw session if it
    needs to manipulate a row directly.
    """
    from pipeline import config as pconfig
    from pipeline import db as pdb
    from pipeline import dns_verify, frontier

    db_file = tmp_path / "pipeline_test.db"
    prev = os.environ.get("PIPELINE_DATABASE_URL")

    # Env must be set BEFORE clearing the settings cache: get_pipeline_settings
    # reads the environment on its first (post-clear) call.
    os.environ["PIPELINE_DATABASE_URL"] = f"sqlite:///{db_file.as_posix()}"
    pconfig.get_pipeline_settings.cache_clear()
    frontier.reset_blocklist_cache()
    dns_verify.clear_mx_cache()

    pdb.reset_engine()
    pdb.init_db()

    try:
        yield pdb
    finally:
        pdb.reset_engine()
        # Rebuild caches so the next test (or the legacy suite) starts clean.
        pconfig.get_pipeline_settings.cache_clear()
        frontier.reset_blocklist_cache()
        dns_verify.clear_mx_cache()
        if prev is None:
            os.environ.pop("PIPELINE_DATABASE_URL", None)
        else:
            os.environ["PIPELINE_DATABASE_URL"] = prev
        try:
            db_file.unlink()
        except FileNotFoundError:
            pass
