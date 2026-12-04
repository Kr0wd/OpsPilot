"""The investigation workflow: triage -> hypothesize -> gather -> correlate -> conclude.

Only `conclude` produces claims, and it enforces the evidence invariant: a
hypothesis survives only if it cites at least one evidence id that exists in the
evidence collected from the telemetry source."""

import re
from datetime import datetime
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from app import observability as obs
from app.agent.contract import flag_untrusted
from app.agent.llm import LLM
from app.agent.schemas import (
    Hypothesis,
    HypothesisDraft,
    IncidentInfo,
    InvestigationResult,
    Score,
)
from app.agent.schemas import EvidenceItem
from app.agent.scope import Scope
from app.agent.tools import Toolbox
from app.models import EvidenceKind, InvestigationOutcome
from app.telemetry.base import TelemetrySource, TimeRange

IDENTIFIED_THRESHOLD = 0.6  # minimum confidence to call a hypothesis a root cause
SINGLE_EVIDENCE_CAP = 0.5  # one piece of evidence is never enough to be conclusive
# Bounds on what an (untrusted) LLM can make the workflow do. They limit work, not answers: candidates beyond
# MAX_DRAFTS are reported as a telemetry gap instead of vanishing, and the limit is generous enough that the
# simulator's whole space of (category, service) causes fits. Lookups are bounded separately, in total.
# A hypothesis whose log evidence stopped while its service kept serving traffic is a fault that was cleared,
# not one that is happening. It stays visible (a human may want to know) but can never be a current root cause.
CLEARED_CAP = 0.4
MASKING_GAP = (
    "services behind {service} may have faults masked: it rejects every request, so they receive no traffic "
    "and show nothing until it is fixed. Re-investigate after recovery"
)
MAX_DRAFTS = 20
MAX_CHECKS_PER_DRAFT = 5
MAX_CHECKS_TOTAL = 25


class State(TypedDict, total=False):
    incident: IncidentInfo
    evidence: dict[str, EvidenceItem]
    gaps: list[str]
    drafts: list[HypothesisDraft]
    scores: list[Score]
    result: InvestigationResult


def _merge(evidence: dict[str, EvidenceItem], items: list[EvidenceItem]) -> dict[str, EvidenceItem]:
    """Add items, skipping findings already collected (same key)."""
    merged = dict(evidence)
    seen = {e.key for e in merged.values()}
    for item in items:
        if item.key not in seen:
            merged[item.id] = item
            seen.add(item.key)
    return merged


_RELAY = re.compile(r"^\w+ returned HTTP \d+$")  # "orders returned HTTP 502": a caller relaying a downstream's status


def _cleared_since(tools: Toolbox, items: list[EvidenceItem]) -> datetime | None:
    """When the fault behind these evidence items was last seen, if it has since stopped; else None.

    Cleared means the cited log findings stopped recurring although their services served later requests.
    Relayed statuses ("X returned HTTP 502") are excluded: they keep recurring while any other fault is
    active, so they say nothing about whether this one stopped. With no later traffic there is nothing to
    compare, so the fault is presumed still active."""
    logs = [e for e in items if e.kind is EvidenceKind.log and not _RELAY.match(e.data["message"])]
    if not logs:
        return None
    for e in logs:
        service, last = e.data["service"], datetime.fromisoformat(e.data["last"])
        if tools.logs_truncated(service) or not tools.served_traffic_after(service, last):
            return None
    return max(datetime.fromisoformat(e.data["last"]) for e in logs)


def _drain(llm: LLM) -> list[str]:
    """Limits the provider applied (for example evidence it did not send): reported, never silent."""
    drain = getattr(llm, "drain_notes", None)
    return drain() if callable(drain) else []


