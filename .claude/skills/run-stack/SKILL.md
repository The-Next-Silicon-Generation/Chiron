---
name: run-stack
description: Start the Chiron stack locally with Docker Compose (frontend on port 8080, backend on port 8001, ML service `vitals_ml` internal on 8002) and check that all services are healthy. Use when asked to run, start or bring up the app.
---

# Run the stack
1. From the repo root: `docker compose up -d --build` (builds the three images locally from `Dockerfile`, `vitals_ml/Dockerfile` and `frontend/Dockerfile`). No `.env` is needed; to override settings `cp .env.example .env` first.
   To use the published images instead, see the container-creation skill (`docker login ghcr.io`, `IMAGE_TAG`, `docker compose pull`).
2. Wait until all services are healthy: `docker compose ps` must show `healthy` for `vitals_ml`, `backend` and `frontend` (start order: `vitals_ml` → `backend` → `frontend`, each after the previous one is healthy).
3. Check the backend: `curl http://localhost:8001/health` returns `{"status":"ok"}`; `curl http://localhost:8001/ready` shows `"mode":"ml"` once the ML service is connected (`"safe"` = NEWS2 only).
4. Dashboard: open `http://localhost:8080/` (same-origin websocket `/ws/dashboard`, proxied by nginx; add `?mode=mock` for the offline demo). Frontend liveness: `curl http://localhost:8080/healthz`.
5. Live data from devices: websocket `ws://localhost:8001/ws/vitals` (contract in `docs/api/websockets.md`).
6. Stop: `docker compose down` (add `-v` to also delete the database volume `chiron-data`).
7. Full automated bring-up test (clean build → healthy → smoke → error paths → restart → log scan, then `down -v`): `bash scripts/verify_stack.sh`; troubleshooting in `docs/RUNBOOK.md`.

Ports, paths and the message contract are TEMPORARY decisions (T2, T5, T6, T7, T10, T18) recorded in `progress/T000 REPOSITORY HEAL.md`.
