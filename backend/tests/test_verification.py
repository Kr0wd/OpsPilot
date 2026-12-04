"""Phase E: post-action verification. Deterministic and offline: fixture telemetry, an injected clock (`now`), a fake
executor. Nothing here says how a real system behaves; it proves what OpsPilot concludes from the telemetry it is
given, and that it never concludes recovery from the executor's say-so."""

import itertools
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.api.recovery import get_executor, get_verification_source
from app.models import (
    ActionProposal,
    ActionStatus,
    ActionVerification,
    AuditLog,
    Incident,
    Investigation,
    InvestigationOutcome,
    InvestigationStatus,
    Severity,
    VerificationOutcome,
    VerificationStatus,
)
from app.recovery import service
from app.recovery.catalog import ACTIONS
from app.recovery.executor import ExecutionResult
from app.recovery.verification import Verifier, VerifyPolicy, poll, poll_due
from app.telemetry.base import LogEntry, Span, TelemetryUnavailable, Trace
from app.telemetry.fixture import FixtureTelemetrySource
from tests.conftest import auth

ALLOWED = frozenset({"gateway", "orders", "payments"})
POLICY = VerifyPolicy(baseline_s=300, poll_interval_s=10, deadline_s=120, min_requests=3, error_rate_max=0.0,
                      required_healthy_polls=2, stale_after_s=600, window_s=600)
CHAIN = ("gateway", "orders", "payments")
_ids = itertools.count(1)


class FakeExecutor:
    def __init__(self, ok=True):
        self.calls, self.ok = [], ok

    def execute(self, action_type, target):
        self.calls.append((action_type, target))
        return ExecutionResult(self.ok, "done" if self.ok else "boom")


def request(ts, failing=(), tag=None):
    """One checkout going gateway -> orders -> payments; spans in `failing` services carry an error."""
    n = next(_ids)
    spans = [Span(span_id=f"s{n}-{svc}", service=svc, operation="op", start=ts + timedelta(milliseconds=i), duration_ms=1,
                  error=svc in failing, incident_id=tag if svc in failing else None) for i, svc in enumerate(CHAIN)]
    return Trace(trace_id=f"{n:032x}", spans=spans)


def add(src, *traces, logs=()):
    src._traces.extend(traces)
    src._logs.extend(logs)


def burst(src, start, n, failing=(), tag=None, step=0.5):
    for i in range(n):
        add(src, request(start + timedelta(seconds=i * step), failing, tag))


def setup(db, source, action_type="failover_database", target="payments", executor=None, policy=POLICY, ref=None):
    incident = Incident(title="t", service="gateway", severity=Severity.high, telemetry_ref=ref)
    inv = Investigation(incident=incident, status=InvestigationStatus.completed, completed_at=datetime.now(UTC),
                        outcome=InvestigationOutcome.root_cause_identified)
    action = ActionProposal(investigation=inv, action_type=action_type, target=target, rationale="r",
                            risk=ACTIONS[action_type].risk, status=ActionStatus.approved, evidence_ids=[])
    db.add_all([incident, inv, action])
    db.commit()
    return action, executor or FakeExecutor(), Verifier(source, policy)


def run_action(db, source, **kw):
    """Execute through the real service path; returns (action, executor, verification)."""
    action, ex, verifier = setup(db, source, **kw)
    # pre-action history: the failure the action is meant to fix, inside the baseline window
    burst(source, datetime.now(UTC) - timedelta(seconds=60), 4, failing=CHAIN)
    service.execute(db, action.id, "carol", ex, ALLOWED, verifier)
    v = db.scalar(select(ActionVerification).where(ActionVerification.action_id == action.id))
    return action, ex, v


def started(v):
    return v.started_at if v.started_at.tzinfo else v.started_at.replace(tzinfo=UTC)


def events(db, action):
    rows = db.scalars(select(AuditLog).where(AuditLog.entity_id == action.id).order_by(AuditLog.created_at))
    return [a.event for a in rows]


