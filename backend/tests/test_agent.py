"""Investigation workflow invariants, persistence and LLM seam. Accuracy against
the simulator's injected faults lives in simulator/tests/test_agent_accuracy.py."""

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from app.agent.graph import MAX_CHECKS_PER_DRAFT, investigate
from app.agent.llm import AnthropicLLM, LLMError, StubLLM, get_llm
from app.agent.schemas import Check, HypothesisDraft, IncidentInfo, Score
from app.agent.service import run_investigation
from app.config import Settings
from app.models import (
    AuditLog,
    Evidence,
    Incident,
    IncidentStatus,
    InvestigationOutcome,
    InvestigationStatus,
    RootCause,
    Severity,
)
from app.telemetry.base import (
    LogEntry,
    MetricPoint,
    MetricSeries,
    Span,
    TelemetryUnavailable,
    TimeRange,
    Trace,
)
from app.telemetry.fixture import FixtureTelemetrySource

NOW = datetime.now(UTC)
RANGE = TimeRange(start=NOW - timedelta(hours=1), end=NOW + timedelta(hours=1))
INFO = IncidentInfo(id=uuid.uuid4(), title="payments failing", service="payments")
DB_ERR = "could not connect to server: Connection refused (db:5432)"


def db_failure_source(logs: bool = True, trace: bool = True, metric: bool = True) -> FixtureTelemetrySource:
    log = LogEntry(timestamp=NOW, service="payments", level="ERROR", message=DB_ERR, trace_id="t" * 32)
    spans = [
        Span(span_id="1", service="payments", operation="POST /payments", start=NOW, duration_ms=3, error=True),
        Span(span_id="2", parent_id="1", service="payments", operation="db.query", start=NOW, duration_ms=1, error=True),
    ]
    series = MetricSeries(
        metric="dependency_errors_total",
        labels={"service": "payments", "dependency": "db"},
        points=[MetricPoint(timestamp=NOW, value=2)],
    )
    return FixtureTelemetrySource(
        logs=[log, log] if logs else [],
        traces=[Trace(trace_id="a" * 32, spans=spans)] if trace else [],
        metrics=[series] if metric else [],
    )


class ScriptedLLM:
    """Returns whatever the test dictates, so invariants can be attacked directly."""

    def __init__(self, drafts, scores_fn):
        self.drafts, self.scores_fn, self.correlate_calls = drafts, scores_fn, 0

    def hypothesize(self, incident, evidence):
        return self.drafts

    def correlate(self, drafts, evidence):
        self.correlate_calls += 1
        return self.scores_fn(evidence)


DRAFT = HypothesisDraft(category="db_failure", service="payments", description="db down")


# -- evidence invariant -----------------------------------------------------------
def test_stub_end_to_end_identifies_root_cause_with_real_evidence_ids():
    result = investigate(INFO, db_failure_source(), StubLLM(), RANGE)
    assert result.outcome is InvestigationOutcome.root_cause_identified
    (h,) = result.hypotheses
    assert (h.category, h.service) == ("db_failure", "payments")
    assert h.confidence >= 0.6
    known = {e.id: e for e in result.evidence}
    assert h.evidence_ids and set(h.evidence_ids) <= set(known)
    assert {known[i].kind.value for i in h.evidence_ids} == {"log", "trace", "metric"}
    # evidence content comes from the adapter records, not from the LLM
    log_evidence = next(e for e in known.values() if e.kind.value == "log")
    assert log_evidence.data["count"] == 2


def test_fabricated_evidence_ids_are_discarded():
    llm = ScriptedLLM(
        [DRAFT, DRAFT],
        lambda ev: [
            Score(index=0, confidence=0.99, evidence_ids=["made-up-id", str(uuid.uuid4())]),  # nothing real
            Score(index=1, confidence=0.9, evidence_ids=[ev[0].id, "made-up-id", ev[1].id]),  # partly real
        ],
    )
    result = investigate(INFO, db_failure_source(), llm, RANGE)
    (h,) = result.hypotheses
    assert len(h.evidence_ids) == 2 and "made-up-id" not in h.evidence_ids
    assert result.discarded == 1 and "1 unsupported claim(s) discarded" in result.summary


