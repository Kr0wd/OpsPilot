"""Persistence models. Types are dialect-neutral so tests can run on SQLite
while production and migrations target PostgreSQL."""

import enum
import uuid
from datetime import UTC, datetime

from sqlalchemy import JSON, Boolean, DateTime, Enum, Float, ForeignKey, Index, Integer, String, Text, Uuid, text
from sqlalchemy import event, inspect, select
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


class VerificationStatus(enum.StrEnum):
    running = "running"
    completed = "completed"


class VerificationOutcome(enum.StrEnum):
    recovered = "recovered"
    partially_recovered = "partially_recovered"
    unresolved = "unresolved"
    inconclusive = "inconclusive"  # the telemetry could not show either way: never reported as recovery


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
    # The incident tag this incident's telemetry carries (the `incident.id` attribute) when it is not our own id.
    # Set, it makes evidence scoping strict: telemetry tagged for any other incident is excluded.
    telemetry_ref: Mapped[str | None] = mapped_column(String(128))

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
    gaps: Mapped[list[str] | None] = mapped_column(JSON)  # what the evidence could not cover, structured (also in summary)
    # Durable run state (phase B): this table is the work queue. A worker claims a `pending` row with a
    # compare-and-set update, holds it by renewing `lease_expires_at`, and a stale lease is recovered, never lost.
    idempotency_key: Mapped[str | None] = mapped_column(String(128))
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    claimed_by: Mapped[str | None] = mapped_column(String(100))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    available_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # retry backoff: not claimable before
    window_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # telemetry window, fixed at enqueue
    error: Mapped[str | None] = mapped_column(Text)  # last failure, kept while a retry is pending

    __table_args__ = (
        Index("uq_investigation_incident_key", "incident_id", "idempotency_key", unique=True),
        # At most one unfinished run per incident, enforced by the database (the per-incident run guard).
        Index(
            "uq_investigation_one_active", "incident_id", unique=True,
            postgresql_where=text("status IN ('pending', 'running')"),
            sqlite_where=text("status IN ('pending', 'running')"),
        ),
    )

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
    executing_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # when it was claimed to run

    investigation: Mapped[Investigation] = relationship(back_populates="actions")
    verification: Mapped["ActionVerification | None"] = relationship(back_populates="action", uselist=False)


class ActionVerification(_Timestamped, Base):
    """Independent check, from incident-scoped telemetry, that an executed action actually restored health.
    Durable: `next_poll_at` is the schedule, every attempt is appended to `attempts`, and the final outcome is set
    exactly once. The executor's own success response is never an input."""

    __tablename__ = "action_verification"

    action_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("action_proposal.id"), unique=True, index=True)
    status: Mapped[VerificationStatus] = mapped_column(_enum(VerificationStatus), default=VerificationStatus.running)
    outcome: Mapped[VerificationOutcome | None] = mapped_column(_enum(VerificationOutcome))
    reason: Mapped[str | None] = mapped_column(Text)  # why this outcome; for anything but `recovered`, what went wrong
    config: Mapped[dict] = mapped_column(JSON, default=dict)  # the window/poll/deadline rules this run was started with
    baseline: Mapped[dict] = mapped_column(JSON, default=dict)  # health indicators captured before the action ran
    scope_services: Mapped[list[str]] = mapped_column(JSON, default=list)
    attempts: Mapped[list[dict]] = mapped_column(JSON, default=list)
    next_step: Mapped[dict | None] = mapped_column(JSON)
    healthy_streak: Mapped[int] = mapped_column(Integer, default=0)
    regressed: Mapped[bool] = mapped_column(Boolean, default=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    deadline_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    next_poll_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    action: Mapped[ActionProposal] = relationship(back_populates="verification")


class AuditLog(_Timestamped, Base):
    __tablename__ = "audit_log"

    actor: Mapped[str] = mapped_column(String(100))
    event: Mapped[str] = mapped_column(String(100), index=True)
    entity_type: Mapped[str] = mapped_column(String(50))
    entity_id: Mapped[uuid.UUID] = mapped_column(Uuid, index=True)
    details: Mapped[dict] = mapped_column(JSON, default=dict)


# ---- record protection ------------------------------------------------------------------------------------------
# The audit trail is append-only and a proposal's identity (what will run, on what, why, how risky) never changes
# after creation; who decided and when is write-once. These ORM guards stop application code from editing them.
# Core `update()` statements (the status compare-and-set) deliberately bypass ORM events; migration 0007 adds
# PostgreSQL triggers that enforce the same rules for any SQL, including a hand-typed UPDATE.
class ImmutableRecord(Exception):
    """An attempt to modify or delete a record that must never change."""


_PROPOSAL_FIXED = ("investigation_id", "root_cause_id", "action_type", "target", "rationale", "risk", "evidence_ids")
_PROPOSAL_WRITE_ONCE = ("decided_by", "decided_at")


@event.listens_for(AuditLog, "before_update")
@event.listens_for(AuditLog, "before_delete")
@event.listens_for(ActionProposal, "before_delete")
def _never_changes(mapper, connection, target) -> None:
    raise ImmutableRecord(f"{mapper.class_.__name__} records are append-only")


@event.listens_for(ActionProposal, "before_update")
def _proposal_guard(mapper, connection, target: ActionProposal) -> None:
    state = inspect(target)
    for col in _PROPOSAL_FIXED:
        if state.attrs[col].history.has_changes():
            raise ImmutableRecord(f"action_proposal.{col} cannot change after creation")
    for col in _PROPOSAL_WRITE_ONCE:
        if state.attrs[col].history.has_changes():  # judge by what the database holds now, not a possibly stale copy
            table = ActionProposal.__table__
            current = connection.execute(select(table.c[col]).where(table.c.id == target.id)).scalar()
            if current is not None:
                raise ImmutableRecord(f"action_proposal.{col} is write-once")
