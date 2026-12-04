import httpx

from app.config import Settings
from app.telemetry.base import LogEntry, MetricSeries, TelemetrySource, TimeRange, Trace
from app.telemetry.loki import LokiLogs
from app.telemetry.prometheus import PrometheusMetrics
from app.telemetry.tempo import TempoTraces


class StackTelemetrySource(TelemetrySource):
    """TelemetrySource over Prometheus (metrics), Loki (logs) and Tempo (traces).

    Backend failures surface as TelemetryError subclasses, never as empty results."""

    def __init__(self, metrics: PrometheusMetrics, logs: LokiLogs, traces: TempoTraces) -> None:
        self._metrics, self._logs, self._traces = metrics, logs, traces

    @classmethod
    def from_settings(cls, s: Settings, client: httpx.Client | None = None) -> "StackTelemetrySource":
        client = client or httpx.Client(timeout=s.telemetry_timeout_s)
        return cls(
            PrometheusMetrics(s.prometheus_url, client),
            LokiLogs(s.loki_url, client),
            TempoTraces(s.tempo_url, client),
        )

    def backend_for(self, kind: str) -> str:
        return {"log": "loki", "trace": "tempo", "metric": "prometheus"}[kind]

    def query_metrics(self, query: str, time_range: TimeRange) -> list[MetricSeries]:
        return self._metrics.query_metrics(query, time_range)

    def query_logs(
        self, service: str, time_range: TimeRange, contains: str | None = None, limit: int = 100
    ) -> list[LogEntry]:
        return self._logs.query_logs(service, time_range, contains, limit)

    def query_traces(
        self, service: str, time_range: TimeRange, errors_only: bool = False, limit: int = 20
    ) -> list[Trace]:
        return self._traces.query_traces(service, time_range, errors_only, limit)

    def get_trace(self, trace_id: str) -> Trace | None:
        return self._traces.get_trace(trace_id)