def test_bad_index_discarded_and_confidence_clamped():
    llm = ScriptedLLM(
        [DRAFT],
        lambda ev: [
            Score(index=7, confidence=0.9, evidence_ids=[ev[0].id]),
            Score(index=-1, confidence=0.9, evidence_ids=[ev[0].id]),
            Score(index=0, confidence=5.0, evidence_ids=[e.id for e in ev]),
        ],
    )
    result = investigate(INFO, db_failure_source(), llm, RANGE)
    assert result.discarded == 2
    assert result.hypotheses[0].confidence == 1.0


def test_single_piece_of_evidence_is_never_conclusive():
    llm = ScriptedLLM([DRAFT], lambda ev: [Score(index=0, confidence=0.99, evidence_ids=[ev[0].id])])
    result = investigate(INFO, db_failure_source(), llm, RANGE)
    assert result.hypotheses[0].confidence == 0.5
    assert result.outcome is InvestigationOutcome.insufficient_evidence


def test_multiple_hypotheses_ranked_and_all_identified():
    other = HypothesisDraft(category="x", service="payments", description="other")
    llm = ScriptedLLM(
        [DRAFT, other],
        lambda ev: [
            Score(index=0, confidence=0.7, evidence_ids=[e.id for e in ev]),
            Score(index=1, confidence=0.9, evidence_ids=[e.id for e in ev]),
        ],
    )
    result = investigate(INFO, db_failure_source(), llm, RANGE)
    assert [h.description for h in result.hypotheses] == ["other", "db down"]
    assert result.outcome is InvestigationOutcome.root_cause_identified
    assert "other" in result.summary and "db down" in result.summary


# -- insufficient evidence ------------------------------------------------------------------
def test_no_telemetry_is_insufficient_and_skips_correlation():
    llm = ScriptedLLM([], lambda ev: [])
    result = investigate(INFO, FixtureTelemetrySource(), llm, RANGE)
    assert result.outcome is InvestigationOutcome.insufficient_evidence
    assert result.hypotheses == [] and result.evidence == []
    assert "no error signals" in result.summary
    assert llm.correlate_calls == 0


def test_log_only_evidence_is_below_threshold():
    result = investigate(INFO, db_failure_source(trace=False, metric=False), StubLLM(), RANGE)
    assert result.outcome is InvestigationOutcome.insufficient_evidence
    assert result.hypotheses[0].confidence == 0.4  # a hypothesis, but not a conclusion


def test_stub_does_not_hypothesize_from_unrelated_errors():
    log = LogEntry(timestamp=NOW, service="payments", level="ERROR", message="disk quota warning")
    result = investigate(INFO, FixtureTelemetrySource(logs=[log]), StubLLM(), RANGE)
    assert result.hypotheses == [] and len(result.evidence) == 1


# -- unavailable backends ---------------------------------------------------------------------
class LogsDown(FixtureTelemetrySource):
    def query_logs(self, *a, **k):
        raise TelemetryUnavailable("loki", "unreachable")


def test_backend_outage_becomes_gap_not_evidence():
    healthy = db_failure_source()
    src = LogsDown(traces=healthy.query_traces("payments", RANGE), metrics=healthy.query_metrics("dependency_errors_total", RANGE))
    result = investigate(INFO, src, StubLLM(), RANGE)
    assert result.gaps and all("loki" in g for g in result.gaps)
    assert "Telemetry gaps" in result.summary
    assert all(e.kind.value != "log" for e in result.evidence)
    assert result.outcome is InvestigationOutcome.insufficient_evidence  # nothing to hypothesize from


# -- bounded LLM influence ----------------------------------------------------------------------
class CountingSource(FixtureTelemetrySource):
    log_calls = 0

    def query_logs(self, *a, **k):
        self.log_calls += 1
        return super().query_logs(*a, **k)


def test_llm_requested_checks_are_capped():
    checks = [Check(tool="logs", service=f"svc{i}") for i in range(50)]
    draft = HypothesisDraft(category="c", service="s", description="d", checks=checks)
    src = CountingSource()
    investigate(INFO, src, ScriptedLLM([draft], lambda ev: []), RANGE)
    assert src.log_calls == 1 + MAX_CHECKS_PER_DRAFT  # triage (incident service) + capped checks


# -- persistence ---------------------------------------------------------------------------------
def make_incident(db) -> Incident:
    incident = Incident(title="payments failing", service="payments", severity=Severity.high)
    db.add(incident)
    db.flush()
    return incident


