"""The three simulated services wired together in one process, with in-memory telemetry.

Used by the tests and the evaluation harness. Starlette's TestClient is an httpx.Client, so it doubles
as the in-process downstream client between services."""

from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from app.telemetry.base import TelemetrySource, TimeRange
from simulator.services import create_gateway, create_orders, create_payments
from simulator.telemetry import Telemetry, to_source


# The in-process stack is a test/evaluation harness: it uses a fixed token and its clients carry it, so the control
# endpoints are exercised through the same authentication as in a deployment.
CONTROL_TOKEN = "in-process-control-token-0123456789"
AUTH = {"Authorization": f"Bearer {CONTROL_TOKEN}"}


def window() -> TimeRange:
    now = datetime.now(UTC)
    return TimeRange(start=now - timedelta(hours=1), end=now + timedelta(hours=1))


class Stack:
    def __init__(self, incident_id: str = "inc-42", timeout_s: float = 0.01) -> None:
        self.incident_id = incident_id
        self.tel = {n: Telemetry(n) for n in ("gateway", "orders", "payments")}
        t = CONTROL_TOKEN
        self.payments = TestClient(create_payments(self.tel["payments"], timeout_s=timeout_s, control_token=t), headers=AUTH)
        self.orders = TestClient(create_orders(self.tel["orders"], self.payments, timeout_s=timeout_s, control_token=t), headers=AUTH)
        self.gateway = TestClient(create_gateway(self.tel["gateway"], self.orders, timeout_s=timeout_s, control_token=t), headers=AUTH)
        self.by_name = {"gateway": self.gateway, "orders": self.orders, "payments": self.payments}

    def inject(self, service: str, kind: str, **extra):
        body = {"kind": kind, "incident_id": self.incident_id, **extra}
        return self.by_name[service].post("/faults", json=body)

    def checkout(self):
        return self.gateway.post("/checkout", json={"order_id": "o-1", "amount": 10})

    def source(self) -> TelemetrySource:
        return to_source(list(self.tel.values()))

    def logs(self, service: str, **kw):
        return self.source().query_logs(service, window(), **kw)

    def request_count(self, service: str, status: str) -> float:
        series = self.source().query_metrics("http_server_requests_total", window())
        return sum(
            s.points[-1].value
            for s in series
            if s.labels["service"] == service and s.labels["status_code"] == status
        )
