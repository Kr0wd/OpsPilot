"""Post-action verification (Phase E): did the executed recovery action actually restore health?

The executor's success response only says the sandbox accepted the action. This module answers the real question
from incident-scoped telemetry (the Phase D `Scope`: window, incident tag, duplicates, malformed records):

1. `capture_baseline` reads health indicators BEFORE the action runs (requests, errors, problem logs per service).
2. After the action, `poll` measures the same indicators over requests that STARTED AFTER the action finished,
   one attempt at a time, on a schedule kept in the database (`next_poll_at`), so a worker, an API call or a
   restarted process can all drive it and a crash loses nothing. Each attempt is compare-and-set claimed.
3. A service is `healthy` only with enough fresh post-action requests, none failing and no new problem logs. Missing,
   stale, conflicting or too-few observations are never counted as health. `recovered` needs several consecutive
   healthy attempts, so a fix that regresses is caught.
4. The outcome is one of recovered | partially_recovered | unresolved | inconclusive, always with a reason. When
   recovery fails, a next step is PROPOSED (a new `proposed` action, never approved or executed here) or recorded as
   advice. Every step is written to the audit log."""

from collections.abc import Collection
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app import observability as obs
from app.agent.contract import clean
from app.agent.scope import Scope
from app.agent.tools import PROBLEM_LEVELS
from app.config import Settings
from app.models import (
    ActionProposal,
    ActionVerification,
    AuditLog,
    VerificationOutcome,
    VerificationStatus,
)
from app.recovery.catalog import NEXT_ACTION, UnsafeAction, validate
from app.telemetry.base import TelemetryError, TelemetrySource, TimeRange

REQUEST_LIMIT = 100  # traces read per service per measurement
LOG_LIMIT = 200
_HEALTHY, _FAILING, _DEGRADED, _NO_DATA, _STALE, _CONFLICT = "healthy", "failing", "degraded", "no_data", "stale", "conflicting"


@dataclass(frozen=True)
class VerifyPolicy:
    baseline_s: float = 300.0
    poll_interval_s: float = 10.0
    deadline_s: float = 120.0
    min_requests: int = 3
    error_rate_max: float = 0.0
    required_healthy_polls: int = 2
    stale_after_s: float = 60.0
    max_attempts: int = 50
    window_s: float = 30.0  # longest look-back of one attempt (it normally judges the requests since the last attempt)

    @classmethod
    def from_settings(cls, s: Settings) -> "VerifyPolicy":
        return cls(s.verify_baseline_s, s.verify_poll_interval_s, s.verify_deadline_s, s.verify_min_requests,
                   s.verify_error_rate_max, s.verify_required_healthy_polls, s.verify_stale_after_s,
                   s.verify_max_attempts, s.verify_window_s)


@dataclass(frozen=True)
class Verifier:
    """What `recovery.service.execute` needs to verify an action: where to read telemetry and the rules."""

    source: TelemetrySource
    policy: VerifyPolicy


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(t: datetime) -> datetime:
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def _audit(session: Session, actor: str, event: str, action: ActionProposal, **details: Any) -> None:
    obs.record_recovery_event(event)
    session.add(AuditLog(actor=actor, event=event, entity_type="action_proposal", entity_id=action.id,
                         details={"action": action.action_type, "target": action.target, **details}))


# ---- measurement -------------------------------------------------------------------------------------------------
def _scope_for(action: ActionProposal, since: datetime, until: datetime) -> Scope:
    incident = action.investigation.incident
    return Scope(TimeRange(start=since, end=until), str(incident.id), incident.telemetry_ref)


def indicators(source: TelemetrySource, scope: Scope, service: str, since: datetime, until: datetime) -> dict:
    """Health of `service` over requests that started in [since, until], from scoped telemetry only."""
    window = TimeRange(start=since, end=until)
    traces = [t for t in scope.traces(source.query_traces(service, window, limit=REQUEST_LIMIT))
              if min(s.start for s in t.spans) >= since]
    touching = [t for t in traces if any(s.service == service for s in t.spans)]
    failed = [t for t in touching if any(s.error for s in t.spans if s.service == service)]
    logs = [e for e in scope.logs(service, source.query_logs(service, window, None, LOG_LIMIT)) if e.level in PROBLEM_LEVELS]
    last = max((min(s.start for s in t.spans) for t in touching), default=None)
    return {
        "requests": len(touching),
        "errors": len(failed),
        "error_rate": round(len(failed) / len(touching), 4) if touching else None,
        "problem_logs": len(logs),
        "last_request": last.isoformat() if last else None,
        "failed_traces": [t.trace_id for t in failed[:3]],
        "ok_traces": [t.trace_id for t in touching if t not in failed][:2],
        "log_samples": sorted({clean(e.message, 120) for e in logs})[:3],
        "conflicts": list(dict.fromkeys(scope.conflicts)),
    }