def test_run_investigation_persists_result(db):
    incident = make_incident(db)
    inv = run_investigation(db, incident.id, db_failure_source(), StubLLM(), RANGE)
    db.commit()

    assert inv.status is InvestigationStatus.completed
    assert inv.outcome is InvestigationOutcome.root_cause_identified
    assert incident.status is IncidentStatus.investigating
    evidence_ids = {str(e.id) for e in db.scalars(select(Evidence))}
    (cause,) = db.scalars(select(RootCause)).all()
    assert (cause.category, cause.service) == ("db_failure", "payments")
    assert cause.evidence_ids and set(cause.evidence_ids) <= evidence_ids  # citations resolve to stored rows
    events = [a.event for a in db.scalars(select(AuditLog).order_by(AuditLog.created_at))]
    assert events == ["investigation.started", "investigation.completed"]


def test_run_investigation_insufficient_evidence_persists_no_causes(db):
    incident = make_incident(db)
    inv = run_investigation(db, incident.id, FixtureTelemetrySource(), StubLLM(), RANGE)
    assert inv.status is InvestigationStatus.completed
    assert inv.outcome is InvestigationOutcome.insufficient_evidence
    assert db.scalars(select(RootCause)).all() == []


class BrokenLLM:
    def hypothesize(self, *a):
        raise LLMError("model unreachable")

    correlate = hypothesize


def test_llm_failure_marks_investigation_failed(db):
    incident = make_incident(db)
    inv = run_investigation(db, incident.id, db_failure_source(), BrokenLLM(), RANGE)
    assert inv.status is InvestigationStatus.failed
    assert "model unreachable" in inv.summary and inv.outcome is None
    assert db.scalars(select(RootCause)).all() == []
    assert "investigation.failed" in [a.event for a in db.scalars(select(AuditLog))]


def test_unknown_incident_raises(db):
    with pytest.raises(LookupError):
        run_investigation(db, uuid.uuid4(), FixtureTelemetrySource(), StubLLM(), RANGE)


# -- LLM provider seam ---------------------------------------------------------------------------
def anthropic(handler) -> AnthropicLLM:
    return AnthropicLLM("sk-test", "claude-sonnet-5-5", httpx.Client(transport=httpx.MockTransport(handler)))


def reply(text: str):
    return lambda r: httpx.Response(200, json={"content": [{"type": "text", "text": text}]})


def test_anthropic_request_shape_and_parsing():
    seen = []
    ok = reply('Sure: {"hypotheses":[{"category":"db_failure","service":"payments","description":"d"}]}')

    def handler(r: httpx.Request):
        seen.append(r)
        return ok(r)

    drafts = anthropic(handler).hypothesize(INFO, [])
    assert drafts[0].service == "payments"
    req = seen[0]
    assert str(req.url) == "https://api.anthropic.com/v1/messages"
    assert req.headers["x-api-key"] == "sk-test" and req.headers["anthropic-version"] == "2023-06-01"
    body = httpx.Response(200, content=req.content).json()
    assert body["model"] == "claude-sonnet-5-5" and "untrusted" in body["system"]


def test_anthropic_scores_parse_as_is_and_conclude_is_what_rejects_them():
    llm = anthropic(reply('{"scores":[{"index":0,"confidence":0.9,"evidence_ids":["fake"],"rationale":"r"}]}'))
    assert llm.correlate([DRAFT], [])[0].evidence_ids == ["fake"]


@pytest.mark.parametrize("handler", [reply("no json here"), reply('{"wrong":1}'), lambda r: httpx.Response(500)])
def test_anthropic_bad_output_or_http_error_raises_llm_error(handler):
    with pytest.raises(LLMError):
        anthropic(handler).hypothesize(INFO, [])


def test_get_llm_selection():
    assert isinstance(get_llm(Settings(llm_provider="stub")), StubLLM)
    assert isinstance(get_llm(Settings(llm_provider="anthropic", anthropic_api_key="k")), AnthropicLLM)
    with pytest.raises(LLMError):
        get_llm(Settings(llm_provider="anthropic", anthropic_api_key=None))
    with pytest.raises(ValueError):
        get_llm(Settings(llm_provider="nope"))


