"""Predictive ML adapter: one persistent websocket to the vitals_ml service (D6).

Normative protocol: vitals_ml/CONTRACT.md v1; Chiron specifics: docs/api/websockets.md §3.

- Background task connects to ML_URL (header `x-ml-token` only when ML_TOKEN is non-empty).
  `start()` never blocks or fails when the ML service is unreachable: the backend runs in
  safe mode (NEWS2 only) until the connection is up.
- On every (re)connect: ping -> pong sets `model_version`, then every stored baseline is
  re-sent with `set_baseline` (baselines come from an async provider callable).
- Requests carry a uuid4-hex `msg_id`. Replies are matched by `msg_id` (dict) with a FIFO
  fallback: an `error` reply with `msg_id: null` resolves the oldest pending request;
  an unknown `msg_id` is logged and dropped.
- No reply within ML_TIMEOUT_S -> outcome "timeout" (request removed from the dict and
  the FIFO); 3 consecutive timeouts -> close + reconnect.
- Reconnect backoff 0.5 s doubling up to ML_RECONNECT_MAX_S. Heartbeat ping every
  ML_PING_INTERVAL_S.
- Socket drop -> `connected` False (safe mode) and pending requests fail immediately.
- Handshake refused with HTTP 403 (bad token) -> log `ml_auth_failed`, stay safe, keep retrying.
- `error` "max sessions reached" -> returned as an error reply (NEWS2), warned once per astronaut.
- `reset()` exists for a follow-up task; T001 never calls it.
- Secrets: the websockets library gets a dedicated logger pinned to >= INFO, so the
  handshake headers (x-ml-token) and frame payloads it logs at DEBUG are never emitted,
  whatever LOG_LEVEL is. Chiron log lines never include the token or the headers dict.
"""

import asyncio
import contextlib
import json
import logging
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus

from app.config import Settings
from app.schemas import VITAL_NAMES

log = logging.getLogger(__name__)
# Logger handed to websockets.connect(). Its level is pinned to max(INFO, our level) before
# every connect so DEBUG lines (request headers incl. x-ml-token, frame payloads) never print.
_ws_log = logging.getLogger(f"{__name__}.websockets")

BACKOFF_START_S = 0.5
MAX_CONSECUTIVE_TIMEOUTS = 3
MAX_SESSIONS_ERROR = "max sessions reached"

UnavailableReason = Literal["disconnected", "timeout", "connection_lost"]

# Async callable returning (astronaut_id, baseline{hr,spo2,sbp,resp,temp}) pairs.
BaselineProvider = Callable[[], Awaitable[Iterable[tuple[str, Mapping[str, float]]]]]


@dataclass(frozen=True)
class MLOutcome:
    """Result of one request. `reply` is the ML reply dict, or None when the ML did not answer."""

    reply: dict[str, Any] | None
    reason: UnavailableReason | None = None

    @property
    def available(self) -> bool:
        return self.reply is not None


class MLClient(Protocol):
    """Port of the predictive ML service used by the pipeline and /ready."""

    @property
    def connected(self) -> bool: ...

    @property
    def model_version(self) -> str | None: ...

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def send_reading(
        self, astronaut_id: str, timestamp: float, vitals: Mapping[str, float | None]
    ) -> MLOutcome: ...

    async def set_baseline(self, astronaut_id: str, baseline: Mapping[str, float]) -> MLOutcome: ...

    async def reset(self, astronaut_id: str) -> MLOutcome: ...


class _Unavailable(Exception):
    """A pending request failed because the connection went away."""


