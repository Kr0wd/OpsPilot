"""Ground-truth scenarios: which faults are injected, and which (category, service) root causes the
agent should report. The expected answer is the injected fault, never derived from agent output."""

from dataclasses import dataclass
from typing import NamedTuple


class Fault(NamedTuple):
    service: str  # service the fault is injected into
    kind: str  # timeout | db_failure | redis_outage | config_error
    target: str | None = None  # timeout only: the downstream service that stops answering
    incident: str | None = None  # the fault belongs to ANOTHER incident (its telemetry carries this tag, not ours)


@dataclass(frozen=True)
class Scenario:
    name: str
    faults: tuple[Fault, ...]
    expected: frozenset[tuple[str, str]]  # {(category, service)}; empty = nothing to find
    traffic: int = 3  # checkout requests sent after injection (0 = no telemetry is produced at all)
    reported_at: str = "gateway"  # the service the incident is filed against (where the search starts)
    # A fault another fault hides: it is injected but, by the system's design, can never emit telemetry.
    # Decided from the architecture, not from results. Kept in the suite and reported separately.
    masked: str = ""
    # Services whose faults are cleared (a rollback) after the first burst of traffic, followed by fresh traffic
    # and only then the single investigation: the sequential remediation of a multi-fault incident.
    then_clear: tuple[str, ...] = ()


def _s(name, faults, expected, **kw) -> Scenario:
    return Scenario(name, tuple(faults), frozenset(expected), **kw)


SCENARIOS: tuple[Scenario, ...] = (
    _s("db_failure@payments", [Fault("payments", "db_failure")], {("db_failure", "payments")}),
    _s("db_failure@orders", [Fault("orders", "db_failure")], {("db_failure", "orders")}),
    _s("redis_outage@orders", [Fault("orders", "redis_outage")], {("redis_outage", "orders")}),
    _s("timeout orders->payments", [Fault("orders", "timeout", "payments")], {("dependency_timeout", "payments")}),
    _s("timeout gateway->orders", [Fault("gateway", "timeout", "orders")], {("dependency_timeout", "orders")}),
    _s("config_error@payments", [Fault("payments", "config_error")], {("config_error", "payments")}),
    _s("config_error@orders", [Fault("orders", "config_error")], {("config_error", "orders")}),
    _s("config_error@gateway", [Fault("gateway", "config_error")], {("config_error", "gateway")}),
    _s(
        "multi: redis@orders + db@payments",
        [Fault("orders", "redis_outage"), Fault("payments", "db_failure")],
        {("redis_outage", "orders"), ("db_failure", "payments")},
    ),
    _s(
        "multi: config@gateway + db@payments",
        [Fault("gateway", "config_error"), Fault("payments", "db_failure")],
        {("config_error", "gateway"), ("db_failure", "payments")},
        masked="the gateway rejects every request, so payments is never called and its fault emits nothing",
    ),
    _s(
        "sequential: config@gateway rolled back, db@payments remains",
        [Fault("gateway", "config_error"), Fault("payments", "db_failure")],
        {("db_failure", "payments")},
        then_clear=("gateway",),
    ),
    _s(
        "multi: redis@orders + config@payments",
        [Fault("orders", "redis_outage"), Fault("payments", "config_error")],
        {("redis_outage", "orders"), ("config_error", "payments")},
    ),
    _s(
        "db_failure@payments, reported at orders",
        [Fault("payments", "db_failure")],
        {("db_failure", "payments")},
        reported_at="orders",
    ),
    # Evidence selection and isolation: real telemetry from a different incident shares the services and the window.
    _s(
        "isolation: another incident's fault on orders is not ours",
        [Fault("payments", "db_failure"), Fault("orders", "redis_outage", incident="other-incident")],
        {("db_failure", "payments")},
    ),
    _s(
        "isolation: only another incident's fault exists (no false alarm)",
        [Fault("payments", "db_failure", incident="other-incident")],
        set(),
    ),
    _s("healthy (no fault)", [], set()),
    _s("fault injected but no traffic (no signal)", [Fault("payments", "db_failure")], set(), traffic=0),
)
