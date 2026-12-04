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


def test_postgres_triggers_keep_the_audit_trail_append_only_and_proposals_tamper_evident(alembic_cfg):
    """Protection below the application: raw SQL cannot edit audit rows, change what a proposal will do, or rewrite
    who decided; the status compare-and-set and result recording still work."""
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    alembic_cfg.set_main_option("script_location", str(BACKEND / "migrations"))
    command.upgrade(alembic_cfg, "head")
    engine = create_engine(URL)
    from sqlalchemy.orm import Session

    from app.models import ActionProposal, AuditLog, Incident, Investigation, Severity

    with Session(engine) as s:  # inserts are allowed; only UPDATE/DELETE are guarded
        incident = Incident(title="t", description="d", service="s", severity=Severity.high)
        inv = Investigation(incident=incident)
        action = ActionProposal(investigation=inv, action_type="failover_database", target="payments", rationale="r",
                                risk=Severity.high, evidence_ids=[])
        s.add_all([incident, inv, action])
        s.flush()
        audit = AuditLog(actor="alice", event="e", entity_type="action_proposal", entity_id=action.id, details={})
        s.add(audit)
        s.commit()
        act, aud = str(action.id), str(audit.id)

    def refused(sql):
        with pytest.raises(DBAPIError, match="append-only|cannot change|cannot be deleted|write-once"):
            with engine.begin() as c:
                c.execute(text(sql), {"a": act, "u": aud})

    refused("UPDATE audit_log SET actor = 'mallory' WHERE id = :u")
    refused("DELETE FROM audit_log WHERE id = :u")
    refused("UPDATE action_proposal SET target = 'orders' WHERE id = :a")
    refused("UPDATE action_proposal SET risk = 'low' WHERE id = :a")
    refused("DELETE FROM action_proposal WHERE id = :a")
    with engine.begin() as c:  # lifecycle writes are allowed, including the first (and only) decision
        c.execute(text("UPDATE action_proposal SET status = 'approved', decided_by = 'alice', decided_at = now() "
                       "WHERE id = :a"), {"a": act})
        c.execute(text("UPDATE action_proposal SET status = 'executed', result = 'ok' WHERE id = :a"), {"a": act})
    refused("UPDATE action_proposal SET decided_by = 'mallory' WHERE id = :a")
    engine.dispose()
