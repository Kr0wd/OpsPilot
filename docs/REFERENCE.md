# OpsPilot

AI-assisted incident investigation for microservices. An agent reads logs, metrics and traces, proposes
evidence-backed root causes with confidence scores, and suggests recovery actions that a human with the
right role must approve before anything runs.

> **Demo software.** It is authenticated (bearer tokens, three roles) but served over plain HTTP and bound to
> `127.0.0.1` only. Read the security notes before changing that.
>
> **The investigation agent runs on a deterministic stub LLM by default.** Demo behavior, tests and the 15-scenario
> evaluation come from the stub. A separate small live NVIDIA NIM run (5 scenarios) is reported under Evaluation. The
> `anthropic` provider exists but has never been run live. The only
> execution target is the bundled simulator. See [Known limitations](#known-limitations).

## Summary

**Problem:** an LLM that reads production telemetry will confidently invent causes and can be steered by text inside
the logs it reads, so the engineering question is how to get useful root-cause hypotheses from it without trusting it.

```mermaid
flowchart LR
    T[Loki / Prometheus / Tempo] --> S[Incident-scoped evidence]
    S --> H[Deterministic correlation]
    H --> L[LLM: hypothesize + score]
    L --> V{Schema + citation check}
    V -->|invalid / uncited| X[Discarded, shown as a gap]
    V -->|valid| R[Ranked root causes]
    R --> P[Proposed actions]
    P --> A[Human approval gate]
    A --> E[Executor, allow-listed]
    E --> VF[Independent verification]
```

### Key AI Engineering Decisions

| Decision | Why | Where |
|---|---|---|
| Deterministic correlation before the LLM | Evidence is scoped, deduplicated and ranked by code, so the model reasons over facts and a stub can replace it in tests | `backend/app/agent/scope.py`, `graph.py` |
| Pydantic schema + citation grounding | Strict tool-call schema; a hypothesis that cites no real evidence id is dropped, a single citation caps confidence | `agent/contract.py`, `graph.py:conclude` |
| Approval gates | Models only propose; an `approver` must approve and execute, only allow-listed actions run, once, with audit rows | `recovery/service.py`, `recovery/catalog.py` |
| Token / thinking controls | Output-token cap, bounded attempts, per-attempt timeout, thinking disabled, recorded (not estimated) token counts | `agent/anthropic.py`, `config.py` |

Study notes for interviews: [docs/STUDY_GUIDE.md](docs/STUDY_GUIDE.md).

## Security notes

- **Authentication and roles.** Every API endpoint except `/health*` needs `Authorization: Bearer <token>`.
  Users and tokens come from `OPSPILOT_AUTH_USERS` (see `.env.example`). With no users configured, the API
  rejects everything (fail closed). Tokens must be at least 20 characters and cannot be the `change-me`
  placeholder; the backend refuses to start otherwise.

  | Role | Can do |
  |---|---|
  | `viewer` | read incidents, investigations, evidence, proposals, audit history |
  | `operator` | + create incidents, run investigations, generate proposals, poll verification |
  | `approver` | + approve, reject and **execute** recovery actions |

  There is no API "admin" role: the API has no administrative endpoints. Administering the simulator (injecting or
  repairing faults directly) is governed by the separate simulator control token, not by an API role.

  | Endpoint | Minimum role | Rate-limited |
  |---|---|---|
  | `GET /incidents[...]`, `.../investigations`, `.../audit`, `GET /proposals[...]`, `GET /auth/me` | viewer | no |
  | `POST /incidents`, `POST /incidents/{id}/investigations`, `POST /investigations/{id}/proposals` | operator | investigate / propose: yes |
  | `POST /proposals/{id}/verification/poll` | operator | yes (poll budget) |
  | `POST /proposals/{id}/approve`, `/reject`, `/execute` | approver | yes |
  | `/health`, `/health/ready`, `/docs`, `/openapi.json` | none | no |

  Errors are JSON `{"detail": ...}`: `401` (missing/invalid/expired token), `403` (role), `404`, `409` (state: replay,
  already decided, another recovery in flight), `422` (validation), `429` (`Retry-After`), `500` (`internal error`,
  details only in the server log).

- **Identity comes from the token.** The audit log records the authenticated user's name. A client-supplied
  "actor" in a request body is ignored (there is a test for this). High-risk actions also need a comment.
- Tokens are compared in constant time, are never returned by the API, and are kept in the browser's
  `sessionStorage` (gone when the tab closes). Denied requests (401/403/429) are counted in a metric and logged.
- **Token expiry.** A user may carry `"expires_at"` (timezone-aware ISO time); from that instant the token answers
  `401 token expired`. Names `agent`, `system` and `anonymous` are reserved for system actors and rejected as users.
- **Rate limits.** Per user, per minute: `OPSPILOT_RATE_LIMIT_PER_MIN` (default 30) for investigate / propose /
  approve / reject / execute, and `OPSPILOT_RATE_LIMIT_POLL_PER_MIN` (default 120) for the verification poll.
  Over budget: `429` with `Retry-After`. The limiter is in memory in one API process (a restart resets it, several
  replicas would each allow the full budget).
- **Human approval boundary.** Only `POST /proposals/{id}/approve` by an `approver` token moves a proposal out of
  `proposed`; the agent only ever creates `proposed` rows (actor `agent`, a name no token can have), the agent package
  has no import path to the approval/execution code (a test scans for it), and model text is never an input to a
  status change. Execution requires the proposal to be `approved`, re-validates the catalog and risk, and runs it
  exactly once (status compare-and-set). Only **one recovery may be in flight** system-wide; a second `execute`
  answers `409` and its proposal stays `approved`. Replayed or refused approve/reject/execute calls answer `409`/`422`
  and are themselves audited (`proposal.blocked`, `action.blocked`).
- **Audit trail.** Every sensitive operation writes actor (from the token), event, target, timestamp and outcome
  (`proposal.created/approved/rejected/blocked`, `action.executing/executed/failed/blocked`, `verification.*`), and a
  refused role on a proposal route writes `access.denied` (actor, operation, required and actual role).
  Unauthenticated (401) and rate-limited (429) requests are logged and counted but not written to the trail, so an
  anonymous caller cannot flood it.
- **Record protection.** The ORM refuses to edit or delete audit rows and refuses to change a proposal's action,
  target, risk, rationale or evidence, or to rewrite who decided. Migration `0007` adds PostgreSQL triggers enforcing
  the same for any SQL (tested against Postgres 16). Limit: the application's own database role owns the tables, so
  anyone holding that role (or a superuser) can drop the triggers; this is tamper-*resistance* against the app and
  casual SQL, not tamper-proof storage. Ship the audit log to an external append-only store if that matters.
- **Simulator control endpoints.** `GET/POST/DELETE /faults`, `POST /actions` and `PUT /recovery-mode` need
  `Authorization: Bearer $OPSPILOT_SIM_CONTROL_TOKEN` (at least 20 characters). With no valid token configured they
  answer `503` (disabled), never open. The backend's executor presents the token; the workload routes (`/checkout`,
  ...) and `/health` stay open. Compose refuses to start without the token. The token travels over plain HTTP on the
  Docker network.
