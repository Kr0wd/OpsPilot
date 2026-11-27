# OpsPilot

AI-assisted incident investigation for microservices. An agent reads logs, metrics and traces, proposes
evidence-backed root causes with confidence scores, and suggests recovery actions that a human with the
right role must approve before anything runs.

> **Demo software.** It is authenticated (bearer tokens, three roles) but served over plain HTTP and bound to
> `127.0.0.1` only. Read the security notes before changing that.
>
> **The investigation agent runs on a deterministic stub LLM, not a live language model.** All demo behavior, tests
> and evaluation results come from the stub. The `anthropic` provider exists but has never been run live. The only
> execution target is the bundled simulator. See [Known limitations](#known-limitations).

## Security notes

- **Authentication and roles.** Every API endpoint except `/health*` needs `Authorization: Bearer <token>`.
  Users and tokens come from `OPSPILOT_AUTH_USERS` (see `.env.example`). With no users configured, the API
  rejects everything (fail closed). Tokens must be at least 20 characters and cannot be the `change-me`
  placeholder; the backend refuses to start otherwise.

  | Role | Can do |
  |---|---|
  | `viewer` | read incidents, investigations, evidence, proposals, audit history |
  | `operator` | + create incidents, run investigations, generate proposals |
  | `approver` | + approve, reject and **execute** recovery actions |

- **Identity comes from the token.** The audit log records the authenticated user's name. A client-supplied
  "actor" in a request body is ignored (there is a test for this). High-risk actions also need a comment.
- Tokens are compared in constant time, are never returned by the API, and are kept in the browser's
  `sessionStorage` (gone when the tab closes). Denied requests (401/403) are counted in a metric and logged.
- **Not production security.** There is no TLS, no token expiry or rotation, no rate limiting or lockout, no
  per-user revocation short of editing the environment and restarting, and no SSO. Put a TLS-terminating
  gateway in front before exposing it anywhere.
- The simulator's `POST /faults` and `POST /actions` are unauthenticated by design (they inject and clear
  faults). Anyone on the host can call them on `127.0.0.1:8001-8003`, bypassing the API's approval flow.
- **Every published port is bound to `127.0.0.1`.** Do not change that to `0.0.0.0`.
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
| Simulator gateway / orders / payments | `:8001` / `:8002` / `:8003` | `/checkout` (gateway), `/faults`, `/actions` |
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
| `OPSPILOT_ANTHROPIC_API_KEY` | empty | only for the `anthropic` provider |
| `OPSPILOT_OTLP_ENDPOINT` | set by Compose | where OpsPilot sends its own telemetry; unset disables it |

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
        -d '{"kind":"db_failure","incident_id":"demo-1"}'
   for i in 1 2 3 4 5; do curl -s -o /dev/null -w '%{http_code}\n' -X POST localhost:8001/checkout \
        -H 'Content-Type: application/json' -d '{"order_id":"o-'$i'"}'; done
   ```
   Other faults: `timeout` (needs `"target":"payments"`, inject on `orders`), `redis_outage` (on `orders`),
   `config_error`. List active faults with `GET /faults` on a service.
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

Last verified on 2026-11-25 (stub LLM; Docker stack running for the live items):

| Suite | Result |
|---|---|
| Backend (`backend`) | 146 passed, 1 skipped (the Postgres migration test needs a disposable database URL) |
| Simulator, no stack (`simulator`) | 52 passed, 3 skipped (the live-stack tests) |
| Simulator, live stack (`OPSPILOT_TEST_STACK=1`) | 55 passed, 0 skipped |
| Frontend (`frontend`, `npm test`) | 58 passed (run before the last backend-only change; no frontend files changed since) |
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

## Known limitations

- **Every reported result uses the deterministic stub LLM.** No live-model run exists, so nothing here shows how a
  real model would reason, cite or calibrate its confidence.
- Authentication is bearer tokens over plain HTTP: no TLS, expiry, rotation, lockout or SSO (see Security notes).
  The simulator's control endpoints are unauthenticated. No multi-tenancy.
- The simulator is the only execution target; recovery actions are simulator control calls, and "executed" means
  the simulator accepted the action, not that the service was independently verified healthy.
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
- Investigations run inline in the HTTP request (no queue or progress streaming).
- The investigation examines at most 20 candidate hypotheses and 25 follow-up lookups (limits on what an LLM can
  trigger). Candidates beyond the limit are reported in the investigation's gaps, never dropped silently.
- Telemetry retention: Prometheus keeps 7 days; Loki and Tempo have no retention limit configured.
- Browser checks: the web UI (incident flow, proposals, approval and execution, audit history) and all three Grafana
  dashboards were checked in a real browser during development. After the final changes, only the incident
  dashboard and an incident page were re-checked in the browser. The viewer role, Grafana datasources and Tempo
  access were re-checked through the API only, and mobile layout was not re-checked. Grafana's Tempo health check
  returns 404 (the plugin does not implement it) although Tempo answers queries.
- The Postgres migration test is skipped unless a disposable database URL is supplied.