def _measure(source: TelemetrySource, action: ActionProposal, services: list[str], since: datetime,
             until: datetime) -> dict[str, dict]:
    out = {}
    for svc in services:
        try:
            out[svc] = indicators(source, _scope_for(action, since, until), svc, since, until)
        except TelemetryError as e:
            out[svc] = {"unavailable": str(e)[:200]}
    return out


def capture_baseline(source: TelemetrySource, action: ActionProposal, policy: VerifyPolicy,
                     now: datetime | None = None) -> tuple[dict, list[str]]:
    """Health before the action: per-service indicators over the baseline window, and the services the failure
    touched (the target plus every service with an error span in a failing request that went through the target)."""
    now = now or _now()
    since = now - timedelta(seconds=policy.baseline_s)
    base: dict[str, Any] = {"captured_at": now.isoformat(), "window": [since.isoformat(), now.isoformat()],
                            "available": True, "services": {}}
    services = [action.target]
    try:
        scope = _scope_for(action, since, now)
        traces = scope.traces(source.query_traces(action.target, TimeRange(start=since, end=now), errors_only=True, limit=20))
        involved = {s.service for t in traces for s in t.spans if s.error}
        services = sorted({action.target} | involved)
    except TelemetryError as e:
        base |= {"available": False, "reason": f"no baseline: {str(e)[:200]}"}
        return base, services
    base["services"] = _measure(source, action, services, since, now)
    if any("unavailable" in v for v in base["services"].values()):
        base["available"] = False
        base["reason"] = "no baseline for: " + ", ".join(s for s, v in base["services"].items() if "unavailable" in v)
    return base, services


def _verdict(ind: dict, p: VerifyPolicy, now: datetime) -> str:
    if "unavailable" in ind:
        return _NO_DATA
    last = ind["last_request"]
    if last and _aware(datetime.fromisoformat(last)) < now - timedelta(seconds=p.stale_after_s):
        return _STALE  # the newest request is too old to say anything about the service now
    if ind["conflicts"]:
        return _CONFLICT
    if ind["errors"] and (ind["error_rate"] or 0) > p.error_rate_max:
        return _FAILING
    if ind["requests"] < p.min_requests:
        return _NO_DATA
    return _DEGRADED if ind["problem_logs"] else _HEALTHY


def _aggregate(verdicts: dict[str, str]) -> str:
    v = set(verdicts.values())
    if _CONFLICT in v:
        return _CONFLICT
    if v == {_HEALTHY}:
        return _HEALTHY
    bad = v & {_FAILING, _DEGRADED}
    if bad and _HEALTHY in v:
        return "mixed"
    if bad:
        return _FAILING
    return "insufficient" if _HEALTHY in v else _NO_DATA  # nothing failed, but not everything could be confirmed


# ---- lifecycle -------------------------------------------------------------------------------------------------
def start(session: Session, action: ActionProposal, baseline: dict, services: list[str], policy: VerifyPolicy,
          started_at: datetime) -> ActionVerification:
    """Create the verification for an action that has just executed. Called inside the execute transaction."""
    v = ActionVerification(
        action_id=action.id, status=VerificationStatus.running, config=asdict(policy), baseline=baseline,
        scope_services=services, attempts=[], healthy_streak=0, regressed=False, started_at=started_at,
        deadline_at=started_at + timedelta(seconds=policy.deadline_s),
        next_poll_at=started_at + timedelta(seconds=policy.poll_interval_s),
    )
    session.add(v)
    session.flush()
    _audit(session, "system", "verification.started", action, deadline_at=v.deadline_at.isoformat(), config=v.config,
           baseline_available=baseline.get("available", False), baseline_reason=baseline.get("reason"),
           baseline={s: {k: i.get(k) for k in ("requests", "errors", "error_rate", "problem_logs")}
                     for s, i in baseline.get("services", {}).items() if "unavailable" not in i},
           services=services)
    return v