class WsMLClient:
    """MLClient over websockets (websockets==17.4, asyncio implementation)."""

    def __init__(
        self,
        url: str,
        token: str = "",
        timeout_s: float = 2.0,
        ping_interval_s: float = 10.0,
        reconnect_max_s: float = 15.0,
        baseline_provider: BaselineProvider | None = None,
    ) -> None:
        self._url = url
        self._token = token
        self._timeout_s = timeout_s
        self._ping_interval_s = ping_interval_s
        self._reconnect_max_s = reconnect_max_s
        self._baseline_provider = baseline_provider

        self._ws: ClientConnection | None = None
        self._connected = False
        self._model_version: str | None = None
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._fifo: deque[str] = deque()
        self._send_lock = asyncio.Lock()
        self._consecutive_timeouts = 0
        self._max_sessions_warned: set[str] = set()
        self._runner: asyncio.Task[None] | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._stopping = False
        # Baseline race (reviewer I2 #5): from the moment the socket is open until `connected`
        # is True we are "handshaking". set_baseline() calls in that window are queued here
        # (latest per astronaut) and drained after the provider resend, right before
        # `connected = True` with no await in between, so none is lost and the newest wins.
        self._handshaking = False
        self._late_baselines: dict[str, dict[str, Any]] = {}

    @classmethod
    def from_settings(
        cls, settings: Settings, baseline_provider: BaselineProvider | None = None
    ) -> "WsMLClient":
        return cls(
            url=settings.ml_url,
            token=settings.ml_token,
            timeout_s=settings.ml_timeout_s,
            ping_interval_s=settings.ml_ping_interval_s,
            reconnect_max_s=settings.ml_reconnect_max_s,
            baseline_provider=baseline_provider,
        )

    # ------------------------------------------------------------ public API
    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def model_version(self) -> str | None:
        return self._model_version

    async def start(self) -> None:
        """Start the background connection task. Returns immediately."""
        if self._runner is not None and not self._runner.done():
            return
        self._stopping = False
        self._runner = asyncio.create_task(self._run(), name="ml-client")

    async def stop(self) -> None:
        """Stop the background task, close the socket and fail pending requests."""
        self._stopping = True
        runner, self._runner = self._runner, None
        if runner is not None:
            runner.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await runner
        close_task, self._close_task = self._close_task, None
        if close_task is not None:
            if not close_task.done():
                close_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await close_task
        self._connected = False
        self._handshaking = False
        self._late_baselines.clear()
        self._fail_pending()

    async def send_reading(
        self, astronaut_id: str, timestamp: float, vitals: Mapping[str, float | None]
    ) -> MLOutcome:
        """Send one reading (non-null vitals only). Never raises for ML-side failures."""
        message = {
            "type": "reading",
            "astronaut_id": astronaut_id,
            "timestamp": float(timestamp),
            "vitals": {v: vitals[v] for v in VITAL_NAMES if vitals.get(v) is not None},
        }
        outcome = await self._request(message)
        reply = outcome.reply
        if reply is not None and reply.get("type") == "error" and reply.get("error") == MAX_SESSIONS_ERROR:
            if astronaut_id not in self._max_sessions_warned:
                self._max_sessions_warned.add(astronaut_id)
                log.warning("ml_max_sessions", extra={"fields": {"astronaut_id": astronaut_id}})
        return outcome

    async def set_baseline(self, astronaut_id: str, baseline: Mapping[str, float]) -> MLOutcome:
        """Send a flight-surgeon baseline.

        Callers persist the baseline first. When disconnected it reaches the ML through the
        baseline provider on the next connect; during a (re)connect handshake it is queued and
        sent right after the provider resend (outcome "disconnected" in both cases).
        """
        message = _baseline_message(astronaut_id, baseline)
        if self._handshaking and not self._connected:
            self._late_baselines[astronaut_id] = message
            return MLOutcome(None, "disconnected")
        return await self._request(message)

    async def reset(self, astronaut_id: str) -> MLOutcome:
        """Drop the ML session of an astronaut. Not used in T001 (follow-up)."""
        return await self._request({"type": "reset", "astronaut_id": astronaut_id})

    # ------------------------------------------------------------ requests
    async def _request(self, message: dict[str, Any], *, during_handshake: bool = False) -> MLOutcome:
        ws = self._ws
        if ws is None or not (self._connected or during_handshake):
            return MLOutcome(None, "disconnected")

        msg_id = uuid.uuid4().hex
        payload = json.dumps({**message, "msg_id": msg_id})
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        async with self._send_lock:  # register + send atomically so the FIFO matches send order
            self._pending[msg_id] = future
            self._fifo.append(msg_id)
            try:
                await ws.send(payload)
            except ConnectionClosed:
                self._forget(msg_id)
                return MLOutcome(None, "connection_lost")
            except asyncio.CancelledError:
                self._forget(msg_id)
                raise

        try:
            reply = await asyncio.wait_for(future, self._timeout_s)
        except asyncio.CancelledError:
            self._forget(msg_id)  # caller cancelled: leave nothing behind in the dict / FIFO
            raise
        except TimeoutError:
            self._forget(msg_id)  # rec. B: remove from the dict AND the FIFO
            self._on_timeout(ws, message.get("type"))
            return MLOutcome(None, "timeout")
        except _Unavailable:
            return MLOutcome(None, "connection_lost")
        return MLOutcome(reply)

    def _forget(self, msg_id: str) -> None:
        self._pending.pop(msg_id, None)
        with contextlib.suppress(ValueError):
            self._fifo.remove(msg_id)

    def _on_timeout(self, ws: ClientConnection, kind: Any) -> None:
        self._consecutive_timeouts += 1
        log.warning(
            "ml_timeout",
            extra={"fields": {"type": kind, "consecutive": self._consecutive_timeouts}},
        )
        if self._consecutive_timeouts >= MAX_CONSECUTIVE_TIMEOUTS and ws is self._ws:
            log.warning(
                "ml_reconnect_after_timeouts", extra={"fields": {"timeouts": self._consecutive_timeouts}}
            )
            self._consecutive_timeouts = 0
            self._connected = False  # safe mode right away; the runner reconnects
            self._close_task = asyncio.get_running_loop().create_task(ws.close())
            self._close_task.add_done_callback(_consume_task_exception)

    def _fail_pending(self) -> None:
        pending, self._pending = self._pending, {}
        self._fifo.clear()
        for future in pending.values():
            if not future.done():
                future.set_exception(_Unavailable("connection lost"))

    # ------------------------------------------------------------ replies
    def _dispatch(self, raw: str | bytes) -> None:
        try:
            reply = json.loads(raw)
        except (TypeError, ValueError):
            log.warning("ml_reply_invalid_json")
            return
        if not isinstance(reply, dict):
            log.warning("ml_reply_not_object")
            return

        msg_id = reply.get("msg_id")
        if msg_id is None:
            # e.g. {"type":"error","msg_id":null} for invalid JSON / too large: oldest pending request.
            while self._fifo and self._fifo[0] not in self._pending:
                self._fifo.popleft()
            if not self._fifo:
                log.warning(
                    "ml_reply_unmatched", extra={"fields": {"msg_id": None, "type": reply.get("type")}}
                )
                return
            msg_id = self._fifo.popleft()
            future = self._pending.pop(msg_id)
        else:
            future = self._pending.pop(msg_id, None) if isinstance(msg_id, str) else None
            if future is None:
                log.warning(
                    "ml_reply_unmatched", extra={"fields": {"msg_id": msg_id, "type": reply.get("type")}}
                )
                return
            with contextlib.suppress(ValueError):
                self._fifo.remove(msg_id)

        self._consecutive_timeouts = 0
        if not future.done():
            future.set_result(reply)

    async def _reader(self, ws: ClientConnection) -> None:
        with contextlib.suppress(ConnectionClosed):
            async for raw in ws:
                self._dispatch(raw)

    # ------------------------------------------------------------ connection lifecycle
    async def _run(self) -> None:
        delay = BACKOFF_START_S
        while not self._stopping:
            was_connected = False
            try:
                was_connected = await self._session()
            except asyncio.CancelledError:
                raise
            except InvalidStatus as exc:
                status = exc.response.status_code
                if status == 403:
                    log.warning("ml_auth_failed", extra={"fields": {"url": self._url, "status": status}})
                else:
                    log.warning("ml_connect_failed", extra={"fields": {"url": self._url, "error": str(exc)}})
            except (OSError, TimeoutError, InvalidHandshake, ConnectionClosed, _Unavailable) as exc:
                log.warning(
                    "ml_connect_failed",
                    extra={"fields": {"url": self._url, "error": f"{type(exc).__name__}: {exc}"}},
                )
            except Exception:
                log.exception("ml_client_error", extra={"fields": {"url": self._url}})

            if self._stopping:
                break
            if was_connected:
                delay = BACKOFF_START_S
            log.info("ml_reconnect_scheduled", extra={"fields": {"delay_s": delay}})
            await asyncio.sleep(delay)
            delay = min(delay * 2, self._reconnect_max_s)

    async def _session(self) -> bool:
        """One connection: handshake, ping, baselines, then serve until the socket closes.

        Returns True if the connection reached the connected state.
        """
        headers = {"x-ml-token": self._token} if self._token else None
        _ws_log.setLevel(max(logging.INFO, log.getEffectiveLevel()))
        ws = await connect(
            self._url,
            additional_headers=headers,
            logger=_ws_log,
            proxy=None,
            open_timeout=max(self._timeout_s, 5.0),
            ping_interval=None,  # application-level ping (CONTRACT v1) is the heartbeat
            close_timeout=self._timeout_s,
        )
        self._ws = ws
        self._consecutive_timeouts = 0
        # Enter "handshaking" before the provider loads, so every baseline persisted after the
        # load is queued; drop older queued entries (the provider has them from the store).
        self._late_baselines.clear()
        self._handshaking = True
        reader = asyncio.create_task(self._reader(ws), name="ml-client-reader")
        heartbeat: asyncio.Task[None] | None = None
        reached = False
        reader_awaited = False  # D23: a reader failure re-raised by `await reader` is logged by _run
        try:
            if not await self._ping(during_handshake=True):
                raise _Unavailable("no pong after connect")
            await self._resend_baselines()
            await self._send_late_baselines()
            # No await between the empty-queue check above and this line: no baseline is lost.
            self._handshaking = False
            self._connected = True
            reached = True
            log.info(
                "ml_connected", extra={"fields": {"url": self._url, "model_version": self._model_version}}
            )
            heartbeat = asyncio.create_task(self._heartbeat(), name="ml-client-heartbeat")
            # D23: a heartbeat failure is retrieved and logged once, as soon as it happens.
            heartbeat.add_done_callback(_consume_task_exception)
            reader_awaited = True
            await reader
        finally:
            if reached and not self._stopping:
                log.warning("ml_disconnected", extra={"fields": {"url": self._url}})
            self._connected = False
            self._handshaking = False
            self._ws = None
            if heartbeat is not None and not heartbeat.done():
                heartbeat.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await heartbeat
            # (a finished heartbeat was already handled by its done-callback)
            if not reader.done():
                reader.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await reader
            elif reader_awaited:
                # `await reader` re-raised any failure to _run, which logs it: retrieve silently.
                if not reader.cancelled():
                    reader.exception()
            else:
                _consume_task_exception(reader)  # finished on its own before being awaited
            self._fail_pending()
            with contextlib.suppress(Exception):
                await ws.close()
        return reached

    async def _ping(self, *, during_handshake: bool = False) -> bool:
        outcome = await self._request({"type": "ping"}, during_handshake=during_handshake)
        reply = outcome.reply
        if reply is None or reply.get("type") != "pong":
            return False
        version = reply.get("model_version")
        if isinstance(version, str):
            self._model_version = version
        return True

    async def _heartbeat(self) -> None:
        while True:
            await asyncio.sleep(self._ping_interval_s)
            await self._ping()

    async def _resend_baselines(self) -> None:
        if self._baseline_provider is None:
            return
        try:
            baselines = list(await self._baseline_provider())
        except Exception:
            log.exception("ml_baselines_load_failed")
            return
        for astronaut_id, values in baselines:
            outcome = await self._request(_baseline_message(astronaut_id, values), during_handshake=True)
            reply = outcome.reply
            if reply is None or reply.get("type") != "ack":
                log.warning(
                    "ml_baseline_resend_failed",
                    extra={
                        "fields": {
                            "astronaut_id": astronaut_id,
                            "reason": outcome.reason,
                            "reply_type": None if reply is None else reply.get("type"),
                        }
                    },
                )
                if reply is None and outcome.reason != "timeout":
                    raise _Unavailable("connection lost while re-sending baselines")
        if baselines:
            log.info("ml_baselines_resent", extra={"fields": {"count": len(baselines)}})

    async def _send_late_baselines(self) -> None:
        """Send baselines queued by set_baseline() during the handshake (newest per astronaut)."""
        while self._late_baselines:
            astronaut_id = next(iter(self._late_baselines))
            message = self._late_baselines.pop(astronaut_id)
            outcome = await self._request(message, during_handshake=True)
            reply = outcome.reply
            if reply is None or reply.get("type") != "ack":
                log.warning(
                    "ml_baseline_resend_failed",
                    extra={
                        "fields": {
                            "astronaut_id": astronaut_id,
                            "reason": outcome.reason,
                            "reply_type": None if reply is None else reply.get("type"),
                        }
                    },
                )
                if reply is None and outcome.reason != "timeout":
                    raise _Unavailable("connection lost while sending queued baselines")


def _consume_task_exception(task: asyncio.Task[Any]) -> None:
    """Retrieve a finished task's exception (avoids 'Task exception was never retrieved')."""
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.warning(
            "ml_task_failed",
            extra={"fields": {"task": task.get_name(), "error": f"{type(exc).__name__}: {exc}"}},
        )


def _baseline_message(astronaut_id: str, baseline: Mapping[str, float]) -> dict[str, Any]:
    return {
        "type": "set_baseline",
        "astronaut_id": astronaut_id,
        "baseline": {v: float(baseline[v]) for v in VITAL_NAMES},
    }
