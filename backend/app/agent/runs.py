"""Durable investigation runs. The `investigation` table is the work queue; nothing lives only in memory.

Life of a run: `enqueue` inserts a `pending` row (idempotency key and one-active-run-per-incident are database
constraints) -> `claim` moves it to `running` with a compare-and-set update and a lease -> `execute` renews the lease
while the workflow runs, then stores the result in the same transaction as a fenced check that this worker still holds
the claim -> `completed`, or back to `pending` (retry with backoff) or `failed` once attempts are exhausted.
A worker that dies stops renewing; `recover_stale` then requeues or fails its run. Every state change is a
compare-and-set, so two workers (or a zombie and its replacement) can never both own or both write a run."""

import threading
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app import observability as obs
from app.agent.graph import investigate
from app.agent.llm import LLM, LLMError
from app.agent.schemas import IncidentInfo
from app.agent.service import audit, store_result
from app.models import Incident, IncidentStatus, Investigation, InvestigationStatus
from app.telemetry.base import TelemetrySource, TimeRange

LOOKBACK = timedelta(minutes=15)  # telemetry window starts this long before the incident was opened
_ACTIVE = (InvestigationStatus.pending, InvestigationStatus.running)


@dataclass(frozen=True)
class RunPolicy:
    lease_s: float = 120.0
    max_attempts: int = 3
    retry_backoff_s: float = 5.0


class ActiveRun(Exception):
    """The incident already has a pending or running investigation."""

    def __init__(self, investigation: Investigation) -> None:
        super().__init__(str(investigation.id))
        self.investigation = investigation


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(t: datetime) -> datetime:
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def window_start_for(incident: Incident) -> datetime:
    return _aware(incident.created_at) - LOOKBACK


# ---- enqueue -------------------------------------------------------------------------------------------------------
def enqueue(session: Session, incident: Incident, key: str | None) -> tuple[Investigation, bool]:
    """Create a pending run. Returns (run, created). A repeated idempotency key returns the original run
    (created=False). Raises ActiveRun if another run for this incident is unfinished. Caller commits."""

    def existing() -> Investigation | None:
        if not key:
            return None
        return session.scalar(select(Investigation).where(
            Investigation.incident_id == incident.id, Investigation.idempotency_key == key))

    def active() -> Investigation | None:
        return session.scalar(select(Investigation).where(
            Investigation.incident_id == incident.id, Investigation.status.in_(_ACTIVE)))

    if found := existing():
        return found, False
    if found := active():
        raise ActiveRun(found)
    inv = Investigation(incident_id=incident.id, status=InvestigationStatus.pending, idempotency_key=key,
                        window_start=window_start_for(incident))
    try:
        with session.begin_nested():  # a concurrent enqueue that wins the race fails here, on the unique indexes
            session.add(inv)
            session.flush()
    except IntegrityError:
        session.expire_all()
        if found := existing():
            return found, False
        raise ActiveRun(active()) from None
    return inv, True


# ---- claim, lease --------------------------------------------------------------------------------------------------
def claim(session: Session, worker_id: str, policy: RunPolicy, *, inv_id: uuid.UUID | None = None,
          now: datetime | None = None) -> Investigation | None:
    """Atomically take one claimable pending run (a specific one if inv_id is given). Commits."""
    now = now or _now()
    query = select(Investigation.id).where(
        Investigation.status == InvestigationStatus.pending,
        or_(Investigation.available_at.is_(None), Investigation.available_at <= now),
    ).order_by(Investigation.created_at).limit(5)
    if inv_id:
        query = query.where(Investigation.id == inv_id)
    for candidate in list(session.scalars(query)):
        won = session.execute(
            update(Investigation)
            .where(Investigation.id == candidate, Investigation.status == InvestigationStatus.pending)
            .values(status=InvestigationStatus.running, claimed_by=worker_id,
                    lease_expires_at=now + timedelta(seconds=policy.lease_s), attempts=Investigation.attempts + 1)
            .execution_options(synchronize_session=False)
        ).rowcount
        session.commit()
        if won == 1:
            session.expire_all()
            return session.get(Investigation, candidate)
    return None


def _own(inv_id: uuid.UUID, worker_id: str):
    return (Investigation.id == inv_id, Investigation.status == InvestigationStatus.running,
            Investigation.claimed_by == worker_id)


def _extend(session: Session, inv_id: uuid.UUID, worker_id: str, policy: RunPolicy, now: datetime | None) -> bool:
    return session.execute(
        update(Investigation).where(*_own(inv_id, worker_id))
        .values(lease_expires_at=(now or _now()) + timedelta(seconds=policy.lease_s))
        .execution_options(synchronize_session=False)
    ).rowcount == 1


def renew_lease(session: Session, inv_id: uuid.UUID, worker_id: str, policy: RunPolicy, now: datetime | None = None) -> bool:
    """Extend the lease if this worker still owns the run. False means the run was taken away. Commits."""
    ok = _extend(session, inv_id, worker_id, policy, now)
    session.commit()
    return ok


class _Heartbeat:
    """Renews the lease from a background thread while the (blocking) workflow runs."""

    def __init__(self, maker: sessionmaker[Session], inv_id: uuid.UUID, worker_id: str, policy: RunPolicy) -> None:
        self._args = (maker, inv_id, worker_id, policy)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name=f"heartbeat-{inv_id}")

    def _run(self) -> None:
        maker, inv_id, worker_id, policy = self._args
        while not self._stop.wait(policy.lease_s / 3):
            try:
                with maker() as s:
                    if not renew_lease(s, inv_id, worker_id, policy):
                        return  # taken away: execute() notices at the fenced write
            except Exception:  # noqa: BLE001 - retried on the next beat; the lease only lapses if renewals keep failing
                obs.log.warning("lease renewal failed for investigation %s", inv_id, exc_info=True)

    def __enter__(self) -> "_Heartbeat":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        self._thread.join(timeout=5)


