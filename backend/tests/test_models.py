from sqlalchemy import select

from app.models import (
    ActionProposal,
    ActionStatus,
    Evidence,
    EvidenceKind,
    Incident,
    Investigation,
    InvestigationStatus,
    RootCause,
    Severity,
)


def test_full_investigation_graph_round_trips(db):
    incident = Incident(title="t", service="payments", severity=Severity.high)
    inv = Investigation(incident=incident)
    ev = Evidence(
        investigation=inv, kind=EvidenceKind.log, source_query="q", summary="s", data={"n": 1}
    )
    db.add_all([incident, inv, ev])
    db.flush()
    db.add_all(
        [
            RootCause(
                investigation=inv, description="bad deploy", confidence=0.9, evidence_ids=[str(ev.id)]
            ),
            ActionProposal(
                investigation=inv,
                action_type="rollback",
                target="payments",
                rationale="r",
                risk=Severity.medium,
            ),
        ]
    )
    db.commit()

    loaded = db.scalars(select(Investigation)).one()
    assert loaded.status is InvestigationStatus.pending
    assert loaded.incident.status.value == "open"
    assert loaded.evidence[0].data == {"n": 1}
    assert loaded.root_causes[0].evidence_ids == [str(ev.id)]
    assert loaded.actions[0].status is ActionStatus.proposed
