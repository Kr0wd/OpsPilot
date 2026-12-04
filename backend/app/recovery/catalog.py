"""The closed set of recovery actions OpsPilot can propose or execute.

Actions are chosen by this catalog from a root-cause category, never by an LLM,
and are re-validated at approval and again at execution."""

import re
from collections.abc import Collection
from dataclasses import dataclass

from app.models import Severity


class UnsafeAction(ValueError):
    """The action is unsupported, targets something outside the sandbox, or was tampered with."""


@dataclass(frozen=True)
class ActionSpec:
    risk: Severity
    description: str


ACTIONS: dict[str, ActionSpec] = {
    "rollback_config": ActionSpec(Severity.medium, "Roll the service back to its last known-good configuration."),
    "failover_database": ActionSpec(Severity.high, "Fail the service over to a healthy database replica."),
    "failover_cache": ActionSpec(Severity.low, "Fail the service over to a healthy cache node."),
    "restart_service": ActionSpec(Severity.medium, "Restart the unresponsive service."),
}

# Root-cause category -> action that addresses it. Categories not listed get no proposal.
CATEGORY_ACTION = {
    "config_error": "rollback_config",
    "db_failure": "failover_database",
    "redis_outage": "failover_cache",
    "dependency_timeout": "restart_service",
}

# When an action's verification finds the problem persists, the next action PROPOSED for the same target (it still
# needs human approval). `restart_service` is the last resort in the catalog: after it, a human takes over.
NEXT_ACTION = {"rollback_config": "restart_service", "failover_database": "restart_service",
               "failover_cache": "restart_service"}

_TARGET = re.compile(r"[a-z][a-z0-9_-]{0,63}")


def validate(action_type: str, target: str, allowed_targets: Collection[str]) -> ActionSpec:
    spec = ACTIONS.get(action_type)
    if spec is None:
        raise UnsafeAction(f"unsupported action {action_type!r}")
    if not _TARGET.fullmatch(target) or target not in allowed_targets:
        raise UnsafeAction(f"target {target!r} is not an allowed service")
    return spec
