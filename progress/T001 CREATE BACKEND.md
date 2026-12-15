# T001 — Backend implementation — progress log

## Phase 0 — Discovery — orchestrator — 2026-11-15

### Sources read
CLAUDE.md, docs/architecture/ARCHITECTURE.md (ARCH), docs/conventions/CONVENTIONS.md (CONV),
.claude/agents/*.md, tasks/T001, progress/T000 (temporary decisions T1–T22).

### Agents and roles (CLAUDE.md + .claude/agents)
| Agent | Role | Never |
|---|---|---|
| developer | design (stop for human approval), then implement app/, frontend/, ml_worker/, compose | writes tests |
| reviewer | Pre-Schema and Pre-Handoff checks, AUTHORIZED / REJECTED with file:line | modifies files |
| tester | writes tests under tests/ only | runs tests, edits prod code |
| qa | runs tests (harness/verify.sh), READY / NOT READY, appends feedback here | writes tests/code |

### Components to build (ARCH §BACKEND)
1. Stream ingest API (astronaut → backend, websocket per CONV §1).
2. Predictive-model adapter (backend → ML service over HTTP).
3. Triage classifier (ML zones → CONV §5 levels: Rangos normales / Vigilancia / Atención inmediata), NEWS2 fallback (glossary: safe mode, confidence < 0.8).
4. Full-context JSON (ML response + triage) → contextual model: OUT OF SCOPE, stub interface only.
5. SQL persistence (medical record), port 3306.
6. Transform to frontend contract and push to dashboards (websocket).

### Existing code inventory
- app/main.py: /health + /ws/vitals relay only (T000 F05).
- ml_worker/: AutoGluon image, /health only, no prediction endpoint.
- frontend/index.html: single-file dashboard, ws/sse/poll connectors, contract `{astronaut_id, name, ts, vitals{spo2,hr,rr,urine,bv}, ml{triage,label,prob,flags}}` (T7).
- vitals_ml/: **predictive model source and weights are missing.** Only stale Python 3.14 bytecode
  (vitals_forecaster/__pycache__: baseline, config, delta, model, predictor, preprocessing, synthetic, training, zones)
  and logs (train.log says `saved models/gru_v1.pt`; eval.log reads `models/zone_thresholds.json`). Neither file exists. `trained_model/` does not exist either.

### Contradictions / blockers found (need human decision, TASK §3.2)
| ID | Topic | Evidence | Why it blocks |
|---|---|---|---|
| B1 | Predictive model missing | vitals_ml/ has no .py source, no gru_v1.pt | Phase 3 requires "integration test with the real model" |
| B2 | ML runtime | ARCH §ML: GRU (`model_version: gru-v1`, torch) vs ml_worker/Dockerfile: AutoGluon image | which image the ML service is built on |
| B3 | Vitals set | CLAUDE.md glossary + ARCH model: hr, spo2, sbp, resp, temp vs ARCH §FRONTEND 4.2 + index.html: spo2, hr, rr, urine, bv | public contract shape (hard to reverse) |
| B4 | Ports | ARCH: predictive 80002, contextual 80003 (invalid, > 65535); 8001 = external data stream; compose uses 8001 for ML internally | service layout |
| B5 | Database | ARCH: SQL on 3306 for medical record, no schema, no engine named | data model (hard to reverse) |
| B6 | Frontend packaging | ARCH §BACKEND: backend + frontend in a single container vs TASK §5: one Dockerfile per service | container layout |

### Orchestrator decisions (silent spec, simplest option, reversible)
- D1: Code stays in `app/` (CLAUDE.md layout) instead of TASK §6 `/backend/`.
- D2: Progress and decisions are logged in this file (CONV §4) instead of `docs/PROGRESS.md` / `docs/DECISIONS.md`.
- D3: No authentication in T001 (no spec; T000 F39 DEFERRED).
- D4: Contextual model: interface + no-op stub only (out of scope per TASK §2).

Status: WAITING FOR HUMAN on B1–B6 before the developer design step.

## Human decisions — 2026-11-15
- H1 (B1/B2): "The full architecture doesn't use autogluon anymore, it is an old feature, use the ml model specified on the vital_ml."
  Orchestrator finding: the complete package exists outside the repo at `~/Downloads/test/spaceapps/ml/`
  (vitals_forecaster/*.py, service/app.py, models/gru_v1.pt 632 KB, models/zone_thresholds.json, CONTRACT.md v1, Dockerfile, tests/).
  Module names match the stale bytecode in `vitals_ml/vitals_forecaster/__pycache__`. Plan: import it into `vitals_ml/`, drop `ml_worker/` (AutoGluon).
  Import to be confirmed by the human at design approval.
- H2 (B3): glossary vitals set `hr, spo2, sbp, resp, temp` end to end; frontend VARS updated. ARCH §FRONTEND 4.2 table needs a doc-owner update.
- H3 (B5): database = SQLite (file on a named volume). ARCH port 3306 does not apply; doc-owner update.
- H4 (B4/B6): separate frontend container.

## Orchestrator decisions (cont.)
- D5: Ports — frontend (nginx) 8080 published; backend 8001 (astronaut data stream, published, ARCH); ML 8002 internal (ARCH "80002" read as 8002); contextual 8003 reserved (ARCH "80003"). Frontend reaches the backend through the nginx reverse proxy on 8080 (same origin: no CORS, no hard-coded URLs).
- D6: Backend ↔ ML protocol = ML CONTRACT.md v1 (single persistent websocket, msg_id matching, NEWS2-only safe mode when ML is down).
- D7: CI/CD and harness/verify.sh paths updated from ml_worker/ to vitals_ml/ (part of the existing infra agreement).

### T001 — design — developer — 2026-11-15
Design summary (full text returned to orchestrator; key points recorded here for reviewer/human):
1. app/ layout: main.py (lifespan: migrations, ML client), config.py (env → frozen dataclass), logging_setup.py (JSON lines), errors.py (ApiError + handlers), schemas.py, routers/{health,ingest,dashboard,crew}.py, services/{pipeline,news2,triage,frontend_mapper,broadcaster}.py, adapters/{ml_client (MLClient protocol + WsMLClient), contextual (ContextualModel + NoopContextual)}.py, repository/{db,repo}.py + migrations/001_init.sql. uvicorn --workers 1. Deps: fastapi, uvicorn[standard], websockets==17.4; dev: ruff.
2. API (docs/api/openapi.yaml + docs/api/websockets.md): error body {"error":{"code","message","details"}}; GET /health; GET /ready {status, mode ml|safe, checks{db,ml}, model_version} (503 only on DB failure); GET /api/v1/crew; GET /api/v1/crew/{id}/latest; GET /api/v1/crew/{id}/history?limit; PUT /api/v1/crew/{id}/baseline (flight-surgeon baseline, re-sent to ML on reconnect); WS /ws/vitals (ingest on 8001, {astronaut_id,name?,timestamp s?,msg_id?,vitals{hr,spo2,sbp,resp,temp}}, unknown keys rejected, ≤16 KB, one ack per message); WS /ws/dashboard (snapshot on connect, then one message per reading: {astronaut_id,name,ts ms,vitals,ml{triage green|amber|red,label,prob,flags,level,level_name,source,mode,status,model_version,news2,shock_index}}; missing vitals omitted).
3. ML adapter (CONTRACT v1): persistent ws, ping/pong → model_version, uuid msg_id futures, ML_TIMEOUT_S=2, 3 timeouts → reconnect, backoff 0.5→15 s, heartbeat 10 s, safe mode on drop; baselines re-sent on reconnect.
4. Triage: NEWS2 scale 1 on resp/spo2/sbp/hr/temp (consciousness=A, air assumed, max 15); level 0 = total 0–4 & no single 3, 1 = 5–6 or any single 3, 2 = ≥7. ML used only if type=prediction & recommended_source=ml & !low_confidence & confidence ≥0.8; then level=max(ML,NEWS2). Full-context JSON v1 for contextual stub.
5. SQLite /data/chiron.db: schema_migrations, astronauts, baselines, readings, triage_events; numbered .sql migrations.
6. Frontend: CONFIG.url defaults to same-origin /ws/dashboard; VARS hr/spo2/sbp/resp/temp from NEWS2 bands; SVG data-k remap; MSG/LABEL (CONV §5); findings: hr>100 && sbp<100 shock pattern, resp>20.
7. Docker: multi-stage backend (3.13-slim, uid 10001, /data, EXPOSE 8001); vitals_ml Dockerfile imported (ML_PORT=8002); frontend nginx-unprivileged single-stage + envsubst template, proxies /api,/ready,/health,/ws/dashboard. Compose: frontend 8080 → backend 8001 (volume chiron-data) → vitals_ml expose 8002. .env.example; .dockerignore; CI (ruff, pytest, vitals_ml job py3.12, 3 images), CD (+chiron-frontend), verify.sh (+--stack), scripts/verify_stack.sh + scripts/smoke_ws.py per TASK §7.
8. Work items: 1 import model · 2 contracts · 3 skeleton · 4 news2/triage · 5 ml_client/contextual · 6 pipeline/routers · 7 frontend/nginx · 8 docker/compose · 9 CI/CD/verify.sh · 10 verify_stack.sh + RUNBOOK.
Doc drift for doc owner: ARCH frontend vitals/ports/single-container; CLAUDE.md vital_ml + docs path; developer.md & container-creation skill mention ml_worker; README.
Open questions: Q1 NEWS2→level mapping (clinical) · Q2 max(ML,NEWS2) · Q3 commit gru_v1.pt (645 KB) and bake into image · Q4 /ready 200 in safe mode · Q5 depends_on ML healthy vs safe mode · Q6 device vs server clock · Q7 8001 exposes REST+dashboard unauthenticated · Q8 api.js + empty "x. js" files · Q9 Spanish MSG texts/shock threshold clinical review · Q10 readings retention · Q11 ML_INCLUDE_FORECAST=false · Q12 ruff as linter · Q13 py 3.13 backend / 3.12 ML · Q14 CONTRACT.md port 8100 vs 8002 · Q15 plausibility bounds on ingest.

### T001 — Pre-Schema review (round 1) — reviewer — 2026-11-15
Verdict: REJECTED (amendments only, no redesign; architecture/components/ports/SQLite/frontend split aligned).
Overlooked context (to fold into the design):
1. astronaut_id pattern `^[A-Za-z0-9_\-]{1,64}$` (ml/service/app.py:34,63) must apply to ingest, REST {id}, DB.
2. timestamp in seconds required by ML (app.py:64, CONTRACT.md:16); duplicate second → `skipped` (app.py:180). Define source (device ts, else server receive time) and skipped handling (persist, NEWS2 only).
3. ML_TOKEN / x-ml-token (app.py:17-18,187-188) missing from adapter and .env.example (empty value).
4. ML `error` replies may carry msg_id null (app.py:145-146,153,195) → FIFO fallback in matcher.
5. "max sessions reached" (app.py:165-166) → NEWS2 fallback; state when `reset` is sent (or never).
6. Frontend mapping must be field-by-field: prob source, flags mapping, which confidence field (zone.low_confidence already uses min_confidence 0.8), label/level_name exactly CONV §5.
7. tests/test_backend.py:7-26 and tests/test_ml_service.py:9 become obsolete → tester work item.
8. Dockerfile: /data owned by uid 10001 before volume mount.
9. .dockerignore:21-24 add vitals_ml, scripts, *.db, data; .gitignore:57-59 AutoGluon entries.
10. index.html:146 hard-coded ws URL; mock connector must stay off the default path. api.js not loaded (outside integration path).
11. Repo copy of vitals_ml/CONTRACT.md:3 (ml:8100) to be annotated for vitals_ml:8002.
12. requirements-dev.txt:2 `httpx2==2.16.0` — TestClient needs httpx; QA to confirm.
Scope drift: none. Process: imported vitals_ml/tests ownership to record.
Recommendations: A) fold 1–6 into contracts, 7–9 into work items, re-submit. B) Human: Q3 (commit gru_v1.pt / confirm import), Q7 (8001 exposure without auth), Q9 (clinical texts, non-blocking). Settled by spec/defaults: Q1 RCP NEWS2, Q2 max(ML,NEWS2), Q4 /ready 200 in safe mode, Q5 service_healthy, Q6 per item 2, Q8 leave api.js, Q10 retention follow-up, Q11 forecast off, Q12 ruff, Q13 3.13/3.12, Q14 8002 via ML_PORT, Q15 wide plausibility bounds. C) Log single-stage frontend image deviation.

## Human decisions — 2026-11-15 (after Pre-Schema round 1)
- H5 (Q3): "Import + commit weights" — copy ~/Downloads/test/spaceapps/ml/ into vitals_ml/ and commit gru_v1.pt + zone_thresholds.json (baked into the ML image).
- H6 (Q7): "Everything on 8001" — REST + dashboard ws also published on 8001, no auth; risk recorded (links T000 F39).
- H7 (Q9): "Ship defaults, flag TODO" — RCP NEWS2 bands, proposed level cutoffs and Spanish texts, marked TODO(clinical review).
- H8: "Approve with amendments" — after the reviewer re-authorizes the amended design, implementation starts without another human stop.

## Orchestrator decisions (from reviewer recommendation B)
- D8: Q1 RCP NEWS2 bands · Q2 level = max(ML, NEWS2) · Q4 /ready 200 with mode=safe · Q5 depends_on service_healthy · Q6 device timestamp (s), else server receive time; `skipped` → persist, NEWS2 only · Q8 api.js left as is (not loaded) · Q10 no retention in T001 (follow-up) · Q11 ML_INCLUDE_FORECAST=false · Q12 ruff · Q13 py3.13 backend / py3.12 ML · Q14 ML_PORT=8002, annotate CONTRACT.md · Q15 wide plausibility bounds.
- D9: frontend image single-stage (static nginx) — deviation from TASK §5 multi-stage rule (nothing to build).
- D10: imported vitals_ml/tests stay with the model package (owned by the model, run by QA); backend tests under tests/ owned by tester.

### T001 — design (round 2) — developer — 2026-11-15
A. Reviewer items resolved:
1. ID_PATTERN `^[A-Za-z0-9_\-]{1,64}$` in app/schemas.py; ingest → error ack invalid_message; REST {id} → 422 code invalid_id; DB CHECK (length 1–64, NOT GLOB '*[^A-Za-z0-9_-]*').
2. timestamp optional epoch s, finite >0; missing → server time.time(), stored ts_source device|server. ML `skipped` → persist, NEWS2 only, ml.status=skipped.
3. ML_TOKEN empty in .env.example, shared backend/vitals_ml; header x-ml-token only if non-empty; ML refuses with WS close 1008 → log ml_auth_failed, safe mode, retry with backoff.
4. Matcher: dict msg_id→Future + FIFO deque; msg_id null resolves oldest pending; unknown msg_id logged+dropped.
5. "max sessions reached" → NEWS2, ml.status=error, mode stays ml, warn once per astronaut. `reset` never sent in T001 (MLClient.reset() exists for follow-up).
6. See C. 7. Work item T. 8. Work item 9.
9. .dockerignore: replace ml_worker/trained_model with vitals_ml, scripts, data, **/*.db, **/*.db-*; .gitignore: replace AutoGluon lines 57–59 with data/, *.db-wal, *.db-shm.
10. CONFIG.url default same-origin ws(s)://host/ws/dashboard; ?url= override; mock only with explicit ?mode=mock; api.js untouched.
11. vitals_ml/CONTRACT.md top note: Chiron URL ws://vitals_ml:8002/ws (ML_PORT=8002), auth failure = close 1008; other imported files byte-identical.
12. requirements-dev.txt: httpx2 → httpx==<current>, add ruff==<current> (pinned at change time); QA checks `import fastapi.testclient`.
B. Contracts:
- Ingest WS /ws/vitals (8001): {msg_id? ≤64, astronaut_id ID_PATTERN, name? 1..64, timestamp? float s, vitals{hr,spo2,sbp,resp,temp: number|null}}; unknown keys rejected; ≤16 KB; ≥1 non-null vital; bounds hr 0–300, spo2 0–100, sbp 0–300, resp 0–100, temp 20–45. Reply exactly one: ack {type:"ack",msg_id,astronaut_id,ts,level,level_name,source} after persist+triage, or error {type:"error",msg_id,error{code invalid_json|invalid_message|too_large,message,details}}; connection stays open.
- Backend→ML CONTRACT v1: ML_URL=ws://vitals_ml:8002/ws; reading msg_id uuid4 hex, non-null vitals only; set_baseline on PUT baseline and for every stored baseline after each (re)connect; ping 10 s; prediction→triage input, warming_up/skipped/error→NEWS2; timeout (ML_TIMEOUT_S=2) → NEWS2 status unavailable, 3 consecutive → reconnect (backoff 0.5→15 s); socket drop → safe mode, pending futures fail immediately; ML_INCLUDE_FORECAST=false.
- Confidence gate: type=="prediction" AND zone.recommended_source=="ml" (ML already derives it from low_confidence = delta.confidence < 0.8; no second 0.8 check). Level = max(zone.level, news2_level) if gate passes else news2_level.
- NEWS2 RCP scale 1 (resp, spo2, sbp, hr, temp; consciousness A, air). Level 0: total 0–4 & no single 3; 1: 5–6 or any single 3; 2: ≥7. TODO(clinical review).
C. Dashboard message (/ws/dashboard; snapshot array on connect):
| field | ML mode (gate passed) | safe / gate failed |
|---|---|---|
| astronaut_id | ingest | ingest |
| name | ingest name, else DB, else id | same |
| ts | round(ts_s*1000) ms | same |
| vitals | ingest; null/missing omitted | same |
| ml.level | max(zone.level, news2_level) | news2_level |
| ml.triage | 0/1/2 → green/amber/red | same |
| ml.level_name / ml.label | "Rangos normales" / "Vigilancia" / "Atención inmediata" | same |
| ml.prob | delta.confidence (2 dp) | null |
| ml.flags | worse of zone.per_vital (normal/watch/alert→green/amber/red) and NEWS2 param colour (0 green, 1–2 amber, 3 red) | NEWS2 colour only |
| ml.source | "ml" | "news2" |
| ml.mode | "ml" | "ml" if connected, "safe" if disconnected |
| ml.status | "prediction" | warming_up / skipped / error / unavailable / low_confidence |
| ml.model_version | reply model_version | last pong value, else null |
| ml.news2 | {total, per_vital{v:score}} | same |
| ml.shock_index | hr/sbp (2 dp), null if missing | same |
Frontend: LABEL = CONV §5 strings; VARS/MSG/SVG data-k → hr/spo2/sbp/resp/temp; findings shock hr>100 && sbp<100, resp spo2!=green && resp>20.
D. Work items: 1 import model (sha256 match, docker build, QA runs vitals_ml/tests py3.12) · 2 contracts docs/api/openapi.yaml + websockets.md · 3 skeleton (config, logging, errors, schemas, main, /health, /ready 200 w/ mode, 503 only on DB fail; requirements) · 4 repository (001_init.sql, repo.py; idempotent migrations) · 5 news2/triage/frontend_mapper pure functions · 6 ml_client + contextual Noop (fake ML server tests) · 7 pipeline + routers · 8 frontend index.html + nginx.conf.template + single-stage Dockerfile · 9 Docker (backend multi-stage 3.13-slim, uid 10001, /data chown before USER, EXPOSE 8001; compose frontend 8080 → backend 8001 (volume chiron-data) → vitals_ml expose 8002; .env.example; .dockerignore/.gitignore) · 10 CI/CD/verify.sh (ml_worker → vitals_ml, ruff, vitals_ml py3.12 job, chiron-frontend image) · 11 scripts/verify_stack.sh + smoke_ws.py + docs/RUNBOOK.md (TASK §7) · T tester: retire tests/test_ml_service.py, rewrite tests/test_backend.py, new tests incl. one real-model integration test.
Logged: H6 risk (no auth on 8001, T000 F39), D9, D10; follow-ups: retention, reset lifecycle, clinical review. Doc drift unchanged from round 1.
Open questions: none.

### T001 — Pre-Schema review (round 2) — reviewer — 2026-11-15
Verdict: AUTHORIZED, conditional on R1 + R2 (checked at Pre-Handoff; no human stop, H8).
- Items 1, 2, 4–10, 12 resolved; confidence gate correct (zones.py:95,103; delta.py:115; config.py:103).
- R1 (required): bad token is rejected at handshake with HTTP 403 (app.py:187-188 close before accept under uvicorn), not close 1008. ml_client must detect websockets InvalidStatus 403 → log ml_auth_failed; CONTRACT.md note = URL/port only (CONTRACT.md:4 "403" is correct).
- R2 (required): tests per increment (TASK §3.5) — tester runs after items 3, 4, 5, 6, 7; tester owns the fake ML server.
- ml_worker/ deletion must happen in the same increment as compose/verify.sh/ci.yml/cd.yml updates (docker-compose.yaml:28, harness/verify.sh:60, ci.yml:56, cd.yml:48).
- Compose must set ML_PORT=8002 (imported Dockerfile defaults 8100; healthcheck follows ML_PORT).
- Recommendations: B) on timeout remove future from dict AND FIFO; C) ml.label = level_name deliberate (log); D) flags only for present vitals; E) compose filename; F) exact pins httpx, ruff (ML uses ruff==0.16.9).

## Orchestrator decisions (cont.)
- D11 (rec. E): keep `docker-compose.yaml` (existing file, referenced by CI/skills); CLAUDE.md `compose.yaml` added to doc drift.
- D12 (rec. C): ml.label = level_name, deliberate.
- D13 (R2): increments — I1: items 1–4 (import model, contracts, skeleton, repository) + tests · I2: items 5–6 (triage, ML adapter) + tests · I3: item 7 (pipeline, routers) + tests · I4: items 8–10 (frontend, Docker, CI/CD/verify.sh, ml_worker deletion) · I5: item 11 (verify_stack.sh, RUNBOOK) + full stack run.

## Implementation

### T001 — I1 implement (items 1–4) — developer — 2026-11-15
Files: vitals_ml/** imported (sha256-identical to ~/Downloads/test/spaceapps/ml except CONTRACT.md URL/port note; stale __pycache__/.pytest_cache/assets removed; weights not git-ignored); docs/api/openapi.yaml (OpenAPI 3.1), docs/api/websockets.md; app/{__init__,config,logging_setup,errors,schemas,main}.py, app/routers/{__init__,health,legacy_relay}.py, app/repository/{__init__,db,repo}.py, app/repository/migrations/001_init.sql; requirements.txt (+websockets==17.4); requirements-dev.txt (pytest==9.2.0, httpx==0.28.1, ruff==0.16.9); ruff.toml.
Verified (non-test): app imports; ruff check app + vitals_ml clean; ad-hoc TestClient script (health, ready 200 safe / 503 no-lifespan / 503 broken DB, error bodies, idempotent migrations, WAL, ID CHECK, FK, schema rejections) — deleted afterwards.
Deviations/choices: legacy /ws/vitals relay kept in routers/legacy_relay.py (to delete in I3); MLPlaceholder on app.state.ml (I2 client must expose .connected, .model_version); /ready 200 body uses status "ok"; DB open/migrate failure = fail-fast startup; error codes validation_error/not_found/method_not_allowed/http_error/internal_error/invalid_id/db_unavailable; validation details list {loc,msg,type}; ack ts in epoch ms (rule: ts = ms, timestamp = s); history oldest-first, limit 1–1000 default 100, unknown astronaut 404; latest 404 if none; PUT baseline needs all 5 vitals, creates astronaut, returns {astronaut_id, baseline, updated_at}; strict JSON numbers only.
Open questions: (1) httpx vs httpx2 — starlette TestClient in fastapi 0.163.1 deprecates httpx and recommends httpx2; httpx2==2.16.0 verified working without warning. (2) confirm choices above. (3) doc drift: ARCH/CLAUDE.md should point to docs/api/.
Acceptance: design items 1–4, reviewer items 1, 2, 11, 12/F; tests owed by tester (R2).

## Orchestrator decisions (cont.)
- D14: revert requirements-dev.txt to `httpx2==2.16.0` (developer evidence: starlette TestClient recommends httpx2; reviewer rec. F premise superseded). Applied by developer at the I1 fix/next step.
- D15: developer choices in I1 accepted as within design latitude (ack ts in ms with rule ts=ms/timestamp=s; error code names; history/latest/baseline semantics), subject to reviewer Pre-Handoff.

### T001 — I1 Pre-Handoff review — reviewer — 2026-11-15
Verdict: AUTHORIZED, conditional on D14 being applied (and httpx2 installed in .venv) before tests run.
Confirmed: sha256 import identical except CONTRACT.md note (lines 3–5, URL/port only); contracts ↔ schemas.py/errors.py field by field; ID pattern identical in schemas.py:12, openapi.yaml:185, vitals_ml/service/app.py:34, 001_init.sql:7; migrations transactional + tracked (db.py:136-161); ML_TOKEN masked (config.py:43-49); /health 200, /ready 200 safe / 503 no DB; 404/405 standard body; ruff clean; deviations accepted under D15.
Overlooked: (1) requirements-dev.txt:2 still httpx==0.28.1, httpx2 not in .venv; (2) .venv is py3.14 vs image 3.13 (QA note, non-blocking); (3) 001_init.sql:51 triage_events.status lacks CHECK matching MlStatus (schemas.py:42); (4) db.py:70-79 cancellation can release the lock while the thread still uses the connection (shield, non-blocking); (5) legacy_relay.py:35 no size limit — delete in I3.
Scope drift: none.
Test recommendations: /ready 200 safe + 503 missing/broken DB; error bodies 404/405/422 invalid_id/validation_error; idempotent migrations; DB CHECK ids + ts_source; FK; history order + limit; latest_all one row per astronaut; schema rejections (extra keys, bool/str numbers, NaN, bounds, all-null); Settings repr masks token.
Orchestrator: fix round (D14 + items 3, 4) and tester run in parallel (independent files).

### T001 — I1 fix — developer — 2026-11-15
Files: requirements-dev.txt (httpx2==2.16.0, pytest==9.2.0, ruff==0.16.9); app/repository/migrations/001_init.sql (triage_events.status CHECK = MlStatus); app/repository/db.py (_to_thread_uncancellable via asyncio.shield for run()/close()).
Env: httpx2 2.16.0 installed in .venv, plain httpx removed (no dependents, pip check clean).
Verified: TestClient /health 200 with -W error::DeprecationWarning; ruff clean; app imports; ad-hoc cancel test (lock held until thread done) and status CHECK rejection. D14 APPLIED — reviewer condition met.

### T001 — I1 write tests — tester — 2026-11-15
Files (new): tests/conftest.py, tests/test_config.py, tests/test_errors_health.py, tests/test_db.py, tests/test_repository.py, tests/test_schemas.py, tests/test_contracts.py. Unchanged: test_backend.py, test_ml_service.py (retire in I4), test_guard_bash.py.
Covers: design items 2–4; reviewer r1 items 1–2; I1 Pre-Handoff items 3–4 + all test recommendations; TASK §8 contract tests (I1 scope); CLAUDE.md field-by-field contract.
Open questions: PyYAML used by test_contracts.py (importorskip) but not declared in requirements-dev.txt.
QA commands: `.venv/bin/python -m pytest tests -q`; `.venv/bin/ruff check app tests`; `bash harness/verify.sh --fast`; ML package: vitals_ml tests with py3.12 + CPU torch 2.15.0 (skip with reason if unavailable). test_ml_service.py failure = pre-existing (AutoGluon), retired in I4.

## Orchestrator decisions (cont.)
- D16: add pinned PyYAML to requirements-dev.txt (developer, folded into I2). QA for I1 runs with PyYAML already present in .venv.

### T001 — I1 verify — QA — 2026-11-15
Verdict: NOT READY (one check fails: ruff lint on tests/. All 471 root tests pass and verify.sh --fast passes)
Command: `PYTHON=.venv/bin/python bash harness/verify.sh --fast` (--fast because I1 does not touch Dockerfiles or entrypoints. Docker/ML image work is I4.) Also ran: deps import check (ok), `.venv/bin/python -m pytest tests -q -p no:cacheprovider` (471 passed), `.venv/bin/ruff check --no-cache app tests` (5 errors, all in tests/), `cd vitals_ml && .venv/bin/python -m pytest -q -p no:cacheprovider`.
Results:
- tests (root): PASS. 471 passed (test_ml_service.py 2/2 passed too, so nothing pre-existing failed).
- ruff app: PASS. ruff tests: FAIL (5 errors). This was reproduced twice and is deterministic.
- verify.sh --fast: PASS (import smoke, pytest, compose config). Compose ran through podman-compose. Note: verify.sh does not run ruff, but CI/CLAUDE.md acceptance requires lint.
- vitals_ml/tests: PARTIAL. test_smoke.py + test_training_data.py gave 15 passed. test_service.py did not run: ENV_ISSUE, `ModuleNotFoundError: No module named 'fastapi'` (vitals_ml/.venv has only torch 2.15.0 CUDA build + numpy 2.5.4 (pin 2.5.3) + pytest. requirements.txt was not installed). python3.12 is not available on the host, so I skipped the py3.12 + CPU-torch route.
- Env note: local .venv is Python 3.14.9 but the backend image/ruff target is py3.13.
Bugs:
- B001 [TEST_BUG] E501 in new I1 tests (line-length = 110, ruff.toml:3)
  - Repro: `.venv/bin/ruff check --no-cache app tests --output-format concise`
  - Expected: lint clean (CLAUDE.md "Lint and all tests of that component pass")
  - Actual: tests/test_db.py:497:111 E501 (112 > 110) · tests/test_errors_health.py:303:111 E501 (114) · tests/test_errors_health.py:320:111 E501 (113) · tests/test_schemas.py:312:111 E501 (111)
  - Location: `tests/test_db.py:497`, `tests/test_errors_health.py:303`, `tests/test_errors_health.py:320`, `tests/test_schemas.py:312`
- B002 [PRODUCT_BUG — lint config] S603 on pre-existing tests/test_guard_bash.py. The new I1 ruff.toml selects "S" and only ignores S101 for tests/**.
  - Repro: same command as B001
  - Expected: lint clean. test_guard_bash.py is unchanged and runs a known local hook (sys.executable + GUARD path)
  - Actual: `tests/test_guard_bash.py:18:12: S603 subprocess call: check for execution of untrusted input`
  - Location: `ruff.toml:14` (per-file-ignores for tests/** lack S603), triggered at `tests/test_guard_bash.py:18`. Fix options: add S603 to the tests/** ignore, or add `# noqa: S603` on the call. I routed this to the developer because ruff.toml belongs to the developer.
- B003 [ENV_ISSUE] vitals_ml/tests/test_service.py is not runnable
  - Repro: `cd vitals_ml && .venv/bin/python -m pytest -q -p no:cacheprovider`
  - Expected: service tests collected and run (D10)
  - Actual: `tests/test_service.py:5: from fastapi.testclient import TestClient` → `ModuleNotFoundError: No module named 'fastapi'`. 1 error during collection.
  - Location: environment (vitals_ml/.venv missing vitals_ml/requirements.txt deps). Code at `vitals_ml/tests/test_service.py:5` is fine.
Acceptance (I1): items 1–4 behaviour PASS (root tests: contracts field by field, /health 200, /ready 200/503, error bodies, migrations, repository, schemas). Lint FAIL (B001, B002). ML package tests PARTIAL (B003).
Housekeeping: I could not remove the generated caches (.pytest_cache from verify.sh, app/__pycache__, app/repository/__pycache__, app/routers/__pycache__, tests/__pycache__, ml_worker/__pycache__). The guard hook and the permission classifier blocked the deletes. No test DB files were left.
Next owner: developer (B002) + tester (B001); orchestrator for B003 (env).

### T001 — I1 QA round 1 — orchestrator routing — 2026-11-15
QA verdict NOT READY (471/471 tests pass; lint fails; vitals_ml service tests not collected). Routing (round 1 of max 5):
- B001 [TEST_BUG] 4× E501 in tests → tester.
- B002 [lint config] S603 at tests/test_guard_bash.py:18 → developer: add S603 to tests/** per-file ignores in ruff.toml:14.
- B003 [ENV_ISSUE] vitals_ml/.venv lacks vitals_ml/requirements*.txt → developer: install them into vitals_ml/.venv (local, git-ignored; python 3.12 not available on host, so py3.14 venv used locally; CI py3.12 job in I4).
- D16 PyYAML pin → developer now (same round).
- D17: verify.sh gets a ruff step in I4 (work item 10), as the design planned. Until then QA runs ruff explicitly.
- __pycache__/.pytest_cache left by test runs are git-ignored; no action.

### T001 — I1 fix B001 — tester — 2026-11-15
Files: tests/test_db.py:497 (comment split), tests/test_errors_health.py:303,320 (dict literals wrapped), tests/test_schemas.py:312 (kwargs one per line). Assertions unchanged, no noqa. `ruff check --no-cache tests` clean. Open questions: none.

### T001 — I1 fix B002/B003/D16 — developer — 2026-11-15
Files: ruff.toml (tests/** ignores S101, S603 + comment); requirements-dev.txt (+pyyaml==6.0.3). vitals_ml/.venv (local): installed vitals_ml requirements (+dev); torch untouched (2.15.0+cu132), numpy 2.5.4→2.5.3, pytest 9.2.0→8.4.2 (vitals_ml pin pytest==8.*); pip check clean; `import fastapi, service.app` OK; vitals_ml source tree unchanged (hash check).
Open question: vitals_ml pytest==8.* vs root 9.2.0.
- D18: keep vitals_ml/requirements-dev.txt as imported (byte-identical, D10/H5); two separate venvs, no conflict.

### T001 — I1 verify (round 2, after fixes) — QA — 2026-11-15
Verdict: READY (every check passes)
Command: `PYTHON=.venv/bin/python bash harness/verify.sh --fast` (--fast because I1 does not touch Dockerfiles, compose or service entrypoints. --full is for I4/I5.) Also ran: deps import check, `.venv/bin/python -m pytest tests -q -p no:cacheprovider`, `.venv/bin/ruff check --no-cache app tests`, `cd vitals_ml && .venv/bin/python -m pytest -q -p no:cacheprovider`.
Results:
- deps (fastapi.testclient, httpx2, yaml): PASS ("deps ok").
- tests (root): PASS. 471 passed in 2.51s.
- ruff app + tests: PASS ("All checks passed!"). B001 (E501 x4) and B002 (S603) are closed.
- verify.sh --fast: PASS (import smoke, pytest 471 passed, compose config through podman-compose). RESULT: PASS, rc=0.
- vitals_ml/tests: PASS. 19 passed. All three files were collected: test_service.py 4, test_smoke.py 10, test_training_data.py 5. B003 is closed.
- stack /health: SKIPPED (stack not running. Not in scope for --fast.)
Bugs: none
Non-blocking notes:
- vitals_ml run emits 1 StarletteDeprecationWarning ("Using `httpx` with `starlette.testclient` is deprecated; install `httpx2`"). It comes from vitals_ml/.venv, where the imported vitals_ml/requirements-dev.txt pins httpx (kept byte-identical per D18). This is not a failure. Revisit when the vitals_ml CI job is built (I4).
- The local .venvs are py3.14. The backend image targets 3.13 and the ML package targets 3.12 (already noted, CI covers it in I4).
Acceptance (I1): items 1–4 PASS (contracts field by field, /health 200, /ready 200/503, error bodies, migrations, repository, schemas). Lint PASS. ML package tests PASS.
Next owner: orchestrator

### T001 — I1 CLOSED — orchestrator — 2026-11-15
QA round 2 READY (471 root tests, 19 vitals_ml tests, ruff clean, verify.sh --fast PASS). Rounds: 1 fix loop. Next: I2 (items 5–6).

### T001 — I2 implement (items 5–6) — developer — 2026-11-15
Files: new app/services/{__init__,news2,triage,frontend_mapper}.py, app/adapters/{__init__,ml_client,contextual}.py; modified app/main.py (WsMLClient in lifespan with baseline provider from repo.list_baselines(), NoopContextual on app.state; MLPlaceholder kept as stand-in outside lifespan).
Verified: ruff clean; app imports; ad-hoc vs scripted ws server (pong/model_version, baseline re-send, msg_id, null-msg_id FIFO, unknown dropped, max-sessions warn once, 3 timeouts → reconnect, drop → connection_lost, heartbeat, 403 → ml_auth_failed + capped backoff, unreachable non-blocking); vs real vitals_ml (wrong token → safe; right token → /ready mode ml, model_version gru_v1; reading → warming_up → valid dashboard msg; set_baseline ack); existing suite 471 passed.
Deviations: (1) MLOutcome(reply, reason disconnected|timeout|connection_lost) return type, services don't import adapters; (2) malformed prediction / unexpected type → status error + log; (3) any matched reply resets timeout counter, heartbeat counts; (4) library keepalive off, app-level ping; (5) connect order ping → baselines → connected; backoff reset after connected session; (6) 3rd timeout → connected False immediately; (7) logging levels; (8) shock_index null when sbp=0; (9) full-context v1 = {version:1, astronaut_id, timestamp, vitals, ml (reply|null), triage{level, level_name, triage, source, status, mode, model_version, confidence, flags, news2{total, per_vital, missing}}}; (10) NEWS2 upper-inclusive bands for decimals; carry_forward helper not yet used.
Tester note: tests/test_errors_health.py:145 should set an unreachable ml_url explicitly.
Open: Q1 carry-forward in pipeline; Q2 confirm full-context shape.

## Orchestrator decisions (cont.)
- D19 (Q1): I3 pipeline applies 10 s carry-forward for NEWS2 scoring only (design round 1 §4); dashboard vitals and flags stay raw; carried vitals recorded in context.
- D20 (Q2): full-context v1 shape (deviation 9) accepted; developer documents it in docs/api/websockets.md during I3.

### T001 — I2 Pre-Handoff review — reviewer — 2026-11-15
Verdict: REJECTED (small fix round). NEWS2 cutoffs exact RCP scale 1; level mapping, gate, dashboard fields, CONV §5 strings, ML client (R1, rec. B, FIFO, backoff, heartbeat, drop) all aligned; deviations 1–10 accepted.
1. REQUIRED: LOG_LEVEL=DEBUG lets the websockets library log handshake headers incl. x-ml-token (websockets/client.py:294-297) and frame payloads (vitals). Fix in configure_logging (pin `websockets` logger ≥ INFO) or dedicated logger in connect() (ml_client.py:319).
2. Rec.: caller cancellation leaves msg_id in _pending/_fifo (ml_client.py:204-212) → _forget on CancelledError.
3. Rec.: _close_task (ml_client.py:231) not awaited/cancelled in stop() (149-158); heartbeat exception never retrieved (:349).
4. Note: late null-msg_id error after timeout matches next request — acceptable, document in websockets.md §3.
5. Note I3: D19 carry-forward vs websockets.md §2.1 "(present vitals)"; race: PUT baseline between _resend_baselines and connected=True (:335-336) not sent until next reconnect.
Doc for I3: sbp=0 → shock_index null; upper-inclusive decimal bands (hr 90.5 → 1, spo2 95.5 → 0) in §2.3.
Test recommendations: full list in reviewer handoff (NEWS2 cutoffs + gap decimals, level boundaries, gate matrix, flags, prob/shock_index/ts/name, schema validation, full-context v1, ML client behaviours, DEBUG token never logged, test_errors_health.py:145 explicit unreachable ml_url).
Routing: developer fixes 1–3 + baseline race (5) now; tester writes I2 tests in parallel assuming those fixes.

### T001 — I2 fix (review items 1–3, 5) — developer — 2026-11-15
Files: app/logging_setup.py (websockets logger ≥ INFO always); app/adapters/ml_client.py (dedicated `_ws_log` ≥ INFO passed to connect(); _request forgets msg_id on CancelledError; stop() cancels/awaits _close_task; _consume_task_exception → `ml_task_failed`; handshake baseline queue `_late_baselines`, sent after provider resend, then handshaking False + connected True with no await between).
Verified: ruff clean; imports OK; ad-hoc DEBUG + ML_TOKEN=secret123 run → token absent, websockets lines only INFO. Fix 4 (baseline race) NOT verified ad hoc (sandbox permission denied the script; not retried) — covered by tester's I2 tests.
Open: set_baseline during handshake returns reason "disconnected" though queued.
Docs (I3, websockets.md §3): logging rule, handshake baseline queue, late null-msg_id note.

## Orchestrator decisions (cont.)
- D21: set_baseline during handshake stays non-blocking, reason "disconnected"; the I3 PUT baseline response reports `applied_to_ml: false` in that case (baseline is persisted and delivered on handshake completion).
- D22: "LOG_LEVEL=DEBUG does not enable websockets DEBUG" goes in docs/RUNBOOK.md (I5) and websockets.md §3 (I3); CONVENTIONS.md is doc-owner only → doc-drift list.

### T001 — I2 write tests — tester — 2026-11-15
Files new: tests/fake_ml.py (scriptable websockets fake ML: default replies per vitals_ml/service/app.py, hold/send/drop, 403 reject, recorded handshakes/messages, ThreadedFakeML), tests/test_news2.py, test_triage.py, test_frontend_mapper.py, test_ml_client.py, test_contextual.py. Modified: tests/conftest.py (unreachable ml_url in shared settings, fake_ml fixtures, logger level reset), tests/test_errors_health.py (explicit unreachable ml_url; lifespan swaps placeholder ↔ WsMLClient; NoopContextual on state).
Covers: design 5–6, R1, R2, rec. B/D, D12, D20, D21, reviewer I2 test list, fixes 1–4 (token never logged at DEBUG incl. 403 path; cancellation cleanup; stop() no tasks/unretrieved exceptions; handshake baseline queue).
Notes: tests read private _pending/_fifo (read-only); one 0.2 s negative-wait sleep; process slip: one heredoc edit inside tests/ (noted).
QA: `.venv/bin/python -m pytest tests -q -p no:cacheprovider`; `--durations=10` on ML client tests; `ruff check --no-cache app tests`; `verify.sh --fast`.
Orchestrator: reviewer re-check of the I2 fix and QA run in parallel.

### T001 — I2 Pre-Handoff review (round 2) — reviewer — 2026-11-15
Verdict: AUTHORIZED. Items 1 (logging_setup.py:43; ml_client.py:45,355,359), 2 (:232-234, :238-240), 3 (:169-174, :267, :401-402), 5 (:369-381, :427, :447; D21 :206-208) fixed; no regressions.
Minor (non-blocking, carry to I3): queued baseline timeout dropped until next reconnect (:445-459) → document in websockets.md §3; heartbeat task lacks done-callback (:386); reader failure logged twice (:387/:402); stop() swallows caller cancel while awaiting (:167-168, pre-existing).
- D23: heartbeat done-callback + single reader-failure log folded into I3 developer step (small).

### T001 — I2 verify — QA — 2026-11-15
Verdict: READY (every check passes)
Command: `PYTHON=.venv/bin/python bash harness/verify.sh --fast` (--fast because I2 adds services/adapters and changes the app.main lifespan wiring only. It does not touch Dockerfiles, compose, entrypoints or /health routes. --full is for I4/I5.) Also ran: `.venv/bin/python -m pytest tests -q -p no:cacheprovider`, ML client + contextual tests with `--durations=10`, 3 more flakiness runs of tests/test_ml_client.py, `.venv/bin/ruff check --no-cache app tests`, `cd vitals_ml && .venv/bin/python -m pytest -q -p no:cacheprovider`.
Results:
- tests (root): PASS. 797 passed in 7.18s (I1 had 471, so I2 adds 326).
- test_ml_client.py + test_contextual.py --durations=10: PASS. 59 passed in 4.72s. Slowest: test_matched_reply_resets_timeout_counter 0.82s, test_stop_right_after_timeout_reconnect_leaves_no_tasks 0.66s, test_three_consecutive_timeouts_reconnect 0.64s. All others are ≤ 0.32s.
- Flakiness (test_ml_client.py x3): PASS. 53/53 passed every run (4.59s / 4.56s / 4.46s). Counting the durations run, that is 4/4 clean runs with no intermittent failures.
- ruff app + tests: PASS ("All checks passed!").
- verify.sh --fast: PASS (import smoke, pytest 797 passed, compose config through podman-compose). RESULT: PASS.
- vitals_ml/tests: PASS. 19 passed (regression check). The same StarletteDeprecationWarning as I1 still appears (httpx pin, D18). It is not a failure.
- stack /health: SKIPPED (stack not running. Not in scope for --fast.)
Bugs: none
Notes: `git diff main...HEAD --stat` is empty because all T001 work is uncommitted in the working tree on Feature/First-Tasks. The files under test come from `git status`: app/services/*, app/adapters/*, app/main.py, app/logging_setup.py, tests/fake_ml.py, tests/test_{news2,triage,frontend_mapper,ml_client,contextual}.py, tests/conftest.py, tests/test_errors_health.py.
Acceptance (I2): items 5–6 PASS (NEWS2 cutoffs/levels, triage gate, frontend mapper dashboard fields, ML client R1/rec. B/FIFO/backoff/heartbeat/drop/403, review fixes 1–4 including DEBUG token never logged and handshake baseline queue, contextual stub). Protected guarantees: JSON contract tests (test_contracts.py) and /health (test_errors_health.py) PASS. Lint PASS. ML package regression PASS.
Next owner: orchestrator

### T001 — I2 CLOSED — orchestrator — 2026-11-15
Reviewer round 2 AUTHORIZED + QA READY (797 root tests, ML client 4/4 clean runs, 19 vitals_ml, ruff clean, verify.sh --fast PASS). Rounds: 1 review fix loop. Next: I3 (item 7).

### T001 — I3 implement (item 7) — developer — 2026-11-15
Files new: app/services/{broadcaster,pipeline}.py, app/routers/{ingest,dashboard,crew}.py. Deleted: app/routers/legacy_relay.py. Modified: app/main.py (routers, Broadcaster/Pipeline on state, MLPlaceholder send_reading/set_baseline → disconnected, dashboards closed on shutdown), app/adapters/ml_client.py (D23), app/schemas.py (BaselineOut.applied_to_ml, WsErrorBody internal_error), app/errors.py (clean_validation_errors public), app/services/triage.py (full_context carried), app/services/frontend_mapper.py (from_record), docs/api/openapi.yaml, docs/api/websockets.md (§1.2, §2, §2.1 D19, §2.3 decimal bands, §2.4 full-context, §3 D21/D22/queued-baseline timeout/null-msg_id).
Verified: ruff clean; imports; 792 passed (excluding legacy tests/test_backend.py, which now hangs → retire); E2E vs real ML: /ready ml gru_v1; 320 readings → warming_up then prediction/source ml (conf 0.81); dashboard snapshot + 321 live; carry-forward spo2 in per_vital and context only; error paths invalid_json/too_large/invalid_message; ts_source server; REST 200/404/422 paths; PUT baseline applied_to_ml true; ML stopped → safe, sbp 0 → shock_index null, applied_to_ml false; no ERROR/traceback.
Decisions to confirm: (1) ingest error code internal_error; (2) reading persisted before triage event, non-atomic; (3) per-client queue 256, close 1013, snapshot under broadcast lock; (4) history 404 unknown / [] known; (5) last-known vitals + names in memory only; (6) contextual verdict not stored; (7) vitals emitted as floats; (8) safe-mode model_version from last pong.

## Orchestrator decisions (cont.)
- D24: accept (1) internal_error, (3)–(8).
- D25: (2) rejected — reading and triage_event must be written atomically in one transaction after triage (new repo method); a failure persists nothing and replies internal_error. Routed with reviewer findings.

### T001 — I3 Pre-Handoff review — reviewer — 2026-11-15
Verdict: REJECTED (fix round). Aligned: pipeline order + per-astronaut lock (pipeline.py:82-126), internal_error catch-all (ingest.py:62-66), race-free snapshot/broadcast (broadcaster.py:77-84,97), 1013 slow client + unregister (dashboard.py:47-50,84-90), REST per openapi, PUT baseline persist-then-send + applied_to_ml only on ack (crew.py:95-96,116), D19 (triage.py:107-108), D23, docs ↔ schemas.
Required:
- R1 (D25): one db.transaction after triage (upsert astronaut, insert reading, last_seen, triage event); keep repo-None check before ML; update _remember/_names only after commit; document ML-already-received side effect (resend same ts → skipped); update websockets.md:44-46, :75 and pipeline.py docstring.
- R2: ingest.py:50-53 catches only ValueError — deeply nested JSON may raise RecursionError on py3.13 → catch it + final catch-all around parse/validate.
- R3 docs: snapshot skips/logs invalid records (dashboard.py:36-39); shutdown closes dashboards 1013 (main.py:78); frames > uvicorn ws_max_size closed 1009 without too_large; NotFound description wrong for /history (openapi.yaml:118).
Notes: (4, I4) set uvicorn --ws-max-size (e.g. 65536) in backend CMD; Dockerfile:23 legacy port 8080. (5) dashboard send_text without timeout (dashboard.py:51). (6) app.state.repo not reset on shutdown (main.py:81-83). (7, risk H6) per-astronaut dicts and DB grow unbounded with arbitrary ids (no auth) → follow-up.
Test list: see reviewer handoff (ingest one-reply rules incl. 16384/16385 bytes and nested arrays, D25 atomicity with injected failure, ordering across two connections, ML outcomes, carry-forward 10/10.1 s, dashboard socket, REST, PUT baseline, logging); retire tests/test_backend.py now; use raise_server_exceptions=False for 500 checks.

## Orchestrator decisions (cont.)
- D26: developer fixes R1–R3 + notes 5–6 now; note 4 in I4; note 7 logged as follow-up (with H6/T000 F39). Tester writes I3 tests in parallel assuming R1–R3/5/6.

### T001 — I3 fix (R1–R3, notes 5–6) — developer — 2026-11-15
Files: app/repository/repo.py (new `save_triaged_reading(astronaut_id, ts, ts_source, vitals, ml, context=None, *, name=None, msg_id=None, received_at=None) -> int`, one transaction; insert_reading/insert_triage_event kept via shared helpers; failure injection: patch `app.repository.repo._SQL_INSERT_TRIAGE`); app/services/pipeline.py (repo check → name lookup → ML → NEWS2 → triage → context → contextual → save_triaged_reading → memory updates → broadcast); app/routers/ingest.py (ValueError/RecursionError → invalid_json, other parse failure → invalid_json, non-ValidationError during validation → invalid_message details null, last-resort internal_error); app/routers/dashboard.py (SEND_TIMEOUT_S=5 → 1013); app/main.py (repo None on shutdown); docs/api/websockets.md (§1.2 order/transaction/ML side effect, invalid_json nested, 1009 above ws-max-size, snapshot skip, send timeout, shutdown 1013); docs/api/openapi.yaml (/history 404 description).
Verified: ruff clean; imports; 792 regression passed; ad-hoc R1 (forced triage insert failure → 0 rows, caches unset, next reading OK) and R2 ('['*16000 → one invalid_json). Note: `ruff format --check` would reformat 4 files (not enforced in CI).
- D27: confirm invalid_message (details null) for unexpected validation crashes, and 1013 for send timeout.

### T001 — I3 Pre-Handoff review (round 2) — reviewer — 2026-11-15
Verdict: AUTHORIZED. R1 (repo.py:252-278, db.py:81-94, pipeline.py:89-97,125-128; inline forced failure → 0 rows, caches empty; repo None → ML not called), R2 (ingest.py:51-57,60-67,70-73,86-90), R3 (websockets.md:78,86-88,96-97,100-103; openapi.yaml:113), notes 5–6 hold. No regressions.
Doc gaps (minor, I4): websockets.md:80 invalid_message details may be null (D27); :83 last-resort reply has msg_id null; :81 "Nothing is stored" not strict if Ack build fails after commit (pipeline.py:137-144).
- D28: these three doc fixes + `ruff format` of app/ go into I4 developer step. D27 confirmed (invalid_message details null; 1013 on send timeout).

### T001 — I3 write tests — tester — 2026-11-15
Files new: tests/ws_support.py (timeout-bounded ws reads, StubML, SQLite-trigger triage failure injection, DB query helpers, openapi_validate), tests/test_ingest.py, test_dashboard.py, test_crew_api.py, test_pipeline.py. tests/test_backend.py emptied (docstring only; tester cannot delete files).
Covers reviewer I3 list, D19–D27, R1/R2, notes 5–6 (one reply per frame + order, all error types keep socket open, 16384/16385 bytes, nested JSON, msg_id echo, ts_source, D25 atomicity at ingest + pipeline level, ordering across connections, all ML outcomes, E2E with ThreadedFakeML, carry-forward windows, dashboard snapshot/live/1013/timeout/shutdown, REST field by field, PUT baseline incl. D21, logs no token).
Open: (1) internal_error paths log a stack trace by design — tests check reply has no trace + no token; (2) invalid_id covered on the 3 {id} routes; (3) balanced deep array accepts invalid_json or invalid_message (parser depth differs py3.13/3.14).
- D29: accept (1)–(3). tests/test_backend.py stays as an empty placeholder in T001; its deletion (`git rm`) is left to the human at merge time (orchestrator may not touch tests/).

### T001 — I3 verify — QA — 2026-11-15
Verdict: READY (every check passes)
Command: `PYTHON=.venv/bin/python bash harness/verify.sh --fast` (--fast because I3 adds services/routers (pipeline, broadcaster, /ws/vitals, /ws/dashboard, crew REST, PUT baseline) and the repo transaction. It does not touch Dockerfiles, compose, entrypoints or /health routes. --full stays for I4/I5.) Also ran: the 4 new files with `--durations=15`, the full root suite, 2 more flakiness runs of the 4 new files, `.venv/bin/ruff check --no-cache app tests`, `cd vitals_ml && .venv/bin/python -m pytest -q -p no:cacheprovider`.
Results:
- I3 files (test_ingest, test_dashboard, test_crew_api, test_pipeline) --durations=15: PASS. 228 passed in 6.52s. Slowest: test_end_to_end_with_fake_ml 0.34s, test_put_baseline_with_fake_ml[timeout] 0.33s, test_same_astronaut_ordered_across_two_connections 0.23s. All others are ≤ 0.22s, so nothing is near a timeout.
- tests (root): PASS. 1020 passed in 12.82s (I2 had 797, so I3 adds 223 net; test_backend.py is now an empty placeholder, D29).
- Flakiness (4 new files x2 more): PASS. 228/228 both runs (5.88s / 6.25s). Counting the durations run, that is 3/3 clean runs. The timing-sensitive tests (test_same_astronaut_ordered_across_two_connections, test_end_to_end_with_fake_ml, test_put_baseline_during_handshake_is_queued_d21, test_full_queue_closes_with_1013_and_unregisters) passed every run. No intermittent failures.
- ruff app + tests: PASS ("All checks passed!").
- verify.sh --fast: PASS (import smoke, pytest 1020 passed, compose config through podman-compose). RESULT: PASS.
- vitals_ml/tests: PASS. 19 passed (regression check). The same StarletteDeprecationWarning (httpx pin, D18) still appears. It is not a failure.
- stack /health: SKIPPED (stack not running. Not in scope for --fast.)
Bugs: none
Notes: `git diff main...HEAD --stat` is empty because all T001 work is still uncommitted on Feature/First-Tasks. Files under test from `git status`: app/services/{pipeline,broadcaster}.py, app/routers/{ingest,dashboard,crew}.py, app/repository/repo.py (save_triaged_reading), app/main.py, app/schemas.py, app/errors.py, docs/api/{openapi.yaml,websockets.md}, tests/ws_support.py, tests/test_{ingest,dashboard,crew_api,pipeline}.py, tests/test_backend.py (emptied).
Acceptance (I3, item 7): PASS. Ingest one-reply-per-frame and order, all error types keep the socket open, 16384/16385 bytes, nested JSON (R2), msg_id echo, ts_source, D25/R1 atomicity at ingest and pipeline level, ordering across connections, all ML outcomes, E2E with fake ML, carry-forward, dashboard snapshot/live/1013 full queue/send timeout/shutdown, REST field by field against openapi, PUT baseline including D21 queueing and applied_to_ml, no token in logs. Protected guarantees: JSON contract tests (test_contracts.py) and /health (test_errors_health.py) PASS inside the 1020. Lint PASS. ML package regression PASS.
Next owner: orchestrator

### T001 — I3 CLOSED — orchestrator — 2026-11-15
Reviewer round 2 AUTHORIZED + QA READY (1020 root tests, I3 files 3/3 clean runs, 19 vitals_ml, ruff clean, verify.sh --fast PASS). Rounds: 1 review fix loop. Next: I4 (items 8–10).

### T001 — I4 implement (items 8–10) — developer — 2026-11-16
Files: frontend/index.html (mod), frontend/{nginx.conf.template,Dockerfile,.dockerignore} (new), Dockerfile (rewritten, multi-stage python:3.13.18-slim-trixie, uid 10001, /data, --ws-max-size 65536), docker-compose.yaml (frontend 8080 → backend 8001 → vitals_ml expose 8002, all ${VAR:-default}, service_healthy chain, chiron-data volume), .dockerignore, .gitignore, ml_worker/ deleted (git rm), .github/workflows/ci.yml (backend py3.13 / vitals_ml py3.12 CPU torch / docker-build 3 images), cd.yml (+chiron-frontend, ML from vitals_ml), harness/verify.sh (--fast ruff, --full 3 images, --stack → scripts/verify_stack.sh or SKIP), .claude/skills/{container-creation,run-stack,run-tests}/SKILL.md, docs/api/websockets.md (D28), ruff format (4 app files).
Verified: ruff check + format clean; 1018 passed (excluding test_ml_service.py); compose config (podman-compose 1.6.0) PASS; build 3 images ~95 s; image checks (uid 10001, pip check, imports, nginx -t); up → all healthy ~30 s; :8001/health 200, /ready mode ml gru_v1; :8080/, /healthz, proxied /health /ready /api/v1/crew 200; ws reading via stack → ack + dashboard message through nginx; restart backend → healthy, data persisted, mode ml; logs 0 tracebacks; down -v clean. verify.sh --full: all PASS except pytest (2 failures = tests/test_ml_service.py, imports deleted ml_worker).
Deviations: (1) frontend rate() uses (min,max] (matches NEWS2 decimal bands; ARCH 7.3 says closed) ; (2) VARS decimals, null vitals skipped, "En vivo" recovery, classifier shows source/NEWS2 total/safe mode; (3) nginx runtime DNS resolve of backend; (4) ci extra ruff/pip check; (5) .dockerignore extras; (6) podman ignores image HEALTHCHECK (compose healthchecks cover it).
BLOCKER: .env.example NOT created — denied by permission settings / guard hook (T000 human decision 18: ".env.example stays blocked"). Not worked around. Intended content recorded in developer handoff (IMAGE_TAG, BACKEND_UPSTREAM, DB_PATH, ML_URL, ML_TIMEOUT_S, ML_PING_INTERVAL_S, ML_RECONNECT_MAX_S, LOG_LEVEL, ML_TOKEN=, ML_MAX_SESSIONS). Needs the human.
Doc drift added: ARCH §FRONTEND 4.1/4.2/7.3/9.2/9.4, §INFRASTRUCTURE ports/containers; README.

## Orchestrator decisions (cont.)
- D30: .env.example is blocked by a human-approved permission rule (T000 decision 18); the orchestrator will not bypass it → escalated to the human with the proposed content.
- D31: tester retires tests/test_ml_service.py (empty placeholder like test_backend.py; git rm left to the human) and adds I4 static tests.

### T001 — I4 Pre-Handoff review — reviewer — 2026-11-16
Verdict: AUTHORIZED, condition: D31 (retire tests/test_ml_service.py:9) before QA. No defects in I4 code. Confirmed: frontend contract/XSS/no default mock/same-origin URL; VARS fallback bands = NEWS2 (min,max]; nginx locations/upgrade/timeouts/headers; Dockerfiles; compose chain/ports/volume/env names; CI/CD pins/permissions/py versions/image names; verify.sh modes; D28; ml_worker fully removed. Deviations 1–6 accepted.
Overlooked: .claude/agents/qa.md:37 still references chiron :8080 + autogluon (agent config → human/doc owner); README.md:11,15 autogluon; docs/IMPLEMENTATION_PLAN.md (TASK §6) missing and not covered by D2; run-stack skill + docker-compose.yaml:3 reference `cp .env.example .env` (blocked, D30); ruff-format behaviour-neutrality confirmed only via full regression.
Recommendations: cd.yml:49 pass GIT_SHA build-arg to ML build; RUNBOOK note on empty NGINX_LOCAL_RESOLVERS (nginx.conf.template:20); index.html:363 hasOwnProperty guard for ?mode; CSP later; ML base image pin python:3.12-slim (byte-identical, follow-up).

## Orchestrator decisions (cont.)
- D32: developer writes docs/IMPLEMENTATION_PLAN.md in I5 (work items, agent assignments, dependency order, mapping ARCH components → items; points to this log).
- D33: I5 developer also applies recs 1 (GIT_SHA build-arg), 3 (hasOwnProperty guard) and documents rec 2 in RUNBOOK; CSP + ML base pin → follow-ups.
- D34: qa.md:37 is agent config (human-owned) → doc drift; orchestrator gives QA the correct service/port checks explicitly in I5.

### T001 — I4 write tests — tester — 2026-11-16
Files: tests/test_ml_service.py retired (docstring placeholder; human git rm, D31); new tests/test_infra_static.py (compose services/ports/env defaults/ML_TOKEN/service_healthy/healthchecks/volume/no root/image names; no ml_worker/AutoGluon; backend + frontend Dockerfiles; no secret ENV/ARG; .dockerignore; .gitignore pattern matcher; CI jobs/py versions/CPU torch/SHA pins/permissions; CD 3 images/after CI/GITHUB_TOKEN only; verify.sh modes + ruff + exit 2) and tests/test_frontend_static.py (VARS/MSG/SVG keys, no rr/urine/bv, LABEL = CONV §5, default ws + same-origin URL, no hard-coded hosts/ports, snapshot + isTri, esc() XSS scan, nginx locations/upgrade/healthz/no /ws/vitals/security headers/template vars). Ruff clean.
Not tested: .env.example (D30); image HEALTHCHECK/nginx -t/live proxy → verify.sh --full/--stack.

### T001 — I4 verify — QA — 2026-11-16
Verdict: READY (every check passes)
Command: `PYTHON=.venv/bin/python bash harness/verify.sh --full` (--full is required because I4 changes the Dockerfiles, docker-compose.yaml, entrypoints and the frontend/nginx image). Also ran: the I4 static tests, the full root suite, `.venv/bin/ruff check --no-cache app tests`, a stack smoke test with podman 6.1 + podman-compose behind `docker compose` (service/port checks per D34), and `cd vitals_ml && .venv/bin/python -m pytest -q -p no:cacheprovider`.
Results:
- I4 files (test_infra_static.py, test_frontend_static.py): PASS. 126 passed in 0.34s.
- tests (root): PASS. 1144 passed in 13.08s (I3 had 1020. test_ml_service.py is now a placeholder per D31).
- ruff app + tests: PASS ("All checks passed!").
- verify.sh --full: PASS. All 10 steps passed: import smoke, ruff, pytest, compose config, build + checks for backend (uid 10001, /data writable, pip check, import), ML (pip check, service.app, vitals_forecaster) and frontend (nginx -t). RESULT: PASS. One harmless warning in the ML image check: pip cache dir /home/ml/.cache/pip is not writable. It is not a failure.
- docker-compose.yaml is valid: PASS (verify.sh step via podman-compose).
- Stack smoke: PASS. `docker compose up -d` → vitals_ml, backend and frontend were all `(healthy)` in `docker compose ps` at the first poll (about 25 s after creation). :8001/health 200 {"status":"ok"}. :8001/ready 200 {"status":"ok","mode":"ml","checks":{"db":"ok","ml":"ok"},"model_version":"gru_v1"}. :8080/ 200 (21568 B). :8080/healthz 200 "ok". :8080/api/v1/crew 200 [] (proxied through nginx). `docker compose logs`: 0 "Traceback" and no error/exception lines. `docker compose down -v` removed the 3 containers, the tnsg_chiron-data volume and the network. `ps` is empty afterwards.
- vitals_ml/tests: PASS. 19 passed (regression check). The same StarletteDeprecationWarning (D18) appears. It is not a failure.
Bugs: none
Notes: `git diff main...HEAD --stat` is empty because the T001 work is still uncommitted on Feature/First-Tasks. Files under test from `git status`: frontend/{index.html,Dockerfile,nginx.conf.template,.dockerignore}, Dockerfile, docker-compose.yaml, .dockerignore, .gitignore, ml_worker/ (deleted), .github/workflows/{ci,cd}.yml, harness/verify.sh, tests/test_{infra_static,frontend_static}.py, tests/test_ml_service.py (placeholder). Not verified: .env.example (blocked, D30, still with the human). CI/CD workflows were checked only statically. They were not run on GitHub.
Acceptance (I4, items 8–10): PASS. Frontend contract/same-origin/nginx proxy, the 3 images build and pass their checks, the compose service_healthy chain comes up healthy, ML mode is reached end-to-end, there are no ml_worker/AutoGluon remnants, and the verify.sh modes work. Protected guarantees: JSON contract tests (test_contracts.py) PASS inside the 1144. /health PASS in tests and on the live stack (backend /health + /ready, frontend /healthz, vitals_ml healthy).
Next owner: orchestrator

### T001 — I4 CLOSED — orchestrator — 2026-11-16
Reviewer AUTHORIZED (0 defects) + QA READY (1144 root tests, verify.sh --full 10/10, live stack healthy in ~25 s with /ready mode ml gru_v1, proxy OK, 0 tracebacks, 19 vitals_ml). Rounds: 0 fix loops. Next: I5 (item 11 + D32/D33).

### T001 — I5 implement (item 11, D32, D33) — developer — 2026-11-16
Files new: scripts/verify_stack.sh (TASK §7 steps 1–9, trap cleanup + summary, HEALTH_TIMEOUT/ML_RECOVER_TIMEOUT/SMOKE_READINGS/KEEP_STACK/SKIP_BUILD; health via compose ps -q + docker inspect; works on Compose v2 + podman-compose), scripts/smoke_ws.py (in-container client, JSON-lines results, phases main/errors/wait_mode/safe/counts/after_restart), docs/RUNBOOK.md, docs/IMPLEMENTATION_PLAN.md. Modified: cd.yml (GIT_SHA build-arg), frontend/index.html (hasOwnProperty mode guard), harness/verify.sh + ci.yml (ruff incl. scripts), ruff.toml (comment), run-tests/run-stack skills (verify_stack line).
Verified: verify_stack.sh real run → 51 PASS / 0 FAIL / 0 SKIP (330 readings, ML prediction gru_v1 through backend, dashboard 330/330 via :8080, error paths, ML stop → safe → recover, backend restart persistence 3/330 → 3/330, logs clean), then down -v; 3 successful full runs + 1 deliberate failing run (exit 1, cleanup OK); bash -n + shellcheck clean; ruff clean; verify.sh --fast 1144 passed.
Deviations: separate mode guard before dispatch (test regex compatibility); ruff scope + scripts; SKIP_BUILD switch (recorded as SKIP); step-numbered row labels.
Open: verify_stack deletes chiron-data volume (TASK §7 step 1 down -v).
- D35: accepted — TASK §7 mandates down -v; documented in RUNBOOK and run-tests skill.

### T001 — I5 Pre-Handoff review — reviewer — 2026-11-16
Verdict: REJECTED (two silent-pass holes). Aligned: all TASK §7 steps (verify_stack.sh:204,211,216,125-150, trap :66-80), prediction proof (smoke_ws.py:338-358), error bodies/ws codes, safe mode, log pattern incl. JSON exc, Compose v2/podman, D33 (cd.yml:47-51, index.html:363-365), RUNBOOK, IMPLEMENTATION_PLAN mapping.
Required: R1 verify_stack.sh:191-196 — client rc≠0 with only PASS rows passes silently → record FAIL. R2 verify_stack.sh:306-308 — docker logs failure/empty output passes → FAIL on rc≠0 or empty backend log.
Notes: smoke_ws.py:366 SMOKE_READINGS > 1000 breaks history check (cap/document); smoke_ws.py:171-210 stricter fields (news2.per_vital ⊆ vitals + ints 0–3, flags == present vitals, prob null on news2, id pattern, ack ts int); verify_stack.sh:178 wrap exec in timeout; :288 label overclaims (restart keeps fs); RUNBOOK.md:4 / IMPLEMENTATION_PLAN.md:4 cite D1–D34 (D35 exists); RUNBOOK.md:102 exit-code wording vs SKIP; plan §4 SQL row missing "pass to the predictive" (baseline re-send).
DoD: 1–5, 8–10 met (3/5 pending I5 QA); 6 NOT met (.env.example D30; all work uncommitted incl. weights → clean clone can't build until committed); 7 pending QA. Placeholders git rm → human.
- D36: developer fixes R1, R2 + all notes now; tester writes I5 static tests in parallel; then reviewer re-check + QA (verify_stack.sh + forced-failure run).

### T001 — I5 write tests — tester — 2026-11-16
Files: new tests/test_stack_scripts.py (bash -n; bash fragments of verify_stack.sh with stubs for SMOKE_READINGS validation, record/smoke R1, log scan R2; node -e mode-guard behaviour (skips without node); smoke_ws.py loaded with stubbed websockets: phases, clamp 301..1000, http(), contract key sets vs openapi/websockets.md/CONV §5/app.schemas, pure check functions with per-field mutations incl. stricter rules, real backend output passes check_dashboard; RUNBOOK/IMPLEMENTATION_PLAN content; D33 cd.yml GIT_SHA + index.html guard; lint scope incl. scripts). Ruff check + format clean.
Open: fragment/node execution beyond bash -n.
- D37: accepted (no Docker/network, full script never executed).

### T001 — I5 fix (R1, R2, notes) — developer — 2026-11-16
Files: scripts/verify_stack.sh (R1 smoke() FAIL row on rc≠0 with only PASS rows, 124 = EXEC_TIMEOUT; R2 docker logs rc captured + empty backend log FAIL; SMOKE_READINGS 301..1000 else exit 2; dc_exec with `timeout -k 10 $EXEC_TIMEOUT` (default 600); restart row relabelled), scripts/smoke_ws.py (stricter checks: flags keys == vitals, per_vital ⊇ present ⊆ five, ints 0–3, total = sum, prob null on news2, id pattern, int ts/level/last_seen; clamp), docs/RUNBOOK.md (D1–D36, exit codes 0/1/2, troubleshooting, step 7 wording), docs/IMPLEMENTATION_PLAN.md (D1–D36, SQL row baseline re-send).
Verified: verify_stack.sh full no-cache run exit 0, 51 PASS / 0 FAIL / 0 SKIP; forced failure exit 1 (6 FAIL) + cleanup; SMOKE_READINGS=1001/abc exit 2; verify.sh --fast PASS (1432 tests, ruff app tests scripts); bash -n + shellcheck + ruff clean; stack down.
Note: ad-hoc R1 harness denied by sandbox (not retried); R1/R2 branches covered by tester stub tests (test_stack_scripts.py).
Orchestrator: reviewer re-check + QA in parallel.

### T001 — I5 Pre-Handoff review (round 2) — reviewer — 2026-11-16
Verdict: AUTHORIZED. R1 closed (verify_stack.sh:212-221, :54, :266; tests test_stack_scripts.py:399-431). R2 closed (:333-339, :342-345; tests :444, :492-511). No new silent-pass paths. Notes applied; stricter smoke_ws checks match contract and app (smoke_ws.py:183-252).
Minor follow-ups: D-range citations (D37 exists); verify_stack.sh:342 BSD `wc -l` padding (use $((lines))); empty-log check only on backend.
DoD: 1, 4, 5, 8, 9, 10 met; 2, 3, 7 pending QA; 6 NOT met (.env.example D30, work uncommitted).

### T001 — I5 verify (final) — QA — 2026-11-16
Verdict: READY (every check passes)
Command: `PYTHON=.venv/bin/python bash harness/verify.sh --full` (--full because this is the final QA and I5 adds the stack scripts plus changes to cd.yml, ci.yml, verify.sh and frontend/index.html). Also ran: the I5/I4 static tests, the full root suite, `ruff check app tests scripts`, `bash scripts/verify_stack.sh` (TASK §7 end to end, full no-cache build), a forced-failure run, and the vitals_ml suite. Host: podman 6.1.4 + podman-compose 1.6.0 behind `docker compose`. Service checks follow D34.
Results:
- Step 1, static/script tests (test_stack_scripts, test_infra_static, test_frontend_static): PASS. 414 passed in 0.75s.
- Step 2, tests (root): PASS. 1432 passed in 11.25s, 0 skipped.
- Step 3, ruff app tests scripts: PASS ("All checks passed!").
- Step 4, verify.sh --full: PASS, 10/10 (import smoke, ruff, pytest, compose config, then build and image checks for backend, ML and frontend). RESULT: PASS.
- Step 5, scripts/verify_stack.sh: PASS. Exit 0. PASS 51 · FAIL 0 · SKIP 0. All of TASK §7 steps 1–9 are covered: clean down -v, no-cache build, up, all 3 services healthy, /health + /ready 200 (mode ml, gru_v1) on :8001 and through the :8080 proxy, /healthz, frontend container → backend, REST schemas, 330 readings acked over /ws/vitals, an ML prediction through the backend (source ml, gru_v1), 330/330 dashboard live messages via :8080, error paths (422 invalid_id/validation_error, 404 not_found, ws invalid_message/invalid_json with the socket kept open), ML stop → mode safe with the backend still up → ML recovers to mode ml, restart backend in place with data persisted (crew 3→3, history 330→330), 0 tracebacks in the logs of all 3 services. Cleanup down -v ran. `docker compose ps` is empty and no chiron volume is left.
- Step 6, forced failure (`SKIP_BUILD=1 FRONTEND_URL=http://localhost:9`): PASS (it failed as expected). Exit 1. PASS 44 · FAIL 6 · SKIP 1 (the build skip). The FAIL rows are the 6 :8080 checks (HTTP 000). RESULT: FAIL, then cleanup down -v ran. `docker compose ps` is empty afterwards, with no leftover containers or volume.
- Step 7, vitals_ml/tests: PASS. 19 passed. The usual StarletteDeprecationWarning (D18) appears. It is not a failure.
- docker-compose.yaml is valid: PASS (verify.sh step). Stack /health: PASS (live, inside verify_stack.sh). The stack is down at the end.
Bugs: none
Notes: `git diff main...HEAD --stat` is empty because all T001 work is uncommitted on Feature/First-Tasks. Files under test from `git status`: scripts/{verify_stack.sh,smoke_ws.py}, docs/{RUNBOOK.md,IMPLEMENTATION_PLAN.md}, .github/workflows/{ci,cd}.yml, harness/verify.sh, frontend/index.html, tests/test_stack_scripts.py. Still open and outside what QA can check: .env.example (D30, human). A clean-clone build needs the work to be committed (reviewer DoD item 6). The placeholder test files need a git rm (human, D29/D31). CI/CD was only checked statically.
Acceptance (I5 / TASK §7 + §8): §7 steps 1–9 PASS. §8 "verify_stack.sh passes end to end / all services healthy" PASS. "Unit + integration tests pass, no unjustified skips" PASS. "Predictive model served through the backend with graceful failure" PASS (live). "Containers run as non-root" PASS (verify.sh image checks). "compose build/up from a clean clone with only .env from .env.example" is NOT verifiable by QA (D30 + uncommitted tree). Protected guarantees: JSON contract (test_contracts.py within the 1432, plus live schema checks) PASS. /health (backend /health + /ready, frontend /healthz, vitals_ml healthy) PASS.
Next owner: orchestrator

### T001 — I5 CLOSED / TASK CLOSING — orchestrator — 2026-11-16
I5: reviewer round 2 AUTHORIZED + final QA READY (1432 root tests, 414 static/script, verify.sh --full 10/10, verify_stack.sh 51 PASS / 0 FAIL / 0 SKIP with full no-cache build, forced failure exit 1 + clean, 19 vitals_ml). Rounds: 1 review fix loop.
Increment rounds: I1 1 QA loop · I2 1 review loop · I3 1 review loop · I4 0 · I5 1 review loop. No item hit the 5-iteration guardrail.
DoD (TASK §8): 1 ✔ · 2 ✔ · 3 ✔ · 4 ✔ · 5 ✔ · 6 ✘ (needs .env.example — D30 — and a commit incl. vitals_ml/models weights) · 7 ✔ · 8 ✔ · 9 ✔ · 10 ✔ (under D2). Reviewer approval ✔; human merge pending (CLAUDE.md acceptance).
Human actions: (a) create .env.example (proposed content in I4 developer entry) or relax the T000 decision-18 rule; (b) `git rm tests/test_backend.py tests/test_ml_service.py`; (c) commit + PR + merge; (d) doc-owner updates: ARCH (§FRONTEND vitals/ranges/interval/SVG/findings/url, §INFRASTRUCTURE ports 8002/8003, SQLite instead of 3306, 3 containers), CLAUDE.md (vital_ml → vitals_ml, docs path, compose.yaml), CONVENTIONS (§4 file naming, D22 logging rule), README (AutogluonModels), .claude/agents/qa.md:37 (D34).
Follow-ups proposed: TASK-002 contextual ML; TASK-003 IaC (Terraform); auth/roles on 8001 + per-astronaut growth limit (H6, T000 F39, I3 note 7); readings retention (Q10); clinical review of NEWS2 cutoffs/texts (H7); ML reset lifecycle; CSP header; pin vitals_ml base image + httpx2 in vitals_ml dev deps (D18); verify_stack BSD wc fix + empty-log check on all services; run CI/CD on GitHub.
Status: implemented & verified; awaiting human actions above.
