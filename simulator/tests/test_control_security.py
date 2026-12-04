"""Phase F: the simulator's control endpoints can break and repair services, so they are authenticated, disabled by
default, and never leak or log the token. The workload routes and /health stay open."""

import logging

import httpx
import pytest
from fastapi.testclient import TestClient

from app.recovery.executor import SimulatorExecutor
from simulator.services import create_payments
from simulator.stack import CONTROL_TOKEN, Stack
from simulator.telemetry import Telemetry

CONTROL = [
    ("GET", "/faults", None),
    ("POST", "/faults", {"kind": "db_failure", "incident_id": "inc-1"}),
    ("POST", "/actions", {"action": "failover_database", "target": "payments"}),
    ("PUT", "/recovery-mode", {"effective": False}),
    ("DELETE", "/faults", None),
]


def app_with(token):
    return TestClient(create_payments(Telemetry("payments"), 0.05, token))


@pytest.mark.parametrize("method,path,body", CONTROL)
def test_control_endpoints_are_disabled_when_no_token_is_configured(method, path, body):
    for token in (None, "", "short"):  # unset, empty, or too weak to count as a credential
        r = app_with(token).request(method, path, json=body, headers={"Authorization": f"Bearer {CONTROL_TOKEN}"})
        assert r.status_code == 503, (token, r.status_code)


@pytest.mark.parametrize("method,path,body", CONTROL)
def test_control_endpoints_reject_missing_wrong_and_malformed_credentials(method, path, body):
    c = app_with(CONTROL_TOKEN)
    for headers in ({}, {"Authorization": "Bearer wrong-token-0123456789abcdef"}, {"Authorization": CONTROL_TOKEN},
                    {"Authorization": f"Basic {CONTROL_TOKEN}"}, {"Authorization": f"Bearer {CONTROL_TOKEN}x"},
                    {"Authorization": "Bearer "}):
        r = c.request(method, path, json=body, headers=headers)
        assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer", (headers, r.status_code)


def test_the_right_token_works_and_nothing_changed_while_it_was_refused():
    c = app_with(CONTROL_TOKEN)
    assert c.post("/faults", json={"kind": "db_failure", "incident_id": "i"}).status_code == 401
    ok = {"Authorization": f"Bearer {CONTROL_TOKEN}"}
    assert c.get("/faults", headers=ok).json() == []  # the refused injection did not happen
    assert c.post("/faults", json={"kind": "db_failure", "incident_id": "i"}, headers=ok).status_code == 201
    assert c.post("/payments", json={"amount": 1}).status_code == 503  # workload traffic needs no token
    assert c.delete("/faults", headers=ok).status_code == 204


def test_health_and_workload_stay_open_and_the_control_token_is_never_logged_or_returned(caplog):
    c = app_with(CONTROL_TOKEN)
    assert c.get("/health").status_code == 200 and c.post("/payments", json={"amount": 1}).status_code == 200
    with caplog.at_level(logging.DEBUG):
        r = c.get("/faults", headers={"Authorization": "Bearer wrong-token-0123456789abcdef"})
    assert CONTROL_TOKEN not in r.text and CONTROL_TOKEN not in caplog.text
    assert "wrong-token" not in caplog.text  # the presented credential is not logged either


def test_the_executor_presents_the_token_and_fails_closed_without_it():
    stack = Stack()
    stack.inject("payments", "db_failure")
    anonymous = {n: TestClient(c.app) for n, c in stack.by_name.items()}  # same services, no credentials
    result = SimulatorExecutor(anonymous).execute("failover_database", "payments")
    assert not result.ok and "401" in result.message
    assert stack.checkout().status_code == 502  # still broken: the unauthenticated action did nothing
    ex = SimulatorExecutor.from_urls({"payments": "http://payments.invalid:8003"}, control_token="t" * 24)
    assert ex._clients["payments"].headers["authorization"] == "Bearer " + "t" * 24
    assert "authorization" not in SimulatorExecutor.from_urls({"payments": "http://x.invalid"})._clients["payments"].headers
    assert isinstance(ex._clients["payments"], httpx.Client)
