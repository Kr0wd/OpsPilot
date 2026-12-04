import uuid
from datetime import datetime
from functools import lru_cache

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.auth import guard
from app.config import AuthUser, Role, get_settings
from app.db import get_session
from app.models import (
    ActionProposal,
    ActionStatus,
    ActionVerification,
    Severity,
    VerificationOutcome,
    VerificationStatus,
)
from app.recovery import service, verification
from app.recovery.catalog import UnsafeAction
from app.recovery.executor import Executor, SimulatorExecutor
from app.telemetry.base import TelemetrySource
from app.telemetry.stack import StackTelemetrySource

router = APIRouter(tags=["recovery"])


class VerificationOut(BaseModel):
    """Independent post-action health check. `outcome` is null while `status` is running."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    status: VerificationStatus
    outcome: VerificationOutcome | None
    reason: str | None
    config: dict
    baseline: dict
    scope_services: list[str]
    attempts: list[dict]
    next_step: dict | None
    healthy_streak: int
    regressed: bool
    started_at: datetime
    deadline_at: datetime
    next_poll_at: datetime
    completed_at: datetime | None


class ProposalOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    investigation_id: uuid.UUID
    root_cause_id: uuid.UUID | None
    action_type: str
    target: str
    rationale: str
    risk: Severity
    status: ActionStatus
    evidence_ids: list[str]
    decided_by: str | None
    decided_at: datetime | None
    executed_at: datetime | None
    result: str | None
    verification: VerificationOut | None = None


class Decision(BaseModel):
    # Unknown fields (a client-supplied "actor", "decided_by") are ignored: the actor is the authenticated user.

    comment: str = Field(default="", max_length=1000)


@lru_cache
def get_executor() -> Executor:
    s = get_settings()
    token = s.sim_control_token.get_secret_value() if s.sim_control_token else None
    return SimulatorExecutor.from_urls(s.simulator_urls, control_token=token)


def get_verification_source() -> TelemetrySource:
    return StackTelemetrySource.from_settings(get_settings())


def allowed_services() -> frozenset[str]:
    return frozenset(get_settings().simulator_urls)


_ERRORS = (service.NotFound, service.InvalidState, service.InvalidInput, UnsafeAction)


def _http(e: Exception) -> HTTPException:
    if isinstance(e, service.NotFound):
        return HTTPException(status.HTTP_404_NOT_FOUND, str(e))
    if isinstance(e, service.InvalidState):
        return HTTPException(status.HTTP_409_CONFLICT, str(e))
    return HTTPException(422, str(e))  # InvalidInput, UnsafeAction


@router.post("/investigations/{investigation_id}/proposals", response_model=list[ProposalOut], status_code=201)
def create_proposals(
    investigation_id: uuid.UUID,
    session: Session = Depends(get_session),
    allowed: frozenset[str] = Depends(allowed_services),
    _: AuthUser = Depends(guard(Role.operator)),
) -> list[ActionProposal]:
    try:
        return service.propose(session, investigation_id, allowed)
    except _ERRORS as e:
        raise _http(e) from e


@router.get("/investigations/{investigation_id}/proposals", response_model=list[ProposalOut])
def list_proposals(investigation_id: uuid.UUID, session: Session = Depends(get_session)) -> list[ActionProposal]:
    try:
        return service.list_proposals(session, investigation_id)
    except service.NotFound as e:
        raise _http(e) from e


@router.get("/proposals/{proposal_id}", response_model=ProposalOut)
def get_proposal(proposal_id: uuid.UUID, session: Session = Depends(get_session)) -> ActionProposal:
    try:
        return service.get_proposal(session, proposal_id)
    except service.NotFound as e:
        raise _http(e) from e


@router.post("/proposals/{proposal_id}/approve", response_model=ProposalOut)
def approve(
    proposal_id: uuid.UUID,
    body: Decision,
    session: Session = Depends(get_session),
    allowed: frozenset[str] = Depends(allowed_services),
    user: AuthUser = Depends(guard(Role.approver)),
) -> ActionProposal:
    try:
        return service.decide(session, proposal_id, user.name, True, body.comment, allowed)
    except _ERRORS as e:
        raise _http(e) from e


@router.post("/proposals/{proposal_id}/reject", response_model=ProposalOut)
def reject(
    proposal_id: uuid.UUID,
    body: Decision,
    session: Session = Depends(get_session),
    allowed: frozenset[str] = Depends(allowed_services),
    user: AuthUser = Depends(guard(Role.approver)),
) -> ActionProposal:
    try:
        return service.decide(session, proposal_id, user.name, False, body.comment, allowed)
    except _ERRORS as e:
        raise _http(e) from e


@router.post("/proposals/{proposal_id}/execute", response_model=ProposalOut)
def execute(
    proposal_id: uuid.UUID,
    session: Session = Depends(get_session),
    allowed: frozenset[str] = Depends(allowed_services),
    executor: Executor = Depends(get_executor),
    source: TelemetrySource = Depends(get_verification_source),
    user: AuthUser = Depends(guard(Role.approver)),
) -> ActionProposal:
    verifier = verification.Verifier(source, verification.VerifyPolicy.from_settings(get_settings()))
    try:
        return service.execute(session, proposal_id, user.name, executor, allowed, verifier)
    except _ERRORS as e:
        raise _http(e) from e


@router.post("/proposals/{proposal_id}/verification/poll", response_model=ProposalOut)
def poll_verification(
    proposal_id: uuid.UUID,
    session: Session = Depends(get_session),
    allowed: frozenset[str] = Depends(allowed_services),
    source: TelemetrySource = Depends(get_verification_source),
    user: AuthUser = Depends(guard(Role.operator, bucket="poll", limit="rate_limit_poll_per_min")),
) -> ActionProposal:
    """Run the next verification attempt if one is due (the schedule is kept server-side; calling more often does
    nothing extra). Read-only against telemetry; it can only record a result and PROPOSE a next step."""
    try:
        action = service.get_proposal(session, proposal_id)  # 404 for an unknown proposal
    except service.NotFound as e:
        raise _http(e) from e
    verification.poll(session, proposal_id, source, allowed, actor=user.name)
    session.refresh(action)
    return action
