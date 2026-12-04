import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.config import get_settings
from app.db import Base, get_session
from app.api.recovery import get_verification_source
from app.main import create_app
from app.telemetry.fixture import FixtureTelemetrySource


USERS = [
    {"name": "alice", "role": "approver", "token": "alice-token-0123456789abcdef"},
    {"name": "bob", "role": "approver", "token": "bob-token-0123456789abcdefgh"},
    {"name": "carol", "role": "approver", "token": "carol-token-0123456789abcdefg"},
    {"name": "olivia", "role": "operator", "token": "olivia-token-0123456789abcdef"},
    {"name": "vera", "role": "viewer", "token": "vera-token-0123456789abcdefgh"},
]
TOKENS = {u["name"]: u["token"] for u in USERS}


def auth(name: str) -> dict[str, str]:
    """Authorization header for one of the configured test users."""
    return {"Authorization": f"Bearer {TOKENS[name]}"}


@pytest.fixture(autouse=True)
def _auth_users(monkeypatch):
    monkeypatch.setenv("OPSPILOT_AUTH_USERS", json.dumps(USERS))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def engine():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def db(engine):
    with sessionmaker(engine, expire_on_commit=False)() as session:
        yield session


@pytest.fixture
def client(engine):
    maker = sessionmaker(engine, expire_on_commit=False)

    def override() -> Session:
        with maker() as session:
            try:
                yield session
                session.commit()
            except Exception:
                session.rollback()
                raise

    app = create_app()
    app.dependency_overrides[get_session] = override
    app.dependency_overrides[get_verification_source] = FixtureTelemetrySource  # offline unless a test says otherwise
    return TestClient(app, headers=auth("alice"))  # default caller: an approver
