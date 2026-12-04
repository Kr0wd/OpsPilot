"""The evaluation harness: scoring math, scenario table integrity, and a real in-process run."""

import json

import pytest

from evaluation.run_eval import main
from evaluation.scenarios import SCENARIOS
from evaluation.scoring import ScenarioResult, score, score_llm


def hyp(category, service, confidence=0.9, ids=("e1",)):
    return {"category": category, "service": service, "confidence": confidence, "evidence_ids": list(ids)}


def result(name, expected, hypotheses, evidence=("e1", "e2"), masked=""):
    return ScenarioResult(
        scenario=name,
        expected=set(expected),
        hypotheses=hypotheses,
        evidence_ids=set(evidence),
        outcome="x",
        seconds=1.0,
        masked=masked,
    )


# -- scoring math, checked against hand-computed values ------------------------------------------
def test_scores_match_hand_computed_values():
    a = result("hit", {("db", "p")}, [hyp("db", "p", 0.95)])  # tp
    b = result("wrong+miss", {("db", "p")}, [hyp("cfg", "o", 0.8)])  # fp + fn
    c = result("extra", {("db", "p")}, [hyp("db", "p", 0.7), hyp("cfg", "o", 0.65)])  # tp + fp
    d = result("clean", set(), [])  # correct abstention
    e = result("false alarm", set(), [hyp("db", "p", 0.9)])  # fp on a no-fault scenario
    agg = score([a, b, c, d, e])
    assert (agg["true_positives"], agg["false_positives"], agg["false_negatives"]) == (2, 3, 1)
    assert agg["precision"] == pytest.approx(2 / 5, abs=1e-4)
    assert agg["recall"] == pytest.approx(2 / 3, abs=1e-4)
    assert agg["f1"] == pytest.approx(2 * (2 / 5) * (2 / 3) / (2 / 5 + 2 / 3), abs=1e-3)
    assert agg["exact_match_accuracy"] == pytest.approx(2 / 5)  # a and d
    assert agg["false_alarm_rate_on_no_fault_scenarios"] == 0.5
    assert agg["top1_hit_rate_on_fault_scenarios"] == pytest.approx(2 / 3, abs=1e-4)  # a, c hit; b misses
    assert agg["mean_confidence_correct"] == pytest.approx((0.95 + 0.7) / 2)
    assert agg["mean_confidence_incorrect"] == pytest.approx((0.8 + 0.65 + 0.9) / 3, abs=1e-4)


def test_only_hypotheses_at_or_above_the_threshold_count_as_reported():
    assert result("t", {("db", "p")}, [hyp("db", "p", 0.59)]).predicted == set()
    assert result("t", {("db", "p")}, [hyp("db", "p", 0.60)]).predicted == {("db", "p")}


def test_undefined_ratios_are_null_not_zero_or_one():
    agg = score([result("healthy", set(), [])])
    assert agg["precision"] is None and agg["recall"] is None and agg["f1"] is None
    assert agg["top1_hit_rate_on_fault_scenarios"] is None
    assert agg["exact_match_accuracy"] == 1.0 and agg["citation_validity"] is None


def test_citation_validity_catches_ids_the_adapters_never_produced():
    ok = result("ok", {("db", "p")}, [hyp("db", "p", ids=("e1",))])
    bad = result("bad", {("db", "p")}, [hyp("db", "p", ids=("e1", "invented"))])
    empty = result("empty", {("db", "p")}, [hyp("db", "p", ids=())])
    assert score([ok, bad, empty])["citation_validity"] == pytest.approx(1 / 3, abs=1e-4)


def test_masked_scenarios_are_reported_separately_but_still_counted():
    miss = result("masked", {("a", "x"), ("b", "y")}, [hyp("a", "x")], masked="b emits nothing")
    hit = result("fine", {("a", "x")}, [hyp("a", "x")])
    agg = score([miss, hit])
    assert agg["exact_match_accuracy"] == 0.5
    assert agg["exact_match_accuracy_excluding_masked"] == 1.0 and agg["masked_scenario_runs"] == 1


# -- scenario table -----------------------------------------------------------------------------------
def test_scenario_table_is_well_formed():
    assert len({s.name for s in SCENARIOS}) == len(SCENARIOS)
    kinds = {"timeout", "db_failure", "redis_outage", "config_error"}
    assert {f.kind for s in SCENARIOS for f in s.faults} == kinds  # every fault type is exercised
    assert any(not s.expected for s in SCENARIOS) and any(len(s.expected) > 1 for s in SCENARIOS)
    assert all(f.kind != "timeout" or f.target for s in SCENARIOS for f in s.faults)


