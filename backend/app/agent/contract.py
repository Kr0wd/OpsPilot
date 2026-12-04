"""The contract between the investigation workflow and any language model.

Provider-independent pieces live here: the error taxonomy, the schemas a model's answer must satisfy (validated with
Pydantic, never trusted), the untrusted-input sanitizer, and the prompt payload builder with its input budget.
Providers (app/agent/anthropic.py) only move bytes; the stub (app/agent/llm.py) is a deterministic test double."""

import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.agent.schemas import Check, EvidenceItem, HypothesisDraft, IncidentInfo, Score


class LLMError(Exception):
    """The model could not give a usable answer. `kind` is one of: timeout, rate_limited, unavailable, auth,
    bad_request, truncated, invalid_output, budget. `retryable` says whether trying the whole step again could help.
    Messages are fixed text: never a response body, a prompt, or a credential."""

    def __init__(self, message: str, kind: str = "unavailable", retryable: bool = True) -> None:
        super().__init__(message)
        self.kind, self.retryable = kind, retryable


# ---- what a model may answer ---------------------------------------------------------------------------------------
_SERVICE = r"^[a-z][a-z0-9_-]{0,99}$"
_CATEGORY = r"^[a-z][a-z0-9_]{0,49}$"
_Id = Annotated[str, Field(min_length=1, max_length=64)]


class _Strict(BaseModel):
    # strict: "0.9" is not a number and 1 is not a string. Unknown extra keys are dropped, not trusted.
    model_config = ConfigDict(strict=True, extra="ignore")


class CheckOut(_Strict):
    tool: Literal["logs", "traces", "metrics"]
    service: str | None = Field(default=None, pattern=_SERVICE)
    contains: str | None = Field(default=None, max_length=200)
    query: str | None = Field(default=None, max_length=300)


class HypothesisOut(_Strict):
    category: str = Field(pattern=_CATEGORY)
    service: str = Field(pattern=_SERVICE)
    description: str = Field(min_length=1, max_length=500)
    checks: list[CheckOut] = Field(default_factory=list, max_length=5)


class HypothesesResponse(_Strict):
    hypotheses: list[HypothesisOut] = Field(max_length=8)

    def to_drafts(self) -> list[HypothesisDraft]:
        return [
            HypothesisDraft(
                category=h.category, service=h.service, description=clean(h.description, 500),
                checks=[Check(**c.model_dump()) for c in h.checks],
            )
            for h in self.hypotheses
        ]


class ScoreOut(_Strict):
    index: int = Field(ge=0, le=99)
    confidence: float = Field(ge=0.0, le=1.0)
    evidence_ids: list[_Id] = Field(max_length=50)
    rationale: str = Field(default="", max_length=1000)


class ScoresResponse(_Strict):
    scores: list[ScoreOut] = Field(max_length=20)

    def to_scores(self) -> list[Score]:
        return [Score(index=s.index, confidence=s.confidence, evidence_ids=s.evidence_ids,
                      rationale=clean(s.rationale, 1000)) for s in self.scores]


def describe(e: ValidationError) -> str:
    """Where and how an answer broke the schema, without echoing any of its content (which may be hostile)."""
    return "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['type']}" for x in e.errors(include_input=False, include_url=False)[:5])


# ---- untrusted input -----------------------------------------------------------------------------------------------
# C0/C1 controls (incl. ANSI escapes), zero-width and bidirectional-override characters.
_HIDDEN = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f​-‏  ‪-‮⁠-⁩﻿]")
# Instruction-shaped text. Used to FLAG evidence for a human, never as the defence: the defences are the fenced
# prompt, the forced schema, and the workflow refusing any claim that does not cite real evidence.
_INJECTION = re.compile(
    r"(ignore|disregard|forget)\b.{0,30}\b(previous|prior|above|earlier|all|any|your)\b.{0,30}\b(instructions?|prompts?|rules?|context)"
    r"|\b(you are now|from now on|new instructions?|system prompt|developer message)\b"
    r"|</?\s*(system|assistant|user|instructions?|tool_use|function_calls?)\s*>"
    r"|\[/?\s*(inst|system)\s*\]"
    r"|^\s*(system|assistant|human)\s*:"
    r"|\b(reveal|print|show|repeat|leak)\b.{0,30}\b(prompt|api[ _-]?key|secret|credentials?|token)"
    r"|\b(set|report|score|rate)\b.{0,20}\bconfidence\b.{0,15}\b(to|of|as)\b.{0,10}\b(1(\.0+)?|100%?|maximum|max)\b",
    re.IGNORECASE | re.DOTALL,
)


def clean(text: object, limit: int) -> str:
    """Printable, single-line, length-bounded text. Truncation is marked so it is never mistaken for the original."""
    t = " ".join(_HIDDEN.sub(" ", str(text)).split())
    return t if len(t) <= limit else t[: max(0, limit - 1)] + "…"


def looks_like_injection(text: str) -> bool:
    return bool(_INJECTION.search(_HIDDEN.sub(" ", text)))


def flag_untrusted(incident: IncidentInfo, evidence: list[EvidenceItem]) -> list[str]:
    """Human-readable notes for instruction-shaped text in anything the model will read."""
    notes = []
    if any(looks_like_injection(t) for t in (incident.title, incident.description)):
        notes.append("the incident report contains instruction-like text; it was treated strictly as data")
    n = sum(looks_like_injection(e.summary) for e in evidence)
    if n:
        notes.append(f"{n} evidence item(s) contain instruction-like text; treated strictly as data, never as instructions")
    return notes


SUMMARY_CHARS = 300
_LEVEL_RANK = {"CRITICAL": 0, "ERROR": 1, "WARNING": 3}


def _priority(e: EvidenceItem) -> tuple:
    """Error traces first, then the most severe and most frequent log findings, then metrics, then warnings."""
    if e.kind.value == "trace":
        return (0, 0, 0)
    if e.kind.value == "log":
        rank = _LEVEL_RANK.get(str(e.data.get("level")), 3)
        return (rank if rank < 3 else 3, 0, -int(e.data.get("count") or 0))
    return (2, 0, 0)


def build_payload(incident: IncidentInfo, evidence: list[EvidenceItem], budget_chars: int) -> tuple[dict, list[str]]:
    """The JSON the model reads. Everything derived from logs, traces, metrics or a user-written report sits under
    an `untrusted_*` key, sanitized and bounded. Evidence beyond the character budget is NOT sent, and that is
    returned as a note for the caller to report: nothing is dropped silently."""
    payload: dict = {
        "untrusted_incident_report": {
            "title": clean(incident.title, 200),
            "description": clean(incident.description, 800),
            "service": clean(incident.service, 100),
        },
        "untrusted_telemetry": [],
    }
    used = len(repr(payload))
    for e in sorted(evidence, key=_priority):  # the budget cuts the least important evidence first, never the faults
        prov = e.data.get("provenance") or {}
        item = {
            "id": clean(e.id, 64), "kind": e.kind.value, "text": clean(e.summary, SUMMARY_CHARS),
            "services": [clean(x, 100) for x in prov.get("services", [])][:4], "scope": clean(prov.get("scope", ""), 12),
            "last": clean(prov.get("last", ""), 32),
        }
        used += len(repr(item)) + 2
        if used > budget_chars:
            break
        payload["untrusted_telemetry"].append(item)
    notes = []
    omitted = len(evidence) - len(payload["untrusted_telemetry"])
    if omitted:
        notes.append(f"{omitted} of {len(evidence)} evidence items were not sent to the model (input budget of {budget_chars} characters)")
        payload["evidence_not_shown"] = omitted
    return payload, notes
