# Chiron — RUNBOOK

How to build, run, test, stop, reset and troubleshoot the Chiron stack locally (TASK T001 §6/§7).
Design and decisions: `progress/T001 CREATE BACKEND.md` (H1–H8, D1–D36). Contracts: `docs/api/openapi.yaml`
(REST) and `docs/api/websockets.md` (ingest, dashboard, backend ↔ ML).

## 1. Prerequisites

| Need | Version used in T001 | Notes |
|---|---|---|
| Docker Engine + Docker Compose v2 **or** Podman + podman-compose | podman 6.1.4 + podman-compose 1.6.0 (behind `docker` / `docker compose`) | every command below is `docker compose …`; both work |
| curl | any | used by `scripts/verify_stack.sh` on the host |
| Python 3.13 venv with `requirements.txt` + `requirements-dev.txt` | only for the non-Docker checks | `harness/verify.sh --fast`, ruff, pytest |
| Python 3.12 + CPU torch 2.15.0 + `vitals_ml/requirements-dev.txt` | only for the ML package tests | CI job `vitals_ml` |

Free host ports: **8080** (frontend) and **8001** (backend). The ML service is not published.

## 2. Services and ports

| Service | Image | Port | Published | Health |
|---|---|---|---|---|
| `frontend` (nginx, static dashboard + same-origin reverse proxy) | `ghcr.io/the-next-silicon-generation/chiron-frontend` | 8080 | yes | `GET /healthz` (nginx itself) |
| `backend` (FastAPI, uvicorn 1 worker) | `ghcr.io/the-next-silicon-generation/chiron` | 8001 | yes (H6: REST, `/ws/vitals`, `/ws/dashboard`, no auth — risk T000 F39) | `GET /health` (liveness), `GET /ready` (DB + ML mode) |
| `vitals_ml` (GRU forecaster, websocket `/ws`) | `ghcr.io/the-next-silicon-generation/chiron-ml` | 8002 | no (compose network only) | `GET /health` inside the network |
| contextual model | — | 8003 reserved | — | not built in T001 (D4, no-op stub) |

Start order (compose `depends_on: service_healthy`): `vitals_ml` → `backend` → `frontend`.
The frontend proxies `/api/`, `/health`, `/ready` and `/ws/dashboard` to `BACKEND_UPSTREAM`; it does
**not** proxy `/ws/vitals` (devices send to `ws://<host>:8001/ws/vitals`).

## 3. Configuration

No `.env` is needed: every variable has a default in `docker-compose.yaml` (`${VAR:-default}`). To override,
put the variables in a `.env` file next to `docker-compose.yaml` (git-ignored) or export them.
`.env.example` is **pending the human** (D30: creating it is blocked by a human-approved permission rule);
until it exists, this table is the reference.

| Variable | Default | Used by | Meaning |
|---|---|---|---|
| `IMAGE_TAG` | `latest` | compose | tag of the three images (`sha-<commit>` for a published build) |
| `BACKEND_UPSTREAM` | `backend:8001` | frontend | host:port nginx proxies to |
| `DB_PATH` | `/data/chiron.db` | backend | SQLite file (on the `chiron-data` volume) |
| `ML_URL` | `ws://vitals_ml:8002/ws` | backend | ML websocket (must start with `ws://` or `wss://`) |
| `ML_TOKEN` | empty | backend + vitals_ml | shared secret, header `x-ml-token`; empty = no auth on the internal link. Never logged |
| `ML_TIMEOUT_S` | `2` | backend | ML reply timeout → NEWS2 (`status: unavailable`) |
| `ML_PING_INTERVAL_S` | `10` | backend | ML heartbeat |
| `ML_RECONNECT_MAX_S` | `15` | backend | reconnect backoff cap (0.5 s doubling) |
| `LOG_LEVEL` | `INFO` | backend | `DEBUG`/`INFO`/`WARNING`/`ERROR`/`CRITICAL`; JSON lines on stdout |
| `ML_MAX_SESSIONS` | `50` | vitals_ml | max concurrent astronauts in the ML service |

Invalid values (e.g. `ML_TIMEOUT_S=abc`, `LOG_LEVEL=LOUD`) make the backend fail fast at startup.

