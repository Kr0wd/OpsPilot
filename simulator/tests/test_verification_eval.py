"""Phase E evaluation: the simulator's controllable recovery behaviour, the verification scoring math (checked against
hand-computed values) and the real in-process verification suite."""

import json

import pytest

from evaluation.scoring import score_verification
from evaluation.verification_eval import VERIFY_SCENARIOS, VerifyResult, main, run_scenario
from simulator.stack import Stack


# -- simulator: an action can be ineffective or take effect late ----------------------------------
def _act(stack, service="payments"):
    return stack.by_name[service].post("/actions", json={"action": "failover_database", "target": service})


def test_ineffective_recovery_reports_success_but_leaves_the_fault():
    s = Stack()
    s.inject("payments", "db_failure")
    assert s.by_name["payments"].put("/recovery-mode", json={"effective": False}).status_code == 200
    assert _act(s).json() == {"cleared": 1}  # the action's own answer claims success...
    assert [s.checkout().status_code for _ in range(3)] == [502, 502, 502]  # ...the service is still broken


def test_delayed_recovery_lands_on_the_nth_request():
    s = Stack()
    s.inject("payments", "db_failure")
    s.by_name["payments"].put("/recovery-mode", json={"effective": True, "delay_requests": 3})
    _act(s)
    assert [s.checkout().status_code for _ in range(5)] == [502, 502, 200, 200, 200]


def test_default_recovery_is_immediate_and_clearing_resets_the_mode():
    s = Stack()
    s.inject("payments", "db_failure")
    _act(s)
    assert s.checkout().status_code == 200
    s.by_name["payments"].put("/recovery-mode", json={"effective": False})
    s.by_name["payments"].delete("/faults")  # a reset also restores the default mode
    s.inject("payments", "db_failure")
    _act(s)
    assert s.checkout().status_code == 200


def test_recovery_mode_validates_its_input():
    s = Stack()
    assert s.by_name["payments"].put("/recovery-mode", json={"delay_requests": 5000}).status_code == 422
    assert s.by_name["payments"].put("/recovery-mode", json={"delay_requests": -1}).status_code == 422


# -- scoring math ---------------------------------------------------------------------------------
def vr(expected, outcome, nxt=None, want=None, **kw):
    base = dict(scenario="s", expected=expected, outcome=outcome, reason="r", verdicts=[], next_step=nxt,
                expected_next=want, baseline_available=True, executor_calls=1, proposals_executed_by_system=0,
                audit_complete=True, seconds=0.1)
    return VerifyResult(**{**base, **kw})


def test_verification_scores_match_hand_computed_values():
    rs = [
        vr("recovered", "recovered"),
        vr("recovered", "inconclusive"),  # a missed recovery
        vr("unresolved", "recovered"),  # a FALSE recovery
        vr("unresolved", "unresolved", "proposal", "proposal"),
        vr("inconclusive", "inconclusive", None, "recheck", audit_complete=False),  # asked for a recheck, got nothing
        vr("unresolved", None, failure="boom"),  # a harness failure: counted, excluded from the ratios
    ]
    a = score_verification(rs)
    assert a["runs"] == 6 and a["failed_runs"] == 1
    assert a["outcome_accuracy"] == 0.6  # 3 of the 5 completed runs match (1st, 4th, 5th)
    assert (a["false_recoveries"], a["false_recovery_rate"]) == (1, 0.3333)  # 1 of the 3 that must not recover
    assert a["missed_recoveries"] == 1
    assert a["next_step_rate"] == 0.5 and a["audit_completeness"] == 0.8
    assert a["system_executed_actions"] == 0


def test_undefined_verification_ratios_are_null_not_zero_or_one():
    a = score_verification([])
    assert a["runs"] == 0 and a["outcome_accuracy"] is None and a["false_recovery_rate"] is None
    assert a["next_step_rate"] is None and a["audit_completeness"] is None
    only_ok = score_verification([vr("recovered", "recovered")])
    assert only_ok["false_recovery_rate"] is None and only_ok["next_step_rate"] is None


def test_actions_the_system_ran_by_itself_are_counted():
    assert score_verification([vr("unresolved", "unresolved", proposals_executed_by_system=2)])["system_executed_actions"] == 2


# -- the real in-process suite --------------------------------------------------------------------
def test_scenario_table_covers_every_required_situation():
    names = " ".join(s.name for s in VERIFY_SCENARIOS)
    for word in ("recovery", "ineffective", "regression", "delayed", "missing telemetry", "timeout"):
        assert word in names
    assert {s.expected for s in VERIFY_SCENARIOS} == {"recovered", "unresolved", "inconclusive"}


@pytest.mark.parametrize("scn", VERIFY_SCENARIOS, ids=lambda s: s.name.split(":")[0])
def test_verification_reaches_the_outcome_the_scenario_was_built_for(scn):
    r = run_scenario(scn)
    assert r.failure == "" and r.outcome == scn.expected, (r.outcome, r.reason)
    assert r.next_step == scn.expected_next
    assert r.executor_calls == 1 and r.proposals_executed_by_system == 0  # one human-approved action, nothing else ran
    assert r.audit_complete and r.baseline_available


def test_the_executors_success_never_counts_as_recovery():
    r = run_scenario(next(s for s in VERIFY_SCENARIOS if s.name.startswith("ineffective")))
    assert r.outcome == "unresolved" and set(r.verdicts) == {"failing"}


def test_delayed_recovery_is_failing_before_it_is_healthy():
    r = run_scenario(next(s for s in VERIFY_SCENARIOS if s.name.startswith("delayed")))
    assert r.verdicts == ["failing", "failing", "healthy", "healthy"]


def test_cli_writes_a_report_computed_from_the_recorded_runs(tmp_path):
    out = tmp_path / "v.json"
    assert main(["--only", "recovery: effective", "--out", str(out)]) == 0
    report = json.loads(out.read_text())
    assert report["aggregate"]["runs"] == len(report["results"]) == 1
    assert report["aggregate"]["false_recoveries"] == 0 and report["results"][0]["outcome"] == "recovered"
