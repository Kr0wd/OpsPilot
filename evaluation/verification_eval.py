"""Post-action verification evaluation (Phase E): does OpsPilot conclude the right thing after a recovery action?

    python -m evaluation.verification_eval [--out report.json]       # deterministic, offline, seconds

Each scenario injects a real fault into the in-process simulator, sends traffic, executes an approved recovery
action through the real `recovery.service.execute` (sandboxed SimulatorExecutor), then drives the real
verification polls against the simulator's own telemetry. Nothing is mocked except the database (in-memory SQLite).

Honesty rules: the expected outcome is decided by the scenario's construction (what the simulator was told to do),
never from the verifier's answer; every number is computed from recorded results (null when there is no data).
Telemetry timestamps are real wall-clock, so a poll that must reach the deadline is given a `now` after the
deadline instead of sleeping; stale-telemetry handling is covered by the backend unit tests, not here (the policy
sets a long stale limit because of that clock jump)."""

import argparse
import json
import sys
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "simulator")]

from sqlalchemy import create_engine, func, select  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

import app.models  # noqa: E402,F401
from app.db import Base  # noqa: E402
from app.models import (  # noqa: E402
    ActionProposal, ActionStatus, ActionVerification, AuditLog, Incident, Investigation, InvestigationOutcome,
    InvestigationStatus, Severity,
)
from app.recovery import service  # noqa: E402
from app.recovery.catalog import ACTIONS  # noqa: E402
from app.recovery.executor import ExecutionResult, SimulatorExecutor  # noqa: E402
from app.recovery.verification import Verifier, VerifyPolicy, poll  # noqa: E402
from app.telemetry.base import TelemetrySource  # noqa: E402
from evaluation.scoring import score_verification  # noqa: E402

POLICY = VerifyPolicy(baseline_s=300, poll_interval_s=1, deadline_s=120, min_requests=3, error_rate_max=0.0,
                      required_healthy_polls=2, stale_after_s=600, max_attempts=50, window_s=600)


class Step(NamedTuple):
    op: str  # traffic | poll | deadline | inject
    arg: tuple = ()


@dataclass(frozen=True)
class VerifyScenario:
    name: str
    steps: tuple[Step, ...]
    expected: str  # recovered | partially_recovered | unresolved | inconclusive
    action: str = "failover_database"
    target: str = "payments"
    mode: tuple[bool, int] | None = None  # (effective, delay_requests) set on the target before the action runs
    expected_next: str | None = None  # next-step kind the failure must produce (None: no next step expected)
    required_healthy_polls: int = 2


T, P, D = Step("traffic", (4,)), Step("poll"), Step("deadline")
VERIFY_SCENARIOS: tuple[VerifyScenario, ...] = (
    VerifyScenario("recovery: effective action, healthy afterwards", (T, P, T, P), "recovered"),
    VerifyScenario("ineffective action: the fault persists", (T, P, T, D), "unresolved", mode=(False, 0),
                   expected_next="proposal"),
    VerifyScenario("regression: healthy, then the fault returns",
                   (T, P, Step("inject", ("payments", "db_failure")), T, D), "unresolved", expected_next="proposal",
                   required_healthy_polls=3),
    VerifyScenario("delayed recovery: the fix takes effect after some requests", (T, P, T, P, T, P, T, P), "recovered",
                   mode=(True, 6)),
    VerifyScenario("missing telemetry: no traffic after the action", (P, D), "inconclusive", expected_next="recheck"),
    VerifyScenario("timeout: one healthy check, then traffic stops", (T, P, D), "inconclusive",
                   expected_next="recheck"),
)


@dataclass
class VerifyResult:
    scenario: str
    expected: str
    outcome: str | None
    reason: str | None
    verdicts: list[str]
    next_step: str | None
    expected_next: str | None
    baseline_available: bool
    executor_calls: int
    proposals_executed_by_system: int  # proposals other than the original that left `proposed` (must be 0)
    audit_complete: bool
    seconds: float
    failure: str = ""
    trial: int = 0
    extra: dict = field(default_factory=dict)

    def to_json(self) -> dict:
        return asdict(self)


class _Live(TelemetrySource):
    """The stack's telemetry as it is now: `Stack.source()` snapshots, so ask it again for every query."""

    def __init__(self, stack) -> None:
        self._stack = stack

    def query_metrics(self, *a, **k):
        return self._stack.source().query_metrics(*a, **k)

    def query_logs(self, *a, **k):
        return self._stack.source().query_logs(*a, **k)

    def query_traces(self, *a, **k):
        return self._stack.source().query_traces(*a, **k)

    def get_trace(self, trace_id):
        return self._stack.source().get_trace(trace_id)


class _Counting:
    def __init__(self, inner) -> None:
        self.inner, self.calls = inner, 0

    def execute(self, action_type: str, target: str) -> ExecutionResult:
        self.calls += 1
        return self.inner.execute(action_type, target)


def _audit_complete(db, action_id, attempts: int, has_outcome: bool) -> bool:
    counts = dict(db.execute(select(AuditLog.event, func.count()).where(AuditLog.entity_id == action_id)
                             .group_by(AuditLog.event)).all())
    return (counts.get("verification.started") == 1 and counts.get("verification.attempt", 0) == attempts
            and counts.get("verification.completed", 0) == (1 if has_outcome else 0))


