"""Data types shared by the investigation workflow."""

import uuid
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.models import EvidenceKind, InvestigationOutcome


class IncidentInfo(BaseModel):
    id: uuid.UUID
    title: str
    description: str = ""
    service: str  # the service the incident was reported against (entry point of the search)
    telemetry_ref: str | None = None  # the incident tag this incident's telemetry carries, when it differs from `id`


class EvidenceItem(BaseModel):
    """One concrete finding returned by a telemetry adapter. The id is what claims cite."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    kind: EvidenceKind
    source_query: str
    summary: str
    data: dict[str, Any] = Field(default_factory=dict)
    key: str  # identity used to de-duplicate repeated findings; not persisted


class Check(BaseModel):
    """A read-only telemetry lookup an LLM may request to test a hypothesis."""

    tool: Literal["logs", "traces", "metrics"]
    service: str | None = Field(default=None, max_length=100)
    contains: str | None = Field(default=None, max_length=200)
    query: str | None = Field(default=None, max_length=300)


class HypothesisDraft(BaseModel):
    category: str = Field(max_length=50)
    service: str = Field(max_length=100)
    description: str
    checks: list[Check] = Field(default_factory=list)


class Score(BaseModel):
    """LLM verdict on draft number `index`, citing evidence ids it believes support it."""

    index: int
    confidence: float
    evidence_ids: list[str]
    rationale: str = ""


class Hypothesis(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    category: str
    service: str
    description: str
    confidence: float
    evidence_ids: list[str]
    rationale: str = ""


class InvestigationResult(BaseModel):
    outcome: InvestigationOutcome
    summary: str
    hypotheses: list[Hypothesis]  # ranked, most confident first; every one has valid evidence
    evidence: list[EvidenceItem]
    gaps: list[str]  # telemetry that could not be retrieved (backend down, truncated, ...)
    discarded: int  # LLM claims dropped for citing no real evidence
