import httpx

from app.telemetry._http import get_json, ns_to_dt, quote
from app.telemetry.base import LogEntry, TelemetryQueryError, TimeRange


def _level(labels: dict[str, str]) -> str:
    text = labels.get("severity_text") or labels.get("detected_level") or "UNKNOWN"
    text = text.upper()
    return "WARNING" if text == "WARN" else text


class LokiLogs:
    """Reads logs ingested through Loki's native OTLP endpoint. OTel resource and
    record attributes arrive as stream labels / structured metadata:
    service.name -> service_name, incident.id -> incident_id, trace_id, severity_text."""

    def __init__(self, base_url: str, client: httpx.Client) -> None:
        self._url = base_url.rstrip("/")
        self._client = client

    def query_logs(
        self, service: str, time_range: TimeRange, contains: str | None = None, limit: int = 100
    ) -> list[LogEntry]:
        logql = f'{{service_name="{quote(service)}"}}'
        if contains:
            logql += f' |= "{quote(contains)}"'
        data = get_json(
            self._client,
            "loki",
            f"{self._url}/loki/api/v1/query_range",
            params={
                "query": logql,
                "start": int(time_range.start.timestamp() * 1e9),
                "end": int(time_range.end.timestamp() * 1e9),
                "limit": limit,
                "direction": "forward",
            },
        )
        if data.get("status") != "success":
            raise TelemetryQueryError("loki", str(data.get("error", "query failed")))

        entries = [
            LogEntry(
                timestamp=ns_to_dt(ts),
                service=service,
                level=_level(stream["stream"]),
                message=line,
                trace_id=stream["stream"].get("trace_id"),
                incident_id=stream["stream"].get("incident_id"),
            )
            for stream in data["data"]["result"]
            for ts, line, *_ in stream["values"]
        ]
        return sorted(entries, key=lambda e: e.timestamp)[:limit]
