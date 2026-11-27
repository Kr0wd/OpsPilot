"""Runs the Alembic migrations against a real PostgreSQL instance.

Set OPSPILOT_TEST_DATABASE_URL to a *disposable* database, e.g.
postgresql+psycopg://opspilot:opspilot@localhost:5432/opspilot. The schema is
dropped and recreated. Skipped when unset.
"""

import os
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect

from app.config import get_settings
from app.db import Base

URL = os.environ.get("OPSPILOT_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="OPSPILOT_TEST_DATABASE_URL not set")

BACKEND = Path(__file__).resolve().parent.parent


@pytest.fixture
def alembic_cfg(monkeypatch):
    monkeypatch.setenv("OPSPILOT_DATABASE_URL", URL)
    get_settings.cache_clear()
    yield Config(str(BACKEND / "alembic.ini"), attributes={})
    get_settings.cache_clear()


def test_migrations_match_models_and_roundtrip(alembic_cfg):
    alembic_cfg.set_main_option("script_location", str(BACKEND / "migrations"))
    engine = create_engine(URL)
    command.downgrade(alembic_cfg, "base")
    command.upgrade(alembic_cfg, "head")

    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert diff == [], f"models drifted from migrations: {diff}"

    command.downgrade(alembic_cfg, "base")
    assert set(inspect(engine).get_table_names()) <= {"alembic_version"}
    command.upgrade(alembic_cfg, "head")
    engine.dispose()
