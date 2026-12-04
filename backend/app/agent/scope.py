"""Incident scoping for telemetry (Phase D).

An adapter answers "what did service X emit between A and B"; it cannot know which incident that belongs to and may
return records outside the window, other incidents' records, duplicates or broken records. Everything that becomes
evidence passes through `Scope` first. Rules, all deterministic:

* window: a record is kept only if start <= timestamp <= end (both ends inclusive). Naive timestamps are ambiguous
  and count as malformed. A trace is kept if any of its spans starts inside the window.
* service: a log whose service differs from the one queried is malformed.
* incident tag: the incident's own tags are its id and its optional `telemetry_ref`. Scoping is STRICT when a
  `telemetry_ref` is set or any record carries the incident's own id: records tagged for a different incident are
  excluded. Otherwise nothing can be proven foreign, so tagged records are kept and the mixture is reported.
  Untagged records are always kept (they cannot be proven foreign) and labelled `untagged` in their provenance.
* duplicates: byte-identical log entries, repeated spans, repeated traces and repeated metric series are collapsed.
* malformed: empty ids/messages, negative durations, non-finite metric values.

Nothing is dropped silently: every exclusion is counted and `report()` turns the counts into human-readable gaps."""

import math
from collections import Counter
from collections.abc import Iterable
from datetime import datetime

from app.telemetry.base import LogEntry, MetricSeries, TimeRange, Trace


def _aware(t: datetime) -> bool:
    return t.tzinfo is not None and t.utcoffset() is not None


