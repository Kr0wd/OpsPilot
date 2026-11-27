"""Shared HTTP/time helpers for the backend adapters."""

import time
from datetime import UTC, datetime

import httpx

from app import observability as obs
from app.telemetry.base import TelemetryQueryError, TelemetryUnavailable


def _get_json(
    client: httpx.Client,
    backend: str,
    url: str,
    params: dict | None = None,
    headers: dict | None = None,
    missing_ok: bool = False,
) -> dict | None:
    """GET and decode JSON, mapping every failure to a typed TelemetryError.

    Returns None only for a 404 when `missing_ok` (an unknown id, not an outage).
    """
    try:
        resp = client.get(url, params=params, headers=headers)
    except httpx.TimeoutException as e:
        raise TelemetryUnavailable(backend, f"timed out ({e.__class__.__name__})") from e
    except httpx.TransportError as e:
        raise TelemetryUnavailable(backend, f"unreachable ({e.__class__.__name__}: {e})") from e
    if resp.status_code == 404 and missing_ok:
        return None
    if resp.status_code >= 500:
        raise TelemetryUnavailable(backend, f"HTTP {resp.status_code}")
    if resp.status_code >= 400:
        raise TelemetryQueryError(backend, f"HTTP {resp.status_code}: {resp.text[:200]}")
    try:
        return resp.json()
    except ValueError as e:
        raise TelemetryUnavailable(backend, "response was not valid JSON") from e


def get_json(
    client: httpx.Client,
    backend: str,
    url: str,
    params: dict | None = None,
    headers: dict | None = None,
    missing_ok: bool = False,
) -> dict | None:
    """_get_json plus a span and outcome/latency metrics per backend query."""
    started = time.perf_counter()
    outcome = "ok"
    with obs.span("telemetry.query", **{"telemetry.backend": backend}):
        try:
            return _get_json(client, backend, url, params, headers, missing_ok)
        except TelemetryUnavailable:
            outcome = "unavailable"
            raise
        except TelemetryQueryError:
            outcome = "query_error"
            raise
        finally:
            obs.record_telemetry_query(backend, outcome, time.perf_counter() - started)


def ns_to_dt(unix_nano: str | int) -> datetime:
    return datetime.fromtimestamp(int(unix_nano) // 1000 / 1e6, tz=UTC)


def quote(value: str) -> str:
    """Escape a value for use inside a double-quoted LogQL / TraceQL string."""
    return value.replace("\\", "\\\\").replace('"', '\\"')