def poll(session: Session, action_id, source: TelemetrySource, allowed: Collection[str], *, now: datetime | None = None,
         force: bool = False, actor: str = "system") -> ActionVerification | None:
    """Run one verification attempt if one is due (or `force`). Commits. Safe to call from anywhere, any number of
    times: the attempt is claimed with a compare-and-set on `next_poll_at`, so concurrent callers do one attempt."""
    now = now or _now()
    v = session.scalar(select(ActionVerification).where(ActionVerification.action_id == action_id))
    if v is None:
        return None
    if v.status is VerificationStatus.completed or (not force and _aware(v.next_poll_at) > now):
        return v
    p = VerifyPolicy(**v.config)
    seen = v.next_poll_at
    claimed = session.execute(
        update(ActionVerification)
        .where(ActionVerification.id == v.id, ActionVerification.status == VerificationStatus.running,
               ActionVerification.next_poll_at == seen)
        .values(next_poll_at=now + timedelta(seconds=p.poll_interval_s))
        .execution_options(synchronize_session=False)
    ).rowcount
    session.commit()
    session.refresh(v)
    if claimed != 1:
        return v  # another caller took this attempt
    action = v.action

    # Each attempt judges the requests since the previous attempt (so old failures cannot condemn a service that has
    # since recovered), never older than the action finished or than the configured window.
    previous = datetime.fromisoformat(v.attempts[-1]["at"]) if v.attempts else _aware(v.started_at)
    since = max(_aware(v.started_at), _aware(previous), now - timedelta(seconds=p.window_s))
    results = _measure(source, action, list(v.scope_services), since, now)
    verdicts = {s: _verdict(i, p, now) for s, i in results.items()}
    overall = _aggregate(verdicts)
    n = len(v.attempts) + 1
    streak = v.healthy_streak + 1 if overall == _HEALTHY else 0
    regressed = v.regressed or (v.healthy_streak > 0 and overall in (_FAILING, "mixed", _CONFLICT))
    keep = ("requests", "errors", "error_rate", "problem_logs", "last_request", "failed_traces", "ok_traces",
            "log_samples", "conflicts", "unavailable")
    attempt = {"n": n, "at": now.isoformat(), "since": since.isoformat(), "verdict": overall, "streak": streak,
               "services": {s: {**{k: i[k] for k in keep if i.get(k) not in (None, [])}, "verdict": verdicts[s]}
                            for s, i in results.items()}}
    v.attempts = [*v.attempts, attempt]
    v.healthy_streak, v.regressed = streak, regressed
    _audit(session, actor, "verification.attempt", action, attempt=n, verdict=overall, streak=streak,
           services=attempt["services"], at=attempt["at"])

    if streak >= p.required_healthy_polls:
        _finish(session, v, VerificationOutcome.recovered,
                f"{streak} consecutive healthy checks after the action: " + _describe(results, verdicts), now, allowed)
    elif now >= _aware(v.deadline_at) or n >= p.max_attempts:
        outcome, reason = _conclude(v, overall, results, verdicts, p)
        _finish(session, v, outcome, reason, now, allowed, verdicts)
    session.commit()
    return v


def _describe(results: dict, verdicts: dict) -> str:
    return "; ".join(f"{s} {verdicts[s]} ({i.get('requests', 0)} requests, {i.get('errors', 0)} failed)"
                     for s, i in sorted(results.items()))