**`LOG_LEVEL=DEBUG` never enables websockets frame logging (D22).** The `websockets` library logger is pinned at
INFO or above whatever `LOG_LEVEL` is, because its DEBUG output contains handshake headers (the `x-ml-token`)
and frame payloads (vitals). Do not change this to debug the ML link; use the backend's own `ml_*` events.

## 4. Build and run

```bash
docker compose build            # three images: Dockerfile, vitals_ml/Dockerfile, frontend/Dockerfile
docker compose up -d
docker compose ps               # wait until vitals_ml, backend, frontend show "healthy" (~30 s)
curl http://localhost:8001/health   # {"status":"ok"}
curl http://localhost:8001/ready    # {"status":"ok","mode":"ml",...,"model_version":"gru_v1"}
```

- Dashboard: `http://localhost:8080/` (same-origin `ws(s)://<host>/ws/dashboard`; `?url=` overrides it,
  `?mode=mock` is the offline demo; any other `?mode=` value falls back to the websocket).
- Device stream: `ws://localhost:8001/ws/vitals`, one JSON reading per frame, one ack per frame
  (`docs/api/websockets.md` §1). The ML model needs ~300 readings (1 Hz) per astronaut before it predicts
  (`ml.status: warming_up` until then; NEWS2 decides meanwhile).
- REST: `GET /api/v1/crew`, `GET /api/v1/crew/{id}/latest`, `GET /api/v1/crew/{id}/history?limit=`,
  `PUT /api/v1/crew/{id}/baseline` (on 8001, and through 8080).
- Logs: `docker compose logs -f backend` (JSON lines; useful events: `ml_connected`, `ml_disconnected`,
  `ml_connect_failed`, `ml_auth_failed`).

## 5. Test

| What | Command | Needs |
|---|---|---|
| Lint + unit/integration tests + compose config | `bash harness/verify.sh --fast` (default) | backend venv (`PYTHON=.venv/bin/python` to choose it) |
| + build the 3 images and check them | `bash harness/verify.sh --full` | Docker/Podman daemon |
| + stack bring-up test | `bash harness/verify.sh --stack` | Docker/Podman + compose + curl |
| Stack bring-up test alone | `bash scripts/verify_stack.sh` | Docker/Podman + compose + curl |
| ML package tests | `cd vitals_ml && python -m pytest` | Python 3.12, CPU torch 2.15.0, `vitals_ml/requirements-dev.txt` |

Lint scope is `ruff check app tests scripts` (root `ruff.toml`); `vitals_ml/` has its own ruff config.

### 5.1 Stack verification (`scripts/verify_stack.sh`, TASK §7)

**Warning:** it starts and ends with `docker compose down -v`, so it **deletes the `chiron-data` volume**
(the local database). Back it up first if it matters (§7).

Steps: 1 `down -v` → 2 `build --no-cache` → 3 `up -d` → 4 wait until all three services are `healthy` →
5 smoke (host curl on :8001 and :8080, the frontend container reaching `http://$BACKEND_UPSTREAM/health`,
then `scripts/smoke_ws.py` inside the backend container: REST groups with schema checks, 330 readings over
`/ws/vitals` until a real ML prediction, a dashboard client on `ws://frontend:8080/ws/dashboard`) →
6 error paths (REST 422/404 with the standard error body, ws `invalid_message`/`invalid_json`;
`docker compose stop vitals_ml` → safe mode, reading still acked by NEWS2, `/ready` 200 `mode: safe`, then
`start vitals_ml` and wait for `mode: ml`) → 7 `docker compose restart backend` → healthy again, data counts not
lower, a new reading is stored → 8 scan all container logs for `Traceback` / unhandled exceptions →
9 summary table. Exit code 0 when no row is FAIL (`SKIP` rows, e.g. step 2 with `SKIP_BUILD=1`, do not fail
the run, but a run with a SKIP row is not a full TASK §7 proof); 1 when any row is FAIL; 2 on a usage error
(bad variable, missing `docker`/`curl`/`timeout`) before the stack is touched.
Step 7 uses `docker compose restart backend` (TASK §7): the same container is restarted in place, so it proves
the data survives a backend process restart, not a container re-creation on the volume.

