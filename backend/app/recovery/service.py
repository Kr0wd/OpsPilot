"""Recovery lifecycle: propose -> approve|reject -> execute (approved only).

Every state change is an atomic compare-and-set on the current status, so two
concurrent callers cannot both approve, both decide, or both execute one action.
Every decision and every blocked attempt is written to the audit log."""

import uuid
from collections.abc import Collection
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app import observability as obs
from app.agent.graph import IDENTIFIED_THRESHOLD
from app.models import (
    ActionProposal,
    ActionStatus,
    AuditLog,
    Investigation,
    InvestigationOutcome,
    InvestigationStatus,
    Severity,
)
from app.recovery.catalog import ACTIONS, CATEGORY_ACTION, UnsafeAction, validate
from app.recovery.executor import ExecutionResult, Executor
from app.recovery.verification import Verifier, capture_baseline, start


class NotFound(LookupError):
    pass


class InvalidState(Exception):
    """The operation is not allowed in the proposal's current state."""


class InvalidInput(ValueError):
    pass


def _audit(session: Session, actor: str, event: str, action: ActionProposal, **details) -> None:
    obs.record_recovery_event(event)
    obs.log.info("%s action=%s target=%s actor=%s", event, action.action_type, action.target, actor)
    session.add(
        AuditLog(
            actor=actor,
            event=event,
            entity_type="action_proposal",
            entity_id=action.id,
            details={"action": action.action_type, "target": action.target, **details},
        )
    )


def _get(session: Session, action_id: uuid.UUID) -> ActionProposal:
    action = session.get(ActionProposal, action_id)
    if action is None:
        raise NotFound(f"proposal {action_id} not found")
    return action


def _claim(session: Session, action: ActionProposal, expected: ActionStatus, new: ActionStatus, **values) -> bool:
    """Atomically move expected -> new. False if another caller changed the status first."""
    claimed = session.execute(
        update(ActionProposal)
        .where(ActionProposal.id == action.id, ActionProposal.status == expected)
        .values(status=new, **values)
        .execution_options(synchronize_session=False)
    ).rowcount
    session.refresh(action)
    return claimed == 1


def _checked(action: ActionProposal, allowed: Collection[str]):
    """Re-validate a stored proposal, including that its risk was not altered."""
    spec = validate(action.action_type, action.target, allowed)
    if action.risk != spec.risk:
        raise UnsafeAction(f"stored risk {action.risk.value!r} does not match the catalog")
    return spec


def get_proposal(session: Session, action_id: uuid.UUID) -> ActionProposal:
    return _get(session, action_id)


def list_proposals(session: Session, investigation_id: uuid.UUID) -> list[ActionProposal]:
    inv = session.get(Investigation, investigation_id)
    if inv is None:
        raise NotFound(f"investigation {investigation_id} not found")
    return sorted(inv.actions, key=lambda a: a.created_at)


def propose(session: Session, investigation_id: uuid.UUID, allowed: Collection[str]) -> list[ActionProposal]:
    """Create proposals for the investigation's identified root causes. Idempotent per root cause.

    A root cause yields no proposal when its category has no catalog action, its target is
    outside the sandbox, or none of its evidence ids resolve to stored evidence."""
    inv = session.get(Investigation, investigation_id)
    if inv is None:
        raise NotFound(f"investigation {investigation_id} not found")
    if inv.status is not InvestigationStatus.completed or inv.outcome is not InvestigationOutcome.root_cause_identified:
        raise InvalidState("investigation has no identified root cause; nothing to propose")

    stored_evidence = {str(e.id) for e in inv.evidence}
    already = {a.root_cause_id for a in inv.actions}
    for rc in sorted(inv.root_causes, key=lambda r: -r.confidence):
        action_type = CATEGORY_ACTION.get(rc.category or "")
        evidence_ids = [i for i in rc.evidence_ids if i in stored_evidence]
        if rc.confidence < IDENTIFIED_THRESHOLD or rc.id in already or not action_type or not evidence_ids:
            continue
        try:
            spec = validate(action_type, rc.service or "", allowed)
        except UnsafeAction:
            continue
        action = ActionProposal(
            investigation=inv,
            root_cause_id=rc.id,
            action_type=action_type,
            target=rc.service,
            rationale=f"{rc.description} (confidence {rc.confidence:.2f}). {spec.description}",
            risk=spec.risk,
            evidence_ids=evidence_ids,
        )
        session.add(action)
        session.flush()
        _audit(session, "agent", "proposal.created", action, risk=spec.risk.value, evidence_ids=evidence_ids)
    session.flush()
    return list_proposals(session, investigation_id)


