from datetime import UTC, datetime, timedelta
import uuid

import pytest

from app.agent.llm import StubLLM
from app.api.investigations import get_investigation_llm, get_telemetry_source
from app.config import get_settings
from app.telemetry.base import TelemetryUnavailable
from app.telemetry.fixture import FixtureTelemetrySource
from tests.test_agent import db_failure_source


@pytest.fixture
def wired(client):
    """Client with the healthy db-failure fixture telemetry and the stub LLM."""
    client.app.dependency_overrides[get_telemetry_source] = db_failure_source
    client.app.dependency_overrides[get_investigation_llm] = StubLLM
    return client


def incident(client, service="payments") -> str:
    body = {"title": "payments failing", "service": service, "severity": "high"}
    return client.post("/incidents", json=body).json()["id"]


def test_start_investigation_returns_hypotheses_and_evidence(wired):
    iid = incident(wired)
    r = wired.post(f"/incidents/{iid}/investigations")
    assert r.status_code == 201
    inv = r.json()
    assert (inv["status"], inv["outcome"], inv["incident_id"]) == ("completed", "root_cause_identified", iid)
    (cause,) = inv["root_causes"]
    assert (cause["category"], cause["service"]) == ("db_failure", "payments")
    evidence_ids = {e["id"] for e in inv["evidence"]}
    assert cause["evidence_ids"] and set(cause["evidence_ids"]) <= evidence_ids
    assert {e["kind"] for e in inv["evidence"]} == {"log", "trace", "metric"}


def test_start_investigation_unknown_incident_404(wired):
    assert wired.post(f"/incidents/{uuid.uuid4()}/investigations").status_code == 404


def test_telemetry_outage_is_a_completed_investigation_with_gaps(client):
    class Down(FixtureTelemetrySource):
        def query_traces(self, *a, **k):
            raise TelemetryUnavailable("tempo", "unreachable")

        query_logs = query_metrics = query_traces

    client.app.dependency_overrides[get_telemetry_source] = Down
    client.app.dependency_overrides[get_investigation_llm] = StubLLM
    r = client.post(f"/incidents/{incident(client)}/investigations")
    assert r.status_code == 201
    assert r.json()["outcome"] == "insufficient_evidence" and "Telemetry gaps" in r.json()["summary"]


def test_unconfigured_llm_is_503(client, monkeypatch):
    monkeypatch.setenv("OPSPILOT_LLM_PROVIDER", "anthropic")
    monkeypatch.delenv("OPSPILOT_ANTHROPIC_API_KEY", raising=False)
    get_settings.cache_clear()
    try:
        r = client.post(f"/incidents/{incident(client)}/investigations")
    finally:
        get_settings.cache_clear()
    assert r.status_code == 503 and "LLM unavailable" in r.json()["detail"]


def test_list_investigations_newest_first_and_empty(wired):
    iid = incident(wired)
    assert wired.get(f"/incidents/{iid}/investigations").json() == []
    first = wired.post(f"/incidents/{iid}/investigations").json()["id"]
    second = wired.post(f"/incidents/{iid}/investigations").json()["id"]
    assert [i["id"] for i in wired.get(f"/incidents/{iid}/investigations").json()] == [second, first]
    assert wired.get(f"/incidents/{uuid.uuid4()}/investigations").status_code == 404


def test_audit_history_spans_incident_investigation_and_actions(wired):
    iid = incident(wired)
    inv = wired.post(f"/incidents/{iid}/investigations").json()
    (proposal,) = wired.post(f"/investigations/{inv['id']}/proposals").json()
    wired.post(f"/proposals/{proposal['id']}/approve", json={"actor": "alice", "comment": "checked"})

    audit = wired.get(f"/incidents/{iid}/audit").json()
    assert [a["event"] for a in audit] == [
        "incident.created",
        "investigation.started",
        "investigation.completed",
        "proposal.created",
        "proposal.approved",
    ]
    assert audit[-1]["actor"] == "alice" and audit[-1]["details"]["comment"] == "checked"
    other = incident(wired)  # another incident's history is not mixed in
    assert [a["event"] for a in wired.get(f"/incidents/{other}/audit").json()] == ["incident.created"]
    assert wired.get(f"/incidents/{uuid.uuid4()}/audit").status_code == 404


def test_investigation_only_looks_back_fifteen_minutes_before_the_incident_opened(client):
    seen = []

    class Recording(FixtureTelemetrySource):
        def query_logs(self, service, time_range, contains=None, limit=100):
            seen.append(time_range)
            return []

    client.app.dependency_overrides[get_telemetry_source] = Recording
    client.app.dependency_overrides[get_investigation_llm] = StubLLM
    iid = incident(client)
    opened = datetime.fromisoformat(client.get(f"/incidents/{iid}").json()["created_at"])
    opened = opened if opened.tzinfo else opened.replace(tzinfo=UTC)
    assert client.post(f"/incidents/{iid}/investigations").status_code == 201
    assert seen and all(timedelta(minutes=14) < opened - r.start <= timedelta(minutes=15) for r in seen)
