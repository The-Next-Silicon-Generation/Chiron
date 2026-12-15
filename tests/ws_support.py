"""Shared helpers for the I3 tests (ingest, dashboard, crew REST, pipeline). Not a test module.

- `recv` / `recv_json` / `expect_silence` / `expect_close`: read a Starlette TestClient websocket
  with a timeout, so a missing reply fails the test instead of hanging it (TestClient's own
  receive() blocks forever).
- `reading(...)`: a valid ingest message (docs/api/websockets.md §1.1).
- `StubML`: in-process stand-in for app.state.ml with scripted MLOutcome replies, call
  recording and an optional gate that holds chosen readings (ordering tests).
- `query` / fail-trigger helpers: inspect the SQLite file directly and inject a database
  failure on the triage_events insert (D25 atomicity tests) whatever repo method writes it.
- `openapi_validate`: validate a JSON body against a docs/api/openapi.yaml component.
"""

import asyncio
import json
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import anyio

from app.adapters.ml_client import MLOutcome

ROOT = Path(__file__).resolve().parents[1]
OPENAPI_PATH = ROOT / "docs" / "api" / "openapi.yaml"

NORMAL = {"hr": 72, "spo2": 98, "sbp": 118, "resp": 14, "temp": 36.7}  # NEWS2 total 0, level 0
T0 = 1731672000.0  # epoch seconds

ACK_KEYS = {"type", "msg_id", "astronaut_id", "ts", "level", "level_name", "source"}
WS_ERROR_KEYS = {"type", "msg_id", "error"}