class Scope:
    def __init__(self, window: TimeRange, incident_id: str, telemetry_ref: str | None = None) -> None:
        self.window = window
        self.own = {incident_id} | ({telemetry_ref} if telemetry_ref else set())
        self._declared = telemetry_ref is not None
        self.tags_seen: set[str] = set()
        self.services_seen: set[str] = set()
        self.excluded: Counter[tuple[str, str]] = Counter()  # (kind, reason) -> distinct records
        self._counted: set = set()  # the same record returned by a repeated query is counted once
        self.conflicts: list[str] = []
        self.foreign_traces: set[str] = set()  # traces excluded as another incident's; their logs follow them out

    def _x(self, kind: str, reason: str, key) -> None:
        if (kind, reason, key) not in self._counted:
            self._counted.add((kind, reason, key))
            self.excluded[kind, reason] += 1

    # ---- helpers ----
    def _inside(self, t: datetime) -> bool:
        return self.window.start <= t <= self.window.end

    def _why_out(self, t: datetime) -> str | None:
        if not _aware(t):
            return "malformed"
        if t < self.window.start:
            return "before_window"
        return "after_window" if t > self.window.end else None

    def _strict(self, tags: Iterable[str | None]) -> bool:
        return self._declared or any(t in self.own for t in tags if t)

    def scope_of(self, tags: Iterable[str | None]) -> str:
        """Provenance label for a group of records: incident | untagged | foreign | mixed."""
        kinds = {("incident" if t in self.own else "foreign") if t else "untagged" for t in tags}
        return kinds.pop() if len(kinds) == 1 else "mixed"

    # ---- logs ----
    def logs(self, service: str, entries: list[LogEntry]) -> list[LogEntry]:
        if entries:
            self.services_seen.add(service)
        self.tags_seen |= {e.incident_id for e in entries if e.incident_id}
        strict = self._strict(e.incident_id for e in entries)
        kept, copies = [], Counter()
        for e in entries:
            k = (e.timestamp, e.service, e.level, e.message, e.trace_id, e.incident_id)
            if not e.level or not e.message.strip() or e.service != service:
                self._x("log", "malformed", k)
            elif (why := self._why_out(e.timestamp)):
                self._x("log", why, k)
            elif (strict and e.incident_id and e.incident_id not in self.own) or e.trace_id in self.foreign_traces:
                self._x("log", "other_incident", k)
            elif copies[k]:
                self._x("log", "duplicate", (k, copies[k]))
                copies[k] += 1
            else:
                copies[k] += 1
                kept.append(e)
        return kept

    # ---- traces ----
    def traces(self, traces: list[Trace]) -> list[Trace]:
        for t in traces:
            self.services_seen |= {s.service for s in t.spans}
            self.tags_seen |= {s.incident_id for s in t.spans if s.incident_id}
        strict = self._strict(s.incident_id for t in traces for s in t.spans)
        kept, ids = [], set()
        for t in traces:
            spans, span_ids, dup_n, foreign = [], {}, Counter(), set()
            for s in t.spans:
                if not s.span_id or s.duration_ms < 0 or not s.service or not _aware(s.start):
                    self._x("span", "malformed", (t.trace_id, s.span_id, s.start))
                elif strict and s.incident_id and s.incident_id not in self.own:
                    foreign.add(s.incident_id)  # another incident's span inside a shared trace: its content stays out
                    self._x("span", "other_incident", (t.trace_id, s.span_id))
                elif s.span_id in span_ids:
                    dup_n[s.span_id] += 1
                    if span_ids[s.span_id] != (s.service, s.operation, s.start, s.error):
                        self.conflicts.append(f"trace {t.trace_id[:8]}: span {s.span_id[:8]} reported twice with different content")
                    self._x("span", "duplicate", (t.trace_id, s.span_id, dup_n[s.span_id]))
                else:
                    span_ids[s.span_id] = (s.service, s.operation, s.start, s.error)
                    spans.append(s)
            tags = {s.incident_id for s in spans if s.incident_id}
            if foreign and not tags & self.own and t.trace_id:
                # the request ran into another incident's fault and none of it is ours: the whole trace is theirs,
                # and so is every log line written while handling it
                self.foreign_traces.add(t.trace_id)
                self._x("trace", "other_incident", t.trace_id)
            elif not t.trace_id or not spans:
                self._x("trace", "malformed", (t.trace_id, tuple(s.span_id for s in t.spans)))
            elif t.trace_id in ids:
                self._x("trace", "duplicate", t.trace_id)
            elif not any(self._inside(s.start) for s in spans):
                self._x("trace", "outside_window", t.trace_id)
            else:
                other = (tags - self.own) | foreign
                if tags & self.own and other:
                    note = " (their spans were left out)" if foreign else ""
                    self.conflicts.append(f"trace {t.trace_id[:8]}: spans carry tags of this incident and of {sorted(other)}{note}")
                ids.add(t.trace_id)
                kept.append(t.model_copy(update={"spans": spans}))
        return kept

    # ---- metrics ----
    def metrics(self, series: list[MetricSeries]) -> list[MetricSeries]:
        for s in series:
            if s.labels.get("service"):
                self.services_seen.add(s.labels["service"])
            if s.labels.get("incident.id"):
                self.tags_seen.add(s.labels["incident.id"])
        strict = self._strict(s.labels.get("incident.id") for s in series)
        kept: dict[tuple, MetricSeries] = {}
        for s in series:
            tag = s.labels.get("incident.id")
            points = []
            for p in s.points:
                pk = (s.metric, tuple(sorted(s.labels.items())), p.timestamp, p.value)
                if not math.isfinite(p.value) or not _aware(p.timestamp):
                    self._x("metric", "malformed", pk)
                elif (why := self._why_out(p.timestamp)):
                    self._x("metric", why, pk)
                else:
                    points.append(p)
            ident = (s.metric, tuple(sorted(s.labels.items())))
            if strict and tag and tag not in self.own:
                self._x("metric", "other_incident", ident)
            elif not points:
                continue  # nothing of this series falls in scope; the exclusions above already counted why
            elif ident in kept:
                self._x("metric", "duplicate", (ident, points[-1].timestamp, points[-1].value))
                old = kept[ident]
                if old.points[-1].timestamp == points[-1].timestamp and old.points[-1].value != points[-1].value:
                    self.conflicts.append(f"metric {s.metric}: the same series reports {old.points[-1].value:g} and {points[-1].value:g} at one time")
                elif points[-1].timestamp > old.points[-1].timestamp:
                    kept[ident] = s.model_copy(update={"points": points})
            else:
                kept[ident] = s.model_copy(update={"points": points})
        return list(kept.values())

    # ---- reporting ----
    _TEXT = {
        "malformed": "malformed (bad or missing fields, ambiguous timestamp)",
        "before_window": "older than the investigation window (stale)",
        "after_window": "newer than the investigation window",
        "outside_window": "entirely outside the investigation window",
        "other_incident": "tagged for a different incident",
        "duplicate": "duplicates",
    }

    def report(self) -> list[str]:
        gaps = [f"excluded {n} {kind} record(s): {self._TEXT[why]}" for (kind, why), n in sorted(self.excluded.items())]
        gaps += list(dict.fromkeys(self.conflicts))
        if not self._declared and not self._strict(self.tags_seen) and len(self.tags_seen) > 1:
            gaps.append(
                f"telemetry in the window carries {len(self.tags_seen)} different incident tags ({', '.join(sorted(self.tags_seen))[:120]}) "
                "and none identifies this incident: evidence from other incidents may be mixed in (set the incident's telemetry_ref)"
            )
        return gaps
