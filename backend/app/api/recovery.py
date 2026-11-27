import uuid
from datetime import datetime
from functools import lru_cache

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.auth import require
from app.config import AuthUser, Role, get_settings
from app.db import get_session
from app.models import ActionProposal, ActionStatus, Severity
from app.recovery import service
from app.recovery.catalog import UnsafeAction
from app.recovery.executor import Executor, SimulatorExecutor

router = APIRouter(tags=["recovery"])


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


class Decision(BaseModel):
    comment: str = Field(default="", max_length=1000)


@lru_cache
def get_executor() -> Executor:
    return SimulatorExecutor.from_urls(get_settings().simulator_urls)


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
    _: AuthUser = Depends(require(Role.operator)),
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
    user: AuthUser = Depends(require(Role.approver)),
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
    user: AuthUser = Depends(require(Role.approver)),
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
    user: AuthUser = Depends(require(Role.approver)),
) -> ActionProposal:
    try:
        return service.execute(session, proposal_id, user.name, executor, allowed)
    except _ERRORS as e:
        raise _http(e) from e
