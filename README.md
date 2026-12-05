<div align="center">

# OpsPilot

**AI-assisted incident investigation: evidence-backed root causes, and recovery actions only a human approver can run.**

[![CI](https://img.shields.io/github/actions/workflow/status/Kr0wd/OpsPilot/ci.yml?label=CI)](https://github.com/Kr0wd/OpsPilot/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/tag/Kr0wd/OpsPilot?label=release)](https://github.com/Kr0wd/OpsPilot/tags)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

</div>

> **Demo software.** Bearer-token auth with three roles, plain HTTP, bound to `127.0.0.1` only. The agent runs on a
> **deterministic stub LLM** by default: the 15-scenario figures below come from the stub, the live NVIDIA NIM figures are
> a separate small run (5 scenarios), the `anthropic` provider has never run live, and the only execution target is the
> bundled simulator. See [Known limitations](docs/REFERENCE.md#known-limitations).

## Why It Exists

- **Problem:** an LLM that reads production telemetry invents confident causes and can be steered by text inside the logs it reads.
- **Fix:** code scopes and correlates evidence first; a hypothesis that cites no real evidence id is discarded and shown as a gap.
- **Safety:** the model only proposes. An `approver` must approve and execute, and only allow-listed actions run, once, with audit rows.

## Architecture

```mermaid
flowchart LR
    T["Loki / Prometheus / Tempo"] --> S["Incident-scoped evidence<br/>15 min window"]
    S --> H["Deterministic correlation"]
    H --> L["LLM: hypothesize + score"]
    L --> V{"Schema + citation check"}
    V -->|invalid or uncited| X["Discarded, shown as a gap"]
    V -->|valid| R["Ranked root causes"]
    R --> P["Proposed actions<br/>fixed catalog"]
    P --> A{"Human approval<br/>approver role"}
    A --> E["Sandboxed executor<br/>simulator only"]
    E --> VF["Independent verification"]
    Q[("PostgreSQL<br/>investigation table = work queue,<br/>audit log")] --- W["worker<br/>lease + heartbeat"]
    W --> L
```

## Engineering Guarantees

| Area | Guarantee | Where |
|---|---|---|
| Grounding | Hypotheses must cite evidence ids the adapters returned; one citation caps confidence; reporting threshold 0.6 | `agent/contract.py`, `graph.py` |
| Approval boundary | Only an `approver` token moves a proposal out of `proposed`; the agent package has no import path to execution (a test scans it) | `recovery/service.py` |
| Execution | Runs exactly once (status compare-and-set); one recovery in flight system-wide, a second `execute` answers `409` | `recovery/` |
| Audit | Actor comes from the token, never the request body; ORM and Postgres triggers refuse edits (tamper-resistant, not tamper-proof) | migration `0007` |
| Rate limits | Per user per minute: 30 for investigate, propose, approve, reject, execute; 120 for verification poll; `429` + `Retry-After` | `ratelimit.py` |
| Durability | DB-backed queue, lease 120 s, 3 attempts with backoff, one unfinished run per incident, `Idempotency-Key` replay | `worker.py` |
| LLM cost | Output cap 2000 tokens, 60 s timeout, 3 bounded attempts, thinking disabled, 20 hypotheses and 25 lookups at most | `agent/anthropic.py`, `config.py` |
| Evaluation, deterministic stub baseline | 15 fault scenarios (stub LLM, measures the plumbing, not a model): exact match 0.9333 (1.0 excluding the one masked scenario), precision 1.0, recall 0.9375, false-alarm 0.0, citation validity 1.0 | `evaluation/` |
| Tests | Backend 328 passed / 2 skipped (330 collected; 249 static `def test_`); simulator 90 passed / 3 skipped / 1 failed (94 collected; 64 static; the failure is a missing local `opentelemetry` exporter package); frontend 67 passed (63 `it(`/`test(` plus 2 `.each` blocks). See [test counts](docs/REFERENCE.md#test-counts) | `make test` |

Live NVIDIA NIM evaluation (`nvidia/nemotron-3.5-super-vl-120b-a12b`, in-process telemetry, 1 trial, 2026-12-05, 5 scenarios, 10 model calls): exact match 0.4, precision 0.5, recall 0.6667, F1 0.5714, schema validity 1.0, citation validity 1.0, mean 9.914 s per investigation. Report: [`docs/evals/nvidia_nim_5scenarios.json`](docs/evals/nvidia_nim_5scenarios.json). This is far below the stub's 0.9333, and n=5 is a small sample, not a benchmark. Earlier n=2 smoke run (2026-12-04): 1/2 exact (`evaluation/results/nvidia_1trial_2scenarios.json`).

## Quick Start

```bash
git clone https://github.com/Kr0wd/OpsPilot.git && cd OpsPilot
cp .env.example .env    # set POSTGRES_PASSWORD, GRAFANA_ADMIN_PASSWORD, OPSPILOT_SIM_CONTROL_TOKEN, and random tokens in OPSPILOT_AUTH_USERS
docker compose up -d --build    # open http://localhost:8080 and sign in with a token (first start takes a minute or two)
```

Generate tokens with `python -c "import secrets; print(secrets.token_urlsafe(32))"`. Checks: `make install`, then
`make check` (lint, typecheck, tests, frontend build). `docker compose down -v` deletes all data.

## Project Layout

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

## More

[Full reference](docs/REFERENCE.md) (security notes, config, evaluation, verification, limitations) ·
[Architecture](docs/ARCHITECTURE.md) · [Study guide](docs/STUDY_GUIDE.md).
Licence: [MIT](LICENSE).
