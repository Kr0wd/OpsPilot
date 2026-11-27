"""Investigation endpoints used by the dashboard: start one, read results, read audit history."""

import uuid
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agent.llm import LLM, LLMError, get_llm
from app.agent.service import run_investigation
from app.auth import require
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
from app.telemetry.base import TelemetrySource, TimeRange
from app.telemetry.stack import StackTelemetrySource

router = APIRouter(tags=["investigations"])

LOOKBACK = timedelta(minutes=15)  # telemetry window starts this long before the incident was opened; older activity is not this incident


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


@router.post("/incidents/{incident_id}/investigations", response_model=InvestigationOut, status_code=201)
def start_investigation(
    incident_id: uuid.UUID,
    session: Session = Depends(get_session),
    source: TelemetrySource = Depends(get_telemetry_source),
    llm: LLM = Depends(get_investigation_llm),
    _: AuthUser = Depends(require(Role.operator)),
) -> Investigation:
    """Runs the investigation inline. Telemetry outages appear as gaps in the summary."""
    incident = _incident(session, incident_id)
    opened = incident.created_at if incident.created_at.tzinfo else incident.created_at.replace(tzinfo=UTC)
    window = TimeRange(start=opened - LOOKBACK, end=datetime.now(UTC) + timedelta(minutes=1))
    return run_investigation(session, incident_id, source, llm, window)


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