# -- a real run ----------------------------------------------------------------------------------------------
@pytest.fixture(scope="module")
def report(tmp_path_factory):
    out = tmp_path_factory.mktemp("eval") / "report.json"
    assert main(["--mode", "inprocess", "--trials", "2", "--out", str(out)]) == 0
    return json.loads(out.read_text())


def test_inprocess_run_reports_every_scenario_for_every_trial(report):
    assert report["mode"] == "inprocess" and report["llm"] == "stub" and report["trials"] == 2
    assert len(report["results"]) == 2 * len(SCENARIOS)
    assert report["aggregate"]["runs"] == len(report["results"])


def test_inprocess_run_is_repeatable(report):
    by_trial = {t: {r["scenario"]: r["predicted"] for r in report["results"] if r["trial"] == t} for t in (0, 1)}
    assert by_trial[0] == by_trial[1]


def test_stub_agent_regression_gate_on_the_simulator_faults(report):
    agg = report["aggregate"]
    assert agg["exact_match_accuracy_excluding_masked"] == 1.0
    assert agg["false_alarm_rate_on_no_fault_scenarios"] == 0.0 and agg["citation_validity"] == 1.0
    # the masked scenario is a known, documented miss: only the observable half can be found
    predicted = [r["predicted"] for r in report["results"] if r["scenario"].startswith("multi: config@gateway")]
    assert predicted and all(p == [["config_error", "gateway"]] for p in predicted)
    assert agg["exact_match_accuracy"] < 1.0


def test_only_filter_selects_scenarios(tmp_path):
    out = tmp_path / "r.json"
    assert main(["--only", "healthy", "--out", str(out)]) == 0
    assert [r["scenario"] for r in json.loads(out.read_text())["results"]] == ["healthy (no fault)"]


# -- scenario isolation, sequential multi-fault, blind-spot disclosure -----------------------------
def test_scoped_source_hides_telemetry_from_other_scenarios():
    from datetime import UTC, datetime, timedelta

    from app.telemetry.base import LogEntry, MetricPoint, MetricSeries, Span, TimeRange, Trace
    from app.telemetry.fixture import FixtureTelemetrySource
    from evaluation.run_eval import ScenarioScopedSource

    now = datetime.now(UTC)
    rng = TimeRange(start=now - timedelta(hours=1), end=now + timedelta(hours=1))
    log = lambda tag: LogEntry(timestamp=now, service="payments", level="ERROR", message="m", incident_id=tag)  # noqa: E731
    trace = lambda tid, tag: Trace(  # noqa: E731
        trace_id=tid, spans=[Span(span_id="1", service="payments", operation="op", start=now, duration_ms=1, error=True, incident_id=tag)]
    )
    series = lambda tag: MetricSeries(  # noqa: E731
        metric="dependency_errors_total", labels={"service": "payments", "incident.id": tag}, points=[MetricPoint(timestamp=now, value=5)]
    )
    inner = FixtureTelemetrySource(
        logs=[log("eval-old"), log("eval-new"), log(None)],
        traces=[trace("a" * 32, "eval-old"), trace("b" * 32, "eval-new")],
        metrics=[series("eval-old"), series("eval-new")],
    )
    scoped = ScenarioScopedSource(inner, "eval-new")
    assert [e.incident_id for e in scoped.query_logs("payments", rng)] == ["eval-new"]
    assert [t.trace_id for t in scoped.query_traces("payments", rng)] == ["b" * 32]
    assert [s.labels["incident.id"] for s in scoped.query_metrics("dependency_errors_total", rng)] == ["eval-new"]
    assert scoped.get_trace("a" * 32) is None and scoped.get_trace("b" * 32) is not None


def test_a_scenario_scoped_to_a_new_tag_sees_nothing_of_a_previous_runs_fault():
    from app.agent.graph import investigate
    from app.agent.llm import StubLLM
    from evaluation.run_eval import ScenarioScopedSource, _incident
    from simulator.stack import Stack, window

    stack = Stack(incident_id="eval-previous")
    assert stack.inject("payments", "db_failure").status_code == 201
    for _ in range(3):
        stack.checkout()
    healthy = next(s for s in SCENARIOS if s.name.startswith("healthy"))
    result = investigate(_incident(healthy), ScenarioScopedSource(stack.source(), "eval-next"), StubLLM(), window())
    assert result.evidence == [] and result.hypotheses == []


