# OpsPilot study guide (AI Engineer interview prep)

Line numbers are from the commit this file was written in; use the function names if they drift.

## 1. One incident, end to end

1. **Report.** An operator files an incident ("payments is failing"). Nothing is analysed yet.
2. **Start a run.** `POST .../investigate` creates a durable investigation row (`agent/runs.py:60 enqueue`). A worker claims it
   with a lease and a heartbeat (`runs.py:93 claim`, `runs.py:166 execute`), so a crash retries instead of hanging.
3. **Triage and evidence.** Plain code, no model, pulls logs, traces and metrics for the incident window and drops records
   tagged with another incident (`agent/scope.py`, `agent/graph.py:96 triage`). This is "deterministic correlation before the LLM".
4. **Hypothesize.** The LLM gets the evidence as untrusted data and must answer through a strict tool schema
   (`agent/anthropic.py:38`, `agent/contract.py:50`). It proposes up to 4 causes and which read-only checks would confirm each.
5. **Gather.** Code runs those checks within a fixed budget (`graph.py:122 gather`).
6. **Score.** The LLM scores each hypothesis and must cite evidence ids (`graph.py:137 correlate`).
7. **Conclude.** Code, not the model, decides what survives (`graph.py:142 conclude`): citations that do not exist are
   dropped, one citation caps confidence at 0.5, faults that stopped recurring are marked "Cleared" and capped at 0.4,
   and 0.6+ counts as a root cause.
8. **Recover.** Proposals come from a fixed catalog (`recovery/catalog.py:46 validate`). An approver approves, then executes
   exactly once (`recovery/service.py:154 execute`), then an independent check measures whether health actually improved
   (`recovery/verification.py`). The executor saying "ok" is never taken as recovery.

## 2. One eval trial

`python -m evaluation.run_eval` injects a known fault (for example `db_failure` on payments), runs the agent, and compares
its top hypothesis to the truth (`evaluation/run_eval.py:102 run_inprocess`, scoring in `evaluation/scoring.py:60 score`).
It reports exact-match rate, false alarms on no-fault scenarios, citation validity and real token counts. The stub LLM
(`agent/llm.py:49`) makes the suite deterministic; `--llm nvidia` swaps in a real model through the same interface
(`agent/openai_compat.py:13`). A real model must output one of four exact labels (`db_failure`, `redis_outage`,
`config_error`, `dependency_timeout`) or it scores as a miss, which is why the prompt lists them.

## 3. Five files to know

| File | What to say about it |
|---|---|
| `backend/app/agent/graph.py:92` | The investigation pipeline as a state graph; `conclude` (line 142) is where model output becomes trusted output |
| `backend/app/agent/contract.py:50` | Strict schemas, injection flagging (`:106`), and the payload budget (`:135`): the model contract |
| `backend/app/agent/anthropic.py:29` | System prompt, timeouts, bounded retries, token accounting; the OpenAI-compatible class reuses it |
| `backend/app/recovery/service.py:154` | Approval-gated, exactly-once execution with audit rows and post-action verification |
| `evaluation/run_eval.py:102` | How the system is measured against injected faults instead of judged by eye |

## 4. Sixty-second pitch

"OpsPilot investigates incidents across microservices. The hard part is not calling an LLM, it is not trusting it. Code
gathers and scopes the evidence first. The model proposes hypotheses through a strict schema and must cite evidence ids, and
deterministic code throws away anything uncited and caps confidence. Recovery actions come from an allow-list, need a human
approver, run once, and are verified independently afterwards. I built an evaluation harness that injects real faults, and I
report honestly that my main results come from a stub model; a real-model smoke run showed it missing my label taxonomy, so I
put the labels in the prompt and re-ran."

## 5. Five likely questions

1. **How do you stop hallucinated causes?** Every hypothesis must cite evidence ids that exist; `conclude` drops the rest and
   caps single-citation answers. The schema is strict, so malformed output is rejected, not repaired.
2. **How do you handle prompt injection from logs?** Telemetry is placed under `untrusted_` keys, the system prompt says never
   to follow it, suspicious lines are flagged for the human (`contract.py:106`), and the model has no write tools at all.
3. **How do you evaluate it?** Injected faults with known answers, exact-match and false-alarm rates, citation validity and
   token counts. Limits: small scenario set, mostly stub results, one real-model smoke run (n=2).
4. **Why not let the agent fix things itself?** Wrong actions cost more than slow ones. Fixed catalog, role-gated approval,
   once-only execution, audit trail, independent verification.
5. **How do you control cost and latency?** Output-token cap, max 4 hypotheses and a fixed check budget, bounded retries with
   backoff, a per-attempt timeout (60 s default for slow hosted cold starts), thinking disabled where supported, and token
   counts taken from the provider rather than estimated.
