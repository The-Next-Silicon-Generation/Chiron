"""Chiron stack smoke client (TASK §7 steps 5-7), driven by scripts/verify_stack.sh.

Runs INSIDE the backend container so the host only needs docker + curl:

    docker compose exec -T backend python - <phase> [args...] < scripts/smoke_ws.py

Only the standard library and the `websockets` package of the backend image are used.
Output: one JSON object per line, {"check": str, "status": "PASS"|"FAIL", "detail": str}.
Exit code 0 when every check of the phase passed, else 1.

Phases:
  main                 REST groups, PUT baseline, >= 301 readings over /ws/vitals until a real ML
                       prediction, dashboard client through the frontend proxy
  errors               invalid input: REST 422 invalid_id / validation_error, 404 not_found,
                       ws invalid_message / invalid_json, socket stays open
  wait_mode <ml|safe> [timeout_s]
                       poll /ready until it reports that mode
  safe                 ML stopped: /ready 200 mode safe, a reading still gets an ack (news2/safe)
  counts               print crew/history counts (detail "crew=<n> history=<n>")
  after_restart <crew> <history>
                       counts not lower than before the restart + one new reading is acked
Environment (optional): SMOKE_API (default http://127.0.0.1:8001), SMOKE_INGEST_WS
(ws://127.0.0.1:8001/ws/vitals), SMOKE_DASHBOARD_WS (ws://frontend:8080/ws/dashboard),
SMOKE_READINGS (330; clamped to 301..1000 — warm-up needs > 300, history limit is 1000).
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request

from websockets.sync.client import connect

API = os.environ.get("SMOKE_API", "http://127.0.0.1:8001")
INGEST_WS = os.environ.get("SMOKE_INGEST_WS", "ws://127.0.0.1:8001/ws/vitals")
DASHBOARD_WS = os.environ.get("SMOKE_DASHBOARD_WS", "ws://frontend:8080/ws/dashboard")
# Clamped to 301..1000: the prediction needs > 300 readings (warm-up) and the history check reads them
# back with one GET .../history?limit=1000 (the endpoint maximum, docs/api/openapi.yaml).
N_READINGS = min(1000, max(301, int(os.environ.get("SMOKE_READINGS", "330"))))
RECV_TIMEOUT_S = 15.0
ID_RE = re.compile(r"[A-Za-z0-9_\-]{1,64}")  # astronaut_id pattern (docs/api/websockets.md §1)

ML_ID = "SMOKE-ML"  # astronaut used for the ML prediction (counts compared across the restart)
ERR_ID = "SMOKE-ERR"
SAFE_ID = "SMOKE-SAFE"
RESTART_ID = "SMOKE-RST"
BASELINE = {"hr": 70.0, "spo2": 98.0, "sbp": 118.0, "resp": 14.0, "temp": 36.7}

VITALS = ("hr", "spo2", "sbp", "resp", "temp")
LEVEL_NAMES = ("Rangos normales", "Vigilancia", "Atención inmediata")
TRIAGE = ("green", "amber", "red")
STATUSES = ("prediction", "warming_up", "skipped", "error", "unavailable", "low_confidence")
ML_KEYS = {
    "triage",
    "label",
    "prob",
    "flags",
    "level",
    "level_name",
    "source",
    "mode",
    "status",
    "model_version",
    "news2",
    "shock_index",
}

FAILED = False


def emit(check: str, ok: bool, detail: str = "") -> bool:
    global FAILED
    if not ok:
        FAILED = True
    print(json.dumps({"check": check, "status": "PASS" if ok else "FAIL", "detail": detail}), flush=True)
    return ok


# ----------------------------------------------------------------------------- HTTP helpers
def http(method: str, path: str, body: object | None = None) -> tuple[int, object]:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(API + path, data=data, method=method)  # noqa: S310 (fixed http URL)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310 (fixed http URL)
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    try:
        return status, json.loads(raw) if raw else None
    except ValueError:
        return status, raw.decode(errors="replace")


# ----------------------------------------------------------------------------- schema checks
# Hand-written checks of docs/api/openapi.yaml schemas (no jsonschema in the image).
# Each returns "" when valid, else the first problem found.
def _is_num(v: object) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _is_int(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_id(v: object) -> bool:
    return isinstance(v, str) and ID_RE.fullmatch(v) is not None


def _keys(obj: object, required: set[str], allowed: set[str] | None = None) -> str:
    if not isinstance(obj, dict):
        return f"not an object: {obj!r:.80}"
    missing = required - obj.keys()
    if missing:
        return f"missing {sorted(missing)}"
    extra = obj.keys() - (allowed if allowed is not None else required)
    return f"unexpected {sorted(extra)}" if extra else ""


def check_error_body(obj: object, code: str) -> str:
    problem = _keys(obj, {"error"})
    if problem:
        return problem
    err = obj["error"]
    problem = _keys(err, {"code", "message", "details"})
    if problem:
        return f"error.{problem}"
    if err["code"] != code:
        return f"error.code {err['code']!r} != {code!r}"
    if not isinstance(err["message"], str):
        return "error.message not a string"
    return ""


def check_ready(obj: object, mode: str) -> str:
    problem = _keys(obj, {"status", "mode", "checks", "model_version"})
    if problem:
        return problem
    if obj["status"] != "ok" or obj["mode"] != mode:
        return f"status/mode {obj['status']}/{obj['mode']} != ok/{mode}"
    if _keys(obj["checks"], {"db", "ml"}):
        return "checks shape"
    expected_ml = "ok" if mode == "ml" else "unavailable"
    if obj["checks"] != {"db": "ok", "ml": expected_ml}:
        return f"checks {obj['checks']}"
    if mode == "ml" and not isinstance(obj["model_version"], str):
        return "model_version not set in ml mode"
    return ""


def check_crew_member(obj: object) -> str:
    problem = _keys(obj, {"astronaut_id", "name", "last_seen"})
    if problem:
        return problem
    if not _is_id(obj["astronaut_id"]) or not isinstance(obj["name"], str):
        return "astronaut_id pattern / name not a string"
    if obj["last_seen"] is not None and not _is_int(obj["last_seen"]):
        return "last_seen not int|null"
    return ""


def check_baseline_out(obj: object, astronaut_id: str) -> str:
    problem = _keys(obj, {"astronaut_id", "baseline", "updated_at", "applied_to_ml"})
    if problem:
        return problem
    if obj["astronaut_id"] != astronaut_id:
        return "astronaut_id mismatch"
    if obj["baseline"] != BASELINE:
        return f"baseline {obj['baseline']} != {BASELINE}"
    if not isinstance(obj["updated_at"], int) or not isinstance(obj["applied_to_ml"], bool):
        return "updated_at/applied_to_ml types"
    return ""


def check_dashboard(obj: object) -> str:
    problem = _keys(obj, {"astronaut_id", "name", "ts", "vitals", "ml"})
    if problem:
        return problem
    if not _is_id(obj["astronaut_id"]):
        return f"astronaut_id {obj['astronaut_id']!r} does not match the id pattern"
    if not _is_int(obj["ts"]) or not isinstance(obj["name"], str):
        return "ts/name types"
    vitals = obj["vitals"]
    if not isinstance(vitals, dict) or not set(vitals) <= set(VITALS):
        return f"vitals {vitals!r:.80}"
    if not all(map(_is_num, vitals.values())):
        return f"vitals {vitals!r:.80}"
    ml = obj["ml"]
    problem = _keys(ml, ML_KEYS)
    if problem:
        return f"ml.{problem}"
    if not _is_int(ml["level"]) or ml["level"] not in (0, 1, 2):
        return f"ml.level {ml['level']!r}"
    lvl = ml["level"]
    if ml["triage"] != TRIAGE[lvl] or ml["level_name"] != LEVEL_NAMES[lvl] or ml["label"] != ml["level_name"]:
        return "ml.triage/level_name/label inconsistent with ml.level"
    if ml["source"] not in ("ml", "news2") or ml["mode"] not in ("ml", "safe"):
        return "ml.source/mode enum"
    if ml["status"] not in STATUSES:
        return f"ml.status {ml['status']!r}"
    if ml["source"] == "news2" and ml["prob"] is not None:
        return f"ml.prob {ml['prob']!r} with source news2 (must be null)"
    if ml["prob"] is not None and not (_is_num(ml["prob"]) and 0 <= ml["prob"] <= 1):
        return f"ml.prob {ml['prob']!r}"
    if (ml["source"] == "ml") != (ml["status"] == "prediction"):
        return "ml.source vs ml.status"
    if not isinstance(ml["flags"], dict) or not all(v in TRIAGE for v in ml["flags"].values()):
        return "ml.flags"
    # flags are per present (raw) vital: exactly the keys of `vitals` (websockets.md §2.1).
    if set(ml["flags"]) != set(vitals):
        return f"ml.flags keys {sorted(ml['flags'])} != vitals keys {sorted(vitals)}"
    news2 = ml["news2"]
    if _keys(news2, {"total", "per_vital"}) or not _is_int(news2["total"]) or news2["total"] < 0:
        return "ml.news2 shape/total"
    per_vital = news2["per_vital"]
    # Scored vitals = present + carried-forward vitals (D19): superset of `vitals`, subset of VITALS.
    if not isinstance(per_vital, dict) or not set(vitals) <= set(per_vital) <= set(VITALS):
        return f"ml.news2.per_vital keys {sorted(per_vital) if isinstance(per_vital, dict) else per_vital!r}"
    if not all(_is_int(v) and 0 <= v <= 3 for v in per_vital.values()):
        return f"ml.news2.per_vital scores {per_vital}"
    if news2["total"] != sum(per_vital.values()):
        return f"ml.news2.total {news2['total']} != sum(per_vital)"
    if ml["model_version"] is not None and not isinstance(ml["model_version"], str):
        return "ml.model_version type"
    if ml["shock_index"] is not None and not _is_num(ml["shock_index"]):
        return "ml.shock_index type"
    return ""


def check_ack(reply: object, msg_id: str, astronaut_id: str) -> str:
    problem = _keys(reply, {"type", "msg_id", "astronaut_id", "ts", "level", "level_name", "source"})
    if problem:
        return f"{problem} in {reply!r:.200}"
    if reply["type"] != "ack" or reply["msg_id"] != msg_id or reply["astronaut_id"] != astronaut_id:
        return f"not the ack for {msg_id}: {reply!r:.200}"
    if not _is_int(reply["ts"]) or reply["ts"] <= 0:
        return f"ts {reply['ts']!r} is not an epoch-ms int"
    if not _is_int(reply["level"]) or reply["level"] not in (0, 1, 2):
        return f"level {reply['level']!r}"
    if reply["level_name"] != LEVEL_NAMES[reply["level"]]:
        return "level/level_name"
    if reply["source"] not in ("ml", "news2"):
        return "source enum"
    return ""


# ----------------------------------------------------------------------------- ws helpers
def reading(astronaut_id: str, i: int, ts: float, msg_id: str) -> dict:
    """Deterministic, physiologically quiet synthetic reading (small sinusoidal variation)."""
    return {
        "msg_id": msg_id,
        "astronaut_id": astronaut_id,
        "name": f"Smoke {astronaut_id}",
        "timestamp": ts,
        "vitals": {
            "hr": round(70 + 2 * math.sin(i / 7), 2),
            "spo2": round(98 + 0.5 * math.sin(i / 11), 2),
            "sbp": round(118 + 2 * math.sin(i / 13), 2),
            "resp": round(14 + 0.5 * math.sin(i / 5), 2),
            "temp": round(36.7 + 0.05 * math.sin(i / 17), 3),
        },
    }


def send_one(ws, payload: dict | str) -> object:
    ws.send(payload if isinstance(payload, str) else json.dumps(payload))
    return json.loads(ws.recv(timeout=RECV_TIMEOUT_S))


class DashboardClient(threading.Thread):
    """Reads /ws/dashboard (through the frontend nginx proxy) while readings are sent."""

    def __init__(self, url: str, astronaut_id: str):
        super().__init__(daemon=True)
        self.url, self.astronaut_id = url, astronaut_id
        self.ready = threading.Event()
        self.stop = threading.Event()
        self.snapshot: object = None
        self.live: list[dict] = []
        self.error = ""

    def run(self) -> None:
        try:
            with connect(self.url, open_timeout=10, max_size=2**22) as ws:
                self.snapshot = json.loads(ws.recv(timeout=RECV_TIMEOUT_S))
                self.ready.set()
                while not self.stop.is_set():
                    try:
                        frame = ws.recv(timeout=0.5)
                    except TimeoutError:
                        continue
                    msg = json.loads(frame)
                    if isinstance(msg, dict) and msg.get("astronaut_id") == self.astronaut_id:
                        self.live.append(msg)
        except Exception as e:  # reported as a FAIL row, never raised
            self.error = f"{type(e).__name__}: {e}"
        finally:
            self.ready.set()


# ----------------------------------------------------------------------------- phases
def phase_rest_basics() -> None:
    status, body = http("GET", "/health")
    emit("backend GET /health (in container)", status == 200 and body == {"status": "ok"}, f"{status} {body}")
    status, body = http("GET", "/ready")
    problem = check_ready(body, "ml") if status == 200 else f"HTTP {status}"
    detail = problem or f"model_version={body['model_version']}"
    emit("backend GET /ready mode ml (schema)", not problem, detail)

    status, body = http("PUT", f"/api/v1/crew/{ML_ID}/baseline", BASELINE)
    problem = check_baseline_out(body, ML_ID) if status == 200 else f"HTTP {status} {body}"
    emit(
        "REST PUT /api/v1/crew/{id}/baseline 200 (schema)",
        not problem,
        problem or f"applied_to_ml={body['applied_to_ml']}",
    )

    status, body = http("GET", "/api/v1/crew")
    if status != 200 or not isinstance(body, list):
        emit("REST GET /api/v1/crew 200 (schema)", False, f"HTTP {status} {body!r:.120}")
    else:
        problems = [p for p in map(check_crew_member, body) if p]
        ids = [m.get("astronaut_id") for m in body]
        ok = not problems and ML_ID in ids and ids == sorted(ids)
        emit("REST GET /api/v1/crew 200 (schema)", ok, problems[0] if problems else f"{len(body)} members")


def phase_prediction() -> None:
    dash = DashboardClient(DASHBOARD_WS, ML_ID)
    dash.start()
    dash.ready.wait(RECV_TIMEOUT_S + 5)
    snap_ok = not dash.error and isinstance(dash.snapshot, list)
    emit(
        "dashboard ws via frontend :8080 snapshot on connect",
        snap_ok,
        dash.error or f"{DASHBOARD_WS} snapshot of {len(dash.snapshot or [])}",
    )

    base = math.floor(time.time()) - N_READINGS - 600  # synthetic 1 s device timestamps
    bad, sources, last_ack = "", {"ml": 0, "news2": 0}, None
    t0 = time.monotonic()
    with connect(INGEST_WS, open_timeout=10) as ws:
        for i in range(N_READINGS):
            msg_id = f"smoke-{i:04d}"
            reply = send_one(ws, reading(ML_ID, i, float(base + i), msg_id))
            problem = check_ack(reply, msg_id, ML_ID)
            if problem:
                bad = f"reading {i}: {problem}"
                break
            sources[reply["source"]] += 1
            last_ack = reply
    elapsed = time.monotonic() - t0
    emit(
        f"ingest {N_READINGS} readings over /ws/vitals, one ack each",
        not bad,
        bad or f"{elapsed:.1f}s, sources {sources}",
    )

    status, latest = http("GET", f"/api/v1/crew/{ML_ID}/latest")
    problem = check_dashboard(latest) if status == 200 else f"HTTP {status} {latest}"
    emit("REST GET /api/v1/crew/{id}/latest 200 (schema)", not problem, problem or f"ts={latest['ts']}")
    if not problem and last_ack is not None:
        ml = latest["ml"]
        ok = (
            ml["status"] in ("prediction", "low_confidence")
            and isinstance(ml["model_version"], str)
            and ml["mode"] == "ml"
            and latest["ts"] == last_ack["ts"]
            and ml["level"] == last_ack["level"]
            and ml["source"] == last_ack["source"]
        )
        emit(
            "ML prediction through the backend (final ack + latest)",
            ok,
            f"status={ml['status']} source={ml['source']} model_version={ml['model_version']} "
            f"prob={ml['prob']} level={ml['level']} ack_source={last_ack['source']}",
        )
    else:
        emit("ML prediction through the backend (final ack + latest)", False, "no latest / no ack")

    status, hist = http("GET", f"/api/v1/crew/{ML_ID}/history?limit=1000")
    if status != 200 or not isinstance(hist, list):
        emit("REST GET /api/v1/crew/{id}/history 200 (schema)", False, f"HTTP {status} {hist!r:.120}")
    else:
        problems = [p for p in map(check_dashboard, hist) if p]
        ts = [m["ts"] for m in hist] if not problems else []
        ok = not problems and len(hist) == N_READINGS and ts == sorted(ts)
        emit(
            "REST GET /api/v1/crew/{id}/history 200 (schema)",
            ok,
            problems[0] if problems else f"{len(hist)} readings, oldest first={ts == sorted(ts)}",
        )

    # Give the dashboard client a moment to drain the last frames.
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and len(dash.live) < N_READINGS and not dash.error:
        time.sleep(0.2)
    dash.stop.set()
    dash.join(5)
    problems = [p for p in map(check_dashboard, dash.live) if p]
    ok = not dash.error and len(dash.live) >= 1 and not problems
    emit(
        "dashboard ws via frontend :8080 live messages (schema)",
        ok,
        dash.error or (problems[0] if problems else f"{len(dash.live)}/{N_READINGS} live messages"),
    )


def phase_errors() -> None:
    status, body = http("GET", "/api/v1/crew/bad%20id!/latest")
    problem = check_error_body(body, "invalid_id") if status == 422 else f"HTTP {status}"
    emit("REST invalid id -> 422 invalid_id (error body)", not problem, problem or "422")

    status, body = http("PUT", f"/api/v1/crew/{ERR_ID}/baseline", {"hr": "fast"})
    problem = check_error_body(body, "validation_error") if status == 422 else f"HTTP {status}"
    if not problem and not isinstance(body["error"]["details"], list):
        problem = "details not a list"
    emit("REST invalid body -> 422 validation_error (error body)", not problem, problem or "422")

    status, body = http("GET", "/api/v1/crew/SMOKE-UNKNOWN/latest")
    problem = check_error_body(body, "not_found") if status == 404 else f"HTTP {status}"
    emit("REST unknown astronaut -> 404 not_found (error body)", not problem, problem or "404")

    with connect(INGEST_WS, open_timeout=10) as ws:
        bad = {"msg_id": "e-1", "astronaut_id": ERR_ID, "vitals": {"rr": 14}}
        reply = send_one(ws, bad)
        ok = (
            isinstance(reply, dict)
            and reply.get("type") == "error"
            and reply.get("msg_id") == "e-1"
            and not check_error_body({"error": reply.get("error")}, "invalid_message")
            and isinstance(reply["error"]["details"], list)
        )
        emit("ws invalid reading -> error invalid_message", ok, f"{reply!r:.160}")
        reply = send_one(ws, "{not json")
        ok = (
            isinstance(reply, dict)
            and reply.get("type") == "error"
            and reply.get("msg_id") is None
            and not check_error_body({"error": reply.get("error")}, "invalid_json")
        )
        emit("ws invalid JSON -> error invalid_json", ok, f"{reply!r:.160}")
        reply = send_one(ws, reading(ERR_ID, 0, float(math.floor(time.time())), "e-2"))
        problem = check_ack(reply, "e-2", ERR_ID)
        emit("ws connection stays open after errors (ack)", not problem, problem or "ack")


def phase_wait_mode(mode: str, timeout_s: float) -> None:
    deadline = time.monotonic() + timeout_s
    status, body = 0, None
    while time.monotonic() < deadline:
        try:
            status, body = http("GET", "/ready")
        except OSError as e:
            status, body = 0, str(e)
        if status == 200 and isinstance(body, dict) and body.get("mode") == mode:
            break
        time.sleep(1)
    problem = check_ready(body, mode) if status == 200 else f"HTTP {status} {body!r:.120}"
    emit(f"/ready reports mode {mode} (within {timeout_s:.0f}s)", not problem, problem or f"{body}")


def phase_safe() -> None:
    phase_wait_mode("safe", 30)
    with connect(INGEST_WS, open_timeout=10) as ws:
        reply = send_one(ws, reading(SAFE_ID, 0, float(math.floor(time.time())), "s-1"))
    problem = check_ack(reply, "s-1", SAFE_ID)
    if not problem and reply["source"] != "news2":
        problem = f"source {reply['source']} != news2"
    emit("ML down: reading still acked (source news2)", not problem, problem or f"level={reply['level']}")
    status, latest = http("GET", f"/api/v1/crew/{SAFE_ID}/latest")
    problem = check_dashboard(latest) if status == 200 else f"HTTP {status}"
    if not problem:
        ml = latest["ml"]
        if (ml["mode"], ml["source"], ml["status"]) != ("safe", "news2", "unavailable"):
            problem = f"mode/source/status {ml['mode']}/{ml['source']}/{ml['status']}"
    emit("ML down: dashboard record mode safe / news2 / unavailable", not problem, problem or "ok")
    status, body = http("GET", "/health")
    emit("ML down: backend stays up (/health 200)", status == 200, f"{status} {body}")


def counts() -> tuple[int, int]:
    status, crew = http("GET", "/api/v1/crew")
    if status != 200 or not isinstance(crew, list):
        raise RuntimeError(f"GET /api/v1/crew -> {status}")
    status, hist = http("GET", f"/api/v1/crew/{ML_ID}/history?limit=1000")
    if status != 200 or not isinstance(hist, list):
        raise RuntimeError(f"GET history -> {status}")
    return len(crew), len(hist)


def phase_counts() -> None:
    crew, hist = counts()
    emit("persisted counts before restart", True, f"crew={crew} history={hist}")


def phase_after_restart(crew_before: int, hist_before: int) -> None:
    crew, hist = counts()
    emit(
        "persisted data survives restart (counts not lower)",
        crew >= crew_before and hist >= hist_before,
        f"crew {crew_before}->{crew}, history {hist_before}->{hist}",
    )
    with connect(INGEST_WS, open_timeout=10) as ws:
        reply = send_one(ws, reading(RESTART_ID, 0, float(math.floor(time.time())), "r-1"))
    problem = check_ack(reply, "r-1", RESTART_ID)
    emit("after restart: new reading acked and stored", not problem, problem or f"source={reply['source']}")


def main(argv: list[str]) -> int:
    phase = argv[0] if argv else "main"
    try:
        if phase == "main":
            phase_rest_basics()
            phase_prediction()
        elif phase == "errors":
            phase_errors()
        elif phase == "wait_mode":
            phase_wait_mode(argv[1], float(argv[2]) if len(argv) > 2 else 60.0)
        elif phase == "safe":
            phase_safe()
        elif phase == "counts":
            phase_counts()
        elif phase == "after_restart":
            phase_after_restart(int(argv[1]), int(argv[2]))
        else:
            emit(f"smoke_ws phase {phase!r}", False, "unknown phase")
    except Exception as e:  # any crash of the client is a FAIL row, not a traceback
        emit(f"smoke_ws {phase} completed", False, f"{type(e).__name__}: {e}")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