def tweak(**over):
    return VerifyPolicy(**{**POLICY.__dict__, **over})


# ---- success, and what the executor's say-so is worth ---------------------------------------------------------------
def test_recovery_is_confirmed_only_by_consecutive_healthy_checks(db):
    src = FixtureTelemetrySource()
    action, ex, v = run_action(db, src)
    t0 = started(v)
    assert v.status is VerificationStatus.running and v.outcome is None  # executor said "done"; nothing is proven yet
    assert v.baseline["available"] and v.baseline["services"]["payments"]["error_rate"] == 1.0
    assert sorted(v.scope_services) == ["gateway", "orders", "payments"]

    burst(src, t0 + timedelta(seconds=1), 4)
    poll(db, action.id, src, ALLOWED, now=t0 + timedelta(seconds=11))
    assert (v.status, v.healthy_streak) == (VerificationStatus.running, 1)
    burst(src, t0 + timedelta(seconds=12), 4)
    poll(db, action.id, src, ALLOWED, now=t0 + timedelta(seconds=21))
    assert (v.status, v.outcome) == (VerificationStatus.completed, VerificationOutcome.recovered)
    assert [a["verdict"] for a in v.attempts] == ["healthy", "healthy"] and v.next_step is None
    assert events(db, action) == ["action.executing", "action.executed", "verification.started",
                                  "verification.attempt", "verification.attempt", "verification.completed"]


def test_an_executor_success_with_no_telemetry_is_inconclusive_never_recovered(db):
    src = FixtureTelemetrySource()
    action, ex, v = run_action(db, src)
    t0 = started(v)
    poll(db, action.id, src, ALLOWED, now=t0 + timedelta(seconds=11))
    assert v.status is VerificationStatus.running
    poll(db, action.id, src, ALLOWED, now=t0 + timedelta(seconds=125))
    assert v.outcome is VerificationOutcome.inconclusive and "no sufficient post-action telemetry" in v.reason
    assert v.next_step["kind"] == "recheck" and ex.calls == [("failover_database", "payments")]


# ---- failure modes ---------------------------------------------------------------------------------------------------
def test_an_ineffective_action_is_unresolved_and_proposes_a_next_step_without_running_it(db):
    src = FixtureTelemetrySource()
    action, ex, v = run_action(db, src)
    t0 = started(v)
    burst(src, t0 + timedelta(seconds=1), 5, failing=CHAIN)
    poll(db, action.id, src, ALLOWED, now=t0 + timedelta(seconds=125))
    assert v.outcome is VerificationOutcome.unresolved and "persists" in v.reason
    assert v.next_step["kind"] == "proposal" and v.next_step["action"] == "restart_service"
    nxt = db.get(ActionProposal, uuid.UUID(v.next_step["proposal_id"]))
    assert (nxt.status, nxt.action_type, nxt.target) == (ActionStatus.proposed, "restart_service", "payments")
    assert ex.calls == [("failover_database", "payments")]  # the consequential action is not run automatically
    created = db.scalars(select(AuditLog).where(AuditLog.entity_id == nxt.id)).all()
    assert [a.event for a in created] == ["proposal.created"] and created[0].details["trigger"] == "verification"


def test_the_last_catalog_action_escalates_instead_of_proposing(db):
    src = FixtureTelemetrySource()
    action, ex, v = run_action(db, src, action_type="restart_service")
    t0 = started(v)
    burst(src, t0 + timedelta(seconds=1), 5, failing=CHAIN)
    poll(db, action.id, src, ALLOWED, now=t0 + timedelta(seconds=125))
    assert v.outcome is VerificationOutcome.unresolved and v.next_step["kind"] == "escalate"
    assert len(db.scalars(select(ActionProposal)).all()) == 1


