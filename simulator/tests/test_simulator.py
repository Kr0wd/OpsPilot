import pytest

from simulator.stack import Stack, window
from simulator.telemetry import Telemetry

INCIDENT = "inc-42"  # Stack's default incident id


@pytest.fixture
def stack():
    return Stack()


# -- normal operation -------------------------------------------------------
def test_checkout_succeeds_and_trace_spans_all_services(stack):
    r = stack.checkout()
    assert r.status_code == 200 and r.json()["status"] == "confirmed"

    src = stack.source()
    (trace,) = src.query_traces("gateway", window())
    assert {s.service for s in trace.spans} == {"gateway", "orders", "payments"}
    assert not any(s.error for s in trace.spans)
    assert [s.parent_id for s in trace.spans].count(None) == 1  # one tree, one root
    assert src.get_trace(trace.trace_id) is not None


def test_normal_requests_emit_metrics_logs_without_incident_context(stack):
    stack.checkout()
    assert stack.request_count("payments", "200") == 1
    assert [e.level for e in stack.logs("payments")] == ["INFO"]
    series = stack.source().query_metrics("http_server_requests_total", window())
    assert all("incident.id" not in s.labels for s in series)
    spans = stack.tel["payments"].span_exporter.get_finished_spans()
    assert all("incident.id" not in s.attributes for s in spans)


def test_logs_carry_trace_id_matching_trace(stack):
    stack.checkout()
    (trace,) = stack.source().query_traces("gateway", window())
    assert {e.trace_id for e in stack.logs("payments")} == {trace.trace_id}


# -- injected failures ---------------------------------------------------------
def test_timeout_fault_orders_to_payments(stack):
    assert stack.inject("orders", "timeout", target="payments").status_code == 201
    assert stack.checkout().status_code == 502  # orders answered 504, gateway reports bad gateway
    assert stack.orders.post("/orders", json={}).status_code == 504
    errors = stack.logs("orders", contains="timeout calling payments")
    assert errors and errors[0].level == "ERROR"
    assert stack.request_count("payments", "200") == 0  # payments never reached
    traces = stack.source().query_traces("orders", window(), errors_only=True)
    assert any(s.error and s.operation.startswith("POST payments") for t in traces for s in t.spans)


def test_db_failure_on_payments(stack):
    stack.inject("payments", "db_failure")
    assert stack.checkout().status_code == 502
    assert stack.payments.post("/payments", json={}).status_code == 503
    assert stack.logs("payments", contains="could not connect to server")
    assert stack.request_count("payments", "503") == 2


def test_redis_outage_degrades_but_succeeds(stack):
    stack.inject("orders", "redis_outage")
    assert stack.checkout().status_code == 200
    (warning,) = stack.logs("orders", contains="redis")
    assert warning.level == "WARNING"
    deps = stack.source().query_metrics("dependency_errors_total", window())
    assert [(s.labels["dependency"], s.points[-1].value) for s in deps] == [("redis", 1)]


def test_config_error_fails_every_request(stack):
    stack.inject("payments", "config_error")
    r = stack.payments.post("/payments", json={})
    assert r.status_code == 500 and "PAYMENTS_API_KEY" in r.json()["error"]
    assert stack.checkout().status_code == 502


# -- incident context -------------------------------------------------------------
def test_incident_context_on_all_signals_while_fault_active(stack):
    stack.inject("payments", "db_failure")
    stack.checkout()
    tel = stack.tel["payments"]
    servers = [s for s in tel.span_exporter.get_finished_spans() if s.kind.name == "SERVER"]
    assert servers and all(s.attributes["incident.id"] == INCIDENT for s in servers)
    assert tel.log_exporter.get_finished_logs()[0].log_record.attributes["incident.id"] == INCIDENT
    series = stack.source().query_metrics("http_server_requests_total", window())
    assert {s.labels["incident.id"] for s in series if s.labels["service"] == "payments"} == {INCIDENT}


def test_fault_kind_is_not_leaked_into_telemetry(stack):
    stack.inject("payments", "db_failure")
    stack.checkout()
    for t in stack.tel.values():
        for s in t.span_exporter.get_finished_spans():
            assert "db_failure" not in str(dict(s.attributes))
        for lr in t.log_exporter.get_finished_logs():
            assert "db_failure" not in str(dict(lr.log_record.attributes)) + str(lr.log_record.body)


def test_clearing_faults_restores_service(stack):
    stack.inject("payments", "db_failure")
    assert stack.checkout().status_code == 502
    assert stack.payments.delete("/faults").status_code == 204
    assert stack.payments.get("/faults").json() == []
    assert stack.checkout().status_code == 200


# -- control endpoints --------------------------------------------------------------
def test_unsupported_or_invalid_faults_rejected(stack):
    assert stack.inject("payments", "redis_outage").status_code == 422  # payments has no cache
    assert stack.inject("gateway", "timeout").status_code == 422  # timeout needs a target
    assert stack.inject("gateway", "bogus").status_code == 422
    assert stack.payments.get("/faults").json() == []


def test_health(stack):
    assert stack.gateway.get("/health").json() == {"status": "ok", "service": "gateway"}


def test_otlp_exporters_construct_without_connecting():
    t = Telemetry("orders", otlp_endpoint="http://localhost:4318")
    assert t.span_exporter is None  # nothing captured in memory
