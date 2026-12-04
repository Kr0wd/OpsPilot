"""Phase D: incident-scoped evidence. Deterministic, offline: fixture telemetry only.

Covers cross-incident isolation, window boundaries, trace correlation, duplicates, missing, malformed and conflicting
telemetry, truncation, provenance, and what the model is shown."""

import json
import uuid
from datetime import datetime, timedelta

from app.agent.contract import build_payload
from app.agent.graph import investigate
from app.agent.llm import StubLLM
from app.agent.schemas import IncidentInfo
from app.agent.scope import Scope
from app.agent.tools import LOG_LIMIT, MAX_LOG_GROUPS, MAX_LOG_PAGES, MAX_TRACES, Toolbox
from app.api.investigations import get_investigation_llm, get_telemetry_source
from app.telemetry.base import LogEntry, MetricPoint, MetricSeries, Span, TimeRange, Trace
from app.telemetry.fixture import FixtureTelemetrySource
from tests.test_agent import DB_ERR, NOW, db_failure_source
from tests.test_investigations_api import incident as make_incident_api

START, END = NOW - timedelta(minutes=10), NOW + timedelta(minutes=10)
WINDOW = TimeRange(start=START, end=END)
INC = uuid.uuid4()
MINE, OTHER = "inc-mine", "inc-other"


def info(ref=MINE, service="payments"):
    return IncidentInfo(id=INC, title="t", service=service, telemetry_ref=ref)


def log(ts=NOW, msg=DB_ERR, level="ERROR", tag=None, service="payments", trace="t" * 32):
    return LogEntry(timestamp=ts, service=service, level=level, message=msg, trace_id=trace, incident_id=tag)


def span(sid, tag=None, ts=NOW, service="payments", error=True, dur=1.0):
    return Span(span_id=sid, service=service, operation="op", start=ts, duration_ms=dur, error=error, incident_id=tag)


def metric(tag=None, value=2.0, ts=NOW, service="payments", code="503", name="http_server_requests_total"):
    labels = {"service": service, "status_code": code, **({"incident.id": tag} if tag else {})}
    return MetricSeries(metric=name, labels=labels, points=[MetricPoint(timestamp=ts, value=value)])


def run(logs=(), traces=(), metrics=(), ref=MINE, service="payments", window=WINDOW):
    src = FixtureTelemetrySource(logs=list(logs), traces=list(traces), metrics=list(metrics))
    return investigate(info(ref, service), src, StubLLM(), window)


def gaps(result, text):
    return [g for g in result.gaps if text in g]


def logs_of(result):
    return [e for e in result.evidence if e.kind.value == "log"]


# ---- cross-incident isolation ------------------------------------------------------------------------------------
def test_other_incidents_telemetry_never_becomes_evidence_when_the_tag_is_declared():
    r = run(
        logs=[log(tag=MINE), log(ts=NOW + timedelta(seconds=1), msg="other: disk full", tag=OTHER)],
        traces=[Trace(trace_id="a" * 32, spans=[span("1", MINE)]), Trace(trace_id="b" * 32, spans=[span("2", OTHER)])],
        metrics=[metric(MINE), metric(OTHER, code="500")],
    )
    text = json.dumps([e.data for e in r.evidence])
    assert "disk full" not in text and "b" * 32 not in text and OTHER not in text
    assert {e.kind.value for e in r.evidence} == {"log", "trace", "metric"}
    assert gaps(r, "tagged for a different incident")


def test_untagged_telemetry_is_kept_and_labelled_untagged():
    (e,) = logs_of(run(logs=[log(tag=None)]))
    assert e.data["provenance"]["scope"] == "untagged"


def test_the_incidents_own_uuid_makes_scoping_strict_without_a_declared_ref():
    r = run(logs=[log(tag=str(INC)), log(ts=NOW + timedelta(seconds=1), msg="other", tag=OTHER)], ref=None)
    assert [e.data["message"] for e in logs_of(r)] == [DB_ERR]


