import json
import uuid

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select

from app.agent.llm import StubLLM
from app.api.investigations import get_investigation_llm, get_telemetry_source
from app.api.recovery import get_executor
from app.config import Settings, get_settings
from app.models import ActionProposal, ActionStatus, AuditLog
from tests.conftest import TOKENS, USERS, auth
from tests.test_agent import db_failure_source
from tests.test_recovery import FakeExecutor, proposal, seed


def as_user(client, name: str) -> TestClient:
    return TestClient(client.app, headers=auth(name))


@pytest.fixture
def executor(client) -> FakeExecutor:
    fake = FakeExecutor()
    client.app.dependency_overrides[get_executor] = lambda: fake
    client.app.dependency_overrides[get_telemetry_source] = db_failure_source
    client.app.dependency_overrides[get_investigation_llm] = StubLLM
    return fake


# -- authentication ---------------------------------------------------------------
def test_health_is_the_only_unauthenticated_surface(client):
    anon = TestClient(client.app)
    assert anon.get("/health").status_code == 200
    assert anon.get("/health/ready").status_code == 200
    for path in ("/incidents", f"/incidents/{uuid.uuid4()}", f"/proposals/{uuid.uuid4()}", "/auth/me"):
        r = anon.get(path)
        assert r.status_code == 401, path
        assert r.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize("header", ["Bearer wrong-token-0123456789abcdef", "Bearer ", "Basic abc", TOKENS["alice"]])
def test_invalid_credentials_are_rejected(client, header):
    r = TestClient(client.app, headers={"Authorization": header}).get("/incidents")
    assert r.status_code == 401


def test_fails_closed_when_no_users_are_configured(client, monkeypatch):
    monkeypatch.setenv("OPSPILOT_AUTH_USERS", "[]")
    get_settings.cache_clear()
    assert client.get("/incidents", headers=auth("alice")).status_code == 401


def test_me_returns_identity_and_never_the_token(client):
    r = as_user(client, "olivia").get("/auth/me")
    assert r.json() == {"name": "olivia", "role": "operator"}
    assert TOKENS["olivia"] not in r.text


@pytest.mark.parametrize(
    "users",
    [
        [{"name": "a", "role": "viewer", "token": "short"}],
        [{"name": "a", "role": "viewer", "token": "change-me-change-me-change-me"}],
        [{"name": "a", "role": "viewer", "token": "x" * 24}, {"name": "a", "role": "viewer", "token": "y" * 24}],
        [{"name": "a", "role": "viewer", "token": "x" * 24}, {"name": "b", "role": "viewer", "token": "x" * 24}],
        [{"name": "a", "role": "admin", "token": "x" * 24}],
    ],
    ids=["short-token", "placeholder-token", "duplicate-name", "duplicate-token", "unknown-role"],
)
def test_weak_or_inconsistent_user_config_is_refused(users):
    with pytest.raises(ValidationError):
        Settings(auth_users=users)


def test_users_parse_from_the_environment_variable(monkeypatch):
    monkeypatch.setenv("OPSPILOT_AUTH_USERS", json.dumps(USERS))
    assert [u.name for u in Settings().auth_users] == [u["name"] for u in USERS]


# -- authorization ------------------------------------------------------------------
def test_viewer_can_read_but_not_mutate(client, db, executor):
    inv_id, _ = seed(db)
    viewer = as_user(client, "vera")
    assert viewer.get("/incidents").status_code == 200
    assert viewer.get(f"/investigations/{inv_id}/proposals").status_code == 200
    body = {"title": "t", "service": "gateway", "severity": "low"}
    assert viewer.post("/incidents", json=body).status_code == 403
    assert viewer.post(f"/investigations/{inv_id}/proposals").status_code == 403
    assert viewer.post(f"/incidents/{uuid.uuid4()}/investigations").status_code == 403


def test_operator_can_work_incidents_but_cannot_decide_or_execute(client, db, executor):
    op = as_user(client, "olivia")
    inc = op.post("/incidents", json={"title": "t", "service": "payments", "severity": "high"})
    assert inc.status_code == 201
    assert db.scalars(select(AuditLog).where(AuditLog.event == "incident.created")).one().actor == "olivia"
    assert op.post(f"/incidents/{inc.json()['id']}/investigations").status_code == 201

    p = proposal(client, db)
    assert op.post(f"/investigations/{p['investigation_id']}/proposals").status_code == 201  # may generate proposals

    for verb in ("approve", "reject"):
        assert op.post(f"/proposals/{p['id']}/{verb}", json={"comment": "x"}).status_code == 403
    assert op.post(f"/proposals/{p['id']}/execute").status_code == 403
    row = db.get(ActionProposal, uuid.UUID(p["id"]))
    db.refresh(row)
    assert row.status is ActionStatus.proposed and row.decided_by is None
    assert executor.calls == []


def test_an_approved_action_still_runs_only_for_an_approver(client, db, executor):
    p = proposal(client, db)
    assert client.post(f"/proposals/{p['id']}/approve", json={"comment": "ok to go"}).status_code == 200
    assert as_user(client, "vera").post(f"/proposals/{p['id']}/execute").status_code == 403
    assert as_user(client, "olivia").post(f"/proposals/{p['id']}/execute").status_code == 403
    assert TestClient(client.app).post(f"/proposals/{p['id']}/execute").status_code == 401
    assert executor.calls == []


def test_approver_decisions_are_attributed_to_the_token_holder(client, db, executor):
    p = proposal(client, db)
    bob, carol = as_user(client, "bob"), as_user(client, "carol")
    assert bob.post(f"/proposals/{p['id']}/approve", json={"comment": "reviewed"}).json()["decided_by"] == "bob"
    assert carol.post(f"/proposals/{p['id']}/execute").json()["status"] == "executed"
    audit = db.scalars(select(AuditLog).order_by(AuditLog.created_at))
    trail = [(a.event, a.actor) for a in audit if a.event.startswith(("proposal.a", "action"))]
    assert trail == [("proposal.approved", "bob"), ("action.executing", "carol"), ("action.executed", "carol")]


def test_denied_requests_write_nothing(client):
    body = {"title": "t", "service": "s", "severity": "low"}
    assert TestClient(client.app).post("/incidents", json=body).status_code == 401
    assert as_user(client, "vera").post("/incidents", json=body).status_code == 403
    assert client.get("/incidents").json() == []
