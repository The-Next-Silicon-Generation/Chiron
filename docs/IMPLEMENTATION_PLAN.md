# T001 — Implementation plan (backend implementation)

TASK §5 Phase 0 / §6 deliverable (D32). This is the plan as executed; the full log of every design round,
review, test run, human decision (H1–H8) and orchestrator decision (D1–D36) is
`progress/T001 CREATE BACKEND.md`. Progress and decisions live in that file instead of `docs/PROGRESS.md` /
`docs/DECISIONS.md` (D2). How to run and verify: `docs/RUNBOOK.md`.

## 1. Agents and loop

| Agent (`.claude/agents/`) | Role in T001 |
|---|---|
| orchestrator | plans, delegates, routes findings, records decisions; writes no product code |
| developer | design (stopped for human approval, H8), then implements `app/`, `frontend/`, `vitals_ml/` import, Docker/compose, CI/CD, scripts, docs |
| reviewer | Pre-Schema review of the design and Pre-Handoff review of every increment → AUTHORIZED / REJECTED |
| tester | writes tests under `tests/` only (incl. the fake ML server) |
| qa | runs `harness/verify.sh` (+ ruff, ML package tests, stack checks) → READY / NOT READY |

Per increment: developer IMPLEMENT → reviewer Pre-Handoff (fix loop if REJECTED) → tester writes tests →
qa VERIFY (fix loop if NOT READY) → orchestrator CLOSE. Max 5 iterations per item (TASK §4); no item needed
more than one fix loop.

## 2. Design work items → increments (D13)

| # | Work item (design round 2, §D) | Increment | Main files |
|---|---|---|---|
| 1 | Import the predictive model package (H1, H5: sources + `gru_v1.pt` + `zone_thresholds.json`, sha256-identical) | I1 | `vitals_ml/**` |
| 2 | Contracts first (TASK §3.4): REST + websockets, error model, ML adapter interface | I1 | `docs/api/openapi.yaml`, `docs/api/websockets.md` |
| 3 | Skeleton: config, JSON logging, error handling, schemas, `/health`, `/ready` | I1 | `app/{config,logging_setup,errors,schemas,main}.py`, `app/routers/health.py` |
| 4 | Persistence: SQLite, numbered migrations, repository | I1 | `app/repository/{db,repo}.py`, `app/repository/migrations/001_init.sql` |
| 5 | Triage: NEWS2, ML confidence gate, level mapping, frontend mapper (pure functions) | I2 | `app/services/{news2,triage,frontend_mapper}.py` |
| 6 | ML adapter (CONTRACT v1 websocket client) + contextual stub | I2 | `app/adapters/{ml_client,contextual}.py` |
| 7 | Pipeline + routers: ingest ws, dashboard ws, crew REST, PUT baseline, broadcaster | I3 | `app/services/{pipeline,broadcaster}.py`, `app/routers/{ingest,dashboard,crew}.py` |
| 8 | Frontend wiring (real backend, same-origin ws, glossary vitals) + nginx proxy image | I4 | `frontend/index.html`, `frontend/{Dockerfile,nginx.conf.template,.dockerignore}` |
| 9 | Docker: backend multi-stage non-root image, compose (3 services, healthchecks, volume) | I4 | `Dockerfile`, `docker-compose.yaml`, `.dockerignore`, `.gitignore` |
| 10 | CI/CD + `harness/verify.sh` (`--fast/--full/--stack`), `ml_worker/` removal | I4 | `.github/workflows/{ci,cd}.yml`, `harness/verify.sh`, skills |
| 11 | Stack verification + runbook (TASK §7) | I5 | `scripts/verify_stack.sh`, `scripts/smoke_ws.py`, `docs/RUNBOOK.md` |
| D32/D33 | This plan; CD `GIT_SHA` build-arg for the ML image; `?mode=` hasOwnProperty guard | I5 | `docs/IMPLEMENTATION_PLAN.md`, `cd.yml`, `frontend/index.html` |
| T | Tests per increment (reviewer R2): I1 config/db/repo/schemas/contracts; I2 news2/triage/mapper/ml_client/contextual + `tests/fake_ml.py`; I3 ingest/dashboard/crew/pipeline; I4 infra + frontend static | I1–I4 | `tests/**` |

## 3. Dependency order and parallelism

