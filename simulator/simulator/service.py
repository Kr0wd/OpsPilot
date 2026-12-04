"""Shared service runtime: request handling with tracing, metrics, logs and
fault injection, plus the control endpoints (/faults, /actions, /recovery-mode, /health).

The control endpoints can break and repair the service, so they need `Authorization: Bearer <control token>`.
With no token configured they are disabled (503), never open. The workload routes and /health stay open."""

import hmac
import time
from collections.abc import Callable

import httpx
from fastapi import Body, Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from opentelemetry.propagate import extract, inject
from opentelemetry.trace import SpanKind, Status, StatusCode

from simulator.faults import (
    ActionRequest,
    CacheError,
    ConfigError,
    DatabaseError,
    DependencyError,
    DependencyTimeout,
    FaultKind,
    FaultRegistry,
    FaultSpec,
    RecoveryMode,
    ServiceError,
)
from simulator.telemetry import INCIDENT_ATTR, Telemetry

Work = Callable[["Runtime", dict], dict]


class Runtime:
    def __init__(
        self,
        name: str,
        telemetry: Telemetry,
        supported: set[FaultKind],
        downstream: dict[str, httpx.Client] | None = None,
        timeout_s: float = 1.0,
    ) -> None:
        self.name = name
        self.t = telemetry
        self.faults = FaultRegistry(supported)
        self.downstream = downstream or {}
        self.timeout_s = timeout_s

    # -- context ---------------------------------------------------------
    def _incident_attrs(self) -> dict[str, str]:
        inc = self.faults.incident_id
        return {INCIDENT_ATTR: inc} if inc else {}

    def _log(self, level: str, msg: str, *args) -> None:
        getattr(self.t.log, level)(msg, *args, extra=self._incident_attrs())

    def _dependency_failed(self, dependency: str, span, message: str, level: str = "error") -> None:
        span.set_status(Status(StatusCode.ERROR, message))
        self.t.dependency_errors.add(1, {"dependency": dependency, **self._incident_attrs()})
        self._log(level, "%s", message)

    # -- dependencies ----------------------------------------------------
    def call(self, target: str, path: str, payload: dict) -> dict:
        with self.t.tracer.start_as_current_span(f"POST {target}{path}", kind=SpanKind.CLIENT) as span:
            span.set_attribute("peer.service", target)
            try:
                fault = self.faults.get(FaultKind.timeout)
                if fault and fault.target == target:
                    time.sleep(self.timeout_s)  # the peer hangs until our client timeout fires
                    raise httpx.ReadTimeout("timed out")
                headers: dict[str, str] = {}
                inject(headers)
                resp = self.downstream[target].post(
                    path, json=payload, headers=headers, timeout=self.timeout_s
                )
            except httpx.TimeoutException as e:
                msg = f"timeout calling {target} after {self.timeout_s}s"
                self._dependency_failed(target, span, msg)
                raise DependencyTimeout(msg) from e
            if resp.status_code >= 500:
                msg = f"{target} returned HTTP {resp.status_code}"
                self._dependency_failed(target, span, msg)
                raise DependencyError(msg)
            return resp.json()

    def db_query(self, statement: str) -> None:
        with self.t.tracer.start_as_current_span("db.query", kind=SpanKind.CLIENT) as span:
            span.set_attribute("db.system", "postgresql")
            span.set_attribute("db.statement", statement)
            if self.faults.get(FaultKind.db_failure):
                msg = "could not connect to server: Connection refused (db:5432)"
                self._dependency_failed("db", span, msg)
                raise DatabaseError(msg)

    def cache_get(self, key: str) -> str | None:
        """Cache lookup that fails open: a Redis outage degrades to a miss."""
        with self.t.tracer.start_as_current_span("redis.GET", kind=SpanKind.CLIENT) as span:
            span.set_attribute("db.system", "redis")
            try:
                if self.faults.get(FaultKind.redis_outage):
                    raise CacheError("redis: connection refused (redis:6379)")
            except CacheError as e:
                self._dependency_failed("redis", span, f"{e}; falling back to database", "warning")
            return None

    # -- request handling --------------------------------------------------
    def serve(self, request: Request, route: str, work: Work, payload: dict) -> JSONResponse:
        started = time.perf_counter()
        self.faults.tick()
        with self.t.tracer.start_as_current_span(
            f"{request.method} {route}", context=extract(dict(request.headers)), kind=SpanKind.SERVER
        ) as span:
            span.set_attributes(self._incident_attrs())
            try:
                if self.faults.get(FaultKind.config_error):
                    raise ConfigError(f"invalid configuration: required setting {self.name.upper()}_API_KEY is not set")
                status, body = 200, work(self, payload)
            except ServiceError as e:
                status, body = e.status_code, {"error": str(e)}
                span.set_status(Status(StatusCode.ERROR, str(e)))
                self._log("error", "%s failed: %s", route, e)
            attrs = {"route": route, "status_code": str(status), **self._incident_attrs()}
            self.t.requests.add(1, attrs)
            self.t.duration.record((time.perf_counter() - started) * 1000, attrs)
            if status == 200:
                self._log("info", "%s handled", route)
            return JSONResponse(body, status_code=status)


MIN_CONTROL_TOKEN = 20


def build_app(rt: Runtime, routes: dict[str, Work], control_token: str | None = None) -> FastAPI:
    app = FastAPI(title=f"sim-{rt.name}")
    app.state.runtime = rt

    def control(request: Request) -> None:
        if not control_token or len(control_token) < MIN_CONTROL_TOKEN:
            raise HTTPException(503, "simulator control is disabled: no valid control token is configured")
        scheme, _, presented = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(presented.encode(), control_token.encode()):
            rt._log("warning", "control request denied: missing or invalid token")  # never logs the token
            raise HTTPException(401, "missing or invalid control token", headers={"WWW-Authenticate": "Bearer"})

    guarded = [Depends(control)]

    def make(route: str, work: Work):
        def handler(request: Request, payload: dict = Body(default_factory=dict)):
            return rt.serve(request, route, work, payload)

        return handler

    for route, work in routes.items():
        app.post(route)(make(route, work))

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "service": rt.name}

    @app.get("/faults", dependencies=guarded)
    def list_faults() -> list[FaultSpec]:
        return rt.faults.active()

    @app.post("/faults", status_code=201, dependencies=guarded)
    def inject_fault(spec: FaultSpec) -> FaultSpec:
        try:
            rt.faults.inject(spec)
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
        rt._log("warning", "fault injection control received")  # operator action, no fault details
        return spec

    @app.post("/actions", dependencies=guarded)
    def apply_action(req: ActionRequest) -> dict[str, int]:
        """Recovery control used by the sandboxed executor."""
        cleared = rt.faults.recover(req.action, req.target, rt.name)
        rt._log("info", "recovery action %s on %s applied", req.action, req.target)
        return {"cleared": cleared}

    @app.put("/recovery-mode", dependencies=guarded)
    def set_recovery_mode(mode: RecoveryMode) -> RecoveryMode:
        rt.faults.mode = mode
        return mode

    @app.delete("/faults", status_code=204, dependencies=guarded)
    def clear_faults() -> None:
        rt.faults.clear()

    return app