def build_graph(source: TelemetrySource, llm: LLM, time_range: TimeRange, incident: IncidentInfo | None = None):
    scope = Scope(time_range, str(incident.id), incident.telemetry_ref) if incident else None
    tools = Toolbox(source, time_range, scope)

    def triage(state: State) -> State:
        service = state["incident"].service
        evidence = _merge({}, tools.error_traces(service))
        services = {service} | {s for e in evidence.values() for s in e.data["services"]}
        tools.services = services
        for svc in sorted(services):
            evidence = _merge(evidence, tools.logs(svc))
        for query in ("http_server_requests_total", "dependency_errors_total"):
            # Counters are cumulative and shared by every service, so keep only the series about the services
            # this incident touches; other services' history is not evidence about it.
            about_incident = [
                m for m in tools.metrics(query)
                if {m.data["labels"].get("service"), m.data["labels"].get("dependency")} & services
            ]
            evidence = _merge(evidence, about_incident)
        return {"evidence": evidence}

    def hypothesize(state: State) -> State:
        evidence = list(state["evidence"].values())
        tools.gaps.extend(flag_untrusted(state["incident"], evidence))  # visible to a human, whatever the model does
        drafts = llm.hypothesize(state["incident"], evidence)
        tools.gaps.extend(_drain(llm))
        if len(drafts) > MAX_DRAFTS:  # never drop candidates silently: a human must be able to see the cut
            tools.gaps.append(f"{len(drafts) - MAX_DRAFTS} of {len(drafts)} proposed hypotheses were not examined (limit {MAX_DRAFTS})")
        return {"drafts": drafts[:MAX_DRAFTS]}

    def gather(state: State) -> State:
        evidence, budget = state["evidence"], MAX_CHECKS_TOTAL
        for draft in state["drafts"]:
            for check in draft.checks[:MAX_CHECKS_PER_DRAFT]:
                if budget <= 0:
                    break
                budget -= 1
                if check.tool == "logs" and check.service:
                    evidence = _merge(evidence, tools.logs(check.service, check.contains))
                elif check.tool == "traces" and check.service:
                    evidence = _merge(evidence, tools.error_traces(check.service))
                elif check.tool == "metrics" and check.query:
                    evidence = _merge(evidence, tools.metrics(check.query))
        return {"evidence": evidence}

    def correlate(state: State) -> State:
        scores = llm.correlate(state["drafts"], list(state["evidence"].values()))
        tools.gaps.extend(n for n in _drain(llm) if n not in tools.gaps)
        return {"scores": scores}

    def conclude(state: State) -> State:
        evidence, drafts = state["evidence"], state.get("drafts", [])
        hypotheses: list[Hypothesis] = []
        discarded = 0
        cleared_notes: list[str] = []
        for score in state.get("scores", []):
            ids = list(dict.fromkeys(i for i in score.evidence_ids if i in evidence))
            if not 0 <= score.index < len(drafts) or not ids:
                discarded += 1  # claim cites no real evidence
                continue
            confidence = min(max(score.confidence, 0.0), 1.0)
            if len(ids) == 1:
                confidence = min(confidence, SINGLE_EVIDENCE_CAP)
            d = drafts[score.index]
            description, rationale = d.description, score.rationale
            if cleared := _cleared_since(tools, [evidence[i] for i in ids]):
                confidence = min(confidence, CLEARED_CAP)
                description = f"Cleared: {description}"
                rationale = f"{rationale} Last seen {cleared.isoformat(timespec='seconds')}; the service handled requests since without it recurring.".strip()
                cleared_notes.append(f"{d.description} (last seen {cleared.isoformat(timespec='seconds')})")
            hypotheses.append(
                Hypothesis(
                    category=d.category,
                    service=d.service,
                    description=description,
                    confidence=round(confidence, 2),
                    evidence_ids=ids,
                    rationale=rationale,
                )
            )
        hypotheses.sort(key=lambda h: h.confidence, reverse=True)

        identified = [h for h in hypotheses if h.confidence >= IDENTIFIED_THRESHOLD]
        if identified:
            outcome = InvestigationOutcome.root_cause_identified
            summary = "Root cause: " + "; ".join(f"{h.description} (confidence {h.confidence:.2f})" for h in identified)
        else:
            outcome = InvestigationOutcome.insufficient_evidence
            reason = (
                "no error signals found in the time range"
                if not evidence
                else "no hypothesis reached the confidence threshold"
            )
            summary = f"Insufficient evidence: {reason}."
        for h in identified:
            if h.category == "config_error":
                tools.gaps.append(MASKING_GAP.format(service=h.service))
        tools.finish(list(evidence.values()), tools.services)  # scoping exclusions, conflicts, missing telemetry
        gaps = tools.gaps
        if cleared_notes:
            summary += " Cleared, no longer active: " + "; ".join(cleared_notes) + "."
        if gaps:
            summary += " Telemetry gaps: " + "; ".join(gaps) + "."
        if discarded:
            summary += f" {discarded} unsupported claim(s) discarded."
        result = InvestigationResult(
            outcome=outcome,
            summary=summary,
            hypotheses=hypotheses,
            evidence=list(evidence.values()),
            gaps=gaps,
            discarded=discarded,
        )
        return {"result": result}

    g = StateGraph(State)
    for name, fn in [("triage", triage), ("hypothesize", hypothesize), ("gather", gather),
                     ("correlate", correlate), ("conclude", conclude)]:
        g.add_node(name, obs.traced_node(name, fn))
    g.add_edge(START, "triage")
    g.add_edge("triage", "hypothesize")
    # Nothing to test -> straight to an insufficient-evidence conclusion.
    g.add_conditional_edges("hypothesize", lambda s: "gather" if s["drafts"] else "conclude")
    g.add_edge("gather", "correlate")
    g.add_edge("correlate", "conclude")
    g.add_edge("conclude", END)
    return g.compile()


def investigate(
    incident: IncidentInfo, source: TelemetrySource, llm: LLM, time_range: TimeRange
) -> InvestigationResult:
    return build_graph(source, llm, time_range, incident).invoke({"incident": incident})["result"]
