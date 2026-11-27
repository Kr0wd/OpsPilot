import math
from datetime import UTC, datetime

import httpx

from app.telemetry._http import get_json
from app.telemetry.base import MetricPoint, MetricSeries, TelemetryQueryError, TimeRange

# Labels added by the OTel collector / Prometheus that describe the pipeline, not the service.
_NOISE = {"instance", "job", "service_instance_id", "telemetry_sdk_language", "telemetry_sdk_name", "telemetry_sdk_version"}
# OTel attribute names cannot contain dots in Prometheus; map back to the contract's names.
_RENAME = {"service_name": "service", "incident_id": "incident.id"}


class PrometheusMetrics:
    def __init__(self, base_url: str, client: httpx.Client) -> None:
        self._url = base_url.rstrip("/")
        self._client = client

    def query_metrics(self, query: str, time_range: TimeRange) -> list[MetricSeries]:
        """Run a PromQL range query. Series with no finite samples are omitted."""
        seconds = (time_range.end - time_range.start).total_seconds()
        data = get_json(
            self._client,
            "prometheus",
            f"{self._url}/api/v1/query_range",
            params={
                "query": query,
                "start": time_range.start.timestamp(),
                "end": time_range.end.timestamp(),
                "step": max(5, math.ceil(seconds / 250)),
            },
        )
        if data.get("status") != "success":
            raise TelemetryQueryError("prometheus", str(data.get("error", "query failed")))

        result = []
        for item in data["data"]["result"]:
            labels = dict(item["metric"])
            name = labels.pop("__name__", query)
            points = [
                MetricPoint(timestamp=datetime.fromtimestamp(ts, tz=UTC), value=float(v))
                for ts, v in item["values"]
                if math.isfinite(float(v))
            ]
            if points:
                labels = {_RENAME.get(k, k): v for k, v in labels.items() if k not in _NOISE}
                result.append(MetricSeries(metric=name, labels=labels, points=points))
        return result
