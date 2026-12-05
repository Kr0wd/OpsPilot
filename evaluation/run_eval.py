"""Fault-injection evaluation: inject known faults, run the investigation agent, score its root causes.

    python -m evaluation.run_eval --mode inprocess                 # deterministic, offline, seconds
    python -m evaluation.run_eval --mode live --settle 35          # against `docker compose up` (slow)
    python -m evaluation.run_eval --llm anthropic ...              # real model (needs OPSPILOT_ANTHROPIC_API_KEY)

Run from the repository root with an environment that has the backend and simulator dependencies.

Honesty rules baked in: the expected answer comes only from the scenario's injected faults; live mode waits a
fixed settle time and investigates ONCE (it never retries until the answer looks right); every number in the
report is computed from recorded results."""

import argparse
import json
import os
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "simulator")]

import httpx  # noqa: E402

from app.agent.graph import investigate  # noqa: E402
from app.agent.contract import LLMError  # noqa: E402
from app.agent.llm import LLM, get_llm  # noqa: E402
from app.agent.schemas import IncidentInfo, InvestigationResult  # noqa: E402
from app.config import Settings  # noqa: E402
from app.telemetry.base import LogEntry, MetricSeries, TelemetrySource, TimeRange, Trace  # noqa: E402
from evaluation.scenarios import SCENARIOS, Scenario  # noqa: E402
from evaluation.scoring import ScenarioResult, score, score_llm  # noqa: E402

LIVE_URLS = {"gateway": "http://127.0.0.1:8001", "orders": "http://127.0.0.1:8002", "payments": "http://127.0.0.1:8003"}


class ScenarioScopedSource(TelemetrySource):
    """Shows an investigation only the telemetry tagged with its own scenario's incident id.

    Live scenarios share one stack, and metric counters are cumulative, so an earlier scenario's activity would
    otherwise stay visible to later ones. Scoping by tag (not by time) makes each scenario independent of what
    ran before it, whatever the ingestion lag. Untagged telemetry (healthy traffic) is invisible by design: the
    agent is being tested on the injected fault, not on background noise."""

    def __init__(self, inner: TelemetrySource, incident_id: str) -> None:
        self._inner, self._tag = inner, incident_id

    def query_metrics(self, query: str, time_range: TimeRange) -> list[MetricSeries]:
        return [s for s in self._inner.query_metrics(query, time_range) if s.labels.get("incident.id") == self._tag]

    def query_logs(self, service: str, time_range: TimeRange, contains: str | None = None, limit: int = 100) -> list[LogEntry]:
        return [e for e in self._inner.query_logs(service, time_range, contains, limit) if e.incident_id == self._tag]

    def query_traces(self, service: str, time_range: TimeRange, errors_only: bool = False, limit: int = 20) -> list[Trace]:
        return [t for t in self._inner.query_traces(service, time_range, errors_only, limit) if self._tagged(t)]

    def get_trace(self, trace_id: str) -> Trace | None:
        t = self._inner.get_trace(trace_id)
        return t if t is not None and self._tagged(t) else None

    def _tagged(self, trace: Trace) -> bool:
        return any(s.incident_id == self._tag for s in trace.spans)


def _record(scn: Scenario, trial: int, result: InvestigationResult, seconds: float, own_tag: str = "") -> ScenarioResult:
    foreign = sum(1 for e in result.evidence if set(e.data.get("incident_ids", [])) - {own_tag})
    return ScenarioResult(
        evidence_items=len(result.evidence),
        foreign_evidence=foreign,
        scenario=scn.name,
        expected=set(scn.expected),
        hypotheses=[
            {"category": h.category, "service": h.service, "confidence": h.confidence, "evidence_ids": h.evidence_ids}
            for h in result.hypotheses
        ],
        evidence_ids={e.id for e in result.evidence},
        outcome=result.outcome.value,
        seconds=round(seconds, 3),
        trial=trial,
        masked=scn.masked,
        gaps=list(result.gaps),
    )


def guarded(run, scn: Scenario, trial: int) -> ScenarioResult:
    """Run one scenario; a model that cannot answer becomes a recorded failure (a miss), not a crashed evaluation."""
    started = time.perf_counter()
    try:
        return run()
    except LLMError as e:
        return ScenarioResult(scenario=scn.name, expected=set(scn.expected), hypotheses=[], evidence_ids=set(),
                              outcome="failed", seconds=round(time.perf_counter() - started, 3), trial=trial,
                              masked=scn.masked, failure=e.kind)


def _incident(scn: Scenario, tag: str | None = None) -> IncidentInfo:
    return IncidentInfo(id=uuid.uuid4(), title=f"eval: {scn.name}", service=scn.reported_at, telemetry_ref=tag)


def run_inprocess(scn: Scenario, trial: int, llm: LLM) -> ScenarioResult:
    from simulator.stack import Stack, window

    stack = Stack(incident_id=f"eval-{uuid.uuid4().hex[:8]}")  # fresh services and telemetry per scenario
    for f in scn.faults:
        extra = {**({"target": f.target} if f.target else {}), **({"incident_id": f.incident} if f.incident else {})}
        assert stack.inject(f.service, f.kind, **extra).status_code == 201, f
    for _ in range(scn.traffic):
        stack.checkout()
    for service in scn.then_clear:
        assert stack.by_name[service].delete("/faults").status_code < 300, service
    if scn.then_clear:
        for _ in range(scn.traffic):
            stack.checkout()
    started = time.perf_counter()
    result = investigate(_incident(scn, stack.incident_id), stack.source(), llm, window())
    return _record(scn, trial, result, time.perf_counter() - started, stack.incident_id)