# ---- execute -------------------------------------------------------------------------------------------------------
def execute(maker: sessionmaker[Session], inv_id: uuid.UUID, worker_id: str, source: TelemetrySource, llm: LLM,
            policy: RunPolicy) -> str:
    """Run a claimed investigation. Returns completed, retry, failed or lost (the claim was taken away: nothing is
    written). Workflow errors never escape: they become a scheduled retry or a recorded failure."""
    with maker() as s:
        inv = s.get(Investigation, inv_id)
        if inv is None or inv.status is not InvestigationStatus.running or inv.claimed_by != worker_id:
            return "lost"
        incident = inv.incident
        info = IncidentInfo(id=incident.id, title=incident.title, description=incident.description, service=incident.service,
                            telemetry_ref=incident.telemetry_ref)
        window = TimeRange(start=_aware(inv.window_start or window_start_for(incident)), end=_now() + timedelta(minutes=1))
        attempt = inv.attempts
        incident.status = IncidentStatus.investigating
        audit(s, inv, "investigation.started", {"attempt": attempt, "worker": worker_id} if attempt > 1 else {})
        s.commit()

    started = time.perf_counter()
    result, error, retryable = None, None, True
    with _Heartbeat(maker, inv_id, worker_id, policy):
        try:
            with obs.span("investigation.run", **{"incident.id": str(info.id), "incident.service": info.service}) as sp:
                result = investigate(info, source, llm, window)
                sp.set_attribute("investigation.outcome", result.outcome.value)
                sp.set_attribute("investigation.evidence", len(result.evidence))
                sp.set_attribute("investigation.hypotheses", len(result.hypotheses))
                sp.set_attribute("investigation.gaps", len(result.gaps))
        except LLMError as e:
            error, retryable = f"LLM failure: {e}", e.retryable  # bad credentials or a rejected request will not heal
        except Exception as e:  # noqa: BLE001 - the worker must survive any workflow bug and record it
            obs.log.exception("investigation %s crashed", inv_id)
            error = f"worker error: {e.__class__.__name__}"

    with maker() as s:
        # Fence: write only if this worker still owns the run, checked inside the writing transaction.
        if not _extend(s, inv_id, worker_id, policy, None):
            s.rollback()
            obs.log.warning("investigation %s was reclaimed; discarding this worker's result", inv_id)
            return "lost"
        inv = s.get(Investigation, inv_id)
        if result is not None:
            store_result(s, inv, result, time.perf_counter() - started)
            inv.claimed_by, inv.lease_expires_at, inv.error = None, None, None
            s.commit()
            return "completed"
        return _retry_or_fail(s, inv, error or "unknown error", policy, retryable)


def _retry_or_fail(s: Session, inv: Investigation, error: str, policy: RunPolicy, retryable: bool = True) -> str:
    inv.claimed_by, inv.lease_expires_at, inv.error = None, None, error
    if retryable and inv.attempts < policy.max_attempts:
        delay = policy.retry_backoff_s * 2 ** (inv.attempts - 1)
        inv.status = InvestigationStatus.pending
        inv.available_at = _now() + timedelta(seconds=delay)
        audit(s, inv, "investigation.retry_scheduled", {"attempt": inv.attempts, "error": error, "retry_in_s": delay})
        s.commit()
        obs.record_investigation("retry", 0)
        return "retry"
    inv.status, inv.summary, inv.completed_at = InvestigationStatus.failed, error, _now()
    audit(s, inv, "investigation.failed", {"error": error, "attempts": inv.attempts})
    s.commit()
    obs.record_investigation("failed", 0)
    return "failed"


# ---- recovery ------------------------------------------------------------------------------------------------------
def recover_stale(session: Session, policy: RunPolicy, *, incident_id: uuid.UUID | None = None,
                  now: datetime | None = None) -> int:
    """Requeue (or fail, if attempts are exhausted) runs whose lease expired: their worker is presumed dead.
    Safe to call from anywhere, any number of times. Commits. Returns how many runs were recovered."""
    now = now or _now()
    expired = or_(Investigation.lease_expires_at.is_(None), Investigation.lease_expires_at < now)
    query = select(Investigation).where(Investigation.status == InvestigationStatus.running, expired)
    if incident_id:
        query = query.where(Investigation.incident_id == incident_id)
    recovered = 0
    for inv in list(session.scalars(query)):
        exhausted = inv.attempts >= policy.max_attempts
        previous = inv.claimed_by
        values = {"claimed_by": None, "lease_expires_at": None, "error": "worker stopped responding"}
        if exhausted:
            values |= {"status": InvestigationStatus.failed, "completed_at": now,
                       "summary": f"Abandoned: the worker stopped responding (after {inv.attempts} attempt(s))"}
        else:
            values |= {"status": InvestigationStatus.pending, "available_at": None}
        won = session.execute(  # compare-and-set on the claim we saw, so a heartbeat that lands first wins
            update(Investigation)
            .where(Investigation.id == inv.id, Investigation.status == InvestigationStatus.running,
                   Investigation.claimed_by == previous, expired)
            .values(**values).execution_options(synchronize_session=False)
        ).rowcount
        if won == 1:
            recovered += 1
            audit(session, inv, "investigation.abandoned" if exhausted else "investigation.requeued",
                  {"attempts": inv.attempts, "previous_worker": previous})
    session.commit()
    session.expire_all()
    return recovered
