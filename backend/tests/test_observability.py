"""OpsPilot's own telemetry, captured with in-memory exporters (installed as the process-wide OTel providers)."""

import httpx
import pytest
from fastapi.testclient import TestClient
from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app import observability
from app.agent.llm import StubLLM
from app.api.investigations import get_investigation_llm, get_telemetry_source
from app.api.recovery import get_executor
from app.config import Settings
from app.telemetry.base import TelemetryUnavailable, TimeRange
from app.telemetry.stack import StackTelemetrySource
from tests.conftest import auth
from tests.test_agent import RANGE, db_failure_source
from tests.test_recovery import FakeExecutor, proposal


@pytest.fixture(scope="module")
def exporters():
    spans = InMemorySpanExporter()
    reader = InMemoryMetricReader()
    tp = TracerProvider()
    tp.add_span_processor(SimpleSpanProcessor(spans))
    trace.set_tracer_provider(tp)
    metrics.set_meter_provider(MeterProvider(metric_readers=[reader]))
    return spans, reader


@pytest.fixture
def obs(exporters):
    spans, reader = exporters
    spans.clear()
    return spans, reader


def counter(reader, name: str, **labels) -> float:
    data = reader.get_metrics_data()
    total = 0.0
    for rm in data.resource_metrics if data else []:
        for sm in rm.scope_metrics:
            for m in sm.metrics:
                if m.name == name:
                    for dp in m.data.data_points:
                        if all(dp.attributes.get(k) == v for k, v in labels.items()):
                            total += getattr(dp, "value", getattr(dp, "count", 0))
    return total


def names(spans) -> list[str]:
    return [s.name for s in spans.get_finished_spans()]


# -- HTTP -------------------------------------------------------------------------------
def server_spans(spans, name):
    return [s for s in spans.get_finished_spans() if s.kind == trace.SpanKind.SERVER and s.name == name]


def test_requests_get_a_server_span_by_route_template_and_request_metrics(client, obs):
    spans, reader = obs
    route = "/incidents/{incident_id}"
    before = counter(reader, "opspilot_http_requests_total", route=route, status_code="404")
    inc_id = "00000000-0000-0000-0000-000000000000"
    assert client.get(f"/incidents/{inc_id}").status_code == 404

    (span,) = server_spans(spans, f"GET {route}")  # FastAPI's own span: exactly one per request
    assert span.name.count(inc_id) == 0 and span.attributes["http.route"] == route
    assert span.attributes["http.response.status_code"] == 404
    assert counter(reader, "opspilot_http_requests_total", route=route, status_code="404") == before + 1
    # the metric label is the template, so ids and tokens can never become label values
    assert counter(reader, "opspilot_http_requests_total", route=f"/incidents/{inc_id}") == 0
    assert counter(reader, "opspilot_http_request_duration_ms", route=route) >= 1


def test_health_checks_are_excluded_from_request_metrics(client, obs):
    _, reader = obs
    client.get("/health")
    client.get("/health/ready")
    assert counter(reader, "opspilot_http_requests_total", route="/health") == 0
    assert counter(reader, "opspilot_http_requests_total", route="/health/ready") == 0


def test_authentication_failures_are_counted_by_reason(client, obs):
    _, reader = obs
    un = counter(reader, "opspilot_auth_failures_total", reason="unauthenticated")
    fo = counter(reader, "opspilot_auth_failures_total", reason="forbidden")
    TestClient(client.app).get("/incidents")
    TestClient(client.app, headers=auth("vera")).post("/incidents", json={"title": "t", "service": "s", "severity": "low"})
    assert counter(reader, "opspilot_auth_failures_total", reason="unauthenticated") == un + 1
    assert counter(reader, "opspilot_auth_failures_total", reason="forbidden") == fo + 1


# -- investigation workflow ------------------------------------------------------------------
def test_investigation_emits_a_run_span_with_a_child_span_per_workflow_stage(client, obs):
    spans, reader = obs
    client.app.dependency_overrides[get_telemetry_source] = db_failure_source
    client.app.dependency_overrides[get_investigation_llm] = StubLLM
    before = counter(reader, "opspilot_investigations_total", outcome="root_cause_identified")
    iid = client.post("/incidents", json={"title": "t", "service": "payments", "severity": "high"}).json()["id"]
    assert client.post(f"/incidents/{iid}/investigations").status_code == 201

    all_spans = list(spans.get_finished_spans())
    finished = {s.name: s for s in all_spans}
    by_id = {s.context.span_id: s for s in all_spans}
    run = finished["investigation.run"]
    assert run.attributes["investigation.outcome"] == "root_cause_identified"
    assert run.attributes["investigation.evidence"] >= 3 and run.attributes["investigation.hypotheses"] == 1
    for stage in ("triage", "hypothesize", "gather", "correlate", "conclude"):
        node = finished[f"agent.{stage}"]
        assert node.parent is not None and node.parent.span_id == run.context.span_id, stage
    # the whole investigation is part of the HTTP request's trace
    (request,) = server_spans(spans, "POST /incidents/{incident_id}/investigations")
    ancestor, chain = run, []
    while ancestor.parent is not None:
        ancestor = by_id[ancestor.parent.span_id]
        chain.append(ancestor.name)
    assert ancestor.context.span_id == request.context.span_id, chain
    assert counter(reader, "opspilot_investigations_total", outcome="root_cause_identified") == before + 1


# -- telemetry backends ------------------------------------------------------------------------
def test_backend_queries_are_spans_and_outcome_metrics(obs):
    spans, reader = obs
    ok_before = counter(reader, "opspilot_telemetry_queries_total", backend="prometheus", outcome="ok")
    down_before = counter(reader, "opspilot_telemetry_queries_total", backend="loki", outcome="unavailable")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.port == 9090:
            return httpx.Response(200, json={"status": "success", "data": {"result": []}})
        raise httpx.ConnectError("refused")

    source = StackTelemetrySource.from_settings(Settings(), httpx.Client(transport=httpx.MockTransport(handler)))
    assert source.query_metrics("up", TimeRange(start=RANGE.start, end=RANGE.end)) == []
    with pytest.raises(TelemetryUnavailable):
        source.query_logs("payments", RANGE)

    by_backend = {s.attributes["telemetry.backend"]: s for s in spans.get_finished_spans() if s.name == "telemetry.query"}
    assert set(by_backend) == {"prometheus", "loki"}
    assert by_backend["loki"].status.status_code == trace.StatusCode.ERROR  # failure visible on the trace
    assert counter(reader, "opspilot_telemetry_queries_total", backend="prometheus", outcome="ok") == ok_before + 1
    assert counter(reader, "opspilot_telemetry_queries_total", backend="loki", outcome="unavailable") == down_before + 1


# -- recovery ------------------------------------------------------------------------------------
def test_recovery_lifecycle_events_are_counted(client, db, obs):
    _, reader = obs
    client.app.dependency_overrides[get_executor] = lambda: FakeExecutor()
    names_ = ("proposal.created", "proposal.approved", "action.executing", "action.executed", "action.blocked")
    before = {n: counter(reader, "opspilot_recovery_events_total", event=n) for n in names_}
    p = proposal(client, db)
    client.post(f"/proposals/{p['id']}/execute")  # blocked: not approved
    client.post(f"/proposals/{p['id']}/approve", json={"comment": "ok"})
    client.post(f"/proposals/{p['id']}/execute")
    for n in names_:
        assert counter(reader, "opspilot_recovery_events_total", event=n) == before[n] + 1, n


def test_setup_without_an_endpoint_is_a_noop():
    assert observability.setup(None)() is None
