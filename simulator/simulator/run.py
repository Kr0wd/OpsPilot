"""Run one simulated service: python -m simulator.run {gateway|orders|payments} [--port N]

Env: OPSPILOT_ORDERS_URL, OPSPILOT_PAYMENTS_URL (downstream), OTEL_EXPORTER_OTLP_ENDPOINT
(e.g. http://localhost:4318; omit to keep telemetry in memory), OPSPILOT_SIM_TIMEOUT_S.
"""

import argparse
import os

import httpx
import uvicorn

from simulator.services import create_gateway, create_orders, create_payments
from simulator.telemetry import Telemetry


def build(service: str):
    telemetry = Telemetry(service, os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"))
    timeout_s = float(os.environ.get("OPSPILOT_SIM_TIMEOUT_S", "1.0"))
    if service == "payments":
        return create_payments(telemetry, timeout_s)
    if service == "orders":
        client = httpx.Client(base_url=os.environ["OPSPILOT_PAYMENTS_URL"])
        return create_orders(telemetry, client, timeout_s)
    client = httpx.Client(base_url=os.environ["OPSPILOT_ORDERS_URL"])
    return create_gateway(telemetry, client, timeout_s)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("service", choices=["gateway", "orders", "payments"])
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    uvicorn.run(build(args.service), host="0.0.0.0", port=args.port)
