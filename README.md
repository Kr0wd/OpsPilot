<div align="center">

# OpsPilot

**AI-assisted incident investigation: evidence-backed root causes, and recovery actions only a human approver can run.**

[![CI](https://img.shields.io/github/actions/workflow/status/Kr0wd/OpsPilot/ci.yml?label=CI)](https://github.com/Kr0wd/OpsPilot/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/tag/Kr0wd/OpsPilot?label=release)](https://github.com/Kr0wd/OpsPilot/tags)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

[Full Technical Reference](docs/REFERENCE.md)

</div>

> **Demo software.** Bearer-token auth with three roles, plain HTTP, bound to `127.0.0.1` only. The agent runs on a
> **deterministic stub LLM** by default: the 15-scenario figures below come from the stub, the live NVIDIA NIM figures are
> a separate small run (5 scenarios), the `anthropic` provider has never run live, and the only execution target is the
> bundled simulator. See [Known limitations](docs/REFERENCE.md#known-limitations).

## System Architecture

```mermaid
flowchart LR
    subgraph SIM["Fault Simulator"]
        GW["gateway"] --> OR["orders"] --> PA["payments"]
    end
    SIM -->|OTLP| OC["OTel Collector"]
    OC --> PR["Prometheus"]
    OC --> LK["Loki"]
    OC --> TP["Tempo"]

    subgraph BE["Backend"]
        API["FastAPI<br/>bearer auth, RBAC:<br/>viewer / operator / approver"]
        Q[("DB-backed lease queue")]
        WK["worker<br/>lease + heartbeat"]
        API -->|enqueue| Q
        Q --> WK
    end

    PR --> WK
    LK --> WK
    TP --> WK

    WK --> LG["LangGraph<br/>triage, hypothesize, gather,<br/>correlate, conclude"]
    LG --> CV{"Citation and Schema Validator<br/>agent/contract.py"}
    CV -->|invalid or uncited| GAP["Discarded, shown as a gap"]
    CV -->|valid| PG[("PostgreSQL<br/>append-only audit via triggers")]

    API -->|propose, approve, execute| AR["Approval-Gated Recovery<br/>approver executes once<br/>simulator-only"]
    PG --- AR
    AR -->|control endpoints, token| SIM
    AR --> VF["Post-Action Verification<br/>vs captured baseline"]
    VF --> PR
    VF --> LK
    VF --> TP
```

Diagram follows the code, which differs from a simple pipeline in a few places: the worker is a separate service
(`python -m app.worker`, `docker-compose.yml`) that reads telemetry and runs the graph, not part of the API process;
`hypothesize` goes straight to `conclude` when there are no drafts (`agent/graph.py`); the validator discards invalid
hypotheses rather than blocking the run; and Grafana (not drawn) reads the same three stores for dashboards.

## Core Engineering Guarantees & Invariants

| Concern | Mechanism | Verified Guarantee |
|---|---|---|
| LLM isolation and citation validation | Code scopes and correlates evidence first; strict schemas and an evidence-id check in `agent/contract.py`; untrusted log text is flagged; output cap 2000 tokens, 60 s timeout, 3 bounded attempts, thinking disabled, 20 hypotheses and 25 lookups at most (`agent/anthropic.py`, `config.py`) | A hypothesis that cites no real evidence id is discarded and shown as a gap; one citation caps confidence; reporting threshold 0.6 |
| Durable runs | DB-backed queue in the investigation table; atomic claims with a 120 s lease, heartbeat, 3 attempts with backoff (`worker.py`, `agent/runs.py`); `Idempotency-Key` replay | Crashed workers' runs are recovered; one unfinished run per incident; workers never run the same investigation |
| Append-only audit | Actor comes from the token, never the request body; ORM guards and Postgres triggers (migration `0007`) | Update and delete on audit rows are refused (tamper-resistant, not tamper-proof) |
| Approval-gated execution | Only an `approver` token moves a proposal out of `proposed`; status compare-and-set; fixed action catalog; the agent package has no import path to execution (a test scans it) (`recovery/`) | Runs exactly once, simulator only; one recovery in flight system-wide, a second `execute` answers `409`; verification may propose next steps, never run them |
| Rate limits | In-process per-user limiter (`ratelimit.py`) | Per user per minute: 30 for investigate, propose, approve, reject, execute; 120 for verification poll; `429` + `Retry-After` |

## Verified Evaluation & Benchmarks

Evaluation, deterministic stub baseline: 15 fault scenarios (stub LLM, measures the plumbing, not a model): exact match 0.9333 (1.0 excluding the one masked scenario), precision 1.0, recall 0.9375, false-alarm 0.0, citation validity 1.0. Harness: `evaluation/`.

Live NVIDIA NIM evaluation (`nvidia/nemotron-3.5-super-vl-120b-a12b`, in-process telemetry, 1 trial, 2026-12-05, 5 scenarios, 10 model calls): exact match 0.4, precision 0.5, recall 0.6667, F1 0.5714, schema validity 1.0, citation validity 1.0, mean 9.914 s per investigation. Report: [`docs/evals/nvidia_nim_5scenarios.json`](docs/evals/nvidia_nim_5scenarios.json). This is far below the stub's 0.9333, and n=5 is a small sample, not a benchmark. Earlier n=2 smoke run (2026-12-04): 1/2 exact (`evaluation/results/nvidia_1trial_2scenarios.json`).

## Tech Stack & Project Layout

| Layer | Technology |
|---|---|
| Backend | Python 3.11+, FastAPI, SQLAlchemy, Alembic |
| Agent | LangGraph; stub LLM (default), NVIDIA NIM via OpenAI-compatible client, Anthropic provider (never run live) |
| Storage | PostgreSQL 16 |
| Telemetry | OpenTelemetry Collector, Prometheus, Loki, Tempo, Grafana |
| Frontend | React + TypeScript, served by nginx |
| Simulator | gateway, orders, payments with injectable faults |
| Delivery | Docker Compose, Makefile, GitHub Actions CI |

```text
OpsPilot/
├── backend/
│   ├── app/
│   │   ├── agent/        # LangGraph: triage, hypothesize, gather, correlate, conclude
│   │   ├── telemetry/    # TelemetrySource + Prometheus, Loki, Tempo adapters
│   │   ├── recovery/     # proposals, approval, catalog, executor, verification
│   │   └── api/  auth.py  ratelimit.py  worker.py  observability.py
│   ├── migrations/       # Alembic (0007 adds audit triggers)
│   └── tests/
├── frontend/             # React + TypeScript, served by nginx
├── simulator/            # gateway, orders, payments with injectable faults
├── evaluation/           # 15-scenario fault-injection harness, results/
├── deploy/               # OTel collector, Prometheus, Loki, Tempo, Grafana
├── docs/                 # REFERENCE.md (full README), ARCHITECTURE.md, STUDY_GUIDE.md
└── docker-compose.yml  Makefile  PLAN.md
```

## Quick Start & Verification Commands

```bash
git clone https://github.com/Kr0wd/OpsPilot.git && cd OpsPilot
cp .env.example .env    # set POSTGRES_PASSWORD, GRAFANA_ADMIN_PASSWORD, OPSPILOT_SIM_CONTROL_TOKEN, and random tokens in OPSPILOT_AUTH_USERS
docker compose up -d --build    # open http://localhost:8080 and sign in with a token (first start takes a minute or two)
```

Generate tokens with `python -c "import secrets; print(secrets.token_urlsafe(32))"`. Checks: `make install`, then
`make check` (lint, typecheck, tests, frontend build). `docker compose down -v` deletes all data.

Tests: backend 328 passed / 2 skipped (330 collected; 249 static `def test_`); simulator 90 passed / 3 skipped / 1 failed (94 collected; 64 static; the failure is a missing local `opentelemetry` exporter package); frontend 67 passed (63 `it(`/`test(` plus 2 `.each` blocks). See [test counts](docs/REFERENCE.md#test-counts). Run with `make test`.

## Current Scope & Limitations

- The agent runs on a deterministic stub LLM by default; the 0.9333 figure measures the plumbing, not a model.
- Live NVIDIA NIM results are n=5, a small sample; they are far below the stub's.
- The `anthropic` provider has never run live.
- Recovery executes only against the bundled simulator, through allow-listed actions.
- Plain HTTP, bound to `127.0.0.1` only; bearer-token auth with three roles, no SSO, TLS or multi-tenancy.
- Rate limiting is in-process.
- One simulator test fails locally because the `opentelemetry` exporter package is missing.

Details: [Known limitations](docs/REFERENCE.md#known-limitations), [Architecture](docs/ARCHITECTURE.md),
[Study guide](docs/STUDY_GUIDE.md). Licence: [MIT](LICENSE).