def test_partial_recovery_when_only_some_services_recover(db):
    src = FixtureTelemetrySource()
    action, ex, v = run_action(db, src)
    t0 = started(v)
    burst(src, t0 + timedelta(seconds=1), 5, failing=("gateway", "orders"))  # payments fine, its callers still fail
    poll(db, action.id, src, ALLOWED, now=t0 + timedelta(seconds=125))
    assert v.outcome is VerificationOutcome.partially_recovered and "some services recovered" in v.reason
    assert v.next_step["kind"] == "reinvestigate"  # the target is fine; the remaining services need a new look


def test_partial_recovery_when_the_error_rate_fell_but_is_still_too_high(db):
    src = FixtureTelemetrySource()
    action, ex, v = run_action(db, src)
    t0 = started(v)
    for i in range(10):  # 1 in 10 still fails everywhere; the baseline was 4 of 4
        add(src, request(t0 + timedelta(seconds=1 + i), CHAIN if i == 0 else ()))
    poll(db, action.id, src, ALLOWED, now=t0 + timedelta(seconds=125))
    assert v.outcome is VerificationOutcome.partially_recovered and "fell from 1 to 0.1" in v.reason


def test_a_regression_is_unresolved_even_though_it_was_healthy_for_a_while(db):
    src = FixtureTelemetrySource()
    action, ex, v = run_action(db, src, policy=tweak(required_healthy_polls=3))
    t0 = started(v)
    burst(src, t0 + timedelta(seconds=1), 4)
    poll(db, action.id, src, ALLOWED, now=t0 + timedelta(seconds=11))
    burst(src, t0 + timedelta(seconds=12), 4, failing=CHAIN)  # the fault comes back
    poll(db, action.id, src, ALLOWED, now=t0 + timedelta(seconds=125))
    assert v.regressed and v.outcome is VerificationOutcome.unresolved and "regressed" in v.reason


def test_delayed_recovery_is_still_recovery_if_health_arrives_before_the_deadline(db):
    src = FixtureTelemetrySource()
    action, ex, v = run_action(db, src, policy=tweak(window_s=10))  # each attempt judges only recent requests
    t0 = started(v)
    burst(src, t0 + timedelta(seconds=1), 4, failing=CHAIN)
    poll(db, action.id, src, ALLOWED, now=t0 + timedelta(seconds=11))
    assert v.status is VerificationStatus.running and v.attempts[0]["verdict"] == "failing"
    burst(src, t0 + timedelta(seconds=15), 4)
    poll(db, action.id, src, ALLOWED, now=t0 + timedelta(seconds=22))
    burst(src, t0 + timedelta(seconds=25), 4)
    poll(db, action.id, src, ALLOWED, now=t0 + timedelta(seconds=33))
    assert v.outcome is VerificationOutcome.recovered and len(v.attempts) == 3


def test_timeout_with_too_few_healthy_checks_is_inconclusive(db):
    src = FixtureTelemetrySource()
    action, ex, v = run_action(db, src)
    t0 = started(v)
    burst(src, t0 + timedelta(seconds=100), 4)
    poll(db, action.id, src, ALLOWED, now=t0 + timedelta(seconds=121))  # the only check is healthy, then time is up
    assert v.healthy_streak == 1 and v.outcome is VerificationOutcome.inconclusive and "1 of 2 required healthy checks" in v.reason


def test_stale_post_action_telemetry_is_never_recovery(db):
    src = FixtureTelemetrySource()
    action, ex, v = run_action(db, src, policy=tweak(deadline_s=90, stale_after_s=60))
    t0 = started(v)
    burst(src, t0 + timedelta(seconds=1), 6)  # healthy, but nothing since: traffic stopped long before the check
    poll(db, action.id, src, ALLOWED, now=t0 + timedelta(seconds=95))
    assert v.attempts[0]["verdict"] != "healthy" and v.healthy_streak == 0
    assert v.outcome is VerificationOutcome.inconclusive and "stale" in v.reason