def test_rolled_back_fault_is_demoted_and_the_remaining_fault_is_reported():
    from app.agent.llm import StubLLM
    from evaluation.run_eval import run_inprocess

    scn = next(s for s in SCENARIOS if s.then_clear)
    r = run_inprocess(scn, 0, StubLLM())
    assert r.exact and r.predicted == {("db_failure", "payments")}
    gateway = [h for h in r.hypotheses if (h["category"], h["service"]) == ("config_error", "gateway")]
    assert gateway and all(h["confidence"] < 0.6 for h in gateway)  # seen, but reported as cleared, not as a root cause


def test_masked_scenario_discloses_that_the_hidden_fault_may_exist(report):
    masked = [r for r in report["results"] if r["masked"]]
    assert masked and all(any("masked" in g for g in r["gaps"]) for r in masked)
    assert report["aggregate"]["masked_blind_spot_disclosure_rate"] == 1.0


def test_disclosure_rate_counts_only_masked_runs_that_say_so():
    said = result("m1", {("a", "x"), ("b", "y")}, [hyp("a", "x")], masked="why")
    said.gaps = ["services behind x may have faults masked"]
    silent = result("m2", {("a", "x"), ("b", "y")}, [hyp("a", "x")], masked="why")
    assert score([said, silent])["masked_blind_spot_disclosure_rate"] == 0.5
    assert score([result("plain", {("a", "x")}, [hyp("a", "x")])])["masked_blind_spot_disclosure_rate"] is None


# -- LLM output validity and failure handling (recorded counters only; no model is called) -----------------------
def test_failed_runs_are_counted_and_kept_as_misses():
    ok = result("a", {("db_failure", "payments")}, [hyp("db_failure", "payments")])
    bad = result("b", {("db_failure", "payments")}, [])
    bad.failure = "timeout"
    a = score([ok, bad])
    assert (a["failed_runs"], a["run_failure_rate"], a["failures_by_kind"]) == (1, 0.5, {"timeout": 1})
    assert a["exact_match_accuracy"] == 0.5 and a["exact_match_accuracy_on_completed_runs"] == 1.0


def test_no_failures_reports_zero_failed_and_null_when_nothing_ran():
    assert score([result("a", set(), [])])["failed_runs"] == 0
    assert score([])["run_failure_rate"] is None


def test_llm_metrics_come_only_from_recorded_counters():
    assert score_llm(None) is None and score_llm({"calls": 0}) is None  # the stub records nothing: nothing is reported
    stats = {"calls": 4, "attempts": 6, "valid": 3, "invalid_output": 1, "retries": 2, "timeouts": 1, "rate_limits": 0,
             "server_errors": 0, "failures": 1, "input_tokens": 100, "output_tokens": 40}
    m = score_llm(stats)
    assert (m["output_validity_rate"], m["retry_rate"], m["call_failure_rate"]) == (0.75, 0.3333, 0.25)


def test_a_failing_model_is_recorded_not_a_crash():
    from app.agent.contract import LLMError
    from evaluation.run_eval import guarded

    def boom():
        raise LLMError("x", "rate_limited")

    r = guarded(boom, SCENARIOS[0], 2)
    assert (r.failure, r.outcome, r.trial, r.hypotheses) == ("rate_limited", "failed", 2, [])


def test_stub_report_has_no_llm_calls_section(report):
    assert report["llm_calls"] is None and report["aggregate"]["failed_runs"] == 0


# -- evidence isolation ---------------------------------------------------------------------------------------------
def test_isolation_metric_counts_foreign_tagged_evidence_and_is_null_without_evidence():
    clean = result("a", set(), [])
    clean.evidence_items, clean.foreign_evidence = 4, 0
    leaky = result("b", set(), [])
    leaky.evidence_items, leaky.foreign_evidence = 4, 1
    a = score([clean, leaky])
    assert (a["evidence_items"], a["foreign_evidence_items"], a["evidence_isolation_rate"]) == (8, 1, 0.875)
    assert score([result("c", set(), [])])["evidence_isolation_rate"] is None


def test_isolation_scenarios_are_in_the_suite_and_the_stub_leaks_nothing(report):
    names = [s.name for s in SCENARIOS if s.name.startswith("isolation:")]
    assert len(names) == 2 and all(any(f.incident for f in s.faults) for s in SCENARIOS if s.name in names)
    assert report["aggregate"]["foreign_evidence_items"] == 0
    assert report["aggregate"]["evidence_isolation_rate"] == 1.0
    assert {r["scenario"] for r in report["results"]} >= set(names)