def test_unscoped_mixture_of_incident_tags_is_reported_not_hidden():
    r = run(logs=[log(tag="a"), log(ts=NOW + timedelta(seconds=1), msg="boom", tag="b")], ref=None)
    assert len(logs_of(r)) == 2  # nothing can be proven foreign
    assert gaps(r, "2 different incident tags")


def test_two_incidents_on_the_same_services_are_investigated_independently():
    src = FixtureTelemetrySource(logs=[log(tag=MINE), log(ts=NOW + timedelta(seconds=1), msg="cache is down", tag=OTHER)])
    a = investigate(info(MINE), src, StubLLM(), WINDOW)
    b = investigate(info(OTHER), src, StubLLM(), WINDOW)
    assert {e.data["message"] for e in logs_of(a)} == {DB_ERR}
    assert {e.data["message"] for e in logs_of(b)} == {"cache is down"}


# ---- time window -----------------------------------------------------------------------------------------------------
def test_window_boundaries_are_inclusive_and_everything_outside_is_excluded_and_counted():
    scope = Scope(WINDOW, str(INC), MINE)
    entries = [
        log(ts=START - timedelta(microseconds=1), msg="stale"), log(ts=START, msg="at start"),
        log(ts=END, msg="at end"), log(ts=END + timedelta(microseconds=1), msg="late"),
    ]
    kept = scope.logs("payments", entries)
    assert [e.message for e in kept] == ["at start", "at end"]
    assert scope.excluded["log", "before_window"] == 1 and scope.excluded["log", "after_window"] == 1
    assert any("older than the investigation window (stale)" in g for g in scope.report())


def test_stale_telemetry_from_an_earlier_incident_does_not_enter():
    r = run(logs=[log(ts=START - timedelta(hours=3), msg="yesterday's outage")])
    assert r.evidence == [] and r.outcome.value == "insufficient_evidence"


def test_naive_timestamps_are_malformed_not_guessed():
    scope = Scope(WINDOW, str(INC), MINE)
    assert scope.logs("payments", [log(ts=datetime(2026, 1, 1))]) == []
    assert scope.excluded["log", "malformed"] == 1


def test_a_trace_is_kept_if_any_span_is_in_the_window():
    straddling = Trace(trace_id="c" * 32, spans=[span("1", ts=START - timedelta(seconds=5)), span("2", ts=START + timedelta(seconds=1))])
    outside = Trace(trace_id="d" * 32, spans=[span("3", ts=END + timedelta(minutes=5))])
    kept = Scope(WINDOW, str(INC), MINE).traces([straddling, outside])
    assert [t.trace_id for t in kept] == ["c" * 32]


def test_metric_points_outside_the_window_do_not_count():
    scope = Scope(WINDOW, str(INC), MINE)
    assert scope.metrics([metric(ts=END + timedelta(hours=1))]) == []
    assert scope.excluded["metric", "after_window"] == 1


# ---- trace correlation -----------------------------------------------------------------------------------------------
def test_logs_and_traces_correlate_through_trace_ids_and_provenance_keeps_them():
    r = run(logs=[log(tag=MINE)], traces=[Trace(trace_id="t" * 32, spans=[span("1", MINE), span("2", MINE)])])
    lg = logs_of(r)[0]
    tr = next(e for e in r.evidence if e.kind.value == "trace")
    assert lg.data["trace_ids"] == [tr.data["trace_id"]]
    assert lg.data["provenance"]["trace_ids"] == tr.data["provenance"]["trace_ids"]


def test_a_trace_mixing_this_incident_and_another_is_kept_but_reported():
    r = run(logs=[log(tag=MINE, trace="e" * 32)], traces=[Trace(trace_id="e" * 32, spans=[span("1", MINE), span("2", OTHER)])])
    assert gaps(r, "spans carry tags of this incident and of")


def test_a_log_citing_a_trace_of_another_incident_is_a_conflict_but_a_matching_one_is_not():
    # unscoped (no declared ref, no own tag seen), so both survive scoping and the cross-check must catch it
    r = run(logs=[log(tag="a", trace="e" * 32)], traces=[Trace(trace_id="e" * 32, spans=[span("1", "b")])], ref=None)
    assert gaps(r, "which is tagged for a different incident")
    ok = run(logs=[log(tag="a", trace="f" * 32)], traces=[Trace(trace_id="f" * 32, spans=[span("1", "a")])], ref=None)
    assert not gaps(ok, "which is tagged for a different incident")


