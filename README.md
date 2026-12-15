# Chiron

Chiron is a health-monitoring system for astronauts living on a space station. Each astronaut's device
streams vital signs once per second; Chiron forecasts where those vitals are heading with a machine-learning
model, scores them with a deterministic clinical early-warning score (NEWS2), triages every reading into
**Rangos normales / Vigilancia / Atención inmediata**, stores it, and shows the whole crew live on a dashboard.

It is a hybrid design: **ML predicts, deterministic code decides when to trust it.** If the model is missing,
warming up or unsure, Chiron keeps working on NEWS2 alone ("safe mode").

> Status: **MVP** (task T001). Runs locally with Docker Compose; CI/CD workflows are written but have not yet
> run on GitHub.

---

## 1. Quick start

Needs Docker + Compose v2 (or Podman + podman-compose) and free ports **8080** and **8001**.

```bash
docker compose up -d --build     # builds frontend, backend, vitals_ml
docker compose ps                # wait until all three are "healthy" (~30 s)
curl http://localhost:8001/ready # {"status":"ok","mode":"ml",...,"model_version":"gru_v1"}
```

| What | Where |
|---|---|
| Crew dashboard | http://localhost:8080/ (add `?mode=mock` for an offline demo) |
| Device stream (one JSON reading per message) | `ws://localhost:8001/ws/vitals` |
| REST API | `http://localhost:8001/api/v1/...` (also through :8080) |
| Stop / wipe data | `docker compose down` / `docker compose down -v` |

No `.env` file is needed: every setting has a default. The variables are listed in
[docs/RUNBOOK.md §3](docs/RUNBOOK.md).

---

## 2. Architecture at a glance

```
 astronaut device ──ws──▶ backend (FastAPI, :8001) ──ws──▶ vitals_ml (GRU forecaster, :8002, internal)
                          │  NEWS2 + triage gate
                          │  SQLite (volume chiron-data)
 browser ──http/ws──▶ frontend (nginx, :8080) ──proxy──▶ backend  (/api, /health, /ready, /ws/dashboard)
```

| Service | Tech | Image (GHCR) |
|---|---|---|
| `frontend` | static HTML/JS/CSS on unprivileged nginx, same-origin reverse proxy | `chiron-frontend` |
| `backend` | Python 3.13, FastAPI, uvicorn (1 worker), SQLite | `chiron` |
| `vitals_ml` | Python 3.12, PyTorch CPU, GRU model `gru_v1` | `chiron-ml` |

Full design: [docs/architecture/ARCHITECTURE.md](docs/architecture/ARCHITECTURE.md).

---

## 3. Features in the MVP

**Ingest**
- Websocket `/ws/vitals`: one reading per message, exactly one reply (ack or typed error) per message.
- Vitals: `hr` (bpm), `spo2` (%), `sbp` (mmHg), `resp` (breaths/min), `temp` (°C). Strict validation,
  16 KB message limit, IDs restricted to `[A-Za-z0-9_-]{1,64}`.

**Prediction (vitals_ml)**
- GRU forecaster over a 300 s window, predicting the next 120 s with a p10–p90 band.
- Delta vs. the astronaut's baseline, danger score, zones `normal / watch / alert` with persistence and
  hysteresis, confidence from the band width.
- Warm-up: no predictions for the first ~300 readings per astronaut.
- Internal-only service, optional shared token (`ML_TOKEN`), versioned message contract
  ([vitals_ml/CONTRACT.md](vitals_ml/CONTRACT.md)).

**Deterministic safety net and triage**
- NEWS2 (RCP scale 1) computed on every reading.
- Triage gate: the ML result is used only when it is a real prediction and the model recommends itself;
  the final level is then `max(ML level, NEWS2 level)`. Otherwise NEWS2 decides.
- **Safe mode**: if the ML service is down or slow (2 s timeout), the backend keeps triaging with NEWS2 and
  reconnects in the background. `/ready` reports `mode: ml | safe`.

**Storage and API**
- SQLite with numbered migrations; each reading and its triage are written in one transaction; data
  survives restarts (named volume `chiron-data`).
- REST: `GET /api/v1/crew`, `GET /api/v1/crew/{id}/latest`, `GET /api/v1/crew/{id}/history?limit=1..1000`,
  `PUT /api/v1/crew/{id}/baseline`. Uniform error body `{"error":{"code","message","details"}}`.
- Probes: `GET /health` (liveness), `GET /ready` (DB + ML mode).
- Full-context JSON (prediction + triage) is built for every reading and handed to the contextual-model
  interface (currently a no-op stub).

**Dashboard**
- Live crew view over `/ws/dashboard` (snapshot on connect, then live updates), per-astronaut vitals,
  triage level in green / amber / red, data source (ML or NEWS2).
- Slow clients are disconnected instead of slowing the pipeline.

**Operations**
- Three non-root images with health checks; compose starts them in order (`vitals_ml` → `backend` →
  `frontend`) only when each is healthy.
- Structured JSON logs; the ML token is never logged.
- CI (GitHub Actions): lint + tests for backend and ML, then builds and checks all three images.
- CD: after CI passes on `main`, publishes the three images to GHCR as `sha-<commit>` and `latest`.
- End-to-end stack test `scripts/verify_stack.sh`: clean build, start, 330 real readings, ML prediction,
  dashboard through :8080, error paths, ML outage → safe mode → recovery, restart persistence, log scan.

