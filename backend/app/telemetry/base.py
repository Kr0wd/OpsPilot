"""Backend-agnostic telemetry contract.

Later phases implement this over Prometheus (metrics), Loki (logs) and Tempo
(traces). The agent only ever depends on these types.
"""

from abc import ABC, abstractmethod
from datetime import datetime

from pydantic import BaseModel, Field


class TelemetryError(Exception):
    """A telemetry backend could not answer. Never swallowed into an empty result:
    'no data' and 'could not ask' must stay distinguishable for the agent."""

    def __init__(self, backend: str, message: str) -> None:
        super().__init__(f"{backend}: {message}")
        self.backend = backend


class TelemetryUnavailable(TelemetryError):
    """Backend unreachable, timed out, or failing (5xx)."""


class TelemetryQueryError(TelemetryError):
    """Backend rejected the query (4xx / error response); retrying will not help."""


class TimeRange(BaseModel):
    start: datetime
    end: datetime


class MetricPoint(BaseModel):
    timestamp: datetime
    value: float


class MetricSeries(BaseModel):
    metric: str
    labels: dict[str, str] = Field(default_factory=dict)
    points: list[MetricPoint]


class LogEntry(BaseModel):
    timestamp: datetime
    service: str
    level: str
    message: str
    trace_id: str | None = None
    incident_id: str | None = None


class Span(BaseModel):
    span_id: str
    parent_id: str | None = None
    service: str
    operation: str
    start: datetime
    duration_ms: float
    error: bool = False
    incident_id: str | None = None


class Trace(BaseModel):
    trace_id: str
    spans: list[Span]


class TelemetrySource(ABC):
    @abstractmethod
    def query_metrics(self, query: str, time_range: TimeRange) -> list[MetricSeries]:
        """Run a backend-native metric query (PromQL for Prometheus)."""

    @abstractmethod
    def query_logs(
        self, service: str, time_range: TimeRange, contains: str | None = None, limit: int = 100
    ) -> list[LogEntry]:
        """Return logs for a service, oldest first, optionally filtered by substring."""

    @abstractmethod
    def query_traces(
        self, service: str, time_range: TimeRange, errors_only: bool = False, limit: int = 20
    ) -> list[Trace]:
        """Return traces that touch a service."""

    @abstractmethod
    def get_trace(self, trace_id: str) -> Trace | None:
        """Return a single trace by id, or None if unknown."""
