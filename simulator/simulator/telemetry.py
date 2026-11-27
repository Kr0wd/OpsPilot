"""Per-service OpenTelemetry providers (traces, metrics, logs).

Providers are instance-scoped (not the OTel globals) so several services can
run in one process for tests. Without an endpoint, telemetry is captured in
memory and can be converted to the backend's TelemetrySource contract; with
`otlp_endpoint`, it is exported over OTLP/HTTP (collector -> Prometheus, Loki,
Tempo in Phase 3).
"""

import logging
from datetime import UTC, datetime

from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
from opentelemetry.sdk._logs.export import (
    BatchLogRecordProcessor,
    InMemoryLogRecordExporter,
    SimpleLogRecordProcessor,
)
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from app.telemetry.base import LogEntry, MetricPoint, MetricSeries, Span, Trace
from app.telemetry.fixture import FixtureTelemetrySource

INCIDENT_ATTR = "incident.id"


class Telemetry:
    def __init__(self, service: str, otlp_endpoint: str | None = None) -> None:
        self.service = service
        resource = Resource.create({"service.name": service})
        self.span_exporter = self.log_exporter = self.metric_reader = None

        self.tracer_provider = TracerProvider(resource=resource)
        self.logger_provider = LoggerProvider(resource=resource)
        if otlp_endpoint:
            from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
            from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

            base = otlp_endpoint.rstrip("/")
            self.tracer_provider.add_span_processor(
                BatchSpanProcessor(OTLPSpanExporter(f"{base}/v1/traces"))
            )
            self.logger_provider.add_log_record_processor(
                BatchLogRecordProcessor(OTLPLogExporter(f"{base}/v1/logs"))
            )
            reader = PeriodicExportingMetricReader(OTLPMetricExporter(f"{base}/v1/metrics"))
        else:
            self.span_exporter = InMemorySpanExporter()
            self.log_exporter = InMemoryLogRecordExporter()
            self.metric_reader = reader = InMemoryMetricReader()
            self.tracer_provider.add_span_processor(SimpleSpanProcessor(self.span_exporter))
            self.logger_provider.add_log_record_processor(SimpleLogRecordProcessor(self.log_exporter))
        self.meter_provider = MeterProvider(resource=resource, metric_readers=[reader])

        self.tracer = self.tracer_provider.get_tracer("opspilot.simulator")
        meter = self.meter_provider.get_meter("opspilot.simulator")
        self.requests = meter.create_counter("http_server_requests_total")
        self.duration = meter.create_histogram("http_server_duration_ms", unit="ms")
        self.dependency_errors = meter.create_counter("dependency_errors_total")

        self.log = logging.getLogger(f"opspilot.sim.{service}")
        self.log.setLevel(logging.INFO)
        self.log.propagate = False
        self.log.handlers = [LoggingHandler(logger_provider=self.logger_provider)]

    def shutdown(self) -> None:
        self.tracer_provider.shutdown()
        self.meter_provider.shutdown()
        self.logger_provider.shutdown()


def _dt(unix_nano: int) -> datetime:
    return datetime.fromtimestamp(unix_nano / 1e9, tz=UTC)


def to_source(telemetries: list[Telemetry]) -> FixtureTelemetrySource:
    """Convert in-memory captured telemetry into the TelemetrySource contract."""
    metrics: list[MetricSeries] = []
    logs: list[LogEntry] = []
    spans_by_trace: dict[str, list[Span]] = {}

    for t in telemetries:
        for s in t.span_exporter.get_finished_spans():
            ctx = s.get_span_context()
            spans_by_trace.setdefault(f"{ctx.trace_id:032x}", []).append(
                Span(
                    span_id=f"{ctx.span_id:016x}",
                    parent_id=f"{s.parent.span_id:016x}" if s.parent else None,
                    service=t.service,
                    operation=s.name,
                    start=_dt(s.start_time),
                    duration_ms=(s.end_time - s.start_time) / 1e6,
                    error=s.status.status_code is StatusCode.ERROR,
                    incident_id=s.attributes.get(INCIDENT_ATTR),
                )
            )
        for rec in t.log_exporter.get_finished_logs():
            r = rec.log_record
            logs.append(
                LogEntry(
                    timestamp=_dt(r.timestamp),
                    service=t.service,
                    level="WARNING" if r.severity_text == "WARN" else r.severity_text,  # OTel names it WARN
                    message=str(r.body),
                    trace_id=f"{r.trace_id:032x}" if r.trace_id else None,
                    incident_id=(r.attributes or {}).get(INCIDENT_ATTR),
                )
            )
        data = t.metric_reader.get_metrics_data()
        for rm in data.resource_metrics if data else []:
            for sm in rm.scope_metrics:
                for m in sm.metrics:
                    for dp in m.data.data_points:
                        labels = {"service": t.service, **{k: str(v) for k, v in dp.attributes.items()}}
                        ts = _dt(dp.time_unix_nano)
                        if hasattr(dp, "count"):  # histogram -> _count / _sum series
                            metrics.append(MetricSeries(metric=f"{m.name}_count", labels=labels, points=[MetricPoint(timestamp=ts, value=dp.count)]))
                            metrics.append(MetricSeries(metric=f"{m.name}_sum", labels=labels, points=[MetricPoint(timestamp=ts, value=dp.sum)]))
                        else:
                            metrics.append(MetricSeries(metric=m.name, labels=labels, points=[MetricPoint(timestamp=ts, value=dp.value)]))

    return FixtureTelemetrySource(
        metrics=metrics, logs=logs, traces=[Trace(trace_id=k, spans=v) for k, v in spans_by_trace.items()]
    )