def test_conflicting_telemetry_blocks_a_recovery_claim(db):
    src = FixtureTelemetrySource()
    action, ex, v = run_action(db, src)
    t0 = started(v)
    burst(src, t0 + timedelta(seconds=100), 4)
    twin = request(t0 + timedelta(seconds=101))
    clash = twin.model_copy(update={"spans": [*twin.spans, twin.spans[0].model_copy(update={"error": True})]})
    add(src, clash)  # the same span reported twice with different content
    poll(db, action.id, src, ALLOWED, now=t0 + timedelta(seconds=121))
    assert v.attempts[0]["verdict"] == "conflicting" and v.healthy_streak == 0
    assert v.outcome is VerificationOutcome.inconclusive and "conflicts" in v.reason


def test_a_telemetry_outage_during_verification_is_a_gap_not_health(db):
    class Down(FixtureTelemetrySource):
        down = False

        def query_traces(self, *a, **k):
            if self.down:
                raise TelemetryUnavailable("tempo", "unreachable")
            return super().query_traces(*a, **k)

        query_logs = query_traces

    src = Down()
    action, ex, v = run_action(db, src)
    src.down = True
    t0 = started(v)
    poll(db, action.id, src, ALLOWED, now=t0 + timedelta(seconds=11))
    assert "unavailable" in v.attempts[0]["services"]["payments"] and v.healthy_streak == 0
    poll(db, action.id, src, ALLOWED, now=t0 + timedelta(seconds=125))
    assert v.outcome is VerificationOutcome.inconclusive


# ---- scoping ---------------------------------------------------------------------------------------------------------
def test_another_incidents_failures_and_pre_action_requests_do_not_count(db):
    src = FixtureTelemetrySource()
    action, ex, v = run_action(db, src, ref="inc-mine")
    t0 = started(v)
    burst(src, t0 + timedelta(seconds=1), 5)  # healthy requests of this incident's services
    burst(src, t0 + timedelta(seconds=2), 5, failing=CHAIN, tag="inc-other")  # another incident's fault, same services
    add(src, request(t0 - timedelta(seconds=5), CHAIN))  # a failure from before the action finished
    poll(db, action.id, src, ALLOWED, now=t0 + timedelta(seconds=11))
    assert v.attempts[0]["verdict"] == "healthy"
    burst(src, t0 + timedelta(seconds=12), 5)
    poll(db, action.id, src, ALLOWED, now=t0 + timedelta(seconds=21))
    assert v.outcome is VerificationOutcome.recovered


def test_problem_logs_after_the_action_keep_a_service_from_being_called_healthy(db):
    src = FixtureTelemetrySource()
    action, ex, v = run_action(db, src)
    t0 = started(v)
    burst(src, t0 + timedelta(seconds=1), 4)  # requests succeed...
    add(src, logs=[LogEntry(timestamp=t0 + timedelta(seconds=2), service="payments", level="WARNING",
                            message="cache unavailable, degraded")])  # ...but the service still reports a problem
    poll(db, action.id, src, ALLOWED, now=t0 + timedelta(seconds=11))
    assert v.attempts[0]["services"]["payments"]["verdict"] == "degraded" and v.healthy_streak == 0


# ---- scheduling, durability, audit ----------------------------------------------------------------------------------
def test_polling_before_it_is_due_or_twice_at_once_does_one_attempt(db):
    src = FixtureTelemetrySource()
    action, ex, v = run_action(db, src)
    t0 = started(v)
    burst(src, t0 + timedelta(seconds=1), 4)
    poll(db, action.id, src, ALLOWED, now=t0 + timedelta(seconds=3))  # not due yet
    assert v.attempts == []
    poll(db, action.id, src, ALLOWED, now=t0 + timedelta(seconds=11))
    poll(db, action.id, src, ALLOWED, now=t0 + timedelta(seconds=11))  # a second caller at the same moment
    assert len(v.attempts) == 1


def test_a_completed_verification_is_final_and_audited_exactly_once(db):
    src = FixtureTelemetrySource()
    action, ex, v = run_action(db, src)
    t0 = started(v)
    poll(db, action.id, src, ALLOWED, now=t0 + timedelta(seconds=125))
    before = events(db, action)
    for _ in range(3):
        poll(db, action.id, src, ALLOWED, now=t0 + timedelta(seconds=200), force=True)
    assert events(db, action) == before and before.count("verification.completed") == 1
    assert before[:3] == ["action.executing", "action.executed", "verification.started"]


