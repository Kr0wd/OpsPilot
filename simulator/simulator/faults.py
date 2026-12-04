"""Fault injection: which faults a service supports, which are active, and the
errors they raise. The incident id is the only context the telemetry carries;
the fault kind is deliberately never emitted, so the agent has to infer it."""

import threading
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field


class FaultKind(StrEnum):
    timeout = "timeout"  # the downstream call hangs until the client timeout
    db_failure = "db_failure"  # database unreachable
    redis_outage = "redis_outage"  # cache unreachable
    config_error = "config_error"  # service rejects every request: bad configuration


class FaultSpec(BaseModel):
    kind: FaultKind
    incident_id: str = Field(min_length=1)
    # timeout only: name of the downstream service that stops responding.
    target: str | None = None


# Recovery action -> (fault kind it clears, whether it only applies to the targeted service itself)
RECOVERY = {
    "rollback_config": (FaultKind.config_error, True),
    "failover_database": (FaultKind.db_failure, True),
    "failover_cache": (FaultKind.redis_outage, True),
    "restart_service": (FaultKind.timeout, False),
}


class ActionRequest(BaseModel):
    action: Literal["rollback_config", "failover_database", "failover_cache", "restart_service"]
    target: str = Field(min_length=1, max_length=100)


class RecoveryMode(BaseModel):
    """How this simulated service responds to recovery actions (a test control, like fault injection).
    The action is always accepted and reported as applied; `effective=False` makes it do nothing, and
    `delay_requests=N` makes its effect land on the Nth further request (the first N-1 still fail), so an executor's success
    response is never proof that the service recovered."""

    effective: bool = True
    delay_requests: int = Field(default=0, ge=0, le=1000)


class ServiceError(Exception):
    status_code = 500


class ConfigError(ServiceError):
    status_code = 500


class DatabaseError(ServiceError):
    status_code = 503


class DependencyTimeout(ServiceError):
    status_code = 504


class DependencyError(ServiceError):
    status_code = 502


class CacheError(Exception):
    """Raised by the cache; callers are expected to degrade, not fail."""


class FaultRegistry:
    def __init__(self, supported: set[FaultKind]) -> None:
        self.supported = supported
        self._active: dict[FaultKind, FaultSpec] = {}
        self._pending: dict[FaultKind, int] = {}  # fault kind -> requests left until a delayed recovery lands
        self.mode = RecoveryMode()
        self._lock = threading.Lock()

    def inject(self, spec: FaultSpec) -> None:
        if spec.kind not in self.supported:
            raise ValueError(f"fault '{spec.kind}' is not supported by this service")
        if spec.kind is FaultKind.timeout and not spec.target:
            raise ValueError("timeout fault requires a target")
        with self._lock:
            self._active[spec.kind] = spec

    def recover(self, action: str, target: str, service: str) -> int:
        """Apply a recovery action; returns how many active faults it cleared.

        Service-local actions only act on the targeted service. A restart of `target`
        also unblocks callers whose timeout fault points at it."""
        kind, local = RECOVERY[action]
        if local and target != service:
            return 0
        with self._lock:
            doomed = [
                k for k, s in self._active.items()
                if k is kind and (local or s.target == target)
            ]
            if not self.mode.effective:
                return len(doomed)  # accepted and reported, but nothing changes
            for k in doomed:
                if self.mode.delay_requests:
                    self._pending[k] = self.mode.delay_requests
                else:
                    del self._active[k]
        return len(doomed)

    def tick(self) -> None:
        """Called once per request served: lands delayed recoveries."""
        with self._lock:
            for k in list(self._pending):
                self._pending[k] -= 1
                if self._pending[k] <= 0:
                    del self._pending[k]
                    self._active.pop(k, None)

    def clear(self) -> None:
        with self._lock:
            self._active.clear()
            self._pending.clear()
            self.mode = RecoveryMode()

    def get(self, kind: FaultKind) -> FaultSpec | None:
        return self._active.get(kind)

    def active(self) -> list[FaultSpec]:
        return list(self._active.values())

    @property
    def incident_id(self) -> str | None:
        specs = self.active()
        return specs[0].incident_id if specs else None