```
Phase 0 discovery ─► human decisions H1–H4 ─► design r1 ─► Pre-Schema REJECTED ─► H5–H8 ─► design r2 ─► AUTHORIZED
I1 (1 import · 2 contracts · 3 skeleton · 4 repository)      contracts frozen before any parallel work
  └► I2 (5 triage · 6 ML adapter)                            needs schemas, config, repo (baselines)
       └► I3 (7 pipeline + routers)                          needs triage, ML client, repo
            └► I4 (8 frontend · 9 Docker/compose · 10 CI/CD/verify.sh)   needs the full backend
                 └► I5 (11 verify_stack + RUNBOOK · D32 · D33)           needs the running stack
```

Ran in parallel (independent files, same increment):
- I1: developer fix round (D14 httpx2, migration CHECK, db cancellation) ‖ tester writing I1 tests.
- I2: developer review fixes (logging, cancellation, handshake baseline queue) ‖ tester writing I2 tests; then reviewer re-check ‖ qa.
- I3: developer R1–R3 fixes ‖ tester writing I3 tests.
- I4: tester infra/frontend static tests after the reviewer AUTHORIZED.
- Within I2: items 5 and 6 are independent (pure services vs adapter); within I4: items 8, 9, 10 were built together because compose, CI and verify.sh reference the same image set and `ml_worker/` had to be removed in one step (reviewer, design r2).

## 4. ARCHITECTURE.md backend components → work items

| ARCH §BACKEND component | Implemented by | Items | Status |
|---|---|---|---|
| Messenger API ("communicate the interested parts"): astronaut stream in, REST for the crew/medical record, health | `routers/ingest.py` (`WS /ws/vitals`), `routers/crew.py`, `routers/health.py`, `errors.py`, `schemas.py`; contract `docs/api/*` | 2, 3, 7 | done |
| Stream the data to the ML predictive model ("via API") | `adapters/ml_client.py` (persistent websocket, CONTRACT v1, D6), `vitals_ml/` service | 1, 6 | done |
| Receive the model alerts and classify them on a triage | `services/triage.py` (confidence gate, level = max(ML, NEWS2)), `services/news2.py` (safe-mode safety net) | 5 | done (clinical review TODO, H7) |
| Full-context JSON → contextual model | `services/triage.py` full-context v1 (D20), `adapters/contextual.py` `NoopContextual` | 5, 6, 7 | **stub only — deferred** (see §5) |
| SQL database for the medical record | `repository/` SQLite on volume `chiron-data` (H3), atomic reading + triage event (D25); stored baselines are re-sent to the predictive model on every ML (re)connect (`adapters/ml_client.py`, `set_baseline`) | 4, 6, 7 | done |
| Transform for the frontend and push | `services/frontend_mapper.py`, `services/broadcaster.py`, `routers/dashboard.py` (`WS /ws/dashboard`), `frontend/index.html` + nginx proxy | 5, 7, 8 | done |
| Packaging and runtime (ARCH §INFRASTRUCTURE) | 3 images + compose + CI/CD + verify scripts (separate frontend container, H4) | 9, 10, 11 | done |

## 5. Deferred items (with reasons)

| Item | Reason | Where logged |
|---|---|---|
| Contextual ML model (port 8003) | out of scope (TASK §2); interface + no-op stub only | D4 |
| Authentication on 8001 (REST, ingest, dashboard) | no spec; H6 publishes everything on 8001 without auth | D3, H6, risk T000 F39 |
| Per-astronaut memory / DB growth limits, readings retention | no spec; tied to the auth risk | D8 Q10, I3 note 7 |
| ML `reset` lifecycle | not needed in T001 (`MLClient.reset()` exists) | design r2 A.5 |
| Clinical review of NEWS2 level cutoffs and Spanish texts | needs a clinician | H7 |
| `.env.example` | creation blocked by a human-approved permission rule; proposed content handed to the human | D30 |
| Frontend CSP header; pin ML base image (`python:3.12-slim` → patch tag) | reviewer recommendations, non-blocking | D33 |
| Doc drift (ARCH ports/vitals/single container/SQL port, CLAUDE.md paths, README, `qa.md`) | doc-owner / human-owned files | progress log, D11, D34 |
| `git rm` of the placeholder `tests/test_backend.py`, `tests/test_ml_service.py` | tester cannot delete files | D29, D31 |