def test_audit_trail_records_attempt_evidence_and_the_failure_reason(db):
    src = FixtureTelemetrySource()
    action, ex, v = run_action(db, src)
    t0 = started(v)
    burst(src, t0 + timedelta(seconds=1), 3, failing=CHAIN)
    poll(db, action.id, src, ALLOWED, now=t0 + timedelta(seconds=125))
    rows = {a.event: a for a in db.scalars(select(AuditLog).where(AuditLog.entity_id == action.id))}
    att, done = rows["verification.attempt"].details, rows["verification.completed"].details
    assert att["verdict"] == "failing" and att["services"]["payments"]["failed_traces"] and att["at"]
    assert done["outcome"] == "unresolved" and done["reason"] and done["next_step"]["kind"] == "proposal"
    assert rows["verification.started"].details["baseline"]["payments"]["errors"] == 4


def test_the_worker_tick_runs_only_due_attempts(db):
    src = FixtureTelemetrySource()
    action, ex, v = run_action(db, src)
    t0 = started(v)
    burst(src, t0 + timedelta(seconds=1), 4)
    assert poll_due(db, src, ALLOWED, now=t0 + timedelta(seconds=3)) == 0
    assert poll_due(db, src, ALLOWED, now=t0 + timedelta(seconds=11)) == 1
    assert poll_due(db, src, ALLOWED, now=t0 + timedelta(seconds=12)) == 0


def test_baseline_gap_is_recorded_when_telemetry_is_down_at_execution(db):
    class Down(FixtureTelemetrySource):
        def query_traces(self, *a, **k):
            raise TelemetryUnavailable("tempo", "unreachable")

    action, ex, verifier = setup(db, Down())
    service.execute(db, action.id, "carol", ex, ALLOWED, verifier)
    v = db.scalar(select(ActionVerification))
    assert v.baseline["available"] is False and "no baseline" in v.baseline["reason"]
    assert ex.calls  # a missing baseline never blocks an approved action


def test_a_failed_execution_or_no_verifier_starts_no_verification(db):
    src = FixtureTelemetrySource()
    action, _, verifier = setup(db, src, executor=FakeExecutor(ok=False))
    service.execute(db, action.id, "carol", FakeExecutor(ok=False), ALLOWED, verifier)
    assert db.scalars(select(ActionVerification)).all() == [] and action.status is ActionStatus.failed
    action2, ex2, _ = setup(db, src)
    service.execute(db, action2.id, "carol", ex2, ALLOWED)  # the pre-phase-E call shape still works
    assert db.scalars(select(ActionVerification)).all() == []


# ---- API -------------------------------------------------------------------------------------------------------------
def test_api_shows_verification_progress_and_poll_is_schedule_gated(client, db):
    src = FixtureTelemetrySource()
    fake = FakeExecutor()
    client.app.dependency_overrides[get_executor] = lambda: fake
    client.app.dependency_overrides[get_verification_source] = lambda: src
    action, _, _ = setup(db, src)
    r = client.post(f"/proposals/{action.id}/execute")
    assert r.status_code == 200
    ver = r.json()["verification"]
    assert ver["status"] == "running" and ver["outcome"] is None and ver["attempts"] == []
    polled = client.post(f"/proposals/{action.id}/verification/poll", headers=auth("bob"))  # operators may poll
    assert polled.status_code == 200 and polled.json()["verification"]["attempts"] == []  # not due yet: no attempt
    assert client.post(f"/proposals/{uuid.uuid4()}/verification/poll").status_code == 404
    assert client.get(f"/proposals/{action.id}").json()["verification"]["id"] == ver["id"]


def test_proposals_without_verification_keep_their_shape(client, db):
    action, _, _ = setup(db, FixtureTelemetrySource())
    assert client.get(f"/proposals/{action.id}").json()["verification"] is None
