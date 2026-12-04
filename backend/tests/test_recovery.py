import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select, update

from app.api.recovery import get_executor, get_verification_source
from app.models import (
    ActionProposal,
    ActionStatus,
    AuditLog,
    Evidence,
    EvidenceKind,
    Incident,
    Investigation,
    InvestigationOutcome,
    InvestigationStatus,
    RootCause,
    Severity,
)
from app.recovery.executor import ExecutionResult
from app.telemetry.fixture import FixtureTelemetrySource
from tests.conftest import auth
from app.recovery.service import _claim


class FakeExecutor:
    def __init__(self, result: ExecutionResult | Exception = ExecutionResult(True, "done")):
        self.calls: list[tuple[str, str]] = []
        self.result = result

    def execute(self, action_type: str, target: str) -> ExecutionResult:
        self.calls.append((action_type, target))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


@pytest.fixture
def executor(client) -> FakeExecutor:
    fake = FakeExecutor()
    client.app.dependency_overrides[get_executor] = lambda: fake
    client.app.dependency_overrides[get_verification_source] = FixtureTelemetrySource  # no telemetry: offline
    return fake


def seed(db, category="db_failure", service="payments", confidence=0.9, identified=True, stored_evidence=True):
    incident = Incident(title="t", service="gateway", severity=Severity.high)
    outcome = InvestigationOutcome.root_cause_identified if identified else InvestigationOutcome.insufficient_evidence
    inv = Investigation(
        incident=incident, status=InvestigationStatus.completed, completed_at=datetime.now(UTC), outcome=outcome
    )
    ev = Evidence(investigation=inv, kind=EvidenceKind.log, source_query="q", summary="s", data={})
    db.add_all([incident, inv, ev])
    db.flush()
    ids = [str(ev.id)] if stored_evidence else [str(uuid.uuid4())]
    db.add(
        RootCause(
            investigation=inv,
            category=category,
            service=service,
            description=f"{category} on {service}",
            confidence=confidence,
            evidence_ids=ids,
        )
    )
    db.commit()
    return inv.id, ids


def propose(client, inv_id):
    return client.post(f"/investigations/{inv_id}/proposals")


def proposal(client, db, **seed_kw) -> dict:
    inv_id, _ = seed(db, **seed_kw)
    return propose(client, inv_id).json()[0]


def decide(client, pid, verb, actor="alice", comment="reviewed, safe to proceed"):
    return client.post(f"/proposals/{pid}/{verb}", json={"comment": comment}, headers=auth(actor))


def run(client, pid, actor="alice"):
    return client.post(f"/proposals/{pid}/execute", headers=auth(actor))


def events(db) -> list[str]:
    return [a.event for a in db.scalars(select(AuditLog).order_by(AuditLog.created_at))]


# -- proposals ----------------------------------------------------------------
@pytest.mark.parametrize(
    "category,action,risk",
    [
        ("config_error", "rollback_config", "medium"),
        ("db_failure", "failover_database", "high"),
        ("redis_outage", "failover_cache", "low"),
        ("dependency_timeout", "restart_service", "medium"),
    ],
)
def test_proposal_has_action_rationale_risk_and_real_evidence(client, db, category, action, risk):
    inv_id, evidence_ids = seed(db, category=category)
    r = propose(client, inv_id)
    assert r.status_code == 201
    (p,) = r.json()
    assert (p["action_type"], p["risk"], p["target"], p["status"]) == (action, risk, "payments", "proposed")
    assert "confidence 0.90" in p["rationale"]
    assert p["evidence_ids"] == evidence_ids
    assert {str(e.id) for e in db.scalars(select(Evidence))} >= set(p["evidence_ids"])
    assert "proposal.created" in events(db)


def test_proposing_twice_does_not_duplicate(client, db):
    inv_id, _ = seed(db)
    first = propose(client, inv_id).json()
    assert propose(client, inv_id).json() == first
    assert len(db.scalars(select(ActionProposal)).all()) == 1


@pytest.mark.parametrize(
    "kw",
    [
        {"category": "something_new"},  # no catalog action
        {"confidence": 0.4},  # not identified with confidence
        {"service": "mainframe"},  # outside the sandbox
        {"stored_evidence": False},  # cited evidence does not exist
    ],
)
def test_no_proposal_when_unsupported_unsafe_or_unbacked(client, db, kw):
    inv_id, _ = seed(db, **kw)
    assert propose(client, inv_id).json() == []


def test_insufficient_evidence_and_unknown_investigation(client, db):
    inv_id, _ = seed(db, identified=False)
    assert propose(client, inv_id).status_code == 409
    assert propose(client, uuid.uuid4()).status_code == 404
    assert client.get(f"/investigations/{uuid.uuid4()}/proposals").status_code == 404


def test_list_and_get_proposal(client, db):
    p = proposal(client, db)
    assert client.get(f"/investigations/{p['investigation_id']}/proposals").json() == [p]
    assert client.get(f"/proposals/{p['id']}").json() == p
    assert client.get(f"/proposals/{uuid.uuid4()}").status_code == 404


# -- approval / rejection ---------------------------------------------------------
def test_approval_is_persisted_and_audited(client, db):
    p = proposal(client, db)
    r = decide(client, p["id"], "approve", actor="alice", comment="DB failover pre-checked")
    assert r.status_code == 200
    body = r.json()
    assert (body["status"], body["decided_by"]) == ("approved", "alice") and body["decided_at"]
    entry = db.scalars(select(AuditLog).where(AuditLog.event == "proposal.approved")).one()
    assert entry.actor == "alice" and entry.details["comment"] == "DB failover pre-checked"
    assert entry.details["action"] == "failover_database"


