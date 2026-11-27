from datetime import UTC, datetime, timedelta

import pytest

from app.telemetry.base import (
    LogEntry,
    MetricPoint,
    MetricSeries,
    Span,
    TelemetrySource,
    TimeRange,
    Trace,
)
from app.telemetry.fixture import FixtureTelemetrySource

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def at(minutes: int) -> datetime:
    return T0 + timedelta(minutes=minutes)


WINDOW = TimeRange(start=at(0), end=at(10))


@pytest.fixture
def source() -> FixtureTelemetrySource:
    return FixtureTelemetrySource(
        metrics=[
            MetricSeries(
                metric="error_rate",
                labels={"service": "payments"},
                points=[MetricPoint(timestamp=at(m), value=m / 10) for m in (0, 5, 20)],
            )
        ],
        logs=[
            LogEntry(timestamp=at(3), service="payments", level="ERROR", message="db timeout"),
            LogEntry(timestamp=at(1), service="payments", level="INFO", message="started"),
            LogEntry(timestamp=at(2), service="orders", level="ERROR", message="db timeout"),
            LogEntry(timestamp=at(30), service="payments", level="ERROR", message="late"),
        ],
        traces=[
            Trace(
                trace_id="t-ok",
                spans=[Span(span_id="1", service="payments", operation="pay", start=at(1), duration_ms=5)],
            ),
            Trace(
                trace_id="t-err",
                spans=[
                    Span(span_id="2", service="orders", operation="order", start=at(2), duration_ms=9),
                    Span(
                        span_id="3",
                        parent_id="2",
                        service="payments",
                        operation="pay",
                        start=at(2),
                        duration_ms=8,
                        error=True,
                    ),
                ],
            ),
        ],
    )


def test_fixture_is_a_telemetry_source(source):
    assert isinstance(source, TelemetrySource)


def test_cannot_instantiate_abstract_interface():
    with pytest.raises(TypeError):
        TelemetrySource()  # type: ignore[abstract]


def test_metrics_filtered_by_name_and_window(source):
    (series,) = source.query_metrics("error_rate", WINDOW)
    assert [p.value for p in series.points] == [0.0, 0.5]
    assert source.query_metrics("unknown", WINDOW) == []


def test_logs_filtered_sorted_and_limited(source):
    logs = source.query_logs("payments", WINDOW)
    assert [e.message for e in logs] == ["started", "db timeout"]
    assert [e.message for e in source.query_logs("payments", WINDOW, contains="timeout")] == ["db timeout"]
    assert len(source.query_logs("payments", WINDOW, limit=1)) == 1


def test_traces_by_service_and_errors_only(source):
    assert {t.trace_id for t in source.query_traces("payments", WINDOW)} == {"t-ok", "t-err"}
    assert [t.trace_id for t in source.query_traces("payments", WINDOW, errors_only=True)] == ["t-err"]
    assert source.query_traces("missing", WINDOW) == []


def test_get_trace(source):
    assert source.get_trace("t-err").trace_id == "t-err"
    assert source.get_trace("nope") is None
