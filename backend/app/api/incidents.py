import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import require
from app.config import AuthUser, Role
from app.db import get_session
from app.models import AuditLog, Incident, IncidentStatus, Severity

router = APIRouter(prefix="/incidents", tags=["incidents"])


class IncidentCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    description: str = ""
    service: str = Field(min_length=1, max_length=100)
    severity: Severity
    telemetry_ref: str | None = Field(default=None, min_length=1, max_length=128)


class IncidentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: str
    description: str
    service: str
    severity: Severity
    status: IncidentStatus
    telemetry_ref: str | None = None
    created_at: datetime


@router.post("", response_model=IncidentOut, status_code=status.HTTP_201_CREATED)
def create_incident(
    body: IncidentCreate,
    session: Session = Depends(get_session),
    user: AuthUser = Depends(require(Role.operator)),
) -> Incident:
    incident = Incident(**body.model_dump())
    session.add(incident)
    session.flush()
    session.add(
        AuditLog(
            actor=user.name,
            event="incident.created",
            entity_type="incident",
            entity_id=incident.id,
            details={"service": incident.service, "severity": incident.severity.value},
        )
    )
    return incident


@router.get("", response_model=list[IncidentOut])
def list_incidents(session: Session = Depends(get_session)) -> list[Incident]:
    return list(session.scalars(select(Incident).order_by(Incident.created_at.desc())))


@router.get("/{incident_id}", response_model=IncidentOut)
def get_incident(incident_id: uuid.UUID, session: Session = Depends(get_session)) -> Incident:
    incident = session.get(Incident, incident_id)
    if incident is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "incident not found")
    return incident
