"""Phase B: durable investigation runs. Uses a file-backed SQLite database (real concurrent connections, and a state
that survives dropping every engine) rather than the shared in-memory one. SQLite stands in for PostgreSQL here:
the compare-and-set and partial-unique-index semantics under test are the same ones PostgreSQL enforces."""

import os
import threading
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app import worker
from app.agent import runs
from app.agent.llm import LLMError, StubLLM
from app.api.investigations import get_investigation_llm, get_telemetry_source
from app.config import get_settings
from app.db import Base, get_session
from app.main import create_app
from app.models import (
    ActionProposal,
    ActionStatus,
    AuditLog,
    Evidence,
    Incident,
    IncidentStatus,
    Investigation,
    InvestigationStatus,
    Severity,
)
from app.recovery.service import recover_stuck_actions
from tests.conftest import auth
from tests.test_agent import db_failure_source
from tests.test_investigations_api import incident as make_incident

POLICY = runs.RunPolicy(lease_s=60, max_attempts=3, retry_backoff_s=0)
NOW = datetime.now(UTC)


PG = os.environ.get("OPSPILOT_TEST_RUNS_URL")  # optional: a disposable PostgreSQL database; its tables are recreated


def make_engine(path):
    if PG:
        engine = create_engine(PG)
        Base.metadata.drop_all(engine)
    else:
        engine = create_engine(f"sqlite:///{path}", connect_args={"timeout": 30, "check_same_thread": False})
    Base.metadata.create_all(engine)
    return engine


@pytest.fixture
def dbfile(tmp_path):
    return tmp_path / "ops.db"


@pytest.fixture
def maker(dbfile):
    engine = make_engine(dbfile)
    yield sessionmaker(engine, expire_on_commit=False)
    engine.dispose()


def new_incident(maker, service="payments"):
    with maker() as s:
        inc = Incident(title="payments failing", service=service, severity=Severity.high)
        s.add(inc)
        s.commit()
        return inc.id


def pending_run(maker, key=None, incident_id=None):
    incident_id = incident_id or new_incident(maker)
    with maker() as s:
        inv, _ = runs.enqueue(s, s.get(Incident, incident_id), key)
        s.commit()
        return inv.id


def get(maker, inv_id):
    with maker() as s:
        return s.get(Investigation, inv_id)


def events(maker, inv_id):
    with maker() as s:
        return [e for (e,) in s.execute(select(AuditLog.event).where(AuditLog.entity_id == inv_id).order_by(AuditLog.created_at))]


class FlakyLLM(StubLLM):
    def __init__(self, failures, exc=LLMError("model unreachable")):
        self.failures, self.exc = failures, exc

    def hypothesize(self, incident, evidence):
        if self.failures > 0:
            self.failures -= 1
            raise self.exc
        return super().hypothesize(incident, evidence)


def run(maker, inv_id, worker_id="w1", llm=None, policy=POLICY):
    return runs.execute(maker, inv_id, worker_id, db_failure_source(), llm or StubLLM(), policy)


# ---- idempotency and the per-incident run guard --------------------------------------------------------------------
def test_same_idempotency_key_returns_the_original_run(maker):
    iid = new_incident(maker)
    first = pending_run(maker, "key-1", iid)
    with maker() as s:
        again, created = runs.enqueue(s, s.get(Incident, iid), "key-1")
    assert (again.id, created) == (first, False)


def test_idempotency_keys_are_per_incident(maker):
    assert pending_run(maker, "same") != pending_run(maker, "same")


def test_replayed_key_after_completion_returns_the_finished_run_without_rerunning(maker):
    iid = new_incident(maker)
    inv_id = pending_run(maker, "k", iid)
    with maker() as s:
        runs.claim(s, "w1", POLICY)
    assert run(maker, inv_id) == "completed"
    with maker() as s:
        again, created = runs.enqueue(s, s.get(Incident, iid), "k")
    assert (again.id, created, again.status) == (inv_id, False, InvestigationStatus.completed)
    with maker() as s:
        assert s.scalar(select(func.count()).select_from(Investigation)) == 1


