"""Adapter unit tests against controlled responses (shapes captured from real
Prometheus 3.1, Loki 3.4 and Tempo 2.7 responses). Live-stack verification lives
in simulator/tests/test_stack_integration.py."""

import base64
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.config import Settings
from app.telemetry.base import (
    TelemetryQueryError,
    TelemetrySource,
    TelemetryUnavailable,
    TimeRange,
)
from app.telemetry.stack import StackTelemetrySource

T0 = datetime(2026, 1, 1, tzinfo=UTC)
WINDOW = TimeRange(start=T0, end=T0 + timedelta(minutes=10))
TRACE_ID = "30f8cf85a722eff55982bea8c1bbcbe0"


def b64(hex_id: str) -> str:
    return base64.b64encode(bytes.fromhex(hex_id)).decode()


def make(handler) -> tuple[StackTelemetrySource, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    client = httpx.Client(transport=httpx.MockTransport(wrapped))
    return StackTelemetrySource.from_settings(Settings(), client), seen


def ok(body: dict) -> httpx.Response:
    return httpx.Response(200, json=body)


def test_is_a_telemetry_source():
    source, _ = make(lambda r: ok({}))
    assert isinstance(source, TelemetrySource)


# -- Prometheus ---------------------------------------------------------------
PROM_LABELS = {
    "__name__": "http_server_requests_total",
    "instance": "abc",
    "job": "payments",
    "service_instance_id": "abc",
    "service_name": "payments",
    "status_code": "503",
    "incident_id": "inc-1",
    "telemetry_sdk_name": "opentelemetry",
}


def test_prometheus_series_translated_to_contract():
    def handler(r):
        assert r.url.path == "/api/v1/query_range"
        assert r.url.params["query"] == "http_server_requests_total"
        ts = T0.timestamp()
        return ok(
            {
                "status": "success",
                "data": {
                    "resultType": "matrix",
                    "result": [
                        {"metric": PROM_LABELS, "values": [[ts, "1"], [ts + 5, "NaN"], [ts + 10, "3"]]},
                        {"metric": {"__name__": "x", "service_name": "gone"}, "values": [[ts, "NaN"]]},
                    ],
                },
            }
        )

    source, _ = make(handler)
    (series,) = source.query_metrics("http_server_requests_total", WINDOW)
    assert series.metric == "http_server_requests_total"
    assert series.labels == {"service": "payments", "status_code": "503", "incident.id": "inc-1"}
    assert [p.value for p in series.points] == [1.0, 3.0]  # NaN sample dropped, all-NaN series omitted
    assert series.points[0].timestamp == T0


def test_prometheus_aggregation_without_name_uses_query_as_metric():
    body = {"status": "success", "data": {"result": [{"metric": {}, "values": [[T0.timestamp(), "2"]]}]}}
    source, _ = make(lambda r: ok(body))
    assert source.query_metrics("sum(up)", WINDOW)[0].metric == "sum(up)"


def test_prometheus_error_body_is_query_error():
    source, _ = make(lambda r: ok({"status": "error", "error": "parse error"}))
    with pytest.raises(TelemetryQueryError, match="parse error"):
        source.query_metrics("(((", WINDOW)


def test_prometheus_http_400_is_query_error():
    source, _ = make(lambda r: httpx.Response(400, text="bad_data"))
    with pytest.raises(TelemetryQueryError):
        source.query_metrics("(((", WINDOW)


# -- Loki -------------------------------------------------------------------------
def stream(ts: datetime, line: str, **labels):
    return {
        "stream": {"service_name": "payments", **labels},
        "values": [[str(int(ts.timestamp() * 1e9)), line]],
    }


def test_loki_logs_translated_sorted_and_context_preserved():
    def handler(r):
        assert r.url.path == "/loki/api/v1/query_range"
        assert r.url.params["query"] == '{service_name="payments"} |= "a \\"quoted\\" word"'
        assert r.url.params["direction"] == "forward"
        return ok(
            {
                "status": "success",
                "data": {
                    "resultType": "streams",
                    "result": [
                        stream(T0 + timedelta(seconds=2), "late", severity_text="WARN", trace_id="t1", incident_id="inc-1"),
                        stream(T0 + timedelta(seconds=1), "early", severity_text="ERROR", detected_level="error"),
                        stream(T0 + timedelta(seconds=3), "no severity", detected_level="info"),
                    ],
                },
            }
        )

    source, _ = make(handler)
    logs = source.query_logs("payments", WINDOW, contains='a "quoted" word')
    assert [e.message for e in logs] == ["early", "late", "no severity"]
    assert [e.level for e in logs] == ["ERROR", "WARNING", "INFO"]
    assert (logs[1].trace_id, logs[1].incident_id, logs[1].service) == ("t1", "inc-1", "payments")
    assert logs[0].incident_id is None  # absent context stays absent, never invented
    assert logs[0].timestamp == T0 + timedelta(seconds=1)


def test_loki_limit_applied():
    result = [stream(T0 + timedelta(seconds=i), f"m{i}") for i in range(5)]
    source, seen = make(lambda r: ok({"status": "success", "data": {"result": result}}))
    assert len(source.query_logs("payments", WINDOW, limit=2)) == 2
    assert seen[0].url.params["limit"] == "2"


# -- Tempo --------------------------------------------------------------------------
def tempo_trace() -> dict:
    ns = int(T0.timestamp() * 1e9)

    def span(sid, parent, name, error=False, incident=None):
        s = {
            "traceId": b64(TRACE_ID),
            "spanId": b64(sid),
            "name": name,
            "startTimeUnixNano": str(ns),
            "endTimeUnixNano": str(ns + 5_000_000),
            "attributes": [],
        }
        if parent:
            s["parentSpanId"] = b64(parent)
        if error:
            s["status"] = {"code": "STATUS_CODE_ERROR"}
        if incident:
            s["attributes"].append({"key": "incident.id", "value": {"stringValue": incident}})
        return s

    def batch(service, *spans):
        return {
            "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service}}]},
            "scopeSpans": [{"scope": {"name": "x"}, "spans": list(spans)}],
        }

    return {
        "batches": [
            batch("gateway", span("1111111111111111", None, "POST /checkout", error=True)),
            batch("payments", span("2222222222222222", "1111111111111111", "POST /payments", True, "inc-1")),
        ]
    }


def test_tempo_get_trace_decodes_ids_and_context():
    source, seen = make(lambda r: ok(tempo_trace()))
    trace = source.get_trace(TRACE_ID)
    assert seen[0].url.path == f"/api/traces/{TRACE_ID}"
    gw, pay = trace.spans
    assert (gw.span_id, gw.parent_id, gw.service, gw.error) == ("1111111111111111", None, "gateway", True)
    assert (pay.parent_id, pay.service, pay.incident_id) == ("1111111111111111", "payments", "inc-1")
    assert pay.duration_ms == 5.0 and gw.incident_id is None


def test_tempo_search_then_fetch_with_traceql():
    def handler(r):
        if r.url.path == "/api/search":
            assert r.url.params["q"] == '{ resource.service.name = "payments" } && { status = error }'
            return ok({"traces": [{"traceID": TRACE_ID}, {"traceID": "f" * 32}]})
        if TRACE_ID in r.url.path:
            return ok(tempo_trace())
        return httpx.Response(404)  # second trace expired between search and fetch

    source, _ = make(handler)
    traces = source.query_traces("payments", WINDOW, errors_only=True)
    assert [t.trace_id for t in traces] == [TRACE_ID]


def test_tempo_unknown_trace_is_none_and_invalid_id_never_hits_backend():
    source, seen = make(lambda r: httpx.Response(404))
    assert source.get_trace("a" * 32) is None
    assert source.get_trace("../../etc/passwd") is None
    assert len(seen) == 1


# -- unavailable backends / timeouts -----------------------------------------------------
@pytest.mark.parametrize(
    "call",
    [
        lambda s: s.query_metrics("up", WINDOW),
        lambda s: s.query_logs("payments", WINDOW),
        lambda s: s.query_traces("payments", WINDOW),
        lambda s: s.get_trace(TRACE_ID),
    ],
)
@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectError("refused"),
        httpx.ReadTimeout("slow"),
        httpx.Response(503),
        httpx.Response(200, text="<html>not json</html>"),
    ],
)
def test_backend_failures_raise_unavailable_not_empty(call, failure):
    def handler(r):
        if isinstance(failure, Exception):
            raise failure
        return failure

    source, _ = make(handler)
    with pytest.raises(TelemetryUnavailable):
        call(source)


def test_real_closed_port_is_unavailable_quickly():
    s = Settings(prometheus_url="http://127.0.0.1:1", telemetry_timeout_s=1.0)
    with pytest.raises(TelemetryUnavailable, match="prometheus"):
        StackTelemetrySource.from_settings(s).query_metrics("up", WINDOW)


def test_error_carries_backend_name():
    source, _ = make(lambda r: httpx.Response(503))
    with pytest.raises(TelemetryUnavailable) as exc:
        source.query_logs("payments", WINDOW)
    assert exc.value.backend == "loki"