# -- cascading timeouts ---------------------------------------------------------------------------
def timeout_source(*links: tuple[str, str]) -> FixtureTelemetrySource:
    """Each (caller, target) link means `caller` logged 'timeout calling <target>'. Signals are complete
    (log + error trace + dependency metric) so every reported hypothesis is confident."""
    logs = [LogEntry(timestamp=NOW, service=c, level="ERROR", message=f"timeout calling {t} after 1.0s") for c, t in links]
    spans = [
        Span(span_id=str(i), service=c, operation=f"POST {t}/x", start=NOW, duration_ms=1000, error=True)
        for i, (c, t) in enumerate(links)
    ]
    series = [
        MetricSeries(
            metric="dependency_errors_total",
            labels={"service": c, "dependency": t},
            points=[MetricPoint(timestamp=NOW, value=3)],
        )
        for c, t in links
    ]
    return FixtureTelemetrySource(logs=logs, traces=[Trace(trace_id="b" * 32, spans=spans)], metrics=series)


def reported(links, reported_at="gateway"):
    info = IncidentInfo(id=uuid.uuid4(), title="t", service=reported_at)
    result = investigate(info, timeout_source(*links), StubLLM(), RANGE)
    return result, {(h.category, h.service) for h in result.hypotheses if h.confidence >= 0.6}


def test_downstream_timeout_that_is_a_consequence_is_not_an_independent_root_cause():
    # The live run: orders timed out calling payments, and so (1.0 s timers) did the gateway calling orders.
    result, found = reported([("gateway", "orders"), ("orders", "payments")])
    assert found == {("dependency_timeout", "payments")}
    assert [h.service for h in result.hypotheses] == ["payments"]  # not even a low-confidence "orders" claim
    assert result.outcome is InvestigationOutcome.root_cause_identified
    assert "orders" in result.hypotheses[0].description  # the caller that saw it is still named


def test_a_lone_timeout_is_still_reported():
    assert reported([("gateway", "orders")])[1] == {("dependency_timeout", "orders")}
    assert reported([("orders", "payments")], reported_at="orders")[1] == {("dependency_timeout", "payments")}


def test_independent_timeouts_are_both_reported():
    _, found = reported([("gateway", "orders"), ("billing", "payments")])
    assert found == {("dependency_timeout", "orders"), ("dependency_timeout", "payments")}


def test_only_the_deepest_target_of_a_longer_chain_is_reported():
    _, found = reported([("gateway", "orders"), ("orders", "payments"), ("payments", "ledger")])
    assert found == {("dependency_timeout", "ledger")}


def test_several_callers_of_one_dead_target_make_one_hypothesis():
    result, found = reported([("gateway", "payments"), ("orders", "payments")])
    assert found == {("dependency_timeout", "payments")} and len(result.hypotheses) == 1
    assert "gateway, orders" in result.hypotheses[0].description


def test_a_timeout_cycle_is_not_collapsed_to_nothing():
    _, found = reported([("orders", "payments"), ("payments", "orders")], reported_at="orders")
    assert found == {("dependency_timeout", "payments"), ("dependency_timeout", "orders")}


def test_cascade_rule_does_not_hide_an_unrelated_root_cause():
    base = db_failure_source()
    mixed = FixtureTelemetrySource(
        logs=base.query_logs("payments", RANGE) + timeout_source(("gateway", "orders"), ("orders", "payments")).query_logs("gateway", RANGE)
        + timeout_source(("orders", "payments")).query_logs("orders", RANGE),
        traces=base.query_traces("payments", RANGE) + timeout_source(("orders", "payments")).query_traces("orders", RANGE),
        metrics=base.query_metrics("dependency_errors_total", RANGE) + timeout_source(("orders", "payments")).query_metrics("dependency_errors_total", RANGE),
    )
    info = IncidentInfo(id=uuid.uuid4(), title="t", service="payments")
    result = investigate(info, mixed, StubLLM(), RANGE)
    categories = {(h.category, h.service) for h in result.hypotheses if h.confidence >= 0.6}
    assert ("db_failure", "payments") in categories and ("dependency_timeout", "orders") not in categories


