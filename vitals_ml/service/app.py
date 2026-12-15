"""
ML service: vital-sign forecaster + delta + zones behind a WebSocket.

Only the backend (Core) connects to it, over the internal Docker network.
One persistent connection carries every astronaut; each message is tagged
with astronaut_id. Every incoming message gets exactly one reply.

Endpoints
  GET  /health   liveness + model version (Docker healthcheck, chaos test)
  GET  /info     window/horizon/vitals/threshold source
  WS   /ws       message contract below (see CONTRACT.md)

Environment
  ML_MODEL_PATH        default /app/models/gru_v1.pt
  ML_ZONES_PATH        default /app/models/zone_thresholds.json
  ML_MODEL_VERSION     default: checkpoint file name (e.g. gru_v1)
  ML_INCLUDE_FORECAST  "true"/"false" (default true)
  ML_TOKEN             optional shared secret; if set, WS requires header x-ml-token
  ML_MAX_SESSIONS      max concurrent astronauts (default 50)
"""
import asyncio
import json
import os
import time
from contextlib import asynccontextmanager
from typing import Literal, Optional, Union

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, status
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from vitals_forecaster import Config, GRUQuantileForecaster, VitalsPredictor, VITAL_NAMES
from vitals_forecaster.config import ZoneConfig

ID_PATTERN = r"^[A-Za-z0-9_\-]{1,64}$"


# ------------------------------------------------------------------ contract
class Vitals(BaseModel):
    model_config = ConfigDict(extra="forbid")      # catches typos like "rr" instead of "resp"
    hr: Optional[float] = None
    spo2: Optional[float] = None
    sbp: Optional[float] = None
    resp: Optional[float] = None
    temp: Optional[float] = None


class Baseline(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hr: float
    spo2: float
    sbp: float
    resp: float
    temp: float


class _Msg(BaseModel):
    model_config = ConfigDict(extra="forbid")
    msg_id: Optional[str] = Field(default=None, max_length=64)


class ReadingMsg(_Msg):
    type: Literal["reading"]
    astronaut_id: str = Field(pattern=ID_PATTERN)
    timestamp: float                                # seconds (epoch or mission clock)
    vitals: Vitals


class ResetMsg(_Msg):
    type: Literal["reset"]
    astronaut_id: str = Field(pattern=ID_PATTERN)


class BaselineMsg(_Msg):
    type: Literal["set_baseline"]
    astronaut_id: str = Field(pattern=ID_PATTERN)
    baseline: Baseline


class PingMsg(_Msg):
    type: Literal["ping"]


Incoming = TypeAdapter(Union[ReadingMsg, ResetMsg, BaselineMsg, PingMsg])


# ------------------------------------------------------------------- state
class State:
    predictor: VitalsPredictor
    model_version: str
    lock: asyncio.Lock
    started: float
    token: Optional[str]
    max_sessions: int


S = State()


def _env_bool(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes")


def load_state() -> None:
    model_path = os.getenv("ML_MODEL_PATH", "/app/models/gru_v1.pt")
    zones_path = os.getenv("ML_ZONES_PATH", "/app/models/zone_thresholds.json")
    cfg = Config()
    if os.path.exists(zones_path):
        with open(zones_path) as f:
            cfg.zones = ZoneConfig.from_dict(json.load(f))
    model = GRUQuantileForecaster.load(model_path)
    S.model_version = os.getenv("ML_MODEL_VERSION",
                                os.path.splitext(os.path.basename(model_path))[0])
    S.predictor = VitalsPredictor(cfg, model, S.model_version,
                                  include_forecast=_env_bool("ML_INCLUDE_FORECAST", True))
    S.lock = asyncio.Lock()
    S.started = time.time()
    S.token = os.getenv("ML_TOKEN") or None
    S.max_sessions = int(os.getenv("ML_MAX_SESSIONS", "50"))


@asynccontextmanager
async def lifespan(_app: FastAPI):
    load_state()
    yield


app = FastAPI(title="Space Apps — vitals ML service", lifespan=lifespan)


@app.get("/health")
def health():
    return {"status": "ok", "model_version": S.model_version,
            "sessions": len(S.predictor._sessions), "uptime_s": round(time.time() - S.started, 1)}


@app.get("/info")
def info():
    c = S.predictor.cfg
    return {"model_version": S.model_version, "vitals": VITAL_NAMES,
            "sample_rate_hz": c.stream.sample_rate_hz, "window_s": c.window.window_s,
            "horizon_s": c.window.horizon_s, "zones": c.zones.to_dict()}


# --------------------------------------------------------------- websocket
def _error(msg_id, text):
    return {"type": "error", "msg_id": msg_id, "error": text}


async def handle(raw: str) -> dict:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return _error(None, "invalid JSON")
    msg_id = data.get("msg_id") if isinstance(data, dict) else None
    try:
        msg = Incoming.validate_python(data)
    except ValidationError as e:
        return _error(msg_id, "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}"
                                        for x in e.errors()[:5]))

    if isinstance(msg, PingMsg):
        return {"type": "pong", "msg_id": msg.msg_id, "model_version": S.model_version}

    p = S.predictor
    if msg.astronaut_id not in p._sessions and len(p._sessions) >= S.max_sessions:
        return _error(msg.msg_id, "max sessions reached")

    if isinstance(msg, ResetMsg):
        p.drop(msg.astronaut_id)
        return {"type": "ack", "msg_id": msg.msg_id, "astronaut_id": msg.astronaut_id}
    if isinstance(msg, BaselineMsg):
        p.set_baseline(msg.astronaut_id, msg.baseline.model_dump())
        return {"type": "ack", "msg_id": msg.msg_id, "astronaut_id": msg.astronaut_id}

    # Reading: inference is CPU-bound, run it off the event loop so /health stays responsive.
    vitals = {k: v for k, v in msg.vitals.model_dump().items() if v is not None}
    async with S.lock:
        out = await asyncio.to_thread(p.step, msg.astronaut_id, msg.timestamp, vitals)
    if out is None:
        return {"type": "skipped", "msg_id": msg.msg_id, "astronaut_id": msg.astronaut_id}
    kind = "prediction" if out["status"] == "ok" else "warming_up"
    return {"type": kind, "msg_id": msg.msg_id, **out}


@app.websocket("/ws")
async def ws(websocket: WebSocket):
    if S.token and websocket.headers.get("x-ml-token") != S.token:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return
    await websocket.accept()
    try:
        while True:
            raw = await websocket.receive_text()
            if len(raw) > 16_384:
                await websocket.send_json(_error(None, "message too large"))
                continue
            await websocket.send_json(await handle(raw))
    except WebSocketDisconnect:
        pass
