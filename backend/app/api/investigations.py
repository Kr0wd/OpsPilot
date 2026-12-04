"""Investigation endpoints used by the dashboard: start one, read results, read audit history."""

import os
import time
import uuid
from datetime import datetime
from functools import lru_cache
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.agent import runs
from app.agent.llm import LLM, LLMError, get_llm
from app.auth import guard
from app.config import AuthUser, Role, get_settings
from app.db import get_session
from app.models import (
    ActionProposal,
    AuditLog,
    EvidenceKind,
    Incident,
    Investigation,
    InvestigationOutcome,
    InvestigationStatus,
)
from app.telemetry.base import TelemetrySource
from app.telemetry.stack import StackTelemetrySource

router = APIRouter(tags=["investigations"])



class EvidenceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    kind: EvidenceKind
    source_query: str
    summary: str
    data: dict[str, Any]
    created_at: datetime


class RootCauseOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    category: str | None
    service: str | None
    description: str
    rationale: str | None
    confidence: float
    evidence_ids: list[str]


class InvestigationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    incident_id: uuid.UUID
    status: InvestigationStatus
    outcome: InvestigationOutcome | None
    summary: str | None
    gaps: list[str] = []

    @field_validator("gaps", mode="before")
    @classmethod
    def _no_gaps_yet(cls, v):  # a run that has not finished has none recorded
        return v or []

    created_at: datetime
    completed_at: datetime | None
    root_causes: list[RootCauseOut]
    evidence: list[EvidenceOut]


class AuditOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    actor: str
    event: str
    entity_type: str
    entity_id: uuid.UUID
    details: dict[str, Any]
    created_at: datetime


@lru_cache
def get_telemetry_source() -> TelemetrySource:
    return StackTelemetrySource.from_settings(get_settings())


def get_investigation_llm() -> LLM:
    try:
        return get_llm(get_settings())
    except LLMError as e:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, f"LLM unavailable: {e}") from e


def _incident(session: Session, incident_id: uuid.UUID) -> Incident:
    incident = session.get(Incident, incident_id)
    if incident is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "incident not found")
    return incident


_KEY = r"^[A-Za-z0-9._:-]{1,128}$"


def _policy() -> runs.RunPolicy:
    s = get_settings()
    return runs.RunPolicy(s.investigation_lease_s, s.investigation_max_attempts, s.investigation_retry_backoff_s)


@router.post(
    "/incidents/{incident_id}/investigations",
    response_model=InvestigationOut,
    status_code=201,
    responses={
        200: {"description": "Idempotent replay of a finished run (header Idempotent-Replay: true)"},
        202: {"description": "Accepted: still pending or running. Poll GET /incidents/{id}/investigations"},
        409: {"description": "The incident already has an unfinished investigation"},
    },
)
def start_investigation(
    incident_id: uuid.UUID,
    response: Response,
    session: Session = Depends(get_session),
    source: TelemetrySource = Depends(get_telemetry_source),
    llm: LLM = Depends(get_investigation_llm),
    _: AuthUser = Depends(guard(Role.operator)),
    idempotency_key: str | None = Header(default=None, pattern=_KEY, description="Repeating a key returns the original run"),
    wait_s: float | None = Query(default=None, ge=0, le=60, description="Worker mode: how long to wait for the result"),
) -> Investigation:
    """Queue an investigation and, by default, run it before answering (201 with the finished run).

    `OPSPILOT_INVESTIGATION_EXECUTION=worker` hands it to the worker process instead and answers 202 if it is not
    done within `wait_s`. Telemetry outages appear as gaps in the summary."""
    incident = _incident(session, incident_id)
    policy, cfg = _policy(), get_settings()
    runs.recover_stale(session, policy, incident_id=incident_id)  # a dead run must not block the incident forever
    try:
        inv, created = runs.enqueue(session, incident, idempotency_key)
    except runs.ActiveRun as e:
        inv, created = e.investigation, False
        # Inline mode has no worker, so a pending run (a recovered or retrying one) is picked up by this request.
        if not (cfg.investigation_execution == "inline" and inv.status is InvestigationStatus.pending):
            raise HTTPException(
                status.HTTP_409_CONFLICT, f"incident already has an unfinished investigation ({inv.id})"
            ) from e
    else:
        if not created:
            response.headers["Idempotent-Replay"] = "true"
    session.commit()
    maker = sessionmaker(bind=session.get_bind(), expire_on_commit=False)
    if cfg.investigation_execution == "inline" and inv.status is InvestigationStatus.pending:
        worker_id = f"api-{os.getpid()}"
        if runs.claim(session, worker_id, policy, inv_id=inv.id):
            runs.execute(maker, inv.id, worker_id, source, llm, policy)
    elif cfg.investigation_execution == "worker":
        deadline = time.monotonic() + (cfg.investigation_wait_s if wait_s is None else wait_s)
        while inv.status in (InvestigationStatus.pending, InvestigationStatus.running) and time.monotonic() < deadline:
            time.sleep(0.25)
            session.expire_all()
            inv = session.get(Investigation, inv.id)
    session.expire_all()
    inv = session.get(Investigation, inv.id)
    if inv.status in (InvestigationStatus.pending, InvestigationStatus.running):
        response.status_code = status.HTTP_202_ACCEPTED
    elif not created:  # a replay, or an earlier run this request adopted and finished
        response.status_code = status.HTTP_200_OK
    return inv


@router.get("/incidents/{incident_id}/investigations", response_model=list[InvestigationOut])
def list_investigations(incident_id: uuid.UUID, session: Session = Depends(get_session)) -> list[Investigation]:
    _incident(session, incident_id)
    query = select(Investigation).where(Investigation.incident_id == incident_id)
    return list(session.scalars(query.order_by(Investigation.created_at.desc())))


@router.get("/incidents/{incident_id}/audit", response_model=list[AuditOut])
def incident_audit(incident_id: uuid.UUID, session: Session = Depends(get_session)) -> list[AuditLog]:
    """Audit entries for the incident, its investigations and their action proposals, oldest first."""
    _incident(session, incident_id)
    investigation_ids = list(session.scalars(select(Investigation.id).where(Investigation.incident_id == incident_id)))
    action_ids = list(
        session.scalars(select(ActionProposal.id).where(ActionProposal.investigation_id.in_(investigation_ids)))
    )
    ids = [incident_id, *investigation_ids, *action_ids]
    return list(session.scalars(select(AuditLog).where(AuditLog.entity_id.in_(ids)).order_by(AuditLog.created_at)))
