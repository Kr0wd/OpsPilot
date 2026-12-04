"""End-to-end: simulator --OTLP--> collector --> Prometheus/Loki/Tempo --> adapters.

Requires `docker compose up -d` and OPSPILOT_TEST_STACK=1. Uses a unique incident
id per run, so results cannot be confused with earlier runs' data.
"""

import os
import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.telemetry.base import TelemetrySource, TimeRange
from app.telemetry.stack import StackTelemetrySource
from simulator.services import create_gateway, create_orders, create_payments
from simulator.stack import AUTH, CONTROL_TOKEN
from simulator.telemetry import Telemetry

pytestmark = pytest.mark.skipif(not os.environ.get("OPSPILOT_TEST_STACK"), reason="OPSPILOT_TEST_STACK not set")


def eventually(fn, timeout_s: float = 90.0):
    """Poll until fn() returns something truthy (backends ingest asynchronously)."""
    deadline = time.monotonic() + timeout_s
    while True:
        value = fn()
        if value or time.monotonic() > deadline:
            return value
        time.sleep(2)


@pytest.fixture(scope="module")
def incident():
    uid = f"inc-{uuid.uuid4().hex[:8]}"
    tel = {n: Telemetry(n, "http://localhost:4318") for n in ("gateway", "orders", "payments")}
    t, h = CONTROL_TOKEN, AUTH
    payments = TestClient(create_payments(tel["payments"], 0.05, t), headers=h)
    orders = TestClient(create_orders(tel["orders"], payments, 0.05, t), headers=h)
    gateway = TestClient(create_gateway(tel["gateway"], orders, 0.05, t), headers=h)
    assert payments.post("/faults", json={"kind": "db_failure", "incident_id": uid}).status_code == 201
    assert gateway.post("/checkout", json={"order_id": uid}).status_code == 502
    for t in tel.values():
        t.shutdown()  # flush OTLP exporters
    return uid


@pytest.fixture(scope="module")
def source() -> TelemetrySource:
    return StackTelemetrySource.from_settings(Settings())


def window() -> TimeRange:
    now = datetime.now(UTC)
    return TimeRange(start=now - timedelta(minutes=10), end=now + timedelta(minutes=1))


def test_logs_carry_incident_service_and_trace_context(incident, source):
    def find():
        logs = source.query_logs("payments", window(), contains="could not connect")
        return [e for e in logs if e.incident_id == incident]

    entries = eventually(find)
    assert len(entries) == 2  # dependency failure + request failure, both logged by payments
    assert {(e.service, e.level) for e in entries} == {("payments", "ERROR")}
    assert len({e.trace_id for e in entries}) == 1 and len(entries[0].trace_id) == 32


def test_metrics_carry_incident_and_service_labels(incident, source):
    q = f'http_server_requests_total{{service_name="payments",incident_id="{incident}",status_code="503"}}'
    series = eventually(lambda: source.query_metrics(q, window()))
    assert series, "metric never reached Prometheus"
    assert series[0].labels["service"] == "payments"
    assert series[0].labels["incident.id"] == incident
    assert series[0].points[-1].value >= 1


def test_trace_spans_all_services_and_matches_log_trace_id(incident, source):
    def find():
        traces = source.query_traces("payments", window(), errors_only=True)
        return [t for t in traces if any(s.incident_id == incident for s in t.spans)]

    (trace,) = eventually(find)
    assert {s.service for s in trace.spans} == {"gateway", "orders", "payments"}
    assert [s.parent_id for s in trace.spans].count(None) == 1
    assert any(s.error for s in trace.spans)

    # the same trace is reachable by id and correlates with the Loki log line
    assert source.get_trace(trace.trace_id).trace_id == trace.trace_id
    logs = source.query_logs("payments", window(), contains="could not connect")
    assert {e.trace_id for e in logs if e.incident_id == incident} == {trace.trace_id}
