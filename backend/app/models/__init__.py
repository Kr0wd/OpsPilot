"""Persistence models. Types are dialect-neutral so tests can run on SQLite
while production and migrations target PostgreSQL."""

import enum
import uuid
from datetime import UTC, datetime

from sqlalchemy import JSON, DateTime, Enum, Float, ForeignKey, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


def _now() -> datetime:
    return datetime.now(UTC)


def _enum(e: type[enum.Enum]) -> Enum:
    # Store the value (not the member name); native PG enums are avoided so
    # migrations stay simple.
    return Enum(e, values_callable=lambda m: [x.value for x in m], native_enum=False, length=32)


class Severity(enum.StrEnum):
    low = "low"
    medium = "medium"
    high = "high"
    critical = "critical"


class IncidentStatus(enum.StrEnum):
    open = "open"
    investigating = "investigating"
    resolved = "resolved"


class InvestigationStatus(enum.StrEnum):
    pending = "pending"
    running = "running"
    completed = "completed"
    failed = "failed"


class InvestigationOutcome(enum.StrEnum):
    root_cause_identified = "root_cause_identified"
    insufficient_evidence = "insufficient_evidence"


class EvidenceKind(enum.StrEnum):
    metric = "metric"
    log = "log"
    trace = "trace"


class ActionStatus(enum.StrEnum):
    proposed = "proposed"
    approved = "approved"
    rejected = "rejected"
    executing = "executing"  # claimed by exactly one executor call; guards double execution
    executed = "executed"
    failed = "failed"


class _Timestamped:
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class Incident(_Timestamped, Base):
    __tablename__ = "incident"

    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    service: Mapped[str] = mapped_column(String(100), index=True)
    severity: Mapped[Severity] = mapped_column(_enum(Severity))
    status: Mapped[IncidentStatus] = mapped_column(_enum(IncidentStatus), default=IncidentStatus.open)

    investigations: Mapped[list["Investigation"]] = relationship(back_populates="incident")


class Investigation(_Timestamped, Base):
    __tablename__ = "investigation"

    incident_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("incident.id"), index=True)
    status: Mapped[InvestigationStatus] = mapped_column(
        _enum(InvestigationStatus), default=InvestigationStatus.pending
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    outcome: Mapped[InvestigationOutcome | None] = mapped_column(_enum(InvestigationOutcome))
    summary: Mapped[str | None] = mapped_column(Text)

    incident: Mapped[Incident] = relationship(back_populates="investigations")
    evidence: Mapped[list["Evidence"]] = relationship(back_populates="investigation")
    root_causes: Mapped[list["RootCause"]] = relationship(back_populates="investigation")
    actions: Mapped[list["ActionProposal"]] = relationship(back_populates="investigation")


class Evidence(_Timestamped, Base):
    __tablename__ = "evidence"

    investigation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("investigation.id"), index=True)
    kind: Mapped[EvidenceKind] = mapped_column(_enum(EvidenceKind))
    source_query: Mapped[str] = mapped_column(Text)
    summary: Mapped[str] = mapped_column(Text)
    data: Mapped[dict] = mapped_column(JSON, default=dict)

    investigation: Mapped[Investigation] = relationship(back_populates="evidence")


class RootCause(_Timestamped, Base):
    __tablename__ = "root_cause"

    investigation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("investigation.id"), index=True)
    category: Mapped[str | None] = mapped_column(String(50))
    service: Mapped[str | None] = mapped_column(String(100))
    description: Mapped[str] = mapped_column(Text)
    rationale: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[float] = mapped_column(Float)
    # IDs of Evidence rows backing this claim (enforced by the agent phase).
    evidence_ids: Mapped[list[str]] = mapped_column(JSON, default=list)

    investigation: Mapped[Investigation] = relationship(back_populates="root_causes")


class ActionProposal(_Timestamped, Base):
    __tablename__ = "action_proposal"

    investigation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("investigation.id"), index=True)
    action_type: Mapped[str] = mapped_column(String(50))
    target: Mapped[str] = mapped_column(String(200))
    rationale: Mapped[str] = mapped_column(Text)
    risk: Mapped[Severity] = mapped_column(_enum(Severity))
    status: Mapped[ActionStatus] = mapped_column(_enum(ActionStatus), default=ActionStatus.proposed)
    decided_by: Mapped[str | None] = mapped_column(String(100))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    root_cause_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("root_cause.id"), index=True)
    # Evidence behind the root cause this action responds to (ids of Evidence rows).
    evidence_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    result: Mapped[str | None] = mapped_column(Text)
    executed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    investigation: Mapped[Investigation] = relationship(back_populates="actions")


class AuditLog(_Timestamped, Base):
    __tablename__ = "audit_log"

    actor: Mapped[str] = mapped_column(String(100))
    event: Mapped[str] = mapped_column(String(100), index=True)
    entity_type: Mapped[str] = mapped_column(String(50))
    entity_id: Mapped[uuid.UUID] = mapped_column(Uuid, index=True)
    details: Mapped[dict] = mapped_column(JSON, default=dict)