# -- candidate hypotheses beyond the cap are never silently dropped -----------------------------------------
def noisy_source() -> FixtureTelemetrySource:
    """Six distinct candidate causes, with the real one (db failure on payments) last in evidence order.
    Real-browser finding: a noisy lookback window produced more candidates than the old cap of 5, and the
    active payments database failure was the one silently dropped."""
    t = lambda n: NOW + timedelta(seconds=n)  # noqa: E731
    db = "could not connect to server: Connection refused (db:5432)"
    cfg = "invalid configuration: required setting {}_API_KEY is not set"
    redis = "redis: connection refused (redis:6379); falling back to database"
    rows = [
        ("gateway", "ERROR", cfg.format("GATEWAY"), 0),
        ("orders", "ERROR", db, 1),
        ("orders", "ERROR", cfg.format("ORDERS"), 2),
        ("orders", "WARNING", redis, 3),
        ("payments", "ERROR", cfg.format("PAYMENTS"), 4),
        ("payments", "ERROR", db, 5),
    ]
    spans = [
        Span(span_id="1", service="gateway", operation="POST /checkout", start=t(0), duration_ms=5, error=True),
        Span(span_id="2", parent_id="1", service="orders", operation="POST /orders", start=t(0), duration_ms=4, error=True),
        Span(span_id="3", parent_id="2", service="payments", operation="db.query", start=t(0), duration_ms=1, error=True),
    ]
    metric = MetricSeries(
        metric="dependency_errors_total",
        labels={"service": "payments", "dependency": "db"},
        points=[MetricPoint(timestamp=NOW, value=3)],
    )
    return FixtureTelemetrySource(
        logs=[LogEntry(timestamp=t(n), service=s, level=lv, message=m) for s, lv, m, n in rows],
        traces=[Trace(trace_id="c" * 32, spans=spans)],
        metrics=[metric],
    )


def test_every_candidate_is_examined_including_the_active_database_failure():
    info = IncidentInfo(id=uuid.uuid4(), title="t", service="gateway")
    result = investigate(info, noisy_source(), StubLLM(), RANGE)
    candidates = {(h.category, h.service) for h in result.hypotheses}
    assert candidates == {
        ("config_error", "gateway"), ("db_failure", "orders"), ("config_error", "orders"),
        ("redis_outage", "orders"), ("config_error", "payments"), ("db_failure", "payments"),
    }
    assert [g for g in result.gaps if "masked" not in g] == []  # nothing was cut off, so no truncation gap
    best = next(h for h in result.hypotheses if (h.category, h.service) == ("db_failure", "payments"))
    assert best.confidence >= 0.6 and best.evidence_ids  # reported as a root cause, with real evidence


def test_candidates_beyond_the_limit_are_reported_as_a_gap_not_silently_dropped(monkeypatch):
    import app.agent.graph as graph

    monkeypatch.setattr(graph, "MAX_DRAFTS", 2)
    info = IncidentInfo(id=uuid.uuid4(), title="t", service="gateway")
    result = graph.investigate(info, noisy_source(), StubLLM(), RANGE)
    assert len(result.hypotheses) <= 2
    assert any("4 of 6 proposed hypotheses were not examined" in g for g in result.gaps)
    assert "not examined" in result.summary  # visible in the text a human reads


def test_total_lookups_stay_bounded_however_many_hypotheses_an_llm_proposes():
    from app.agent.graph import MAX_CHECKS_TOTAL, MAX_DRAFTS

    drafts = [
        HypothesisDraft(category="c", service=f"s{i}", description="d", checks=[Check(tool="logs", service=f"svc{i}-{j}") for j in range(5)])
        for i in range(MAX_DRAFTS + 10)
    ]
    src = CountingSource()
    result = investigate(INFO, src, ScriptedLLM(drafts, lambda ev: []), RANGE)
    assert src.log_calls == 1 + MAX_CHECKS_TOTAL  # triage + the global budget, not 30 drafts x 5 checks
    assert any(f"{10} of {MAX_DRAFTS + 10} proposed hypotheses were not examined" in g for g in result.gaps)


# -- cleared faults are not reported as current, and evidence stays within the incident --------------
def _ago(seconds):
    return NOW - timedelta(seconds=seconds)


