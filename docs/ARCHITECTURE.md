# OpsPilot architecture (summary)

```
simulator (gateway -> orders -> payments, fault injection)
   | OTLP
OTel collector -> Prometheus / Loki / Tempo -> Grafana
                         |
          backend/app/telemetry  (StackTelemetrySource; Fixture for tests)
                         |  incident-scoped evidence (window, services, provenance, gaps)
POST /incidents/{id}/investigations
   -> agent/runs.py   durable queue row (idempotency key, one active run per incident)
   -> worker.py       leases, retries, crash recovery
   -> agent/graph.py  LangGraph: triage -> hypothesize -> gather -> correlate -> conclude
        LLM: agent/llm.py interface; StubLLM (default) | anthropic.py (schema-validated, bounded)
   -> evidence store + root cause (every claim must cite existing evidence ids)
   -> recovery/        proposals (read-only agent) -> human approve -> executor -> verification
   -> audit table      append-only (Postgres triggers)
frontend (React/TS) -> API with bearer auth and viewer/operator/approver roles
```

## Invariants
- **Evidence:** a root-cause claim without existing evidence ids is rejected (`agent/contract.py`).
- **Approval:** the agent only proposes. Execution needs a separate human approval; the agent has no import path to `recovery/executor.py`.
- **Execution boundary:** `recovery/catalog.py` allow-lists actions and the executor only targets the bundled simulator, whose control endpoints need a token.
- **Verification:** after execution `recovery/verification.py` compares incident-scoped telemetry with a captured baseline and may propose next steps, never run them.
- **Fail closed:** telemetry or LLM unavailable yields an explicit gap/failure, never an empty or invented result.
- **Audit:** approvals, executions and verifications are recorded; update/delete is blocked by Postgres triggers.

## Limits
Stub LLM is the tested default; the Anthropic provider has not run live. The `ci` workflow ran once on GitHub (push to `main`, 2026-12-04, success); live NVIDIA NIM results are in `docs/evals/nvidia_nim_5scenarios.json`. No SSO, TLS, multi-tenancy or external security review.
