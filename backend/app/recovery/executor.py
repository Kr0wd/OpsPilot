"""Executes approved actions. Only SimulatorExecutor exists: a sandbox that can reach
nothing except the allowlisted simulator services, through their /actions endpoint."""

from dataclasses import dataclass
from typing import Protocol

import httpx

from app.recovery.catalog import UnsafeAction, validate


@dataclass(frozen=True)
class ExecutionResult:
    ok: bool
    message: str


class Executor(Protocol):
    def execute(self, action_type: str, target: str) -> ExecutionResult: ...


class SimulatorExecutor:
    def __init__(self, clients: dict[str, httpx.Client]) -> None:
        self._clients = clients  # service name -> client; also the sandbox allowlist

    @classmethod
    def from_urls(cls, urls: dict[str, str], timeout_s: float = 5.0) -> "SimulatorExecutor":
        return cls({n: httpx.Client(base_url=u, timeout=timeout_s) for n, u in urls.items()})

    def execute(self, action_type: str, target: str) -> ExecutionResult:
        try:
            validate(action_type, target, self._clients)
        except UnsafeAction as e:
            return ExecutionResult(False, f"refused by sandbox: {e}")
        # A restart of `target` is observed by its callers, so tell every service.
        names = list(self._clients) if action_type == "restart_service" else [target]
        cleared = 0
        for name in names:
            try:
                resp = self._clients[name].post("/actions", json={"action": action_type, "target": target})
            except httpx.HTTPError as e:
                return ExecutionResult(False, f"{name} unreachable ({e.__class__.__name__})")
            if resp.status_code != 200:
                return ExecutionResult(False, f"{name} rejected the action (HTTP {resp.status_code})")
            cleared += resp.json()["cleared"]
        note = f"cleared {cleared} fault(s)" if cleared else "no matching fault was active"
        return ExecutionResult(True, f"{action_type} on {target}: {note}")