def _past_db_failure(later_traffic: bool, recurs: bool = False) -> FixtureTelemetrySource:
    """payments logged db errors 10 minutes ago. Optionally it served a request since, healthy or failing again."""
    err = lambda t, tid: LogEntry(timestamp=t, service="payments", level="ERROR", message=DB_ERR, trace_id=tid)  # noqa: E731
    logs = [err(_ago(600), "t" * 32)] + ([err(_ago(5), "u" * 32)] if recurs else [])
    failing = [
        Span(span_id="1", service="payments", operation="POST /payments", start=_ago(600), duration_ms=3, error=True),
        Span(span_id="2", parent_id="1", service="payments", operation="db.query", start=_ago(600), duration_ms=1, error=True),
    ]
    healthy = [Span(span_id="3", service="payments", operation="POST /payments", start=_ago(30), duration_ms=3)]
    traces = [Trace(trace_id="a" * 32, spans=failing)] + ([Trace(trace_id="b" * 32, spans=healthy)] if later_traffic else [])
    series = MetricSeries(
        metric="dependency_errors_total",
        labels={"service": "payments", "dependency": "db"},
        points=[MetricPoint(timestamp=_ago(600), value=2)],
    )
    return FixtureTelemetrySource(logs=logs, traces=traces, metrics=[series])


def test_a_fault_that_stopped_while_the_service_kept_serving_is_reported_as_cleared_not_active():
    result = investigate(INFO, _past_db_failure(later_traffic=True), StubLLM(), RANGE)
    assert result.outcome is InvestigationOutcome.insufficient_evidence
    (h,) = result.hypotheses
    assert (h.category, h.service) == ("db_failure", "payments")
    assert h.description.startswith("Cleared:") and h.confidence < 0.6
    assert "Cleared, no longer active" in result.summary and "Root cause:" not in result.summary


def test_a_fault_with_no_later_traffic_is_still_presumed_active():
    result = investigate(INFO, _past_db_failure(later_traffic=False), StubLLM(), RANGE)
    assert result.outcome is InvestigationOutcome.root_cause_identified
    assert not result.hypotheses[0].description.startswith("Cleared")


def test_a_fault_that_recurs_after_healthy_traffic_is_active():
    result = investigate(INFO, _past_db_failure(later_traffic=True, recurs=True), StubLLM(), RANGE)
    assert result.outcome is InvestigationOutcome.root_cause_identified


def test_recovery_is_never_assumed_when_the_check_itself_fails():
    class Flaky(FixtureTelemetrySource):
        def query_traces(self, service, time_range, errors_only=False, limit=20):
            if not errors_only:
                raise TelemetryUnavailable("tempo", "down")
            return super().query_traces(service, time_range, errors_only, limit)

    src = _past_db_failure(later_traffic=True)
    flaky = Flaky(logs=src._logs, traces=src._traces, metrics=src._metrics)
    result = investigate(INFO, flaky, StubLLM(), RANGE)
    assert result.outcome is InvestigationOutcome.root_cause_identified
    assert any("recovery check" in g for g in result.gaps)


def test_log_first_and_last_do_not_depend_on_the_order_the_backend_returns_entries():
    earlier, later = _ago(300), _ago(100)
    mk = lambda t: LogEntry(timestamp=t, service="payments", level="ERROR", message=DB_ERR)  # noqa: E731
    result = investigate(INFO, FixtureTelemetrySource(logs=[mk(later), mk(earlier)]), StubLLM(), RANGE)
    (log,) = [e for e in result.evidence if e.kind.value == "log"]
    assert log.data["first"] == earlier.isoformat() and log.data["last"] == later.isoformat()


def test_metrics_about_services_outside_the_incident_are_not_evidence():
    other = MetricSeries(
        metric="dependency_errors_total",
        labels={"service": "inventory", "dependency": "db"},
        points=[MetricPoint(timestamp=NOW, value=9)],
    )
    src = db_failure_source()
    src = FixtureTelemetrySource(logs=src._logs, traces=src._traces, metrics=[*src._metrics, other])
    result = investigate(INFO, src, StubLLM(), RANGE)
    assert not any(e.data.get("labels", {}).get("service") == "inventory" for e in result.evidence)
    assert any(e.data.get("labels", {}).get("service") == "payments" for e in result.evidence)