def run_live(scn: Scenario, trial: int, llm: LLM, source: TelemetrySource, settle_s: float) -> ScenarioResult:
    token = os.environ.get("OPSPILOT_SIM_CONTROL_TOKEN")  # the same token the stack was started with
    http = httpx.Client(timeout=10, headers={"Authorization": f"Bearer {token}"} if token else {})

    def clear_faults() -> None:
        for url in LIVE_URLS.values():
            http.delete(f"{url}/faults")

    clear_faults()
    begin = datetime.now(UTC)
    incident_id = f"eval-{uuid.uuid4().hex[:8]}"
    try:
        for f in scn.faults:
            body = {"kind": f.kind, "incident_id": f.incident or incident_id, **({"target": f.target} if f.target else {})}
            http.post(f"{LIVE_URLS[f.service]}/faults", json=body).raise_for_status()
        send_traffic = lambda: [  # noqa: E731
            http.post(f"{LIVE_URLS['gateway']}/checkout", json={"order_id": incident_id}) for _ in range(scn.traffic)
        ]
        send_traffic()
        for service in scn.then_clear:
            http.delete(f"{LIVE_URLS[service]}/faults").raise_for_status()
        if scn.then_clear:
            send_traffic()
    finally:
        clear_faults()
    time.sleep(settle_s)  # fixed: telemetry needs time to land in Loki/Tempo/Prometheus; no retry on a wrong answer
    window = TimeRange(start=begin - timedelta(seconds=10), end=datetime.now(UTC) + timedelta(minutes=1))
    started = time.perf_counter()
    result = investigate(_incident(scn, incident_id), ScenarioScopedSource(source, incident_id), llm, window)
    return _record(scn, trial, result, time.perf_counter() - started, incident_id)


def build_report(mode: str, llm_name: str, trials: int, results: list[ScenarioResult], settle: float | None,
                 llm_stats: dict | None = None) -> dict:
    return {
        "mode": mode,
        "llm": llm_name,
        "trials": trials,
        "settle_seconds": settle,
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "aggregate": score(results),
        "llm_calls": score_llm(llm_stats),  # measured on the wire; null for the stub
        "results": [r.to_json() for r in results],
    }


def format_table(report: dict) -> str:
    lines = [f"{'scenario':<46} {'expected':<42} {'reported':<42} ok"]
    for r in report["results"]:
        fmt = lambda pairs: ", ".join(f"{c}@{s}" for c, s in pairs) or "-"  # noqa: E731
        lines.append(f"{r['scenario'][:45]:<46} {fmt(r['expected']):<42} {fmt(r['predicted']):<42} {'yes' if r['exact'] else 'NO'}")
    a = report["aggregate"]
    lines += ["", f"runs={a['runs']}  exact-match accuracy={a['exact_match_accuracy']} (excluding {a['masked_scenario_runs']} masked: {a['exact_match_accuracy_excluding_masked']})  precision={a['precision']}  recall={a['recall']}  f1={a['f1']}"]
    lines.append(f"false alarms on no-fault scenarios={a['false_alarm_rate_on_no_fault_scenarios']}  citation validity={a['citation_validity']}")
    lines.append(f"evidence items={a['evidence_items']}  from other incidents={a['foreign_evidence_items']}  isolation rate={a['evidence_isolation_rate']}")
    lines.append(f"failed runs={a['failed_runs']} {a['failures_by_kind'] or ''}")
    if (c := report.get("llm_calls")):
        lines.append(f"model output validity={c['output_validity_rate']}  retries={c['retries']}  timeouts={c['timeouts']}  rate limits={c['rate_limits']}  tokens in/out={c['input_tokens']}/{c['output_tokens']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mode", choices=["inprocess", "live"], default="inprocess")
    ap.add_argument("--llm", choices=["stub", "anthropic", "nvidia"], default="stub")
    ap.add_argument("--trials", type=int, default=1)
    ap.add_argument("--settle", type=float, default=35.0, help="live mode: seconds to wait for telemetry")
    ap.add_argument("--only", help="run scenarios whose name contains this text, or exactly one of several joined by |")
    ap.add_argument("--out", type=Path, help="write the JSON report here")
    args = ap.parse_args(argv)

    settings = Settings(llm_provider=args.llm)
    llm = get_llm(settings)
    source = None
    if args.mode == "live":
        from app.telemetry.stack import StackTelemetrySource

        source = StackTelemetrySource.from_settings(settings)
    # "--only A|B|C" selects those exact scenario names; a single value without "|" is a substring filter.
    names = args.only.split("|") if args.only and "|" in args.only else None
    chosen = [s for s in SCENARIOS if not args.only or (s.name in names if names else args.only in s.name)]

    results: list[ScenarioResult] = []
    for trial in range(args.trials):
        for scn in chosen:
            r = guarded(
                (lambda: run_inprocess(scn, trial, llm)) if args.mode == "inprocess"
                else (lambda: run_live(scn, trial, llm, source, args.settle)),
                scn, trial,
            )
            results.append(r)
            print(f"[trial {trial + 1}/{args.trials}] {scn.name}: {'FAILED:' + r.failure if r.failure else 'ok' if r.exact else 'MISS'}", file=sys.stderr, flush=True)

    report = build_report(args.mode, args.llm, args.trials, results, args.settle if args.mode == "live" else None,
                          getattr(llm, "stats", None) and llm.stats.snapshot())
    print(format_table(report))
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2))
        print(f"\nreport written to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