- **Not production security.** There is no TLS, no token rotation or lockout, no per-user revocation short of editing
  the environment and restarting, no SSO and no separation of duties (an approver may execute their own approval).
  `/docs` and `/openapi.json` are public (schema only). Put a TLS-terminating gateway in front before exposing it.
- **Every published port is bound to `127.0.0.1`.** Do not change that to `0.0.0.0`. Anyone on the host can still
  reach the simulators' workload routes, but not their control endpoints without the control token.
- Executable actions are a fixed catalog (rollback config, fail over database/cache, restart service) run by a
  sandboxed executor that can only reach the three simulator services.
- Secrets live in `.env` (git-ignored): the database password, the Grafana admin password, the API tokens and
  an optional LLM key.

## Architecture

```
                         +-----------+  /api   +-----------+      +------------+
   browser  ---------->  | frontend  | ------> |  backend  | ---> | PostgreSQL |
   :8080                 |  (nginx)  |         | (FastAPI, |      | incidents, |
                         +-----------+         | LangGraph)|      | evidence,  |
                                               +--+-----+--+      | audit log  |
                              queries (HTTP)     |     | executes +------------+
                       +-------------+-----------+     | approved actions
                       v             v           v     v
                  Prometheus       Loki       Tempo   simulator: gateway -> orders -> payments
                  (metrics)       (logs)     (traces)        (fault injection, OpenTelemetry)
                       ^             ^           ^           |
                       +------+------+-----------+           |
        OpsPilot's own ------> OTel Collector <---- OTLP/HTTP-+
        telemetry (OTLP)             ^
                                 Grafana (dashboards over all three)  :3000
```

- **backend** (`backend/`): FastAPI + SQLAlchemy/Alembic. `app/telemetry` has the `TelemetrySource` interface and
  the Prometheus/Loki/Tempo adapters; `app/agent` is the LangGraph workflow (triage, hypothesize, gather,
  correlate, conclude); `app/recovery` is proposals, approval and the executor; `app/auth.py` is
  authentication and roles; `app/observability.py` is OpsPilot's own OpenTelemetry.
- **frontend** (`frontend/`): React + TypeScript, built with Vite, served by nginx, which proxies `/api` to the backend.
- **simulator** (`simulator/`): three small services with injectable faults (timeout, database failure, Redis
  outage, configuration error), instrumented with OpenTelemetry. The database and Redis are simulated in-process.
