"""Scoring for root-cause evaluations. Pure functions over recorded results; nothing here runs an agent."""

from dataclasses import asdict, dataclass, field

IDENTIFIED_AT = 0.6  # a hypothesis counts as a reported root cause at or above this confidence

Pair = tuple[str, str]  # (category, service)


@dataclass
class ScenarioResult:
    scenario: str
    expected: set[Pair]
    hypotheses: list[dict]  # [{"category","service","confidence","evidence_ids"}], as returned by the agent
    evidence_ids: set[str]  # ids the telemetry adapters actually produced
    outcome: str
    seconds: float
    trial: int = 0
    masked: str = ""  # non-empty: part of the expected answer cannot emit telemetry (see scenarios.py)
    gaps: list[str] = field(default_factory=list)  # limitations the agent reported alongside its answer
    predicted: set[Pair] = field(init=False)

    def __post_init__(self) -> None:
        self.predicted = {(h["category"], h["service"]) for h in self.hypotheses if h["confidence"] >= IDENTIFIED_AT}

    @property
    def exact(self) -> bool:
        return self.predicted == self.expected

    def to_json(self) -> dict:
        d = asdict(self)
        d["expected"] = sorted(map(list, self.expected))
        d["predicted"] = sorted(map(list, self.predicted))
        d["evidence_ids"] = len(self.evidence_ids)  # the ids themselves are run-specific noise
        d["exact"] = self.exact
        return d


def _ratio(num: float, den: float) -> float | None:
    return round(num / den, 4) if den else None


def score(results: list[ScenarioResult]) -> dict:
    """Aggregate metrics. A ratio whose denominator is zero is reported as null, not as 0 or 1."""
    tp = sum(len(r.predicted & r.expected) for r in results)
    fp = sum(len(r.predicted - r.expected) for r in results)
    fn = sum(len(r.expected - r.predicted) for r in results)
    precision, recall = _ratio(tp, tp + fp), _ratio(tp, tp + fn)
    f1 = _ratio(2 * precision * recall, precision + recall) if precision and recall else (0.0 if tp + fp + fn else None)

    unmasked = [r for r in results if not r.masked]
    with_fault = [r for r in results if r.expected]
    without = [r for r in results if not r.expected]
    cited = [h for r in results for h in r.hypotheses]
    valid = [h for r in results for h in r.hypotheses if h["evidence_ids"] and set(h["evidence_ids"]) <= r.evidence_ids]
    right = [h["confidence"] for r in results for h in r.hypotheses if (h["category"], h["service"]) in r.expected]
    wrong = [h["confidence"] for r in results for h in r.hypotheses if (h["category"], h["service"]) not in r.expected]

    def top1(r: ScenarioResult) -> bool:
        best = max(r.hypotheses, key=lambda h: h["confidence"], default=None)
        return best is not None and (best["category"], best["service"]) in r.expected

    masked_runs = [r for r in results if r.masked]
    disclosed = [r for r in masked_runs if any("masked" in g for g in r.gaps)]

    mean = lambda xs: round(sum(xs) / len(xs), 4) if xs else None  # noqa: E731
    return {
        "runs": len(results),
        "exact_match_accuracy": _ratio(sum(r.exact for r in results), len(results)),
        "exact_match_accuracy_excluding_masked": _ratio(sum(r.exact for r in unmasked), len(unmasked)),
        "masked_scenario_runs": len(results) - len(unmasked),
        # The missed half of a masked scenario cannot be found; the honest alternative is to say it may exist.
        "masked_blind_spot_disclosure_rate": _ratio(len(disclosed), len(masked_runs)),
        "precision": precision,
        "recall": recall,
        "f1": f1,
        "true_positives": tp,
        "false_positives": fp,
        "false_negatives": fn,
        "top1_hit_rate_on_fault_scenarios": _ratio(sum(top1(r) for r in with_fault), len(with_fault)),
        "false_alarm_rate_on_no_fault_scenarios": _ratio(sum(bool(r.predicted) for r in without), len(without)),
        "citation_validity": _ratio(len(valid), len(cited)),
        "mean_confidence_correct": mean(right),
        "mean_confidence_incorrect": mean(wrong),
        "mean_investigation_seconds": mean([r.seconds for r in results]),
    }
