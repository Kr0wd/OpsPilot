"""The three simulated services: gateway -> orders -> payments.

orders uses a cache (Redis) and a database; payments uses a database. The
database and Redis are simulated in-process (spans, errors), not real servers.
"""

import httpx
from fastapi import FastAPI

from simulator.faults import FaultKind
from simulator.service import Runtime, build_app
from simulator.telemetry import Telemetry

K = FaultKind


def _checkout(rt: Runtime, p: dict) -> dict:
    return rt.call("orders", "/orders", p)


def _create_order(rt: Runtime, p: dict) -> dict:
    rt.cache_get(f"order:{p.get('order_id')}")
    rt.db_query("INSERT INTO orders ...")
    rt.call("payments", "/payments", p)
    return {"order_id": p.get("order_id"), "status": "confirmed"}


def _charge(rt: Runtime, p: dict) -> dict:
    rt.db_query("INSERT INTO payments ...")
    return {"status": "charged"}


def create_payments(telemetry: Telemetry, timeout_s: float = 1.0, control_token: str | None = None) -> FastAPI:
    rt = Runtime("payments", telemetry, {K.db_failure, K.config_error}, timeout_s=timeout_s)
    return build_app(rt, {"/payments": _charge}, control_token)


def create_orders(telemetry: Telemetry, payments: httpx.Client, timeout_s: float = 1.0,
                  control_token: str | None = None) -> FastAPI:
    rt = Runtime("orders", telemetry, set(K), {"payments": payments}, timeout_s)
    return build_app(rt, {"/orders": _create_order}, control_token)


def create_gateway(telemetry: Telemetry, orders: httpx.Client, timeout_s: float = 1.0,
                   control_token: str | None = None) -> FastAPI:
    rt = Runtime("gateway", telemetry, {K.timeout, K.config_error}, {"orders": orders}, timeout_s)
    return build_app(rt, {"/checkout": _checkout}, control_token)