---

## 4. Future features

| Feature | Notes |
|---|---|
| **Contextual model** (port 8003) | Second ML stage that reads the full-context JSON and classifies each alert as real emergency, false positive or error. Interface and stub already exist (TASK-002 proposed). |
| **Authentication** on port 8001 | Ingest, REST and dashboard are currently open (accepted MVP risk). |
| **Infrastructure as code / deployment** | CD only publishes images today (TASK-003 proposed). |
| Data retention and per-astronaut limits | No retention policy or growth cap yet. |
| Clinical review | NEWS2 cut-offs and Spanish level texts are defaults flagged `TODO(clinical review)`. |
| ML session reset lifecycle | Client method exists, not wired to any workflow. |
| Hardening | Content-Security-Policy on the frontend, pinned ML base image, image scanning/SBOM, CI build cache. |
| `.env.example` | Blocked by a project permission rule; the RUNBOOK table is the reference meanwhile. |

---

## 5. Documentation for the MVP

Read in this order:

| # | Document | What it gives you |
|---|---|---|
| 1 | [CLAUDE.md](CLAUDE.md) | Project rules, glossary (window, horizon, baseline, delta, zones, NEWS2, safe mode…), agent workflow |
| 2 | [docs/architecture/ARCHITECTURE.md](docs/architecture/ARCHITECTURE.md) | System design: infrastructure, ML pipeline, backend, frontend |
| 3 | [docs/conventions/CONVENTIONS.md](docs/conventions/CONVENTIONS.md) | Language, API style, deployment, tasks/progress, triage levels |
| 4 | [docs/api/websockets.md](docs/api/websockets.md) | Ingest, dashboard and backend↔ML message contracts, field by field |
| 5 | [docs/api/openapi.yaml](docs/api/openapi.yaml) | REST API contract (open in any OpenAPI viewer) |
| 6 | [vitals_ml/CONTRACT.md](vitals_ml/CONTRACT.md), [vitals_ml/README.md](vitals_ml/README.md), [vitals_ml/RESULTS.md](vitals_ml/RESULTS.md) | ML service protocol, model, evaluation results |
| 7 | [docs/RUNBOOK.md](docs/RUNBOOK.md) | Build, run, configure, test, reset, troubleshoot |
| 8 | [tasks/T001 CREATE BACKEND.md](tasks/T001%20CREATE%20BACKEND.md) + [progress/T001 CREATE BACKEND.md](progress/T001%20CREATE%20BACKEND.md) | What the MVP had to deliver, and every decision taken while building it |
| 9 | [docs/IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md) | How T001 was split into increments, and what was deferred |

---

## 6. Development workflow: spec-anchored SDD

Chiron is built with **Spec-Driven Development (SDD)**, now in its **spec-anchored** form:

- **Specs stay alive after the code exists.** Architecture, conventions, contracts (`docs/api/`,
  `vitals_ml/CONTRACT.md`) and tasks are not throw-away inputs; they are maintained for the life of the
  feature and describe what the system *does*.
- **Every change starts at the spec.** A new feature or behaviour change first updates (or adds) the spec
  and a task in `tasks/`, then the code.
- **Spec and code move together.** A pull request that changes behaviour must update the matching spec in
  the same PR. Drift between them is a defect: the reviewer flags it, and it is fixed in either the spec or
  the code — whichever is wrong — before merge.
- **Decisions are recorded.** Anything agreed while implementing goes to `progress/<task>.md` and, if it
  changes the design, back into the spec.

Agents (`.claude/agents/`): **developer** writes code, **tester** writes tests, **reviewer** checks code
against the specs, **qa** runs the tests and triages findings. A task is done when its acceptance criteria
have passing tests, lint and all tests pass, message formats match the contracts field by field, and the
reviewer approved and a person merged.

---

## 7. Verify

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt -r requirements-dev.txt
PYTHON=.venv/bin/python bash harness/verify.sh --fast   # import smoke, ruff, pytest, compose config
PYTHON=.venv/bin/python bash harness/verify.sh --full   # + builds and checks the 3 images
bash scripts/verify_stack.sh                             # full end-to-end stack test (deletes chiron-data)
```

ML package tests: see [vitals_ml/README.md](vitals_ml/README.md) (Python 3.12 + CPU torch).

## 8. Images (GHCR)

CD publishes `ghcr.io/the-next-silicon-generation/{chiron,chiron-ml,chiron-frontend}` from `main`.
To run a published build: `docker login ghcr.io`, `export IMAGE_TAG=sha-<full commit sha>`,
`docker compose pull && docker compose up -d`. Do not `docker compose push` by hand: it would overwrite
the images published by CD.

## 9. Repository layout

```
app/              backend (routers, services: news2/triage/pipeline, adapters: ML + contextual, repository)
vitals_ml/        predictive model service (GRU, weights in models/gru_v1.pt)
frontend/         dashboard (index.html) + nginx image
docs/             architecture, conventions, API contracts, runbook
tasks/ progress/  task specs and their decision logs
tests/            backend tests (pytest)
scripts/          stack verification (verify_stack.sh, smoke_ws.py)
harness/          verify.sh (same checks as CI)
.github/workflows CI and CD
```