- **evaluation** (`evaluation/`): the fault-injection evaluation harness (see below).
- **deploy/**: collector, Prometheus, Loki, Tempo and Grafana (datasources and dashboards) configuration.

How a claim is kept honest: every root-cause hypothesis must cite evidence IDs that exist in the evidence the
telemetry adapters returned; anything else is discarded. Evidence is limited to the 15 minutes before the incident
opened, and a fault whose service kept serving requests without the error recurring is shown as **"Cleared:"**
(confidence capped at 0.4), never as a current root cause. Recovery actions come from a fixed catalog, are only
*proposed* by the agent, and run only after an approval by an approver. Every decision and blocked attempt is audited.

## Quick start

Requirements: Docker with Compose v2. (Tested with Docker Desktop 29.9 / Compose 5.7 on Windows.)

```sh
cp .env.example .env
# edit .env: set POSTGRES_PASSWORD and GRAFANA_ADMIN_PASSWORD (letters and digits), and replace the
# placeholder tokens in OPSPILOT_AUTH_USERS with random ones, one per user:
python -c "import secrets; print(secrets.token_urlsafe(32))"
docker compose up -d --build
docker compose ps           # wait until services show (healthy); the first start takes a minute or two
```

Open <http://localhost:8080> and sign in with one of the tokens from `OPSPILOT_AUTH_USERS`.

| Service | URL (localhost only) | Notes |
|---|---|---|
| Frontend | <http://localhost:8080> | `/api/*` is proxied to the backend |
| Backend API | <http://localhost:8000> (docs at `/docs`) | migrations run automatically on start |
| Grafana | <http://localhost:3000> | user `admin`, password `GRAFANA_ADMIN_PASSWORD`; anonymous access off |
| Simulator gateway / orders / payments | `:8001` / `:8002` / `:8003` | `/checkout` (gateway); `/faults`, `/actions`, `/recovery-mode` need `OPSPILOT_SIM_CONTROL_TOKEN` |
| Prometheus / Loki / Tempo | `:9090` / `:3100` / `:3200` | query APIs |
| OTLP receiver | `:4318` | simulator and OpsPilot send telemetry here |

PostgreSQL is not published on the host.

Stop with `docker compose stop` (keeps containers) or `docker compose down` (removes containers). Either way data
stays in the named volumes `pgdata`, `lokidata`, `tempodata`, `promdata` and `grafanadata`. **`docker compose down -v`
deletes all data.** Start again with `docker compose up -d`. Containers use `restart: unless-stopped`.

**Changing `POSTGRES_PASSWORD` later does not change the database's password** (PostgreSQL applies it only when it
first creates the data directory), and the backend will then fail to log in and restart-loop. Either keep the
old value, delete the volume (`down -v`, loses data), or rotate it in place:
`docker compose exec postgres psql -U opspilot -d opspilot -c "ALTER USER opspilot PASSWORD 'new-value'"`.

### Configuration

All settings are environment variables (`.env` is read by Compose; see `.env.example`).

| Variable | Default | Purpose |
|---|---|---|
| `POSTGRES_PASSWORD` | none (required) | database password |
| `GRAFANA_ADMIN_PASSWORD` | none (required) | Grafana admin password |
| `OPSPILOT_AUTH_USERS` | none (required) | JSON list of `{name, role, token}`; see Security notes |
| `OPSPILOT_LLM_PROVIDER` | `stub` | `stub` (deterministic, offline) or `anthropic` |
| `OPSPILOT_LLM_MODEL` | `claude-sonnet-5-5` | model used by the `anthropic` provider |
| `OPSPILOT_ANTHROPIC_API_KEY` | empty | only for the `anthropic` provider; held as a secret, never logged or returned |
| `OPSPILOT_LLM_TIMEOUT_S` / `_MAX_ATTEMPTS` | `60` / `3` | per-attempt timeout; bounded HTTP attempts per model call (backoff, `Retry-After` honoured, capped) |
| `OPSPILOT_LLM_MAX_OUTPUT_TOKENS` / `_MAX_INPUT_CHARS` | `2000` / `60000` | output token cap; evidence beyond the input budget is not sent and is reported as a gap |
| `OPSPILOT_SIM_CONTROL_TOKEN` | none (required by Compose) | bearer token for the simulators' control endpoints; the executor presents it. Unset = control disabled, recovery actions fail closed |
| `OPSPILOT_RATE_LIMIT_PER_MIN` / `_POLL_PER_MIN` | `30` / `120` | per-user budgets for consequential operations / verification polls (429 + `Retry-After` over budget) |
| `OPSPILOT_OTLP_ENDPOINT` | set by Compose | where OpsPilot sends its own telemetry; unset disables it |
| `OPSPILOT_INVESTIGATION_EXECUTION` | `inline` (Compose: `worker`) | `inline`: the request runs its own investigation; `worker`: the `worker` service runs it |
| `OPSPILOT_INVESTIGATION_WAIT_S` | `30` | worker mode: how long a POST waits for the result before answering 202 |
| `OPSPILOT_INVESTIGATION_LEASE_S` / `_MAX_ATTEMPTS` / `_RETRY_BACKOFF_S` | `120` / `3` / `5` | lease before a silent run is presumed dead; attempts per run; retry delay (doubles) |
| `OPSPILOT_WORKER_POLL_S` / `OPSPILOT_ACTION_STALE_S` | `2` / `300` | worker poll interval; age after which an `executing` action is marked interrupted |
| `OPSPILOT_VERIFY_BASELINE_S` / `_POLL_INTERVAL_S` / `_DEADLINE_S` | `300` / `10` / `120` | post-action verification: pre-action baseline window; seconds between attempts; seconds until it must conclude |
| `OPSPILOT_VERIFY_MIN_REQUESTS` / `_ERROR_RATE_MAX` / `_REQUIRED_HEALTHY_POLLS` | `3` / `0.0` / `2` | requests needed before a service counts as measured; highest error rate still "healthy"; consecutive healthy attempts needed |
| `OPSPILOT_VERIFY_STALE_AFTER_S` / `_WINDOW_S` / `_MAX_ATTEMPTS` | `60` / `30` / `50` | newest request older than this is stale; longest look-back of one attempt; attempt cap |

### Durable investigation runs

The `investigation` table is the work queue (no in-memory background tasks). `POST /incidents/{id}/investigations`
inserts a `pending` run; a worker claims it with a compare-and-set update (`running`, `claimed_by`, a lease),
renews the lease from a heartbeat thread while the workflow runs, and writes the result in a transaction that first
re-checks it still owns the run, so a worker that was presumed dead cannot overwrite its replacement.

- **Idempotency:** send `Idempotency-Key: <1-128 chars of A-Za-z0-9._:->`. Repeating a key for the same incident returns
  the original run (200, header `Idempotent-Replay: true`) instead of starting another.
- **One unfinished run per incident**, enforced by a partial unique index. A second POST while one is pending or
  running answers **409** naming it (in `inline` mode a *pending* run, e.g. a retry, is picked up by the request).
- **Responses:** 201 finished run; **202** still pending/running (worker mode, poll `GET /incidents/{id}/investigations`);
  200 replay; 409 conflict. `?wait_s=` (0-60) overrides the wait in worker mode. Default `inline` mode keeps the old
  behaviour: the POST returns the finished investigation.
- **Retries:** an LLM error or workflow crash requeues the run with exponential backoff until `MAX_ATTEMPTS`, then marks
  it `failed` (audit events `investigation.retry_scheduled`, `investigation.failed`).
- **Recovery:** a `running` run whose lease expired is requeued, or failed ("Abandoned") once attempts are used up
  (`investigation.requeued` / `investigation.abandoned`). It runs on every worker tick, on every POST for that
  incident, so a dead run never blocks it forever.
- **Stuck actions:** a recovery action left `executing` by a crash is closed as `failed` with "interrupted ... outcome
  unknown" and an `action.interrupted` audit entry. It is never re-run automatically, because it may have taken effect.
- **Worker:** `python -m app.worker` (the `worker` Compose service). Scale it with `--scale worker=N`.

The `anthropic` provider is implemented and unit-tested against a mocked HTTP transport, but **has never been run
against the live API**. The default `stub` provider is what the demo, the tests and the evaluation results use.

## Dashboards (Grafana)

Provisioned automatically (folder "General"): **Service metrics** (request rate, 5xx ratio, status codes, mean
and p95 latency, dependency errors, incident-tagged errors), **Logs and traces** (log volume by level, error
and incident-tagged logs, error traces; log lines link to their trace in Tempo and spans link back to their
logs), and **Backend (self-observability)** (OpsPilot's own requests, investigation outcomes and durations,
telemetry-backend query health, recovery events, denied requests, its logs and traces).

Notes: counters that first appear already counted (a new status code or incident id) are missed by
`increase()`/`rate()` for that first sample, so "(range)" panels slightly undercount brand-new series. The two
OpsPilot-backend count panels (investigations, recovery events) therefore show raw "since backend start" totals,
because `increase()` showed 0 for them in a real-browser check.
OpsPilot's own HTTP spans come from FastAPI's built-in tracing, which also traces `/health` checks.

## Demo walkthrough

Needs `curl` and a POSIX-style shell (Git Bash works on Windows). In PowerShell use `curl.exe` and
`Invoke-RestMethod`.

1. **Healthy path:** `curl -s -X POST localhost:8001/checkout -H 'Content-Type: application/json' -d '{"order_id":"o-1"}'`
2. **Inject a fault** (database failure in `payments`) and send traffic; each request now fails with HTTP 502:
   ```sh
   curl -s -X POST localhost:8003/faults -H 'Content-Type: application/json' \
        -H "Authorization: Bearer $OPSPILOT_SIM_CONTROL_TOKEN" -d '{"kind":"db_failure","incident_id":"demo-1"}'
   for i in 1 2 3 4 5; do curl -s -o /dev/null -w '%{http_code}\n' -X POST localhost:8001/checkout \
        -H 'Content-Type: application/json' -d '{"order_id":"o-'$i'"}'; done
   ```
   Other faults: `timeout` (needs `"target":"payments"`, inject on `orders`), `redis_outage` (on `orders`),
   `config_error`. List active faults with `GET /faults` on a service (same `Authorization` header).
3. **Wait about 30 seconds** for telemetry to reach Loki, Tempo and Prometheus. Investigating too early gives
   "insufficient evidence"; run it again.
4. **In the UI**, sign in with an `operator` or `approver` token, create an incident on service `gateway`, and
   **Run investigation**. Expect "Database unreachable from payments" with its confidence and the supporting
   logs, metrics and traces.
5. **Generate recovery proposals**: *Failover database* on `payments`, risk **high**, with its evidence.
6. **Approve** it with an `approver` token (a comment is required for high-risk actions), then **Execute action**
   and confirm. With a `viewer` or `operator` token the controls are absent, and the API answers 403 anyway.
7. **Confirm recovery:** repeat step 1; it returns 200. The audit history shows who did what.
8. **See the cleared-fault behavior:** send a few more healthy requests, wait about 30 seconds, then **Re-run
   investigation**. The database failure now appears as "Cleared: ..." below the reporting threshold and the
   outcome is "insufficient evidence", because the service served requests since the errors stopped. If no traffic
   flows after recovery, a fault is still presumed active.
9. **Look in Grafana** (<http://localhost:3000>) at the spike in 5xx and the incident-tagged logs and traces.

To show a double fault, inject on two services (for example `config_error` on `gateway` plus `db_failure` on
`payments`): only the gateway fault is visible, and the investigation says services behind it may be masked.
Roll the gateway fault back, send traffic and investigate again to find the payments fault.

Before a public demo: use fresh random tokens and passwords (never show `.env` on screen), start from a clean
dashboard, and state up front that the agent is a deterministic stub running against a simulator.

## Testing

Unit and API tests need no infrastructure. Python 3.11 and Node 22+ are required.

Shortcut: `pip install -r requirements-dev.lock` (pinned versions, also used by CI) and `npm ci` in `frontend/`, then
`make check` runs lint, typecheck, all tests and the frontend build. GitHub Actions (`.github/workflows/ci.yml`) runs the
same checks plus the Postgres migration test on every push and pull request; it has not yet run on GitHub because
nothing has been pushed.

```sh
# backend (SQLite in memory; the Postgres migration test is skipped unless a database URL is given)
cd backend && python -m venv .venv && . .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install fastapi uvicorn sqlalchemy alembic "psycopg[binary]" pydantic-settings httpx langgraph pytest \
            opentelemetry-sdk opentelemetry-exporter-otlp-proto-http
python -m pytest

# simulator tests, incl. the agent against injected faults and the evaluation harness (same environment)
cd simulator && python -m pytest

# frontend
cd frontend && npm ci && npm test && npm run build
```

### Test counts

Measured 2026-12-05 (stub LLM, no live stack). Static counts and runner totals are different numbers and both are listed:

| Suite | Static count | Runner total | Notes |
|---|---|---|---|
| Backend (`backend`) | 249 `def test_` | 328 passed, 2 skipped (330 collected) | parametrized tests expand; the Postgres migration test is skipped unless a disposable database URL is given |
| Simulator, no stack (`simulator`) | 64 `def test_` | 90 passed, 3 skipped, 1 failed (94 collected) | the failure is `test_otlp_exporters_construct_without_connecting`: `ModuleNotFoundError: opentelemetry.exporter` in this local environment (package not installed), not a code defect; live-stack tests skip without the stack |
| Simulator, live stack (`OPSPILOT_TEST_STACK=1`) | n/a | 55 passed, 0 skipped | from 2026-11-25, not re-run |
| Frontend (`frontend`, `npm test`) | 63 `it(`/`test(` plus 2 `.each` blocks | 67 passed (5 files) | |

Earlier versions of this table listed 246 backend and 64 simulator tests from a session record; 64 was the static count, not a runner total.

| In-process evaluation | 15 scenarios, 14 exact; the masked scenario is the one miss |
| Live evaluation, 1 trial | 15 scenarios, 14 exact; the masked scenario is the one miss |

Optional infrastructure-backed tests:

- **Live telemetry stack** (simulator -> collector -> Prometheus/Loki/Tempo -> adapters): `docker compose up -d`,
  then `cd simulator && OPSPILOT_TEST_STACK=1 python -m pytest`. These write telemetry under the service names
  `gateway`, `orders`, `payments`.
- **Postgres migrations:** set `OPSPILOT_TEST_DATABASE_URL` to a **disposable** database (the test drops and
  recreates the schema; never point it at the compose database), e.g.
  `docker run -d --rm -p 127.0.0.1:55432:5432 -e POSTGRES_USER=opspilot -e POSTGRES_PASSWORD=testonly -e POSTGRES_DB=opspilot postgres:16-alpine`
  then `OPSPILOT_TEST_DATABASE_URL=postgresql+psycopg://opspilot:testonly@127.0.0.1:55432/opspilot python -m pytest`
  (use `127.0.0.1`, not `localhost`, on Windows).

Frontend development with hot reload: `cd frontend && npm run dev` (Vite proxies `/api` to `localhost:8000`).

## Evaluation: root-cause accuracy

`evaluation/` injects known faults into the simulator, runs the investigation agent, and scores the root
causes it reports against the faults that were injected. The expected answer comes only from the scenario
table (`evaluation/scenarios.py`: 15 scenarios covering every fault type, single and double faults, a double fault
where the first fault is rolled back before investigating, an incident reported at a different service, a healthy
system, and a fault that produces no telemetry).

> **All evaluation results below come from the deterministic stub LLM, not a live language model.** The stub's
> rules were written against the simulator's own log messages, so these numbers measure the pipeline (telemetry
> -> evidence -> citation -> persistence) and not how well a model reasons. The `anthropic` provider has never
> been run live.

```sh
# from the repository root, in the backend environment
python -m evaluation.run_eval --mode inprocess --out evaluation/results/inprocess.json   # deterministic, seconds
python -m evaluation.run_eval --mode live --settle 35 --out evaluation/results/live.json # against `docker compose up`
python -m evaluation.run_eval --llm anthropic ...   # real model; needs a key; NOT run by the authors
```

Method: a hypothesis counts as a reported root cause at confidence >= 0.6; a scenario is correct only if the set
of reported `(category, service)` pairs equals the injected set exactly. Live mode waits a fixed settle time and
investigates **once** per scenario (it never retries until the answer looks right). Metrics: exact-match accuracy,
micro precision/recall/F1, top-1 hit rate, false-alarm rate on no-fault scenarios, citation validity (every cited
evidence id was produced by an adapter), and mean confidence when right vs wrong. One scenario is *masked*: with
a config error in the gateway, requests never reach `payments`, so its database fault emits nothing and cannot be
found. It stays in the suite and is reported both in and out of the headline number.

### Results (deterministic stub LLM, measured on this machine)

"Live" means run against the Docker stack (real Loki, Tempo and Prometheus), still with the stub LLM. The first two
columns use the current code; the third predates scenario scoping, cleared-fault detection and the 15th scenario.

| Metric | In-process (15 runs) | Live, 1 trial (15 runs) | Live, 3 trials (42 runs, earlier code) |
|---|---|---|---|
| Runs | 15 | 15 | 42 |
| Exact-match accuracy (all) | 0.9333 | 0.9333 | 0.9286 |
| Exact-match accuracy (excluding the masked scenario) | 1.0 | 1.0 | 1.0 |
| Precision | 1.0 | 1.0 | 1.0 |
| Recall | 0.9375 | 0.9375 | 0.9333 |
| F1 | 0.9677 | 0.9677 | 0.9655 |
| False positives / false negatives | 0 / 1 | 0 / 1 | 0 / 3 |
| Top-1 hit rate (fault scenarios) | 1.0 | 1.0 | 1.0 |
| False-alarm rate (no-fault scenarios) | 0.0 | 0.0 | 0.0 |
| Citation validity | 1.0 | 1.0 | 1.0 |
| Mean confidence, correct hypotheses | 0.9167 | 0.8633 | 0.9143 |
| Mean confidence, incorrect hypotheses | 0.4 | 0.4 | n/a |
| Masked scenario discloses the blind spot | 1.0 | 1.0 | not measured |

Reading the confidence rows: the "incorrect" 0.4 comes from faults the agent reported as **cleared** (capped at 0.4,
below the 0.6 reporting threshold), so they are not false alarms. In the earlier 3-trial run no hypothesis was ever
wrong. Confidence separating right from wrong answers is therefore still **untested** on a real model.

### Real-model smoke run (NVIDIA NIM, 2026-12-04)
Two scenarios (`db_failure@payments` and its "reported at orders" variant), 1 trial, in-process telemetry, model
`nvidia/nemotron-3.5-super-vl-120b-a12b` via the OpenAI-compatible `--llm nvidia` provider, 4000 max output tokens, 1 attempt,
30 s timeout. **This is a smoke test, not a benchmark (n=2). Its first attempt scored 0/2 exact (unsaved; the model used categories outside the taxonomy and one call timed out); the saved artifact is the re-run below, 1/2 exact.**
- `db_failure@payments`: completed, 2 valid schema answers, citation validity 1.0, but the model named
  `database_connectivity@payments` and `dependency_failure@orders`, categories outside the fault taxonomy, so it scores as a miss.
- the variant: the model call timed out (30 s, no retry), so no answer.
- Tokens as reported by the provider: 5921 in / 1522 out over 3 calls (2 valid, 1 timeout).
- Stub vs live: the stub is deterministic and scored 14/15 exact on the full suite; the real model, on the only scenario it
  answered, did not map to the taxonomy. A first attempt with a 1000-token cap was truncated because this model spends
  tokens on reasoning; `chat_template_kwargs.enable_thinking=false` is now sent (not confirmed to be honoured by NIM).
- No conclusion about model accuracy can be drawn from this run. The first-attempt figures above are historical; the authoritative artifact is `evaluation/results/nvidia_1trial_2scenarios.json` (the re-run).

**Re-run after listing the taxonomy in the prompt and raising the timeout to 60 s** (same model and settings, 1 trial):
**1/2 exact**, recall 1.0, precision 0.67, citation validity 1.0, model output validity 1.0, 0 timeouts, 0 retries,
tokens 11894 in / 2678 out. Both scenarios now use valid categories. The remaining miss is the correct `db_failure@payments`
plus an extra `dependency_timeout@orders`, which the scorer counts as a false positive. Still n=2, so
this shows the label and timeout failures are fixed, not that the model is accurate. The report file above holds this run.

Raw reports: `evaluation/results/inprocess.json` (current; the earlier 14-scenario run is kept as
`inprocess_14scenarios_before_scoping.json`), `evaluation/results/live_final_1trial.json` (current live run),
`evaluation/results/live.json` (3 trials, settle time 35 s, earlier code),
`evaluation/results/live_1trial_before_cascade_fix.json` (the earlier single live run),
`evaluation/results/live_3trial_before_cap_fix.json` (the previous 3-trial run; `live.json` is a repeat of it
after the hypothesis-cap fix, with identical aggregate metrics),
`evaluation/results/live_timeout_after_fix.json` (a 2-scenario live check after the fix). The 3-trial report was
checked after the run: 42 results, 14 per trial, none missing, duplicated or unknown; accuracy, precision, recall,
F1 and the false-alarm rate were recomputed from the raw per-run fields and match the stored aggregate. (Citation
validity is computed during the run from the evidence the adapters returned; the report keeps only counts of those
ids, so it cannot be recomputed from the file. No hypothesis in the report is missing cited evidence.)

What the misses are, and are not:

- **The only miss is the masked scenario**, in every run reported here (3 of 3 trials in the 3-trial run, and the
  current in-process and live runs) (`multi: config@gateway + db@payments`): the gateway
  rejects every request, so `payments` is never called and its database fault emits nothing. Only the observable
  half is reported, as designed, and the report now says services behind the gateway may be masked. In the
  3-trial run, all 39 other live runs were exact matches.
- **The cascading-timeout false positive from the first live run is gone:** `timeout orders->payments` is now
  exact in all 3 trials (the stub reports only the deepest timing-out dependency; see Known limitations).
- **No false positives and no false alarms** occurred in the 42 live runs (including 6 no-fault runs). Because no
  hypothesis was ever wrong, "mean confidence when wrong" is n/a and **whether confidence separates right from
  wrong is untested**.
- **The 3 trials are not independent samples.** The stub is deterministic, so identical answers across trials
  show that ingestion, queries and the pipeline are repeatable, not that the agent has low variance. A real LLM
  would need many more trials.
- Before scenario scoping was added, every live run, even the no-fault ones, saw some evidence: cumulative metric series from earlier scenarios stay
  visible (see Known limitations). It never produced a hypothesis here, because hypotheses need a log line.

## Incident-scoped evidence

Everything that becomes evidence passes `app/agent/scope.py` first. Adapters answer "service X, window A..B"; they
cannot say which incident a record belongs to, so the pipeline does:

- **Window**: a record counts only if `start <= timestamp <= end` (inclusive); a trace counts if any span starts inside.
  Naive timestamps are malformed (never guessed).
- **Incident tag**: an incident may carry `telemetry_ref` (the `incident.id` its telemetry is tagged with; optional in
  `POST /incidents`). With a `telemetry_ref`, or when records carry the incident's own id, scoping is *strict*: logs,
  spans and metric series tagged for another incident are excluded, a trace that ran into another incident's fault is
  excluded whole (with the logs written while handling it), and another incident's spans inside a shared trace are
  left out. Without either, nothing can be proven foreign: tagged records are kept and the mix is reported as a gap.
- **Hygiene**: exact duplicates collapse, malformed records are dropped, conflicting readings are reported.
- **Truncation**: logs are read page by page (5 x 200), distinct messages per service are capped at 25 keeping the most
  severe and frequent, error traces at 5, and the model input by characters (error traces and severe logs first).
  Every cut is reported.
- **Provenance**: each evidence item has `data.provenance` (backend, query, window, services, trace ids, record count,
  first/last timestamp, `scope` = incident | untagged | foreign | mixed). `GET .../investigations` also returns
  `gaps`: every exclusion, truncation, missing service and conflict, shown in the incident page next to the evidence.

## Post-action verification

"Executed" only means the sandbox accepted the action. After an approved action runs, OpsPilot checks, independently
of the executor's answer, whether the services actually recovered (`app/recovery/verification.py`):

1. **Baseline**: before the executor runs, per-service request/error counts of the `OPSPILOT_VERIFY_BASELINE_S`
   before it are captured from the same incident-scoped telemetry (`Scope`: incident tag, window, duplicates).
   If telemetry is down the baseline is recorded as unavailable; the approved action is never blocked by it.
2. **Attempts**: every `..._POLL_INTERVAL_S` an attempt measures the requests since the action finished (or since the
   previous attempt, at most `..._WINDOW_S` back) per involved service. Verdict per attempt: `healthy`, `failing`,
   `degraded` (problem logs), `no_data` (too few requests or telemetry unavailable), `stale` (newest request older
   than `..._STALE_AFTER_S`), `conflicting` (the scope found contradictory records), or `mixed`/`insufficient`.
3. **Outcome** (set once, at `..._REQUIRED_HEALTHY_POLLS` consecutive healthy attempts, or at the deadline):
   `recovered`; `partially_recovered` (some services recovered, or the target's error rate fell by at least half but
   is still above the limit); `unresolved` (still failing, or it recovered and then regressed); `inconclusive`
   (missing, stale, conflicting or too little telemetry). Missing, delayed, stale or conflicting telemetry can never
   produce `recovered`.
4. **Next step**, only for an unresolved/partial/inconclusive result: a *proposed* follow-up action (the next one in
   the catalog, if not already tried and the target is still failing), otherwise advice to reinvestigate, escalate or
   re-check. It needs the normal human approval; nothing is approved or executed automatically.
5. **Audit**: `verification.started` (with the baseline), one `verification.attempt` per check (verdict, per-service
   counts, failed trace ids, timestamp) and exactly one `verification.completed` (outcome, reason, next step), all in
   the incident's audit trail.

Attempts are scheduled in the database (`action_verification.next_poll_at`, claimed by compare-and-set), so a crash
or a second caller never duplicates an attempt. They are driven by the `worker` service every tick and, so that inline
mode works without one, by the incident page (`POST /proposals/{id}/verification/poll`, operator role, only runs an
attempt if one is due). `GET` proposals return `verification` (status, outcome, reason, baseline, attempts, next step).

`python -m evaluation.verification_eval` runs six scenarios (effective recovery, ineffective action, regression,
delayed recovery, missing telemetry, timeout) against the in-process simulator, whose recovery can be made ineffective
or late (`PUT /recovery-mode`). It reports outcome accuracy, false recoveries (must be 0), next-step rate, consequential
actions run by the system (must be 0) and audit completeness, all computed from the recorded runs.

## LLM contract

`app/agent/contract.py` is the provider-independent contract: strict Pydantic response models (bounded lists, string
lengths, confidence 0..1, no type coercion), a typed `LLMError` (`kind`, `retryable`), and the untrusted-input
sanitizer. `StubLLM` is a deterministic rule-based **test double**; `app/agent/anthropic.py` is the Anthropic provider
(forced tool use for structured output, validated again on receipt). Bad credentials and rejected requests are not
retried by the run queue; timeouts, rate limits, overload and invalid output are. Logs, traces, metrics and the
incident text are sent only under `untrusted_*` keys, stripped of control/bidi characters and length-bounded;
instruction-like text is flagged to the reader as a gap. The real defence is structural: a hypothesis with no real
evidence id is discarded and a single citation is capped, whatever the model says. All of this is tested offline
(`backend/tests/test_llm_contract.py`, mock transport). **The Anthropic provider has never been run against the live
API**, so nothing here says how well a real model diagnoses incidents. `evaluation/run_eval.py --llm anthropic`
reports output validity, retries, timeouts, token use and failed runs from recorded counters only.

### Live NVIDIA NIM evaluation, 5 scenarios (2026-12-05)

Command: `python -m evaluation.run_eval --mode inprocess --llm nvidia --trials 1 --only "db_failure@payments|redis_outage@orders|timeout orders->payments|config_error@gateway|multi: redis@orders + db@payments" --out docs/evals/nvidia_nim_5scenarios.json`
(`--only` accepts exact names joined by `|`). Model `nvidia/nemotron-3.5-super-vl-120b-a12b`, in-process telemetry (not the live observability stack), 1 trial. Report: `docs/evals/nvidia_nim_5scenarios.json` (no key or headers). This is **separate from, and not comparable to,** the 0.9333 figure above, which is the deterministic stub over 15 scenarios.

| Metric | Live NIM, 5 scenarios | Stub, 15 scenarios |
|---|---|---|
| Exact-match accuracy | 0.4 (2 of 5) | 0.9333 |
| Precision / recall / F1 | 0.5 / 0.6667 / 0.5714 | 1.0 / 0.9375 / 0.9677 |
| True / false positives, false negatives | 4 / 4 / 2 | n/a |
| Top-1 hit rate on fault scenarios | 0.8 | n/a |
| Model output (schema) validity | 1.0 (10 of 10 calls valid) | n/a |
| Citation validity | 1.0 | 1.0 |
| Retries / timeouts / rate limits | 0 / 0 / 0 | n/a |
| Mean investigation time | 9.914 s (5 to 17 s per scenario) | n/a |
| Tokens in / out | 24237 / 5552 | n/a |
| Mean confidence, correct / incorrect | 0.85 / 0.575 | n/a |

Misses: `db_failure@payments` (correct cause plus an extra `dependency_timeout@orders`), `timeout orders->payments` (reported
`config_error@orders` and `dependency_timeout@orders`, not `dependency_timeout@payments`), and the multi-fault scenario (found
`db_failure@payments`, missed `redis_outage@orders`, added `dependency_timeout@orders`). The model always returned schema-valid,
cited answers; its weakness here is false positives and one missed fault. n=5 with 1 trial is a small sample: no claim about
the model's general accuracy. Cost was not recorded by the harness.

## Known limitations

- **Scoping is only as good as the tags.** Telemetry that carries no incident tag (for example aggregate request
  counters) cannot be attributed to an incident: it is kept, labelled `untagged`, and may belong to another one.
  Without a `telemetry_ref` the pipeline cannot isolate incidents at all; it reports the mixture instead.
  Delayed telemetry is detected only as "nothing arrived in the window"; ingestion time is not observable.

- **Every reported result uses the deterministic stub LLM.** No live-model run exists, so nothing here shows how a
  real model would reason, cite or calibrate its confidence.
- Authentication is bearer tokens over plain HTTP: no TLS, rotation, lockout or SSO (see Security notes). Rate limits
  are per process. Record protection is enforced by the application and database triggers, not by an external
  append-only store. No multi-tenancy. None of this has had an external security review or penetration test.
- The simulator is the only execution target; recovery actions are simulator control calls. "Executed" means the
  simulator accepted the action; whether the service recovered is decided separately by post-action verification
  (above), which is only as good as the telemetry and tags it reads. Verification needs real traffic: with none, the
  outcome is `inconclusive`, never `recovered`. Thresholds are defaults, not tuned against real services, and the
  evaluation scenarios use a simulator, so they say nothing about real recovery dynamics. Telemetry timestamps come
  from the producers' clocks (no skew correction), and each attempt judges only requests since the previous one.
- The stub's rules were written against the simulator's own log messages, so the evaluation measures the pipeline
  (telemetry -> evidence -> citation -> persistence), not how well a language model reasons.
- Live evaluation scenarios share one stack, so each investigation reads telemetry through a wrapper that shows it
  only data tagged with that scenario's own incident id (`ScenarioScopedSource`). That isolates scenarios from each
  other (a live no-fault run now sees no evidence), at the price of hiding untagged background traffic from the
  agent. It was verified with a live 1-trial run; the 3-trial run in the results table predates it.
- A fault counts as cleared only if its service handled a later request without the error recurring. With no later
  traffic, silence is indistinguishable from "stopped being observed", so the fault is still reported as active.
  Intermittent faults can be misread as cleared. Cleared hypotheses stay visible, capped below the root-cause
  threshold and marked "Cleared:".
- Investigation evidence is limited to the 15 minutes before the incident was opened, and triage metrics to the
  services involved. Logs and traces are not linked to the incident by id (the incident record has no telemetry
  tag), so unrelated errors from those services inside the window can still appear.
- Error traces are capped at 5 per lookup, so older traces from other faults in the window can crowd out a live
  fault's own traces. The fault is still found but its confidence can drop (0.95 to 0.7 in one live check).
- Relayed statuses ("X returned HTTP 502") are ignored when deciding whether a fault stopped, because they keep
  recurring while any other fault is active. That rule matches the simulator's log wording.
- Redis is not part of the Docker stack (the simulated Redis outage is a fault the simulator injects).
- A fault hidden behind a service that rejects every request (`multi: config@gateway + db@payments`) is still
  not found, because it emits no telemetry. The report now says so (a "masked" gap) instead of staying silent;
  once the first fault is rolled back, the second is found (`sequential: config@gateway rolled back ...`).
- Cascading timeouts: the stub reports only the deepest dependency that is itself timing out. This relies on the
  intermediate service logging its own "timeout calling X" line, and the rule was written for the simulator's
  wording; it says nothing about how a real language model handles cascades.
- Investigation runs are durable (database queue, leases, retries, recovery; see above), but there is no progress
  streaming: the UI polls every 2 seconds while a run is unfinished. A lease is a timeout, not proof of death: a
  worker that stalls longer than the lease loses its run and its late result is discarded. The queue is a
  polling table, not a message broker (fine for this scale). Lease/retry timing was tested with injected clocks and a
  real second process, not under sustained load.
- The investigation examines at most 20 candidate hypotheses and 25 follow-up lookups (limits on what an LLM can
  trigger). Candidates beyond the limit are reported in the investigation's gaps, never dropped silently.
- Telemetry retention: Prometheus keeps 7 days; Loki and Tempo have no retention limit configured.
- Browser checks: the web UI (incident flow, proposals, approval and execution, audit history) and all three Grafana
  dashboards were checked in a real browser during development. After the final changes, only the incident
  dashboard and an incident page were re-checked in the browser. The viewer role, Grafana datasources and Tempo
  access were re-checked through the API only, and mobile layout was not re-checked. Grafana's Tempo health check
  returns 404 (the plugin does not implement it) although Tempo answers queries.
- The Postgres migration test is skipped unless a disposable database URL is supplied.
