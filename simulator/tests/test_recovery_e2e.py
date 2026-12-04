"""End to end: injected simulator fault -> investigation -> proposal -> human approval ->
sandboxed execution against the simulator -> service recovers. Only approved actions run."""

import json
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.config import get_settings

# The API now requires a bearer token; the acting human is whoever owns the token.
TOKEN = "oncall-token-0123456789abcdef"
os.environ["OPSPILOT_AUTH_USERS"] = json.dumps([{"name": "oncall", "role": "approver", "token": TOKEN}])
get_settings.cache_clear()
from app.agent.llm import StubLLM
from app.agent.service import run_investigation
from app.api.recovery import get_executor, get_verification_source
from app.db import Base, get_session
from app.main import create_app
from app.models import AuditLog, Incident, Severity
from app.recovery.executor import SimulatorExecutor
from app.telemetry.base import TimeRange
from tests.test_simulator import Stack


class Env:
    def __init__(self, faults: list[tuple[str, str, dict]]) -> None:
        self.stack = Stack()
        for service, kind, extra in faults:
            body = {"kind": kind, "incident_id": "inc-e2e", **extra}
            assert self.stack.by_name[service].post("/faults", json=body).status_code == 201
        for _ in range(2):
            self.stack.checkout()

        engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
        Base.metadata.create_all(engine)
        self.maker = sessionmaker(engine, expire_on_commit=False)

        now = datetime.now(UTC)
        window = TimeRange(start=now - timedelta(hours=1), end=now + timedelta(hours=1))
        with self.maker() as s:
            incident = Incident(title="checkout failing", service="gateway", severity=Severity.high)
            s.add(incident)
            s.flush()
            self.investigation_id = run_investigation(s, incident.id, self.stack.source(), StubLLM(), window).id
            s.commit()

        def session():
            with self.maker() as s:
                yield s
                s.commit()

        api = create_app()
        api.dependency_overrides[get_session] = session
        api.dependency_overrides[get_executor] = lambda: SimulatorExecutor(self.stack.by_name)
        api.dependency_overrides[get_verification_source] = lambda: self.stack.source()  # in-process, no network
        self.api = TestClient(api, headers={"Authorization": f"Bearer {TOKEN}"})

    def proposals(self) -> list[dict]:
        return self.api.post(f"/investigations/{self.investigation_id}/proposals").json()

    def approve_and_run(self, pid: str) -> dict:
        ok = {"comment": "verified against runbook"}
        assert self.api.post(f"/proposals/{pid}/approve", json=ok).status_code == 200
        r = self.api.post(f"/proposals/{pid}/execute")
        assert r.status_code == 200
        return r.json()

    def faults(self, service: str) -> list[dict]:
        return self.stack.by_name[service].get("/faults").json()


@pytest.mark.parametrize(
    "fault,action,target",
    [
        (("payments", "config_error", {}), "rollback_config", "payments"),
        (("payments", "db_failure", {}), "failover_database", "payments"),
        (("orders", "timeout", {"target": "payments"}), "restart_service", "payments"),
    ],
)
def test_approved_action_recovers_the_service(fault, action, target):
    env = Env([fault])
    assert env.stack.checkout().status_code == 502  # broken before
    (p,) = env.proposals()
    assert (p["action_type"], p["target"], p["status"]) == (action, target, "proposed")
    assert p["evidence_ids"]  # backed by stored evidence

    assert env.stack.checkout().status_code == 502  # a proposal alone changes nothing
    done = env.approve_and_run(p["id"])
    assert done["status"] == "executed" and "cleared 1 fault" in done["result"]
    assert env.stack.checkout().status_code == 200  # recovered after


def test_nothing_runs_without_approval_or_after_rejection():
    env = Env([("payments", "db_failure", {})])
    (p,) = env.proposals()
    assert env.api.post(f"/proposals/{p['id']}/execute").status_code == 409
    assert env.faults("payments")  # fault still active: the executor was never invoked

    env.api.post(f"/proposals/{p['id']}/reject", json={"comment": "no"})
    assert env.api.post(f"/proposals/{p['id']}/execute").status_code == 409
    assert env.faults("payments") and env.stack.checkout().status_code == 502


def test_multiple_faults_get_separate_proposals_and_actions_stay_scoped():
    env = Env([("orders", "redis_outage", {}), ("payments", "db_failure", {})])
    by_action = {p["action_type"]: p for p in env.proposals()}
    assert set(by_action) == {"failover_cache", "failover_database"}

    env.approve_and_run(by_action["failover_database"]["id"])
    assert env.faults("payments") == []  # approved action took effect
    assert [f["kind"] for f in env.faults("orders")] == ["redis_outage"]  # unapproved one untouched
    assert env.api.get(f"/proposals/{by_action['failover_cache']['id']}").json()["status"] == "proposed"


def test_audit_trail_covers_the_whole_lifecycle():
    env = Env([("payments", "config_error", {})])
    (p,) = env.proposals()
    env.approve_and_run(p["id"])
    with env.maker() as s:
        query = select(AuditLog).where(AuditLog.entity_id == uuid.UUID(p["id"])).order_by(AuditLog.created_at)
        trail = [(a.event, a.actor) for a in s.scalars(query)]
    assert trail == [
        ("proposal.created", "agent"),
        ("proposal.approved", "oncall"),
        ("action.executing", "oncall"),
        ("action.executed", "oncall"),
        ("verification.started", "system"),  # Phase E: the executor's success is not the end; verification follows
    ]


# -- sandbox -------------------------------------------------------------------------
def test_executor_refuses_actions_and_targets_outside_the_sandbox():
    ex = SimulatorExecutor(Stack().by_name)
    for action, target in [("drop_database", "payments"), ("failover_database", "mainframe"), ("restart_service", "../x")]:
        result = ex.execute(action, target)
        assert not result.ok and "refused by sandbox" in result.message


def test_simulator_rejects_unknown_actions():
    stack = Stack()
    assert stack.payments.post("/actions", json={"action": "format_disk", "target": "payments"}).status_code == 422


def test_service_local_actions_only_affect_their_own_service():
    stack = Stack()
    stack.inject("payments", "db_failure")
    other = stack.orders.post("/actions", json={"action": "failover_database", "target": "payments"})
    assert other.json() == {"cleared": 0}
    assert stack.payments.get("/faults").json()  # still broken: orders cannot fail over payments' database
    own = stack.payments.post("/actions", json={"action": "failover_database", "target": "payments"})
    assert own.json() == {"cleared": 1}