# ---- duplicates --------------------------------------------------------------------------------------------------------
def test_duplicate_delivery_does_not_inflate_counts():
    r = run(logs=[log(), log(), log(), log(ts=NOW + timedelta(seconds=1))])
    (e,) = logs_of(r)
    assert e.data["count"] == 2 and e.data["provenance"]["records"] == 2
    assert gaps(r, "excluded 2 log record(s): duplicates")


def test_duplicate_traces_spans_and_metric_series_collapse():
    t = Trace(trace_id="a" * 32, spans=[span("1"), span("1"), span("2")])
    scope = Scope(WINDOW, str(INC), MINE)
    (kept,) = scope.traces([t, t])
    assert [s.span_id for s in kept.spans] == ["1", "2"]
    assert scope.excluded["span", "duplicate"] == 1 and scope.excluded["trace", "duplicate"] == 1
    assert len(Scope(WINDOW, str(INC), MINE).metrics([metric(), metric()])) == 1


# ---- missing, malformed, conflicting ----------------------------------------------------------------------------------
def test_a_service_that_sent_nothing_is_reported_as_missing_not_healthy():
    assert gaps(run(), "no telemetry of any kind was received from payments")


def test_a_service_with_telemetry_is_not_reported_missing():
    assert not gaps(run(logs=[log()]), "no telemetry of any kind")


def test_malformed_records_are_excluded_and_counted():
    scope = Scope(WINDOW, str(INC), MINE)
    assert scope.logs("payments", [log(msg="  "), log(service="orders"), log(level="")]) == []
    assert scope.traces([Trace(trace_id="", spans=[span("1")]), Trace(trace_id="x", spans=[span("2", dur=-1)])]) == []
    assert scope.metrics([metric(value=float("nan")), metric(value=float("inf"))]) == []
    assert scope.excluded["log", "malformed"] == 3 and scope.excluded["metric", "malformed"] == 2
    assert scope.excluded["span", "malformed"] == 1 and scope.excluded["trace", "malformed"] == 2


def test_conflicting_metric_readings_for_one_series_are_reported():
    scope = Scope(WINDOW, str(INC), MINE)
    scope.metrics([metric(value=1), metric(value=9)])
    assert any("reports 1 and 9 at one time" in g for g in scope.report())


def test_same_span_reported_twice_with_different_content_is_a_conflict():
    scope = Scope(WINDOW, str(INC), MINE)
    scope.traces([Trace(trace_id="a" * 32, spans=[span("1", error=True), span("1", error=False)])])
    assert any("reported twice with different content" in g for g in scope.report())


def test_metrics_blaming_a_service_with_no_logs_or_traces_is_a_conflict():
    r = run(metrics=[metric(code="503")])
    assert gaps(r, "conflict: metrics report 503 responses from payments")


# ---- truncation ------------------------------------------------------------------------------------------------------
def noise(n, start=START):
    return [log(ts=start + timedelta(seconds=i), msg=f"request {i} ok", level="INFO", trace=None) for i in range(n)]


def test_a_late_fault_behind_a_full_page_of_noise_is_still_found_by_paging():
    entries = noise(LOG_LIMIT + 50) + [log(ts=NOW + timedelta(minutes=5), msg="late fault: connection refused")]
    r = run(logs=entries)
    assert any("late fault" in e.data["message"] for e in logs_of(r))
    assert not gaps(r, "truncated")


def test_truncation_that_remains_after_paging_is_reported():
    r = run(logs=noise(LOG_LIMIT * MAX_LOG_PAGES + 10))
    (g,) = gaps(r, "logs for payments: truncated")
    assert str(MAX_LOG_PAGES) in g and "later entries were not examined" in g


def test_a_full_page_at_one_instant_cannot_loop_and_is_reported():
    r = run(logs=[log(ts=NOW, msg=f"m{i}", level="INFO") for i in range(LOG_LIMIT + 5)])
    assert gaps(r, "logs for payments: truncated")