| Variable | Default | Effect |
|---|---|---|
| `HEALTH_TIMEOUT` | `180` | seconds to wait for `healthy` (steps 4, 6, 7) |
| `ML_RECOVER_TIMEOUT` | `90` | seconds to wait for `/ready` `mode: ml` |
| `SMOKE_READINGS` | `330` | readings sent for the ML prediction; integer 301..1000 (warm-up needs > 300; the history check reads them back with `limit=1000`, the API maximum), else exit 2 |
| `EXEC_TIMEOUT` | `600` | seconds before a `docker compose exec` call (smoke client, frontend probe) is killed (`timeout`, rc 124 → FAIL row) |
| `KEEP_STACK` | `0` | `1` = leave the stack running at the end (default: `down -v`) |
| `SKIP_BUILD` | `0` | `1` = skip step 2 (faster re-runs; not a clean-build proof) |
| `BACKEND_URL` / `FRONTEND_URL` | `http://localhost:8001` / `http://localhost:8080` | host URLs |

**Reading a failure.**
- Every row is `RES CHECK DETAIL`; the number is the TASK §7 step. The last line gives the log directory
  (`/tmp/verify_stack.XXXXXX`): `1-down.log`, `2-build.log`, `3-up.log`, `6-*.log`, `7-restart.log`,
  `8-logs-<service>.log` (full container logs), `smoke.jsonl` (raw client results), `smoke.stderr`.
- `aborted` row: steps 1–4 failed, later steps were not run (nothing to test). The failing step's log tail is
  printed above the summary.
- Step 4 timeout: the script prints `docker compose ps` and the last 100 log lines of every service that is not
  healthy (see §6 "A service is not healthy").
- Smoke rows come from `scripts/smoke_ws.py`; the detail is the first problem found (missing/unexpected field,
  wrong enum, HTTP code). `ML prediction through the backend` needs `ml.status` `prediction` or
  `low_confidence` and a `model_version`; if it fails with `warming_up`, the ML service did not get enough
  1-second readings (raise `SMOKE_READINGS`).
- `smoke_ws.py … no result lines`: the client could not run in the backend container (container down, `exec`
  failed); see `smoke.stderr`.
- `smoke_ws.py … exit code`: the client exited non-zero (or was killed after `EXEC_TIMEOUT`, rc 124) although
  every row it printed was PASS; see `smoke.stderr`.
- Step 8 `docker logs failed` / `empty log output` (backend): the logs could not be read, so nothing was
  scanned; this is a FAIL, never a silent pass.
- Step 8 FAIL: the matching lines are printed with 3 lines of context; the full log is `8-logs-<service>.log`.
  The smoke never triggers `internal_error` paths (which log a stack trace by design), so any Traceback is real.
- Re-run with `KEEP_STACK=1` to inspect the stack after a failure, then `docker compose down -v`.

## 6. Troubleshooting

**A service is not healthy.** `docker compose ps`, then `docker compose logs <service>`.
- `vitals_ml`: model loading takes a few seconds (`start_period` 30 s). Missing `models/gru_v1.pt` → build problem.
- `backend`: a config error (`ConfigError: …` in the log) stops it at startup; a DB it cannot open/migrate
  (volume permissions: `/data` must be writable by uid 10001) also stops it. It only starts after `vitals_ml` is
  healthy.
- `frontend`: `nginx: [emerg] …` in the log usually means the template rendered badly (see the resolver item below).

**Safe mode (`/ready` → `"mode":"safe"`, dashboard "modo seguro (sin ML)").** The backend is not connected to the
ML service, so every reading is triaged by NEWS2 only (`ml.source: news2`, `ml.status: unavailable`). This is the
designed fallback, not an outage: readings are still acked, stored and pushed. `/ready` stays 200 (503 only when the
database fails). Causes: `vitals_ml` stopped/restarting (the backend reconnects with backoff up to
`ML_RECONNECT_MAX_S`, then `mode` returns to `ml`), wrong `ML_URL`, or a token mismatch (next item).
`ml.status` values while connected (`warming_up`, `low_confidence`, `skipped`, `error`) are also NEWS2 decisions
but keep `mode: ml` (`docs/api/websockets.md` §2.2).

**ML token 403 (`ml_auth_failed` in the backend log).** The ML service refuses the websocket handshake with HTTP 403
when `ML_TOKEN` differs between `backend` and `vitals_ml`. Compose passes the same `${ML_TOKEN}` to both; a mismatch
means one side was overridden. Set the same value for both and `docker compose up -d` again. The backend stays in
safe mode and retries with backoff meanwhile. The token is never logged (settings print it as `***`).

