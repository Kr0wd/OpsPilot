"""LLM seam for the investigation workflow.

The workflow only needs two judgements: propose hypotheses from the first evidence, and score them against all
evidence. Providers implement the `LLM` protocol: StubLLM here is a deterministic, rule-based TEST DOUBLE (offline
tests, the demo and the evaluation pipeline); AnthropicLLM (app/agent/anthropic.py) asks a real model through a
schema-validated contract (app/agent/contract.py). Neither is trusted: the workflow validates every evidence id and
bounds every requested lookup. A provider may also offer `drain_notes()` (limits it applied, reported as gaps) and
`stats` (what happened on the wire, used by the evaluation harness)."""

import re
from typing import Protocol

from app.agent.anthropic import AnthropicLLM
from app.agent.contract import LLMError
from app.agent.schemas import Check, EvidenceItem, HypothesisDraft, IncidentInfo, Score
from app.config import Settings
from app.models import EvidenceKind


class LLM(Protocol):
    def hypothesize(self, incident: IncidentInfo, evidence: list[EvidenceItem]) -> list[HypothesisDraft]: ...

    def correlate(self, drafts: list[HypothesisDraft], evidence: list[EvidenceItem]) -> list[Score]: ...


# ---------------------------------------------------------------------------
# Deterministic stub
# ---------------------------------------------------------------------------
_ROOT_LOGS = {  # category -> (message fragment, description template)
    "db_failure": ("could not connect to server", "Database unreachable from {service}"),
    "redis_outage": ("redis: connection refused", "Redis outage affecting {service}"),
    "config_error": ("invalid configuration", "Configuration error in {service}"),
}
_TIMEOUT = re.compile(r"timeout calling (\w+)")
_TRACE_OP = {  # category -> predicate over (error span service, operation) for a draft's service
    "db_failure": lambda svc, s, op: s == svc and op == "db.query",
    "redis_outage": lambda svc, s, op: s == svc and op.startswith("redis"),
    "config_error": lambda svc, s, op: s == svc,
    "dependency_timeout": lambda svc, s, op: op.startswith(f"POST {svc}"),
}
_METRIC = {  # category -> predicate over a metric series' (metric, labels) for a draft's service
    "db_failure": lambda svc, m, l: m == "dependency_errors_total" and l.get("service") == svc and l.get("dependency") == "db",
    "redis_outage": lambda svc, m, l: m == "dependency_errors_total" and l.get("service") == svc and l.get("dependency") == "redis",
    "dependency_timeout": lambda svc, m, l: m == "dependency_errors_total" and l.get("dependency") == svc,
    "config_error": lambda svc, m, l: m == "http_server_requests_total" and l.get("service") == svc and l.get("status_code") == "500",
}


class StubLLM:
    """Rule-based stand-in that reasons only over evidence it is shown."""

    def hypothesize(self, incident: IncidentInfo, evidence: list[EvidenceItem]) -> list[HypothesisDraft]:
        found: dict[tuple[str, str], str] = {}
        timeouts: dict[str, set[str]] = {}  # target -> services that logged "timeout calling <target>"
        for e in evidence:
            if e.kind is not EvidenceKind.log:
                continue
            service, message = e.data["service"], e.data["message"]
            for category, (fragment, template) in _ROOT_LOGS.items():
                if fragment in message:
                    found[(category, service)] = template.format(service=service)
            if m := _TIMEOUT.search(message):
                timeouts.setdefault(m.group(1), set()).add(service)
        # A timeout calling X is a consequence, not a cause, when X itself times out calling something deeper
        # (the caller's timer simply ran out while X waited). Report only the deepest targets. In a cycle
        # nothing is "deepest", so keep them all rather than report nothing.
        callers = {c for cs in timeouts.values() for c in cs}
        for target in [t for t in timeouts if t not in callers] or list(timeouts):
            found[("dependency_timeout", target)] = (
                f"{target} not responding (timeouts calling it from {', '.join(sorted(timeouts[target]))})"
            )
        return [
            HypothesisDraft(
                category=cat,
                service=svc,
                description=desc,
                checks=[Check(tool="logs", service=svc), Check(tool="traces", service=svc)],
            )
            for (cat, svc), desc in found.items()
        ]

    def correlate(self, drafts: list[HypothesisDraft], evidence: list[EvidenceItem]) -> list[Score]:
        return [self._score(i, d, evidence) for i, d in enumerate(drafts)]

    def _score(self, index: int, d: HypothesisDraft, evidence: list[EvidenceItem]) -> Score:
        weights = {"primary": 0.4, "symptom": 0.1, "trace": 0.25, "metric": 0.2}
        hits: dict[str, list[str]] = {k: [] for k in weights}
        for e in evidence:
            x = e.data
            if e.kind is EvidenceKind.log:
                if d.category == "dependency_timeout":
                    m = _TIMEOUT.search(x["message"])
                    primary = bool(m and m.group(1) == d.service)
                else:
                    primary = x["service"] == d.service and _ROOT_LOGS[d.category][0] in x["message"]
                if primary:
                    hits["primary"].append(e.id)
                elif re.fullmatch(rf"{d.service} returned HTTP \d+", x["message"]):
                    hits["symptom"].append(e.id)
            elif e.kind is EvidenceKind.trace:
                if any(_TRACE_OP[d.category](d.service, s["service"], s["operation"]) for s in x["error_spans"]):
                    hits["trace"].append(e.id)
            elif e.kind is EvidenceKind.metric and _METRIC[d.category](d.service, x["metric"], x["labels"]):
                hits["metric"].append(e.id)
        confidence = min(0.95, sum(w for k, w in weights.items() if hits[k]))
        found = [k for k in weights if hits[k]]
        return Score(
            index=index,
            confidence=confidence,
            evidence_ids=[i for k in weights for i in hits[k]],
            rationale="supported by " + (", ".join(found) if found else "no evidence"),
        )


def get_llm(settings: Settings) -> LLM:
    if settings.llm_provider == "stub":
        return StubLLM()
    if settings.llm_provider == "anthropic":
        if settings.anthropic_api_key is None or not settings.anthropic_api_key.get_secret_value():
            raise LLMError("OPSPILOT_ANTHROPIC_API_KEY is not set", "auth", retryable=False)
        return AnthropicLLM(
            settings.anthropic_api_key, settings.llm_model, timeout_s=settings.llm_timeout_s,
            max_attempts=settings.llm_max_attempts, max_output_tokens=settings.llm_max_output_tokens,
            max_input_chars=settings.llm_max_input_chars, backoff_s=settings.llm_backoff_s,
        )
    if settings.llm_provider == "nvidia":
        if settings.nvidia_api_key is None or not settings.nvidia_api_key.get_secret_value():
            raise LLMError("OPSPILOT_NVIDIA_API_KEY is not set", "auth", retryable=False)
        from app.agent.openai_compat import OpenAICompatLLM

        return OpenAICompatLLM(
            settings.nvidia_api_key, settings.nvidia_model, timeout_s=settings.llm_timeout_s,
            max_attempts=settings.llm_max_attempts, max_output_tokens=settings.llm_max_output_tokens,
            max_input_chars=settings.llm_max_input_chars, backoff_s=settings.llm_backoff_s,
        )
    raise ValueError(f"unknown llm_provider: {settings.llm_provider!r}")