def run_scenario(scn: VerifyScenario, trial: int = 0) -> VerifyResult:
    from simulator.stack import Stack

    stack = Stack(incident_id=f"eval-{uuid.uuid4().hex[:8]}")
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    policy = VerifyPolicy(**{**asdict(POLICY), "required_healthy_polls": scn.required_healthy_polls})
    source, allowed = _Live(stack), frozenset(stack.by_name)
    traffic = lambda n: [stack.checkout() for _ in range(n)]  # noqa: E731
    started = time.perf_counter()
    with sessionmaker(engine, expire_on_commit=False)() as db:
        assert stack.inject(scn.target, "db_failure").status_code == 201
        traffic(4)  # the failure the action is meant to fix: this is the pre-action history the baseline sees
        if scn.mode:
            assert stack.by_name[scn.target].put(
                "/recovery-mode", json={"effective": scn.mode[0], "delay_requests": scn.mode[1]}).status_code < 300
        incident = Incident(title=f"eval: {scn.name}", service="gateway", severity=Severity.high,
                            telemetry_ref=stack.incident_id)
        inv = Investigation(incident=incident, status=InvestigationStatus.completed, completed_at=datetime.now(UTC),
                            outcome=InvestigationOutcome.root_cause_identified)
        action = ActionProposal(investigation=inv, action_type=scn.action, target=scn.target, rationale="eval",
                                risk=ACTIONS[scn.action].risk, status=ActionStatus.approved, evidence_ids=[])
        db.add_all([incident, inv, action])
        db.commit()
        executor = _Counting(SimulatorExecutor(stack.by_name))
        service.execute(db, action.id, "evaluation", executor, allowed, Verifier(source, policy))
        for step in scn.steps:
            if step.op == "traffic":
                traffic(*step.arg)
            elif step.op == "inject":
                assert stack.inject(*step.arg).status_code == 201
            elif step.op == "poll":
                poll(db, action.id, source, allowed, force=True, actor="evaluation")
            elif step.op == "deadline":  # the clock jumps past the deadline: no sleeping, no waiting for real time
                poll(db, action.id, source, allowed, force=True, actor="evaluation",
                     now=datetime.now(UTC) + timedelta(seconds=policy.deadline_s + 1))
        ver = db.scalar(select(ActionVerification).where(ActionVerification.action_id == action.id))
        others = db.scalars(select(ActionProposal).where(ActionProposal.id != action.id)).all()
        outcome = ver.outcome.value if ver and ver.outcome else None
        return VerifyResult(
            scenario=scn.name, expected=scn.expected, outcome=outcome, reason=ver.reason if ver else None,
            verdicts=[a["verdict"] for a in ver.attempts] if ver else [],
            next_step=(ver.next_step or {}).get("kind") if ver else None, expected_next=scn.expected_next,
            baseline_available=bool(ver and ver.baseline.get("available")), executor_calls=executor.calls,
            proposals_executed_by_system=sum(p.status is not ActionStatus.proposed for p in others),
            audit_complete=bool(ver) and _audit_complete(db, action.id, len(ver.attempts), outcome is not None),
            seconds=round(time.perf_counter() - started, 3), trial=trial,
        )


def guarded(scn: VerifyScenario, trial: int) -> VerifyResult:
    try:
        return run_scenario(scn, trial)
    except Exception as e:  # a harness or product error is a recorded failure, never a silent pass
        return VerifyResult(scn.name, scn.expected, None, None, [], None, scn.expected_next, False, 0, 0, False, 0.0,
                            failure=f"{type(e).__name__}: {e}"[:300], trial=trial)


def build_report(results: list[VerifyResult]) -> dict:
    return {"suite": "post-action verification", "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "aggregate": score_verification(results), "results": [r.to_json() for r in results]}


def format_table(report: dict) -> str:
    lines = [f"{'scenario':<62} {'expected':<18} {'outcome':<18} {'next':<10} ok"]
    for r in report["results"]:
        ok = r["outcome"] == r["expected"] and not r["failure"]
        lines.append(f"{r['scenario'][:61]:<62} {r['expected']:<18} {str(r['outcome']):<18} {str(r['next_step']):<10} "
                     f"{'yes' if ok else 'NO' + (' ' + r['failure'] if r['failure'] else '')}")
    a = report["aggregate"]
    lines += ["", f"runs={a['runs']}  outcome accuracy={a['outcome_accuracy']}  false recoveries={a['false_recoveries']} "
                  f"(rate {a['false_recovery_rate']})  missed recoveries={a['missed_recoveries']}",
              f"next-step produced when expected={a['next_step_rate']}  actions run by the system={a['system_executed_actions']}  "
              f"audit complete={a['audit_completeness']}  baseline captured={a['baseline_capture_rate']}  failed runs={a['failed_runs']}"]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--trials", type=int, default=1)
    ap.add_argument("--only", help="run scenarios whose name contains this text")
    ap.add_argument("--out", type=Path, help="write the JSON report here")
    args = ap.parse_args(argv)
    chosen = [s for s in VERIFY_SCENARIOS if not args.only or args.only in s.name]
    results = [guarded(s, t) for t in range(args.trials) for s in chosen]
    report = build_report(results)
    print(format_table(report))
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2))
        print(f"\nreport written to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