**Frontend: `/api`, `/ready` or `/ws/dashboard` return 502/504, or nginx fails with an invalid `resolver`
(D33 rec. 2).** nginx resolves `BACKEND_UPSTREAM` at request time with the DNS servers in `NGINX_LOCAL_RESOLVERS`,
which the nginx image entrypoint fills from `/etc/resolv.conf` because the image sets
`NGINX_ENTRYPOINT_LOCAL_RESOLVERS=1`. If that variable ends up **empty** (unusual container runtime or
`resolv.conf` without a `nameserver`), the template renders `resolver  valid=10s …` and nginx refuses to start.
Check with `docker compose exec frontend cat /etc/resolv.conf` and
`docker compose exec frontend grep resolver /etc/nginx/conf.d/default.conf`. Fix the runtime DNS, or set the
resolver explicitly for the frontend (local compose override, no code change):
`NGINX_ENTRYPOINT_LOCAL_RESOLVERS: ""` (disables the auto-fill) **and** `NGINX_LOCAL_RESOLVERS: <dns ip>`
(Docker's embedded DNS is `127.0.0.11`; with podman/netavark it is the network gateway IP shown in
`resolv.conf`). Setting only the first one leaves `${NGINX_LOCAL_RESOLVERS}` unrendered and nginx will not start.
A 502 with a correct resolver usually just means
the backend is restarting.

**Port already in use** (`bind: address already in use` / podman `rootlessport … address already in use`). Something
else listens on 8080 or 8001: `ss -ltnp | grep -E ':(8080|8001)'`. Stop it, or change the left side of the port
mapping in a local compose override (`docker-compose.override.yaml`, not committed). `scripts/verify_stack.sh` then
needs `BACKEND_URL` / `FRONTEND_URL` accordingly.

**Podman notes.**
- `docker compose` may print `>>>> Executing external compose provider "/usr/bin/podman-compose"` on stderr; harmless.
- Podman builds OCI-format images by default, which do not keep the Dockerfile `HEALTHCHECK`; the compose
  `healthcheck:` entries are what counts (all three services have one).
- Rootless podman needs a working user session for healthcheck timers; if `docker compose ps` stays at
  `starting`, run `podman healthcheck run <container>` once to check, and make sure the user systemd session is
  running (`loginctl enable-linger $USER` for headless hosts).
- `docker compose ps` output differs between Compose v2 and podman-compose; scripts use
  `docker compose ps -q` + `docker inspect` (works with both).

**Dashboard shows "Sin señal del backend".** No message for 5 s: no device is sending, or the `/ws/dashboard`
socket dropped (slow client closed with 1013, backend restart). The page reconnects by itself.

## 7. Stop and reset data

```bash
docker compose down             # stop and remove containers; the database volume stays
docker compose down -v          # also delete the chiron-data volume (all readings, baselines, crew)
```

Data location: SQLite file `/data/chiron.db` (+ `-wal`/`-shm`) inside the backend container, on the named volume
`chiron-data` (compose project prefix, e.g. `tnsg_chiron-data`; `docker volume ls`). Backup while running:
`docker compose exec -T backend python -c "import sqlite3; s=sqlite3.connect('/data/chiron.db'); d=sqlite3.connect('/data/backup.db'); s.backup(d)"`
then `docker compose cp backend:/data/backup.db ./backup.db`. No retention in T001 (follow-up, D8 Q10).
ML state (per-astronaut windows) is in memory only: restarting `vitals_ml` restarts warm-up; stored baselines are
re-sent by the backend on reconnect.

## 8. Publishing images

Images are built and pushed by CI/CD only (`.github/workflows/ci.yml` → `cd.yml` on `main`, tags `sha-<commit>` and
`latest`; the ML image carries the commit in its `org.opencontainers.image.revision` label via `GIT_SHA`). To pull
and run published images, follow the `container-creation` skill (`.claude/skills/container-creation/SKILL.md`):
`docker login ghcr.io`, `export IMAGE_TAG=sha-<commit>`, `docker compose pull`, `docker compose up -d`.
Never `docker compose push` by hand.