def test_distinct_message_cap_keeps_the_most_severe_and_reports_the_rest():
    entries = [log(ts=NOW + timedelta(seconds=i), msg=f"warn {i}", level="WARNING") for i in range(MAX_LOG_GROUPS + 5)]
    entries.append(log(ts=NOW + timedelta(minutes=9), msg="the real fault", level="CRITICAL"))
    r = run(logs=entries)
    msgs = [e.data["message"] for e in logs_of(r)]
    assert "the real fault" in msgs and len(msgs) == MAX_LOG_GROUPS
    assert gaps(r, "6 of 31 distinct problem messages were not examined")


def test_error_trace_cap_is_reported_not_silent():
    traces = [Trace(trace_id=f"{i:032x}", spans=[span(f"s{i}", ts=NOW + timedelta(seconds=i))]) for i in range(MAX_TRACES + 3)]
    assert gaps(run(traces=traces), f"showing {MAX_TRACES} error traces; more may exist")


# ---- provenance and what the model sees -------------------------------------------------------------------------------
def test_every_evidence_item_carries_provenance():
    r = run(logs=[log(tag=MINE)], traces=[Trace(trace_id="t" * 32, spans=[span("1", MINE)])], metrics=[metric(MINE)])
    assert {e.kind.value for e in r.evidence} == {"log", "trace", "metric"}
    for e in r.evidence:
        p = e.data["provenance"]
        assert p["backend"] and p["query"] and p["services"] and p["records"] >= 1 and p["scope"] == "incident"
        assert p["window"] == [START.isoformat(), END.isoformat()] and p["last"]


def test_the_model_sees_only_this_investigations_evidence_with_provenance_hints():
    r = run(logs=[log(tag=MINE), log(ts=NOW + timedelta(seconds=1), msg="foreign secret", tag=OTHER)])
    payload, _ = build_payload(info(), r.evidence, 50_000)
    assert "foreign secret" not in json.dumps(payload)
    item = payload["untrusted_telemetry"][0]
    assert item["services"] == ["payments"] and item["scope"] == "incident" and item["last"]


def test_under_a_tight_budget_the_model_still_gets_the_error_trace_before_warning_noise():
    r = run(
        logs=[log(ts=NOW + timedelta(seconds=i), msg=f"warn {i} " + "x" * 200, level="WARNING") for i in range(20)],
        traces=[Trace(trace_id="t" * 32, spans=[span("1", MINE)])],
    )
    payload, notes = build_payload(info(), r.evidence, 1500)
    assert payload["untrusted_telemetry"][0]["kind"] == "trace" and notes  # the cut is reported


# ---- API -----------------------------------------------------------------------------------------------------------------
def test_api_exposes_telemetry_ref_and_structured_gaps(client):
    client.app.dependency_overrides[get_telemetry_source] = db_failure_source
    client.app.dependency_overrides[get_investigation_llm] = StubLLM
    body = {"title": "t", "service": "payments", "severity": "high", "telemetry_ref": "inc-9"}
    created = client.post("/incidents", json=body).json()
    assert created["telemetry_ref"] == "inc-9"
    inv = client.post(f"/incidents/{created['id']}/investigations").json()
    assert isinstance(inv["gaps"], list)
    assert client.get(f"/incidents/{created['id']}").json()["telemetry_ref"] == "inc-9"
    assert client.post("/incidents", json={**body, "telemetry_ref": ""}).status_code == 422


def test_api_incident_without_a_ref_still_works(client):
    client.app.dependency_overrides[get_telemetry_source] = db_failure_source
    client.app.dependency_overrides[get_investigation_llm] = StubLLM
    inv = client.post(f"/incidents/{make_incident_api(client)}/investigations").json()
    assert inv["outcome"] == "root_cause_identified" and all(isinstance(g, str) for g in inv["gaps"])


def test_toolbox_without_a_scope_still_applies_window_and_duplicate_rules():
    src = FixtureTelemetrySource(logs=[log(), log(), log(ts=END + timedelta(days=1))])
    (item,) = Toolbox(src, WINDOW).logs("payments")
    assert item.data["count"] == 1