def test_a_config_error_reports_that_services_behind_it_may_be_masked():
    log = LogEntry(timestamp=NOW, service="gateway", level="ERROR", message="invalid configuration: bad upstream", trace_id="t" * 32)
    span = Span(span_id="1", service="gateway", operation="POST /checkout", start=NOW, duration_ms=1, error=True)
    series = MetricSeries(
        metric="http_server_requests_total",
        labels={"service": "gateway", "status_code": "500"},
        points=[MetricPoint(timestamp=NOW, value=3)],
    )
    src = FixtureTelemetrySource(logs=[log], traces=[Trace(trace_id="a" * 32, spans=[span])], metrics=[series])
    result = investigate(IncidentInfo(id=uuid.uuid4(), title="x", service="gateway"), src, StubLLM(), RANGE)
    assert any("gateway" in g and "masked" in g for g in result.gaps)
    assert "masked" in result.summary


def test_a_stopped_fault_is_not_kept_alive_by_symptom_logs_from_another_active_fault():
    """orders' own db errors stopped 10 minutes ago and it served requests since. The gateway keeps logging
    "orders returned HTTP 502" because a different fault (payments) is active now; that must not revive it."""
    orders_db = LogEntry(timestamp=_ago(600), service="orders", level="ERROR", message=DB_ERR, trace_id="t" * 32)
    symptom = LogEntry(timestamp=_ago(5), service="gateway", level="ERROR", message="orders returned HTTP 502", trace_id="u" * 32)
    failing = Trace(trace_id="a" * 32, spans=[
        Span(span_id="1", service="orders", operation="POST /orders", start=_ago(600), duration_ms=3, error=True),
        Span(span_id="2", parent_id="1", service="orders", operation="db.query", start=_ago(600), duration_ms=1, error=True),
    ])
    later = Trace(trace_id="b" * 32, spans=[Span(span_id="3", service="orders", operation="POST /orders", start=_ago(30), duration_ms=3)])
    src = FixtureTelemetrySource(logs=[orders_db, symptom], traces=[failing, later])
    result = investigate(IncidentInfo(id=uuid.uuid4(), title="x", service="orders"), src, StubLLM(), RANGE)
    (h,) = [h for h in result.hypotheses if (h.category, h.service) == ("db_failure", "orders")]
    assert h.description.startswith("Cleared:") and h.confidence < 0.6


def test_a_fault_still_producing_its_own_logs_is_active_even_when_symptoms_are_old():
    recent = LogEntry(timestamp=_ago(2), service="orders", level="ERROR", message=DB_ERR, trace_id="t" * 32)
    old_symptom = LogEntry(timestamp=_ago(600), service="gateway", level="ERROR", message="orders returned HTTP 502", trace_id="u" * 32)
    later = Trace(trace_id="b" * 32, spans=[Span(span_id="3", service="gateway", operation="POST /checkout", start=_ago(30), duration_ms=3)])
    failing = Trace(trace_id="a" * 32, spans=[Span(span_id="1", service="orders", operation="db.query", start=_ago(2), duration_ms=1, error=True)])
    src = FixtureTelemetrySource(logs=[recent, old_symptom], traces=[failing, later])
    result = investigate(IncidentInfo(id=uuid.uuid4(), title="x", service="orders"), src, StubLLM(), RANGE)
    assert result.outcome is InvestigationOutcome.root_cause_identified


def test_a_stale_timeout_is_not_kept_alive_by_relayed_statuses_of_an_active_fault():
    """orders logged "timeout calling payments" 10 minutes ago and served requests since. The relayed
    "payments returned HTTP 503" lines recur because payments' database is failing now; they must not revive it."""
    old = LogEntry(timestamp=_ago(600), service="orders", level="ERROR", message="timeout calling payments after 1.0s", trace_id="t" * 32)
    relay = LogEntry(timestamp=_ago(5), service="orders", level="ERROR", message="payments returned HTTP 503", trace_id="u" * 32)
    failing = Trace(trace_id="a" * 32, spans=[Span(span_id="1", service="orders", operation="POST payments/payments", start=_ago(600), duration_ms=1000, error=True)])
    later = Trace(trace_id="b" * 32, spans=[Span(span_id="3", service="orders", operation="POST /orders", start=_ago(30), duration_ms=3)])
    src = FixtureTelemetrySource(logs=[old, relay], traces=[failing, later])
    result = investigate(IncidentInfo(id=uuid.uuid4(), title="x", service="orders"), src, StubLLM(), RANGE)
    (h,) = [h for h in result.hypotheses if h.category == "dependency_timeout"]
    assert h.description.startswith("Cleared:") and h.confidence < 0.6