def _conclude(v: ActionVerification, overall: str, results: dict, verdicts: dict, p: VerifyPolicy
              ) -> tuple[VerificationOutcome, str]:
    desc = _describe(results, verdicts)
    if overall in (_FAILING, "mixed") and v.regressed:
        return VerificationOutcome.unresolved, f"health returned and then regressed: {desc}"
    if overall == "mixed":
        return VerificationOutcome.partially_recovered, f"some services recovered, others did not: {desc}"
    if overall == _FAILING:
        target = results.get(v.action.target, {})
        before = v.baseline.get("services", {}).get(v.action.target, {}).get("error_rate")
        after = target.get("error_rate")
        if before and after is not None and after <= before / 2 and after > p.error_rate_max:
            return (VerificationOutcome.partially_recovered,
                    f"{v.action.target} error rate fell from {before:g} to {after:g} but is still above "
                    f"{p.error_rate_max:g}: {desc}")
        return VerificationOutcome.unresolved, f"the failure persists after the action: {desc}"
    why = {
        _HEALTHY: f"deadline reached with {v.healthy_streak} of {p.required_healthy_polls} required healthy checks",
        _CONFLICT: "the telemetry conflicts, so recovery cannot be confirmed",
        "insufficient": "some services look healthy but others have no usable post-action telemetry",
        _NO_DATA: "no sufficient post-action telemetry arrived before the deadline",
    }[overall]
    if _STALE in verdicts.values():
        why += " (the newest requests are stale)"
    return VerificationOutcome.inconclusive, f"{why}: {desc}"


def _finish(session: Session, v: ActionVerification, outcome: VerificationOutcome, reason: str, now: datetime,
            allowed: Collection[str], verdicts: dict | None = None) -> None:
    v.status, v.outcome, v.reason, v.completed_at = VerificationStatus.completed, outcome, reason, now
    if outcome in (VerificationOutcome.unresolved, VerificationOutcome.partially_recovered):
        v.next_step = _next_step(session, v, allowed, verdicts or {})
    elif outcome is VerificationOutcome.inconclusive:
        v.next_step = {"kind": "recheck", "text": "Check the target's health manually or re-run the investigation: "
                       "the telemetry could not confirm or refute recovery."}
    _audit(session, "system", "verification.completed", v.action, outcome=outcome.value, reason=reason,
           attempts=len(v.attempts), next_step=v.next_step)


def _next_step(session: Session, v: ActionVerification, allowed: Collection[str], verdicts: dict) -> dict:
    """A failed recovery proposes the next catalog action for the target, as a NEW `proposed` row that still needs a
    human to approve and execute. Where the catalog has none, or the target itself is fine, it says what to do."""
    action = v.action
    nxt = NEXT_ACTION.get(action.action_type)
    still = sorted(s for s, d in verdicts.items() if d in (_FAILING, _DEGRADED))
    if still and action.target not in still:
        return {"kind": "reinvestigate", "text": f"{action.target} recovered but {', '.join(still)} did not: "
                "run a new investigation focused on the remaining services."}
    tried = {(a.action_type, a.target) for a in action.investigation.actions}
    if nxt and (nxt, action.target) not in tried:
        try:
            spec = validate(nxt, action.target, allowed)
        except UnsafeAction:
            spec = None
        if spec:
            proposal = ActionProposal(
                investigation=action.investigation, root_cause_id=action.root_cause_id, action_type=nxt,
                target=action.target, risk=spec.risk, evidence_ids=list(action.evidence_ids),
                rationale=f"Verification of {action.action_type} on {action.target} found it "
                          f"{v.outcome.value.replace('_', ' ')}: {v.reason} Proposed next step; it needs approval "
                          f"before it runs. {spec.description}")
            session.add(proposal)
            session.flush()
            _audit(session, "system", "proposal.created", proposal, risk=spec.risk.value, trigger="verification",
                   after=str(action.id))
            return {"kind": "proposal", "proposal_id": str(proposal.id), "action": nxt,
                    "text": f"{nxt} on {action.target} is proposed and awaits approval."}
    return {"kind": "escalate", "text": "No further automated action is available for this target: escalate to a "
            "human operator and re-investigate."}


def poll_due(session: Session, source: TelemetrySource, allowed: Collection[str], limit: int = 10,
             now: datetime | None = None) -> int:
    """Worker tick: run every attempt that is due. Returns how many attempts ran."""
    now = now or _now()
    ids = list(session.scalars(
        select(ActionVerification.action_id)
        .where(ActionVerification.status == VerificationStatus.running, ActionVerification.next_poll_at <= now)
        .order_by(ActionVerification.next_poll_at).limit(limit)))
    ran = 0
    for action_id in ids:
        before = session.scalar(select(ActionVerification.next_poll_at).where(ActionVerification.action_id == action_id))
        v = poll(session, action_id, source, allowed, now=now)
        ran += bool(v and v.next_poll_at != before)
    return ran