def test_an_incident_cannot_have_two_unfinished_runs(maker):
    iid = new_incident(maker)
    first = pending_run(maker, None, iid)
    with maker() as s, pytest.raises(runs.ActiveRun) as e:
        runs.enqueue(s, s.get(Incident, iid), None)
    assert e.value.investigation.id == first


def test_the_database_itself_rejects_a_second_active_run(maker):
    iid = new_incident(maker)
    pending_run(maker, None, iid)
    with maker() as s:
        s.add(Investigation(incident_id=iid, status=InvestigationStatus.running))
        with pytest.raises(IntegrityError):
            s.commit()


def test_finished_runs_do_not_block_a_new_one(maker):
    iid = new_incident(maker)
    inv_id = pending_run(maker, None, iid)
    with maker() as s:
        runs.claim(s, "w1", POLICY)
    run(maker, inv_id)
    assert pending_run(maker, None, iid) != inv_id


def test_concurrent_enqueues_create_exactly_one_run(maker):
    iid = new_incident(maker)
    results, barrier = [], threading.Barrier(8)

    def go():
        with maker() as s:
            barrier.wait()
            try:
                _, created = runs.enqueue(s, s.get(Incident, iid), None)
                s.commit()
                results.append("created" if created else "replay")
            except runs.ActiveRun:
                results.append("conflict")

    threads = [threading.Thread(target=go) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results.count("created") == 1 and results.count("created") + results.count("conflict") == 8
    with maker() as s:
        assert s.scalar(select(func.count()).select_from(Investigation)) == 1


def test_concurrent_claims_have_exactly_one_winner(maker):
    inv_id = pending_run(maker)
    wins, barrier = [], threading.Barrier(8)

    def go(n):
        with maker() as s:
            barrier.wait()
            if runs.claim(s, f"w{n}", POLICY):
                wins.append(n)

    threads = [threading.Thread(target=go, args=(n,)) for n in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    inv = get(maker, inv_id)
    assert len(wins) == 1 and inv.claimed_by == f"w{wins[0]}" and inv.attempts == 1
    assert inv.status is InvestigationStatus.running


# ---- crashes, leases, recovery -------------------------------------------------------------------------------------
def test_a_crashed_worker_is_recovered_and_the_run_finishes_elsewhere(maker):
    inv_id = pending_run(maker)
    with maker() as s:
        runs.claim(s, "dead-worker", POLICY, now=NOW)  # ...and then the process dies: no execute, no heartbeat
    with maker() as s:
        assert runs.recover_stale(s, POLICY, now=NOW + timedelta(seconds=30)) == 0  # lease still valid
    assert get(maker, inv_id).claimed_by == "dead-worker"
    with maker() as s:
        assert runs.recover_stale(s, POLICY, now=NOW + timedelta(seconds=61)) == 1
    assert get(maker, inv_id).status is InvestigationStatus.pending
    with maker() as s:
        assert runs.claim(s, "w2", POLICY).id == inv_id
    assert run(maker, inv_id, "w2") == "completed"
    inv = get(maker, inv_id)
    assert inv.status is InvestigationStatus.completed and inv.attempts == 2 and inv.claimed_by is None
    assert "investigation.requeued" in events(maker, inv_id)


def test_a_run_that_keeps_killing_its_workers_is_abandoned_not_looped_forever(maker):
    inv_id = pending_run(maker)
    for n in range(POLICY.max_attempts):
        with maker() as s:
            assert runs.claim(s, f"w{n}", POLICY, now=NOW)
        with maker() as s:
            runs.recover_stale(s, POLICY, now=NOW + timedelta(hours=1))
    inv = get(maker, inv_id)
    assert inv.status is InvestigationStatus.failed and "Abandoned" in inv.summary and inv.attempts == 3
    assert events(maker, inv_id)[-1] == "investigation.abandoned"
    with maker() as s:
        assert runs.claim(s, "w9", POLICY) is None


def test_recovery_is_safe_to_repeat_and_ignores_healthy_runs(maker):
    inv_id = pending_run(maker)
    with maker() as s:
        runs.claim(s, "w1", POLICY, now=NOW)
    with maker() as s:
        assert runs.recover_stale(s, POLICY, now=NOW + timedelta(hours=1)) == 1
        assert runs.recover_stale(s, POLICY, now=NOW + timedelta(hours=1)) == 0
    healthy = pending_run(maker)
    with maker() as s:
        runs.claim(s, "w2", POLICY, inv_id=healthy)
        assert runs.recover_stale(s, POLICY) == 0
    assert get(maker, healthy).status is InvestigationStatus.running and inv_id != healthy


def test_a_zombie_worker_cannot_overwrite_the_run_that_replaced_it(maker):
    inv_id = pending_run(maker)
    with maker() as s:
        runs.claim(s, "zombie", POLICY, now=NOW)
    with maker() as s:
        runs.recover_stale(s, POLICY, now=NOW + timedelta(hours=1))
        runs.claim(s, "w2", POLICY)
    assert run(maker, inv_id, "zombie") == "lost"  # woke up late: its result is discarded
    with maker() as s:
        assert s.scalar(select(func.count()).select_from(Evidence)) == 0
    assert run(maker, inv_id, "w2") == "completed"
    with maker() as s:
        assert s.scalar(select(func.count()).select_from(Evidence)) >= 3
        assert s.scalars(select(AuditLog.event).where(AuditLog.event == "investigation.completed")).all() == ["investigation.completed"]


def test_heartbeat_extends_only_the_owners_lease(maker):
    inv_id = pending_run(maker)
    with maker() as s:
        runs.claim(s, "w1", POLICY, now=NOW)
    with maker() as s:
        assert runs.renew_lease(s, inv_id, "w1", POLICY, now=NOW + timedelta(seconds=50))
        assert not runs.renew_lease(s, inv_id, "intruder", POLICY, now=NOW + timedelta(seconds=50))
    with maker() as s:
        assert runs.recover_stale(s, POLICY, now=NOW + timedelta(seconds=100)) == 0  # renewed at +50, valid to +110


@pytest.mark.skipif(PG is not None, reason="restarts the SQLite file engine")
def test_state_survives_a_restart(dbfile):
    engine = make_engine(dbfile)
    m1 = sessionmaker(engine, expire_on_commit=False)
    inv_id = pending_run(m1)
    with m1() as s:
        runs.claim(s, "old-process", POLICY, now=NOW - timedelta(hours=1))  # died mid-run an hour ago
    engine.dispose()  # the whole application goes away

    engine2 = create_engine(f"sqlite:///{dbfile}", connect_args={"timeout": 30})
    m2 = sessionmaker(engine2, expire_on_commit=False)
    settings = get_settings().model_copy(update={"investigation_retry_backoff_s": 0})
    assert worker.run_once(m2, db_failure_source(), StubLLM, "new-process", settings) is True
    inv = get(m2, inv_id)
    assert inv.status is InvestigationStatus.completed and inv.attempts == 2
    engine2.dispose()


# ---- retries and failures ------------------------------------------------------------------------------------------
def test_transient_llm_failure_is_retried_and_then_succeeds(maker):
    inv_id = pending_run(maker)
    llm = FlakyLLM(failures=1)
    with maker() as s:
        runs.claim(s, "w1", POLICY)
    assert run(maker, inv_id, llm=llm) == "retry"
    inv = get(maker, inv_id)
    assert (inv.status, inv.attempts, inv.error) == (InvestigationStatus.pending, 1, "LLM failure: model unreachable")
    with maker() as s:
        assert runs.claim(s, "w1", POLICY).attempts == 2
    assert run(maker, inv_id, llm=llm) == "completed"
    assert get(maker, inv_id).error is None
    assert events(maker, inv_id).count("investigation.started") == 2
    assert "investigation.retry_scheduled" in events(maker, inv_id)


def test_retries_wait_for_the_backoff(maker):
    inv_id = pending_run(maker)
    policy = runs.RunPolicy(lease_s=60, max_attempts=3, retry_backoff_s=30)
    with maker() as s:
        runs.claim(s, "w1", policy)
    assert run(maker, inv_id, llm=FlakyLLM(1), policy=policy) == "retry"
    with maker() as s:
        assert runs.claim(s, "w1", policy) is None  # not yet
        assert runs.claim(s, "w1", policy, now=datetime.now(UTC) + timedelta(seconds=31)).id == inv_id


def test_failure_after_the_last_attempt_is_recorded_not_retried(maker):
    inv_id = pending_run(maker)
    llm = FlakyLLM(failures=99)
    outcomes = []
    for _ in range(POLICY.max_attempts):
        with maker() as s:
            assert runs.claim(s, "w1", POLICY)
        outcomes.append(run(maker, inv_id, llm=llm))
    assert outcomes == ["retry", "retry", "failed"]
    inv = get(maker, inv_id)
    assert inv.status is InvestigationStatus.failed and inv.summary == "LLM failure: model unreachable"
    assert events(maker, inv_id)[-1] == "investigation.failed"
    with maker() as s:
        assert runs.claim(s, "w1", POLICY) is None


def test_an_unexpected_workflow_crash_becomes_a_retry_not_a_dead_worker(maker):
    inv_id = pending_run(maker)
    with maker() as s:
        runs.claim(s, "w1", POLICY)
    assert run(maker, inv_id, llm=FlakyLLM(1, exc=RuntimeError("boom"))) == "retry"
    assert get(maker, inv_id).error == "worker error: RuntimeError"  # class name only: no message leaks into the record


# ---- worker loop ---------------------------------------------------------------------------------------------------
def test_worker_runs_pending_work_and_idles_when_there_is_none(maker):
    settings = get_settings()
    assert worker.run_once(maker, db_failure_source(), StubLLM, "w1", settings) is False
    inv_id = pending_run(maker)
    assert worker.run_once(maker, db_failure_source(), StubLLM, "w1", settings) is True
    inv = get(maker, inv_id)
    assert inv.status is InvestigationStatus.completed
    with maker() as s:
        assert s.get(Incident, inv.incident_id).status is IncidentStatus.investigating
    assert worker.run_once(maker, db_failure_source(), StubLLM, "w1", settings) is False


def test_worker_leaves_work_queued_when_the_llm_is_unavailable(maker):
    def unavailable():
        raise LLMError("no key")

    inv_id = pending_run(maker)
    assert worker.run_once(maker, db_failure_source(), unavailable, "w1", get_settings()) is False
    inv = get(maker, inv_id)
    assert inv.status is InvestigationStatus.pending and inv.attempts == 0


# ---- stuck recovery actions ----------------------------------------------------------------------------------------
def test_actions_left_executing_by_a_crash_are_closed_as_interrupted_never_rerun(maker):
    inv_id = pending_run(maker)
    old, fresh = NOW - timedelta(hours=1), NOW
    with maker() as s:
        def mk(since):
            return ActionProposal(
                investigation_id=inv_id, action_type="failover_database", target="payments", rationale="r",
                risk=Severity.high, status=ActionStatus.executing, executing_since=since)

        stuck, active = mk(old), mk(fresh)
        s.add_all([stuck, active])
        s.commit()
        stuck_id, active_id = stuck.id, active.id
    with maker() as s:
        assert recover_stuck_actions(s, max_age_s=300, now=NOW) == 1
    with maker() as s:
        a, b = s.get(ActionProposal, stuck_id), s.get(ActionProposal, active_id)
        assert a.status is ActionStatus.failed and "unknown" in a.result
        assert b.status is ActionStatus.executing
        assert s.scalar(select(AuditLog.event).where(AuditLog.entity_id == stuck_id)) == "action.interrupted"
    with maker() as s:
        assert recover_stuck_actions(s, max_age_s=300, now=NOW) == 0


# ---- API -----------------------------------------------------------------------------------------------------------
@pytest.fixture
def api(maker):
    def override():
        with maker() as session:
            try:
                yield session
                session.commit()
            except Exception:
                session.rollback()
                raise

    app = create_app()
    app.dependency_overrides[get_session] = override
    app.dependency_overrides[get_telemetry_source] = db_failure_source
    app.dependency_overrides[get_investigation_llm] = StubLLM
    return TestClient(app, headers=auth("olivia"))


def test_api_repeated_key_runs_once_and_replays(api):
    iid = make_incident(api)
    first = api.post(f"/incidents/{iid}/investigations", headers={"Idempotency-Key": "abc-123"})
    again = api.post(f"/incidents/{iid}/investigations", headers={"Idempotency-Key": "abc-123"})
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.headers["Idempotent-Replay"] == "true" and again.json()["id"] == first.json()["id"]
    assert len(api.get(f"/incidents/{iid}/investigations").json()) == 1


def test_api_rejects_a_malformed_idempotency_key(api):
    iid = make_incident(api)
    assert api.post(f"/incidents/{iid}/investigations", headers={"Idempotency-Key": "bad key!"}).status_code == 422


def test_api_answers_409_while_a_run_is_unfinished(api, maker):
    iid = uuid.UUID(make_incident(api))
    with maker() as s:
        busy = Investigation(incident_id=iid, status=InvestigationStatus.running, claimed_by="other",
                             lease_expires_at=datetime.now(UTC) + timedelta(minutes=5))
        s.add(busy)
        s.commit()
        busy_id = str(busy.id)
    r = api.post(f"/incidents/{iid}/investigations")
    assert r.status_code == 409 and busy_id in r.json()["detail"]


def test_api_recovers_a_dead_run_so_the_incident_is_not_blocked_forever(api, maker):
    iid = uuid.UUID(make_incident(api))
    with maker() as s:
        s.add(Investigation(incident_id=iid, status=InvestigationStatus.running, claimed_by="dead",
                            lease_expires_at=datetime.now(UTC) - timedelta(minutes=5), attempts=1))
        s.commit()
    r = api.post(f"/incidents/{iid}/investigations")
    assert r.status_code == 200 and r.json()["status"] == "completed"  # recovered, then finished by this request
    (inv,) = api.get(f"/incidents/{iid}/investigations").json()
    assert inv["status"] == "completed"


def test_api_worker_mode_answers_202_then_the_worker_finishes_it(api, maker, monkeypatch):
    monkeypatch.setenv("OPSPILOT_INVESTIGATION_EXECUTION", "worker")
    get_settings.cache_clear()
    iid = make_incident(api)
    r = api.post(f"/incidents/{iid}/investigations?wait_s=0")
    assert r.status_code == 202 and r.json()["status"] == "pending" and r.json()["root_causes"] == []
    assert api.post(f"/incidents/{iid}/investigations?wait_s=0").status_code == 409  # still unfinished
    assert worker.run_once(maker, db_failure_source(), StubLLM, "w1", get_settings()) is True
    (inv,) = api.get(f"/incidents/{iid}/investigations").json()
    assert inv["status"] == "completed" and inv["root_causes"][0]["category"] == "db_failure"


def test_api_worker_mode_returns_the_result_when_a_worker_is_quick_enough(api, maker, monkeypatch):
    monkeypatch.setenv("OPSPILOT_INVESTIGATION_EXECUTION", "worker")
    get_settings.cache_clear()
    iid = make_incident(api)
    stop = threading.Event()

    def background_worker():
        while not stop.is_set():
            worker.run_once(maker, db_failure_source(), StubLLM, "bg", get_settings())
            stop.wait(0.05)

    t = threading.Thread(target=background_worker)
    t.start()
    try:
        r = api.post(f"/incidents/{iid}/investigations?wait_s=20")
    finally:
        stop.set()
        t.join()
    assert r.status_code == 201 and r.json()["status"] == "completed"
