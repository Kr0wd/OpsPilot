"""Runs an investigation for a stored incident and persists the outcome."""

import time
import uuid
from datetime import UTC, datetime

from sqlalchemy.orm import Session

from app import observability as obs
from app.agent.graph import investigate
from app.agent.llm import LLM, LLMError
from app.agent.schemas import IncidentInfo, InvestigationResult
from app.models import (
    AuditLog,
    Evidence,
    Incident,
    IncidentStatus,
    Investigation,
    InvestigationStatus,
    RootCause,
)
from app.telemetry.base import TelemetrySource, TimeRange


def run_investigation(
    session: Session,
    incident_id: uuid.UUID,
    source: TelemetrySource,
    llm: LLM,
    time_range: TimeRange,
) -> Investigation:
    """Investigate an incident. Flushes but does not commit; the caller owns the transaction.

    An LLM failure marks the investigation `failed` (recorded, not raised). Telemetry
    backend failures are not failures: they appear as gaps in the summary."""
    incident = session.get(Incident, incident_id)
    if incident is None:
        raise LookupError(f"incident {incident_id} not found")

    inv = Investigation(incident=incident, status=InvestigationStatus.running, attempts=1, claimed_by="inline")
    incident.status = IncidentStatus.investigating
    session.add(inv)
    session.flush()
    audit(session, inv, "investigation.started", {})

    started = time.perf_counter()
    info = IncidentInfo(id=incident.id, title=incident.title, description=incident.description, service=incident.service,
                        telemetry_ref=incident.telemetry_ref)
    try:
        with obs.span("investigation.run", **{"incident.id": str(incident.id), "incident.service": incident.service}) as sp:
            result = investigate(info, source, llm, time_range)
            sp.set_attribute("investigation.outcome", result.outcome.value)
            sp.set_attribute("investigation.evidence", len(result.evidence))
            sp.set_attribute("investigation.hypotheses", len(result.hypotheses))
            sp.set_attribute("investigation.gaps", len(result.gaps))
    except LLMError as e:
        obs.record_investigation("failed", time.perf_counter() - started)
        obs.log.error("investigation failed incident=%s: %s", incident.id, e)
        inv.status = InvestigationStatus.failed
        inv.summary = f"LLM failure: {e}"
        inv.completed_at = datetime.now(UTC)
        audit(session, inv, "investigation.failed", {"error": str(e)})
        session.flush()
        return inv

    store_result(session, inv, result, time.perf_counter() - started)
    return inv


def store_result(session: Session, inv: Investigation, result: InvestigationResult, seconds: float) -> None:
    """Persist a finished workflow result on its investigation (evidence, root causes, outcome, audit). Flushes."""
    incident = inv.incident
    for e in result.evidence:
        session.add(
            Evidence(
                id=uuid.UUID(e.id),
                investigation=inv,
                kind=e.kind,
                source_query=e.source_query,
                summary=e.summary,
                data=e.data,
            )
        )
    for h in result.hypotheses:
        session.add(
            RootCause(
                id=uuid.UUID(h.id),
                investigation=inv,
                category=h.category,
                service=h.service,
                description=h.description,
                rationale=h.rationale,
                confidence=h.confidence,
                evidence_ids=h.evidence_ids,
            )
        )
    obs.record_investigation(result.outcome.value, seconds)
    obs.log.info(
        "investigation completed incident=%s outcome=%s hypotheses=%d gaps=%d",
        incident.id, result.outcome.value, len(result.hypotheses), len(result.gaps),
    )
    inv.status = InvestigationStatus.completed
    inv.outcome = result.outcome
    inv.summary = result.summary
    inv.gaps = list(result.gaps)
    inv.completed_at = datetime.now(UTC)
    audit(
        session,
        inv,
        "investigation.completed",
        {"outcome": result.outcome.value, "hypotheses": len(result.hypotheses), "gaps": len(result.gaps)},
    )
    session.flush()


def audit(session: Session, inv: Investigation, event: str, details: dict) -> None:
    session.add(AuditLog(actor="agent", event=event, entity_type="investigation", entity_id=inv.id, details=details))