def test_rejection_is_persisted_and_audited(client, db):
    p = proposal(client, db)
    r = decide(client, p["id"], "reject", actor="bob", comment="not now")
    assert (r.json()["status"], r.json()["decided_by"]) == ("rejected", "bob")
    assert events(db)[-1] == "proposal.rejected"


def test_high_risk_approval_requires_a_comment(client, db):
    p = proposal(client, db)  # failover_database = high
    assert decide(client, p["id"], "approve", comment="  ").status_code == 422
    assert client.get(f"/proposals/{p['id']}").json()["status"] == "proposed"
    low = proposal(client, db, category="redis_outage")
    assert decide(client, low["id"], "approve", comment="").status_code == 200


def test_decision_can_only_be_made_once(client, db):
    p = proposal(client, db)
    assert decide(client, p["id"], "approve").status_code == 200
    assert decide(client, p["id"], "approve").status_code == 409
    assert decide(client, p["id"], "reject").status_code == 409
    assert client.get(f"/proposals/{p['id']}").json()["status"] == "approved"


def test_actor_in_request_body_is_ignored_identity_comes_from_the_token(client, db):
    p = proposal(client, db, category="redis_outage")  # low risk: no comment needed
    r = client.post(f"/proposals/{p['id']}/approve", json={"actor": "mallory", "comment": ""}, headers=auth("bob"))
    assert r.json()["decided_by"] == "bob"
    assert db.scalars(select(AuditLog).where(AuditLog.event == "proposal.approved")).one().actor == "bob"


@pytest.mark.parametrize("verb", ["approve", "reject", "execute"])
def test_unknown_proposal_is_404(client, executor, verb):
    assert client.post(f"/proposals/{uuid.uuid4()}/{verb}", json={}).status_code == 404


# -- execution safeguards -----------------------------------------------------------------
def test_unapproved_action_is_never_executed_and_attempt_is_audited(client, db, executor):
    p = proposal(client, db)
    assert run(client, p["id"]).status_code == 409
    assert executor.calls == []
    assert client.get(f"/proposals/{p['id']}").json()["status"] == "proposed"
    blocked = db.scalars(select(AuditLog).where(AuditLog.event == "action.blocked")).one()
    assert "not approved" in blocked.details["reason"]


def test_rejected_action_is_never_executed(client, db, executor):
    p = proposal(client, db)
    decide(client, p["id"], "reject")
    assert run(client, p["id"]).status_code == 409
    assert executor.calls == []


def test_approved_action_executes_exactly_once(client, db, executor):
    p = proposal(client, db)
    decide(client, p["id"], "approve")
    r = run(client, p["id"], actor="carol")
    assert r.status_code == 200
    assert (r.json()["status"], r.json()["result"]) == ("executed", "done") and r.json()["executed_at"]
    assert executor.calls == [("failover_database", "payments")]
    assert run(client, p["id"]).status_code == 409  # no second run
    assert executor.calls == [("failover_database", "payments")]
    assert events(db) == [
        "proposal.created",
        "proposal.approved",
        "action.executing",
        "action.executed",
        "verification.started",
        "action.blocked",
    ]


@pytest.mark.parametrize(
    "result", [ExecutionResult(False, "sandbox said no"), RuntimeError("boom")], ids=["failed-result", "exception"]
)
def test_executor_failure_is_recorded_not_raised(client, db, executor, result):
    executor.result = result
    p = proposal(client, db)
    decide(client, p["id"], "approve")
    r = run(client, p["id"])
    assert r.status_code == 200 and r.json()["status"] == "failed"
    assert "sandbox said no" in r.json()["result"] or "executor error: RuntimeError" in r.json()["result"]
    assert "action.failed" in events(db)
    assert run(client, p["id"]).status_code == 409  # a failed action is not silently retried


@pytest.mark.parametrize(
    "field,value",
    [("action_type", "drop_database"), ("target", "mainframe"), ("target", "../etc/passwd"), ("risk", Severity.low)],
)
def test_tampered_approved_action_is_refused_at_execution(client, db, executor, field, value):
    p = proposal(client, db)
    decide(client, p["id"], "approve")
    db.execute(update(ActionProposal).where(ActionProposal.id == uuid.UUID(p["id"])).values(**{field: value}))  # below the ORM
    db.commit()

    assert run(client, p["id"]).status_code == 422
    assert executor.calls == []
    db.expire_all()
    assert db.get(ActionProposal, uuid.UUID(p["id"])).status is ActionStatus.failed
    assert "action.blocked" in events(db)


def test_tampered_proposal_cannot_be_approved(client, db, executor):
    p = proposal(client, db)
    # tampering below the application (the ORM now refuses this edit; see test_security.py)
    db.execute(update(ActionProposal).where(ActionProposal.id == uuid.UUID(p["id"])).values(action_type="drop_database"))
    db.commit()
    assert decide(client, p["id"], "approve").status_code == 422
    assert client.get(f"/proposals/{p['id']}").json()["status"] == "proposed"


def test_claim_is_atomic_second_claimant_loses(client, db):
    p = proposal(client, db)
    row = db.get(ActionProposal, uuid.UUID(p["id"]))
    assert _claim(db, row, ActionStatus.proposed, ActionStatus.approved) is True
    assert _claim(db, row, ActionStatus.proposed, ActionStatus.approved) is False