# ------------------------------------------------------------------ ingest messages
def reading(
    astronaut_id: str = "A-01",
    *,
    msg_id: str | None = None,
    timestamp: float | None = T0,
    name: str | None = None,
    vitals: dict[str, Any] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """A valid ingest message. timestamp=None omits it (server receive time is used)."""
    msg: dict[str, Any] = {"astronaut_id": astronaut_id, "vitals": dict(NORMAL if vitals is None else vitals)}
    if msg_id is not None:
        msg["msg_id"] = msg_id
    if timestamp is not None:
        msg["timestamp"] = timestamp
    if name is not None:
        msg["name"] = name
    msg.update(extra)
    return msg


def prediction(
    level: int = 1,
    source: str = "ml",
    confidence: float = 0.834,
    per_vital: dict[str, str] | None = None,
    model_version: str = "gru_v1",
    msg_id: str | None = "m1",
) -> dict[str, Any]:
    """ML `prediction` reply (vitals_ml/CONTRACT.md v1 shape, forecast off)."""
    return {
        "type": "prediction",
        "msg_id": msg_id,
        "astronaut_id": "A-01",
        "timestamp": T0,
        "model_version": model_version,
        "status": "ok",
        "delta": {"per_vital": {}, "confidence": confidence},
        "zone": {
            "overall": "watch",
            "level": level,
            "per_vital": dict.fromkeys(NORMAL, "normal") if per_vital is None else per_vital,
            "recommended_source": source,
            "low_confidence": source != "ml",
        },
    }


# ------------------------------------------------------------------ TestClient websockets
def recv(ws: Any, timeout: float = 5.0) -> dict[str, Any]:
    """Next raw ASGI message sent by the app to this TestClient websocket (fails on timeout)."""

    async def _receive() -> dict[str, Any]:
        with anyio.fail_after(timeout):
            return await ws._send_rx.receive()

    return ws.portal.call(_receive)


def recv_json(ws: Any, timeout: float = 5.0) -> Any:
    """Next text frame as JSON. Fails if the server closed the socket instead."""
    message = recv(ws, timeout)
    assert message["type"] == "websocket.send", f"expected a frame, got {message!r}"
    assert message.get("text") is not None, f"expected a text frame, got {message!r}"
    return json.loads(message["text"])


def expect_silence(ws: Any, timeout: float = 0.2) -> None:
    """Assert the server sends nothing within `timeout` seconds."""
    try:
        message = recv(ws, timeout)
    except TimeoutError:
        return
    raise AssertionError(f"unexpected message from the server: {message!r}")


def expect_close(ws: Any, code: int, timeout: float = 5.0) -> None:
    """Assert the next message is a server-side close with `code`."""
    message = recv(ws, timeout)
    assert message["type"] == "websocket.close", f"expected a close, got {message!r}"
    assert message.get("code") == code


def wait_until(predicate: Callable[[], bool], timeout: float = 5.0, step: float = 0.01) -> None:
    """Poll (from the test thread) until `predicate()` is true. Fails on timeout."""
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError(f"condition not met within {timeout} s")
        time.sleep(step)


def live_task_names(client: Any) -> list[str]:
    """Names of the not-done asyncio tasks of the TestClient app loop."""

    async def _names() -> list[str]:
        return [t.get_name() for t in asyncio.all_tasks() if not t.done()]

    return client.portal.call(_names)


# ------------------------------------------------------------------ ML stand-in
class StubML:
    """app.state.ml stand-in. `reply(astronaut_id, ts, vitals)` returns the MLOutcome to give.

    - `readings` / `baselines` record every call in arrival order (recorded on entry).
    - `hold_ts`: readings with these timestamps wait until `release()` is awaited in the app loop.
    - `raise_on_reading` / `raise_on_baseline`: the call raises RuntimeError.
    """

    def __init__(
        self,
        reply: Callable[[str, float, dict[str, Any]], MLOutcome] | None = None,
        *,
        connected: bool = True,
        model_version: str | None = "gru_v1",
        baseline_outcome: MLOutcome | None = None,
    ) -> None:
        self.connected = connected
        self.model_version = model_version
        self._reply = reply or (lambda a, t, v: MLOutcome(None, "disconnected"))
        self.baseline_outcome = baseline_outcome or MLOutcome(None, "disconnected")
        self.readings: list[tuple[str, float, dict[str, Any]]] = []
        self.finished: list[float] = []
        self.baselines: list[tuple[str, dict[str, float]]] = []
        self.hold_ts: set[float] = set()
        self.raise_on_reading = False
        self.raise_on_baseline = False
        self._gate: asyncio.Event | None = None
        self._released = False

    async def send_reading(self, astronaut_id: str, timestamp: float, vitals: Any) -> MLOutcome:
        self.readings.append((astronaut_id, timestamp, dict(vitals)))
        if timestamp in self.hold_ts and not self._released:
            if self._gate is None:
                self._gate = asyncio.Event()
            await self._gate.wait()
        if self.raise_on_reading:
            raise RuntimeError("stub ML failure")
        outcome = self._reply(astronaut_id, timestamp, dict(vitals))
        self.finished.append(timestamp)
        return outcome

    async def set_baseline(self, astronaut_id: str, baseline: Any) -> MLOutcome:
        self.baselines.append((astronaut_id, dict(baseline)))
        if self.raise_on_baseline:
            raise RuntimeError("stub ML failure")
        return self.baseline_outcome

    async def release(self) -> None:
        """Let held readings continue (await it in the app loop)."""
        self._released = True
        if self._gate is not None:
            self._gate.set()


# ------------------------------------------------------------------ SQLite inspection
def query(db_path: str, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    conn = sqlite3.connect(db_path, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()


def count(db_path: str, table: str) -> int:
    assert table in {"astronauts", "baselines", "readings", "triage_events"}
    return query(db_path, f"SELECT COUNT(*) AS n FROM {table}")[0]["n"]  # noqa: S608 - fixed names


_FAIL_TRIGGER = (
    "CREATE TRIGGER test_fail_triage BEFORE INSERT ON triage_events "
    "BEGIN SELECT RAISE(ABORT, 'injected triage insert failure'); END"
)


def install_triage_failure(db_path: str) -> None:
    """Every INSERT into triage_events fails from now on (database-level injection)."""
    conn = sqlite3.connect(db_path, timeout=5.0)
    try:
        conn.execute(_FAIL_TRIGGER)
        conn.commit()
    finally:
        conn.close()


def remove_triage_failure(db_path: str) -> None:
    conn = sqlite3.connect(db_path, timeout=5.0)
    try:
        conn.execute("DROP TRIGGER IF EXISTS test_fail_triage")
        conn.commit()
    finally:
        conn.close()


# ------------------------------------------------------------------ OpenAPI
_COMPONENTS: dict[str, Any] | None = None


def openapi_validate(instance: Any, component: str) -> None:
    """Validate `instance` against components.schemas[component] of docs/api/openapi.yaml."""
    global _COMPONENTS
    import yaml
    from test_contracts import validate

    if _COMPONENTS is None:
        _COMPONENTS = yaml.safe_load(OPENAPI_PATH.read_text(encoding="utf-8"))["components"]["schemas"]
    validate(instance, {"$ref": f"#/components/schemas/{component}"}, _COMPONENTS)
