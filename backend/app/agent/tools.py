"""Telemetry lookups that turn adapter results into evidence items.

Each item is built only from records an adapter actually returned. A backend
failure never yields evidence; it is recorded as a gap instead."""

from collections import defaultdict
from datetime import datetime

from app.agent.schemas import EvidenceItem
from app.models import EvidenceKind
from app.telemetry.base import TelemetryError, TelemetrySource, TimeRange

LOG_LIMIT = 200
MAX_TRACES = 5
RECOVERY_TRACES = 20  # enough that the failing request itself cannot crowd out a later one
PROBLEM_LEVELS = {"WARNING", "ERROR", "CRITICAL"}


class Toolbox:
    def __init__(self, source: TelemetrySource, time_range: TimeRange) -> None:
        self._source, self._range = source, time_range
        self.gaps: list[str] = []

    def error_traces(self, service: str) -> list[EvidenceItem]:
        try:
            traces = self._source.query_traces(service, self._range, errors_only=True, limit=MAX_TRACES)
        except TelemetryError as e:
            self.gaps.append(f"traces for {service}: {e}")
            return []
        items = []
        for t in traces:
            errors = [s for s in t.spans if s.error]
            by_service: dict[str, list[str]] = defaultdict(list)
            for s in errors:
                by_service[s.service].append(s.operation)
            items.append(
                EvidenceItem(
                    kind=EvidenceKind.trace,
                    source_query=f"traces service={service} errors_only",
                    summary=f"trace {t.trace_id[:8]}: errors in "
                    + "; ".join(f"{svc} ({', '.join(ops)})" for svc, ops in by_service.items()),
                    data={
                        "trace_id": t.trace_id,
                        "services": sorted({s.service for s in t.spans}),
                        "error_spans": [
                            {"span_id": s.span_id, "service": s.service, "operation": s.operation}
                            for s in errors
                        ],
                        "incident_ids": sorted({s.incident_id for s in t.spans if s.incident_id}),
                    },
                    key=f"trace:{t.trace_id}",
                )
            )
        return items

    def logs(self, service: str, contains: str | None = None) -> list[EvidenceItem]:
        """Warning/error logs for a service, grouped by (level, message) into one item each."""
        try:
            entries = self._source.query_logs(service, self._range, contains, LOG_LIMIT)
        except TelemetryError as e:
            self.gaps.append(f"logs for {service}: {e}")
            return []
        if len(entries) >= LOG_LIMIT:
            self.gaps.append(f"logs for {service}: truncated at {LOG_LIMIT} entries")
        groups: dict[tuple[str, str], list] = defaultdict(list)
        for e in entries:
            if e.level in PROBLEM_LEVELS:
                groups[(e.level, e.message)].append(e)
        return [
            EvidenceItem(
                kind=EvidenceKind.log,
                source_query=f"logs service={service}" + (f" contains={contains!r}" if contains else ""),
                summary=f"{service} {level} x{len(es)}: {message}",
                data={
                    "service": service,
                    "level": level,
                    "message": message,
                    "count": len(es),
                    "first": min(e.timestamp for e in es).isoformat(),
                    "last": max(e.timestamp for e in es).isoformat(),
                    "trace_ids": sorted({e.trace_id for e in es if e.trace_id})[:5],
                    "incident_ids": sorted({e.incident_id for e in es if e.incident_id}),
                },
                key=f"log:{service}:{level}:{message}",
            )
            for (level, message), es in groups.items()
        ]

    def served_traffic_after(self, service: str, since: datetime) -> bool:
        """True if a request that reached `service` started after `since`. Used to tell a fault that stopped
        from one that merely stopped being observed: silence only counts as recovery if traffic kept flowing.
        A failed lookup is a gap and answers False (recovery is never assumed)."""
        try:
            traces = self._source.query_traces(service, TimeRange(start=since, end=self._range.end), limit=RECOVERY_TRACES)
        except TelemetryError as e:
            self.gaps.append(f"recovery check for {service}: {e}")
            return False
        return any(min(s.start for s in t.spans) > since for t in traces if t.spans)

    def logs_truncated(self, service: str) -> bool:
        return any(g.startswith(f"logs for {service}: truncated") for g in self.gaps)

    def metrics(self, query: str) -> list[EvidenceItem]:
        """One item per series. Request counters keep only non-2xx series (the problem signal)."""
        try:
            series = self._source.query_metrics(query, self._range)
        except TelemetryError as e:
            self.gaps.append(f"metrics {query!r}: {e}")
            return []
        items = []
        for s in series:
            if not s.points:
                continue
            code = s.labels.get("status_code", "")
            if s.metric == "http_server_requests_total" and code.startswith("2"):
                continue
            value = s.points[-1].value
            label_text = ",".join(f"{k}={v}" for k, v in sorted(s.labels.items()) if k != "incident.id")
            items.append(
                EvidenceItem(
                    kind=EvidenceKind.metric,
                    source_query=f"metrics {query}",
                    summary=f"{s.metric}{{{label_text}}} = {value:g}",
                    data={
                        "metric": s.metric,
                        "labels": s.labels,
                        "incident_ids": [s.labels["incident.id"]] if "incident.id" in s.labels else [],
                        "value": value,
                        "timestamp": s.points[-1].timestamp.isoformat(),
                    },
                    key=f"metric:{s.metric}:{sorted(s.labels.items())}",
                )
            )
        return items