def decide(
    session: Session, action_id: uuid.UUID, actor: str, approve: bool, comment: str, allowed: Collection[str]
) -> ActionProposal:
    action = _get(session, action_id)
    verb = "approve" if approve else "reject"
    try:
        if approve:
            spec = _checked(action, allowed)  # an unsafe proposal can never be approved
            if spec.risk is Severity.high and not comment.strip():
                raise InvalidInput("approving a high-risk action requires a comment")
        new = ActionStatus.approved if approve else ActionStatus.rejected
        if not _claim(session, action, ActionStatus.proposed, new, decided_by=actor, decided_at=datetime.now(UTC)):
            raise InvalidState(f"proposal is {action.status.value}, not proposed")
    except (InvalidState, InvalidInput, UnsafeAction) as e:  # a replayed or refused decision leaves a record too
        _audit(session, actor, "proposal.blocked", action, attempted=verb, reason=str(e))
        session.commit()
        raise
    _audit(session, actor, f"proposal.{new.value}", action, comment=comment)
    session.flush()
    return action


def execute(
    session: Session, action_id: uuid.UUID, actor: str, executor: Executor, allowed: Collection[str],
    verifier: Verifier | None = None,
) -> ActionProposal:
    """Run an approved action exactly once. Commits the claim before calling the executor,
    so a crash mid-execution leaves an auditable `executing` row, never a silent re-run.
    With a `verifier`, health indicators are captured before the executor runs and, if it reports success, an
    independent verification is started (the executor's answer alone is never taken as recovery)."""
    action = _get(session, action_id)
    if action.status is not ActionStatus.approved:
        _audit(session, actor, "action.blocked", action, reason=f"status is {action.status.value}, not approved")
        session.commit()  # keep the record of the blocked attempt
        raise InvalidState(f"proposal is {action.status.value}; only approved actions can be executed")
    try:
        _checked(action, allowed)
    except UnsafeAction as e:
        _claim(session, action, ActionStatus.approved, ActionStatus.failed, result=f"blocked: {e}")
        _audit(session, actor, "action.blocked", action, reason=str(e))
        session.commit()
        raise
    if not _claim(session, action, ActionStatus.approved, ActionStatus.executing, executing_since=datetime.now(UTC)):
        _audit(session, actor, "action.blocked", action, reason="claimed by another request")
        session.commit()
        raise InvalidState("proposal was claimed by another request")
    # One recovery at a time: a restart touches every service, so any other in-flight action conflicts. Both of two
    # racing requests may see each other and back off (safe: they retry); they can never both run.
    busy = session.scalar(select(func.count()).select_from(ActionProposal)
                          .where(ActionProposal.status == ActionStatus.executing, ActionProposal.id != action.id))
    if busy:
        _claim(session, action, ActionStatus.executing, ActionStatus.approved, executing_since=None)
        _audit(session, actor, "action.blocked", action, reason="another recovery action is already in progress")
        session.commit()
        raise InvalidState("another recovery action is already in progress; retry when it has finished")
    _audit(session, actor, "action.executing", action)
    session.commit()

    baseline, services = None, [action.target]
    if verifier:
        try:
            baseline, services = capture_baseline(verifier.source, action, verifier.policy)
        except Exception as e:  # noqa: BLE001 - a missing baseline must never block an approved action
            baseline = {"available": False, "reason": f"no baseline: {e.__class__.__name__}", "services": {}}
    try:
        result = executor.execute(action.action_type, action.target)
    except Exception as e:  # executor boundary: any failure is recorded, never lost
        result = ExecutionResult(False, f"executor error: {e.__class__.__name__}")
    final = ActionStatus.executed if result.ok else ActionStatus.failed
    finished = datetime.now(UTC)
    _claim(session, action, ActionStatus.executing, final, result=result.message, executed_at=finished)
    _audit(session, actor, f"action.{final.value}", action, result=result.message)
    if verifier and result.ok and baseline is not None:
        start(session, action, baseline, services, verifier.policy, finished)
    session.flush()
    return action


def recover_stuck_actions(session: Session, max_age_s: float, now: datetime | None = None) -> int:
    """Close actions left `executing` by a crash. Whether the executor ran is unknown, so the action is marked
    `failed` (never re-run automatically: it may already have taken effect) and the audit says why; a human decides
    whether to propose it again. Commits. Returns how many were closed."""
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(seconds=max_age_s)
    since = func.coalesce(ActionProposal.executing_since, ActionProposal.decided_at)
    closed = 0
    for action in list(session.scalars(select(ActionProposal).where(
            ActionProposal.status == ActionStatus.executing, since < cutoff))):
        if _claim(session, action, ActionStatus.executing, ActionStatus.failed, executed_at=now,
                  result="interrupted: the process stopped while this ran; whether it took effect is unknown, "
                         "check the target before proposing it again"):
            _audit(session, "system", "action.interrupted", action, executing_since=str(action.executing_since))
            closed += 1
    session.commit()
    return closed
