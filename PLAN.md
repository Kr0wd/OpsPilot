# OpsPilot — Phased Plan

AI agent investigates microservice incidents from logs, metrics and traces, produces evidence-backed root causes, and proposes recovery actions that need human approval.

Env checked: Python 3.11.9, Node 26.13, Docker 29.9 (no git repo yet).

## Structure
```
backend/app/{api,agent,telemetry,models}   FastAPI, LangGraph agent, telemetry query adapters, DB models
backend/tests
frontend/                                  React + TS (Vite)
simulator/services/                        small demo microservices + fault injection
deploy/{prometheus,grafana,otel}           configs
docs/
docker-compose.yml                         (later)
```

## Design decisions
- **Telemetry stores:** Prometheus (metrics) and Loki (logs) are not in the stack you listed. Tempo or Jaeger would be needed for traces. Phase 1 uses a small `TelemetrySource` interface (logs/metrics/traces) with a file-backed fixture implementation. The Prometheus-backed metrics source is added in Phase 3. Logs and traces are decided in Phase 3.
- **LLM:** the agent's tool-calling loop is provider-pluggable and defaults to a deterministic stub, so tests never depend on a live model.
- **Evidence invariant:** every root-cause claim must cite evidence IDs that exist in the investigation's evidence store. Claims without evidence are rejected.
- **Approval invariant:** the agent can only *propose* actions. Execution is a separate endpoint that requires an explicit human approval, and every step is audit-logged.
- **Postgres/Redis:** Postgres for incidents, evidence, proposals and audit. Redis for the job queue and event streaming, added only when the sync path is too slow.

## Phases (each ends with passing tests; no phase starts before the previous is green)
1. **Skeleton + domain model.** FastAPI app, `/health`, Postgres schema with migrations (incident, investigation, evidence, root_cause, action_proposal, audit), the `TelemetrySource` interface and a fixture implementation, pytest setup. *Done when: tests pass and the API can create and read an incident.*
2. **Simulator + telemetry.** ✅ Done. Services gateway → orders → payments (DB and Redis simulated in-process) with OpenTelemetry traces, metrics and logs, and injectable faults (timeout, db_failure, redis_outage, config_error). Telemetry leaves via OTLP/HTTP, so the OTel collector and the Prometheus/Loki/Tempo wiring belong to Phase 3. *Done when: injecting a fault produces visible metrics, and logs and traces are retrievable.*
3. **Telemetry adapters.** ✅ Done. Prometheus (metrics), Loki (logs) and Tempo (traces) adapters behind `StackTelemetrySource`, plus `docker-compose.yml` with the OTel collector. Backend failures raise `TelemetryUnavailable` or `TelemetryQueryError`, never an empty result. *Done when: adapter tests pass against the compose stack.*
4. **Investigation agent (LangGraph).** ✅ Done (stub LLM verified; real Anthropic provider implemented but not run live). Graph: triage → hypothesize → gather evidence (tools) → correlate → conclude. Evidence store with IDs, hypothesis ranking, confidence scores and the evidence invariant. *Done when: on the simulator's injected faults, the agent's root cause matches the known fault, tested deterministically with the stub LLM.*
5. **Recovery proposals + approval.** ✅ Done. The agent proposes actions (rollback, restart, scale, flag off) with risk and rationale. The approve/reject API, the audit log, and a sandboxed executor against the simulator. *Done when: nothing executes without approval, which tests prove.*
6. **Frontend (React/TS).** ✅ Done. Incident list, investigation timeline with evidence and root-cause views, approve/reject UI, live progress. *Done when: the type-check and component tests pass, and a manual walkthrough works.* (Component tests and the API flow are verified; the rendered UI has not been checked in a browser.)
7. **Observability + packaging.** ✅ Done. One `docker compose up -d --build` runs backend, frontend, simulator, PostgreSQL, collector, Prometheus, Loki, Tempo and Grafana with health checks, volumes and restart policies. Grafana has provisioned datasources and three dashboards (service metrics, logs and traces, OpsPilot backend); OpsPilot instruments itself with OpenTelemetry (traces, metrics, logs); `evaluation/` is the fault-injection evaluation harness (results in `evaluation/results/`); `README.md` documents setup, demo, testing and limitations.

## Out of scope (until requested)
SSO, TLS termination, token rotation and rate limiting (bearer-token auth with viewer/operator/approver roles exists), multi-tenancy, real cloud remediation, Kubernetes, alert-source integrations (PagerDuty etc.).
