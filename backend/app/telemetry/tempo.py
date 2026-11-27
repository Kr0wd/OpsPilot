import base64
import re

import httpx

from app.telemetry._http import get_json, ns_to_dt, quote
from app.telemetry.base import Span, TimeRange, Trace

_TRACE_ID = re.compile(r"[0-9a-f]{32}")


def _hex(raw: str) -> str:
    """Tempo's search API returns hex ids but trace-by-id returns base64 (OTLP JSON)."""
    if re.fullmatch(r"[0-9a-f]{16}|[0-9a-f]{32}", raw):
        return raw
    return base64.b64decode(raw).hex()


def _attr(attributes: list[dict], key: str) -> str | None:
    return next((a["value"].get("stringValue") for a in attributes if a["key"] == key), None)


def _parse(trace_id: str, data: dict) -> Trace:
    spans = []
    for batch in data.get("batches", []):
        service = _attr(batch["resource"]["attributes"], "service.name") or "unknown"
        for scope in batch.get("scopeSpans", []):
            for s in scope["spans"]:
                start, end = int(s["startTimeUnixNano"]), int(s["endTimeUnixNano"])
                spans.append(
                    Span(
                        span_id=_hex(s["spanId"]),
                        parent_id=_hex(s["parentSpanId"]) if s.get("parentSpanId") else None,
                        service=service,
                        operation=s["name"],
                        start=ns_to_dt(start),
                        duration_ms=(end - start) / 1e6,
                        error=s.get("status", {}).get("code") in ("STATUS_CODE_ERROR", 2),
                        incident_id=_attr(s.get("attributes", []), "incident.id"),
                    )
                )
    return Trace(trace_id=trace_id, spans=sorted(spans, key=lambda s: s.start))


class TempoTraces:
    def __init__(self, base_url: str, client: httpx.Client) -> None:
        self._url = base_url.rstrip("/")
        self._client = client

    def query_traces(
        self, service: str, time_range: TimeRange, errors_only: bool = False, limit: int = 20
    ) -> list[Trace]:
        # Two spansets joined with && match traces that contain both (any spans).
        traceql = f'{{ resource.service.name = "{quote(service)}" }}'
        if errors_only:
            traceql += " && { status = error }"
        found = get_json(
            self._client,
            "tempo",
            f"{self._url}/api/search",
            params={
                "q": traceql,
                "start": int(time_range.start.timestamp()),
                "end": int(time_range.end.timestamp()) + 1,
                "limit": limit,
            },
        )
        traces = (self.get_trace(t["traceID"]) for t in found.get("traces", []))
        return [t for t in traces if t is not None]  # None: trace expired between search and fetch

    def get_trace(self, trace_id: str) -> Trace | None:
        if not _TRACE_ID.fullmatch(trace_id):
            return None  # not a valid id, so it cannot exist (and never reaches the URL)
        data = get_json(
            self._client,
            "tempo",
            f"{self._url}/api/traces/{trace_id}",
            headers={"Accept": "application/json"},
            missing_ok=True,
        )
        return None if data is None else _parse(trace_id, data)
