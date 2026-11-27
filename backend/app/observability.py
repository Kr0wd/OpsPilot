"""OpsPilot's own telemetry (traces, metrics, logs) over OpenTelemetry.

Call sites use the global OpenTelemetry API, which is a no-op until `setup()` installs SDK providers
(only when OPSPILOT_OTLP_ENDPOINT is set). Metric names are prefixed `opspilot_`; the resource is
`service.name=opspilot-backend`, so the stack's collector, Prometheus, Loki and Tempo carry it like any
other service."""

import logging
import time
from collections.abc import Callable
from contextlib import contextmanager

from opentelemetry import metrics, trace

log = logging.getLogger("opspilot")
_meter = metrics.get_meter("opspilot.backend")

_requests = _meter.create_counter("opspilot_http_requests_total", description="HTTP requests handled")
_request_ms = _meter.create_histogram("opspilot_http_request_duration_ms", unit="ms")
_investigations = _meter.create_counter("opspilot_investigations_total", description="Investigations by outcome")
_investigation_ms = _meter.create_histogram("opspilot_investigation_duration_ms", unit="ms")
_telemetry_queries = _meter.create_counter("opspilot_telemetry_queries_total", description="Backend telemetry queries")
_telemetry_ms = _meter.create_histogram("opspilot_telemetry_query_duration_ms", unit="ms")
_recovery_events = _meter.create_counter("opspilot_recovery_events_total", description="Recovery lifecycle events")
_auth_failures = _meter.create_counter("opspilot_auth_failures_total", description="Denied requests")

_UNMEASURED_PREFIX = "/health"  # container health checks would otherwise dominate the request metrics


def tracer() -> trace.Tracer:
    return trace.get_tracer("opspilot.backend")


@contextmanager
def span(name: str, **attributes):
    """A child span of the current one. Exceptions are recorded and re-raised."""
    with tracer().start_as_current_span(name, attributes=attributes) as s:
        yield s


def count_auth_failure(reason: str) -> None:
    _auth_failures.add(1, {"reason": reason})


def record_telemetry_query(backend: str, outcome: str, seconds: float) -> None:
    _telemetry_queries.add(1, {"backend": backend, "outcome": outcome})
    _telemetry_ms.record(seconds * 1000, {"backend": backend})


def record_investigation(outcome: str, seconds: float) -> None:
    _investigations.add(1, {"outcome": outcome})
    _investigation_ms.record(seconds * 1000, {"outcome": outcome})


def record_recovery_event(event: str) -> None:
    _recovery_events.add(1, {"event": event})


def traced_node(name: str, fn: Callable) -> Callable:
    """Wrap a LangGraph node so each workflow stage is a span."""

    def run(state):
        with span(f"agent.{name}"):
            return fn(state)

    return run


def instrument_app(app) -> None:
    """Request metrics for every route (health checks excluded).

    HTTP spans are not created here: FastAPI emits its own server span (plus endpoint/dependency spans)
    whenever a tracer provider is installed, and a second one would only duplicate it."""

    @app.middleware("http")
    async def observe(request, call_next):
        if request.url.path.startswith(_UNMEASURED_PREFIX):
            return await call_next(request)
        started = time.perf_counter()
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
            return response
        finally:
            route = request.scope.get("route")
            path = route.path if route else "unmatched"  # template, never the raw URL (no ids/tokens in labels)
            attrs = {"method": request.method, "route": path, "status_code": str(status_code)}
            _requests.add(1, attrs)
            _request_ms.record((time.perf_counter() - started) * 1000, attrs)


def setup(otlp_endpoint: str | None) -> Callable[[], None]:
    """Install exporting providers if an endpoint is configured. Returns a shutdown function."""
    if not otlp_endpoint:
        return lambda: None

    from opentelemetry._logs import set_logger_provider
    from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
    from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    base = otlp_endpoint.rstrip("/")
    resource = Resource.create({"service.name": "opspilot-backend"})

    tracer_provider = TracerProvider(resource=resource)
    tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(f"{base}/v1/traces")))
    trace.set_tracer_provider(tracer_provider)

    meter_provider = MeterProvider(
        resource=resource, metric_readers=[PeriodicExportingMetricReader(OTLPMetricExporter(f"{base}/v1/metrics"))]
    )
    metrics.set_meter_provider(meter_provider)

    logger_provider = LoggerProvider(resource=resource)
    logger_provider.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter(f"{base}/v1/logs")))
    set_logger_provider(logger_provider)
    log.setLevel(logging.INFO)
    log.addHandler(LoggingHandler(logger_provider=logger_provider))

    def shutdown() -> None:
        tracer_provider.shutdown()
        meter_provider.shutdown()
        logger_provider.shutdown()

    return shutdown
