"""Root-cause accuracy of the investigation agent against faults injected into the
simulator. Telemetry comes from real simulator runs (captured via OpenTelemetry),
the expected answer is the fault that was injected. The LLM is the deterministic stub."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app.agent.graph import investigate
from app.agent.llm import StubLLM
from app.agent.schemas import IncidentInfo
from app.models import InvestigationOutcome
from app.telemetry.base import TimeRange
from evaluation.scenarios import SCENARIOS as SCENARIOS_ALL
from simulator.stack import Stack

SCENARIOS = {s.name: s for s in SCENARIOS_ALL if not s.masked}  # masked faults are covered in test_eval.py


def run(name: str):
    scn = SCENARIOS[name]
    incident = str(uuid.uuid4())
    stack = Stack(incident_id=incident)
    for f in scn.faults:
        assert stack.inject(f.service, f.kind, **({"target": f.target} if f.target else {})).status_code == 201
    for _ in range(scn.traffic):
        stack.checkout()
    for service in scn.then_clear:  # a rollback, then fresh traffic, as in the evaluation harness
        assert stack.by_name[service].delete("/faults").status_code < 300
    if scn.then_clear:
        for _ in range(scn.traffic):
            stack.checkout()
    now = datetime.now(UTC)
    window = TimeRange(start=now - timedelta(hours=1), end=now + timedelta(hours=1))
    info = IncidentInfo(id=uuid.uuid4(), title="checkout failing", service=scn.reported_at)
    return incident, investigate(info, stack.source(), StubLLM(), window)


@pytest.mark.parametrize("name", SCENARIOS)
def test_agent_identifies_injected_fault(name):
    incident, result = run(name)
    expected = SCENARIOS[name].expected
    identified = {(h.category, h.service) for h in result.hypotheses if h.confidence >= 0.6}
    assert identified == expected, result.summary

    known = {e.id: e for e in result.evidence}
    for h in result.hypotheses:  # every claim cites real evidence from the telemetry
        assert h.evidence_ids and set(h.evidence_ids) <= set(known)
    if expected:
        assert result.outcome is InvestigationOutcome.root_cause_identified
        # incident context from the telemetry survives into the cited evidence
        cited = [known[i].data for h in result.hypotheses for i in h.evidence_ids]
        assert any(incident in d.get("incident_ids", []) for d in cited)
    else:
        assert result.outcome is InvestigationOutcome.insufficient_evidence
        assert result.hypotheses == [] and result.evidence == []


def test_overall_accuracy_is_reported():
    correct = 0
    for name, scn in SCENARIOS.items():
        expected = scn.expected
        _, result = run(name)
        identified = {(h.category, h.service) for h in result.hypotheses if h.confidence >= 0.6}
        correct += identified == expected
    print(f"\nroot-cause accuracy: {correct}/{len(SCENARIOS)}")
    assert correct == len(SCENARIOS)
