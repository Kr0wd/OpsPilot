from app.telemetry.base import (
    LogEntry,
    MetricSeries,
    TelemetrySource,
    TimeRange,
    Trace,
)


class FixtureTelemetrySource(TelemetrySource):
    """In-memory source holding pre-recorded telemetry. Used for tests and offline dev.

    Metric queries match series by exact metric name; there is no query language.
    """

    def __init__(
        self,
        metrics: list[MetricSeries] | None = None,
        logs: list[LogEntry] | None = None,
        traces: list[Trace] | None = None,
    ) -> None:
        self._metrics = metrics or []
        self._logs = logs or []
        self._traces = traces or []

    def query_metrics(self, query: str, time_range: TimeRange) -> list[MetricSeries]:
        result = []
        for s in self._metrics:
            if s.metric != query:
                continue
            points = [p for p in s.points if time_range.start <= p.timestamp <= time_range.end]
            result.append(s.model_copy(update={"points": points}))
        return result

    def query_logs(
        self, service: str, time_range: TimeRange, contains: str | None = None, limit: int = 100
    ) -> list[LogEntry]:
        matches = [
            e
            for e in self._logs
            if e.service == service
            and time_range.start <= e.timestamp <= time_range.end
            and (contains is None or contains in e.message)
        ]
        return sorted(matches, key=lambda e: e.timestamp)[:limit]

    def query_traces(
        self, service: str, time_range: TimeRange, errors_only: bool = False, limit: int = 20
    ) -> list[Trace]:
        result = []
        for t in self._traces:
            spans = [
                s
                for s in t.spans
                if s.service == service and time_range.start <= s.start <= time_range.end
            ]
            if not spans or (errors_only and not any(s.error for s in t.spans)):
                continue
            result.append(t)
        return result[:limit]

    def get_trace(self, trace_id: str) -> Trace | None:
        return next((t for t in self._traces if t.trace_id == trace_id), None)
