"""Telemetry lookups that turn adapter results into evidence items.

Each item is built only from records an adapter actually returned, after they pass the incident `Scope`
(window, incident tag, duplicates, malformed records). A backend failure never yields evidence; it is recorded as a
gap instead. Every item carries `data["provenance"]`: which backend and query produced it, over which window, for
which services/traces/incident tags, and how many records support it."""

from collections import defaultdict
from datetime import datetime

from app.agent.schemas import EvidenceItem
from app.agent.scope import Scope
from app.models import EvidenceKind
from app.telemetry.base import LogEntry, TelemetryError, TelemetrySource, TimeRange

LOG_LIMIT = 200  # entries per page
MAX_LOG_PAGES = 5  # a service's logs are read forward page by page, so a late fault is not cut off behind early noise
MAX_LOG_GROUPS = 25  # distinct (level, message) findings kept per service; the rest are counted and reported
MAX_TRACES = 5
_SEVERITY = {"CRITICAL": 3, "ERROR": 2, "WARNING": 1}
RECOVERY_TRACES = 20  # enough that the failing request itself cannot crowd out a later one
PROBLEM_LEVELS = {"WARNING", "ERROR", "CRITICAL"}


class Toolbox:
    def __init__(self, source: TelemetrySource, time_range: TimeRange, scope: Scope | None = None) -> None:
        self._source, self._range = source, time_range
        self.scope = scope or Scope(time_range, "")  # unscoped callers still get window/duplicate/malformed handling
        self.gaps: list[str] = []
        self.services: set[str] = set()  # services this investigation covers, set by triage

    def _provenance(self, kind: str, query: str, services: list[str], **extra) -> dict:
        backend = getattr(self._source, "backend_for", lambda k: type(self._source).__name__.lower())(kind)
        return {
            "backend": backend, "query": query, "services": sorted(services),
            "window": [self._range.start.isoformat(), self._range.end.isoformat()], **extra,
        }

    def error_traces(self, service: str) -> list[EvidenceItem]:
        try:
            traces = self._source.query_traces(service, self._range, errors_only=True, limit=MAX_TRACES)
        except TelemetryError as e:
            self.gaps.append(f"traces for {service}: {e}")
            return []
        items = []
        traces = self.scope.traces(traces)
        if len(traces) >= MAX_TRACES:
            self.gaps.append(f"traces for {service}: showing {MAX_TRACES} error traces; more may exist")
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
                        "provenance": self._provenance(
                            "trace", f"traces service={service} errors_only", sorted({s.service for s in t.spans}),
                            trace_ids=[t.trace_id], records=len(t.spans), first=t.spans[0].start.isoformat(),
                            last=t.spans[-1].start.isoformat(),
                            scope=self.scope.scope_of(s.incident_id for s in t.spans),
                        ),
                    },
                    key=f"trace:{t.trace_id}",
                )
            )
        return items

    def _read_logs(self, service: str, contains: str | None) -> tuple[list[LogEntry], bool]:
        """All entries of the window, page by page. Returns (entries, still_truncated)."""
        entries: list[LogEntry] = []
        start = self._range.start
        for _ in range(MAX_LOG_PAGES):
            page = self._source.query_logs(service, TimeRange(start=start, end=self._range.end), contains, LOG_LIMIT)
            entries += page
            if len(page) < LOG_LIMIT:
                return entries, False
            if page[-1].timestamp <= start:  # a full page at one instant cannot be advanced past
                break
            start = page[-1].timestamp  # inclusive: the overlap is removed as exact duplicates
        return entries, True

    def logs(self, service: str, contains: str | None = None) -> list[EvidenceItem]:
        """Warning/error logs for a service, grouped by (level, message) into one item each."""
        try:
            raw, truncated = self._read_logs(service, contains)
        except TelemetryError as e:
            self.gaps.append(f"logs for {service}: {e}")
            return []
        if truncated:
            self.gaps.append(
                f"logs for {service}: truncated at {len(raw)} entries ({MAX_LOG_PAGES} pages of {LOG_LIMIT}); "
                "later entries were not examined"
            )
        entries = self.scope.logs(service, raw)
        groups: dict[tuple[str, str], list] = defaultdict(list)
        for e in entries:
            if e.level in PROBLEM_LEVELS:
                groups[(e.level, e.message)].append(e)
        ranked = sorted(groups.items(), key=lambda g: (-_SEVERITY[g[0][0]], -len(g[1]), g[0][1]))
        if len(ranked) > MAX_LOG_GROUPS:
            self.gaps.append(
                f"logs for {service}: {len(ranked) - MAX_LOG_GROUPS} of {len(ranked)} distinct problem messages "
                f"were not examined (limit {MAX_LOG_GROUPS}; most severe and most frequent kept)"
            )
        query = f"logs service={service}" + (f" contains={contains!r}" if contains else "")
        return [
            EvidenceItem(
                kind=EvidenceKind.log,
                source_query=query,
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
                    "provenance": self._provenance(
                        "log", query, [service], records=len(es), scope=self.scope.scope_of(e.incident_id for e in es),
                        trace_ids=sorted({e.trace_id for e in es if e.trace_id})[:5],
                        first=min(e.timestamp for e in es).isoformat(), last=max(e.timestamp for e in es).isoformat(),
                    ),
                },
                key=f"log:{service}:{level}:{message}",
            )
            for (level, message), es in ranked[:MAX_LOG_GROUPS]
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
        for s in self.scope.metrics(series):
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
                        "provenance": self._provenance(
                            "metric", f"metrics {query}",
                            [v for v in (s.labels.get("service"), s.labels.get("dependency")) if v],
                            records=len(s.points), last=s.points[-1].timestamp.isoformat(),
                            scope=self.scope.scope_of([s.labels.get("incident.id")]),
                        ),
                    },
                    key=f"metric:{s.metric}:{sorted(s.labels.items())}",
                )
            )
        return items

    # ---- cross-checks and the final report ----
    def cross_check(self, items: list[EvidenceItem]) -> list[str]:
        """Conflicts between findings that should agree. Reported, never resolved by guessing."""
        out = []
        traces = {e.data["trace_id"]: set(e.data["incident_ids"]) for e in items if e.kind is EvidenceKind.trace}
        for e in items:
            if e.kind is EvidenceKind.log and e.data["incident_ids"]:
                for tid in e.data["trace_ids"]:
                    if traces.get(tid) and not traces[tid] & set(e.data["incident_ids"]):
                        out.append(f"conflict: a {e.data['service']} log cites trace {tid[:8]}, which is tagged for a different incident")
        seen = {e.data["service"] for e in items if e.kind is EvidenceKind.log} | {
            sv for e in items if e.kind is EvidenceKind.trace for sv in e.data["services"]}
        for e in items:
            if e.kind is not EvidenceKind.metric or e.data["metric"] != "http_server_requests_total":
                continue
            code, svc = e.data["labels"].get("status_code", ""), e.data["labels"].get("service")
            if code.startswith("5") and e.data["value"] > 0 and svc and svc not in seen:
                out.append(f"conflict: metrics report {code} responses from {svc} but no log or trace evidence from it was found")
        return sorted(set(out))

    def missing(self, services: set[str]) -> list[str]:
        """Services in scope from which no telemetry of any kind arrived: missing, delayed, or truly silent."""
        return [f"no telemetry of any kind was received from {s} in the window (missing, not yet ingested, or silent)"
                for s in sorted(services - self.scope.services_seen)]

    def finish(self, items: list[EvidenceItem], services: set[str]) -> None:
        """Append what scoping excluded, what conflicts and what is missing. Call once, when evidence is final."""
        found = self.missing(services) + self.cross_check(items) + self.scope.report()
        self.gaps += [g for g in found if g not in self.gaps]
