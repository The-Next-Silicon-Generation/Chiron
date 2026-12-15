"""Scriptable fake vitals_ml websocket server for the ML client tests (T001 I2, R2).

Protocol: vitals_ml/CONTRACT.md v1 (Chiron notes: docs/api/websockets.md §3).

- `FakeML` runs `websockets.asyncio.server` on 127.0.0.1 with an ephemeral port inside the
  test's event loop: `async with FakeML() as fake: ... fake.url ...`.
- Default replies follow the real service: ping -> pong (model_version), set_baseline / reset
  -> ack, reading -> warming_up, anything else -> error.
- Per test scripting: `fake.scripts[type] = fn(msg)` where fn returns a reply dict, a raw
  string, a list of replies, or None (= hold, no reply). `fn` may be async (awaited inline,
  so later messages of that connection wait, as with the real in-order service).
- `fake.send(reply)` pushes any frame (out-of-order replies, null / unknown msg_id).
- `fake.drop()` closes the current connection; `fake.reject_status = 403` refuses the
  handshake with an HTTP status via process_request.
- Every handshake (accepted or not) is recorded with its headers; every message is recorded
  per connection. `wait_for(predicate)` waits on a condition notified on every event.
- `ThreadedFakeML` runs the same server in its own loop/thread, for TestClient lifespans.

The server uses a silent dedicated logger: its DEBUG lines would contain the client's
x-ml-token header and must not pollute the client-side log assertions.
"""

import asyncio
import contextlib
import inspect
import json
import logging
import socket
import threading
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any

from websockets.asyncio.server import Server, ServerConnection, serve
from websockets.exceptions import ConnectionClosed

_SERVER_LOG = logging.getLogger("tests.fake_ml.server")
_SERVER_LOG.propagate = False
_SERVER_LOG.addHandler(logging.NullHandler())
_SERVER_LOG.setLevel(logging.CRITICAL)

Reply = dict[str, Any] | list[Any] | str | None
Script = Callable[[dict[str, Any]], Reply | Awaitable[Reply]]


def closed_port_url() -> str:
    """ws:// URL on 127.0.0.1 with a port nothing listens on (connection refused)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return f"ws://127.0.0.1:{port}/ws"


async def eventually(predicate: Callable[[], bool], timeout: float = 3.0, step: float = 0.005) -> None:
    """Wait until `predicate()` is true (for client-side state that has no event). Fails on timeout."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError(f"condition not met within {timeout} s")
        await asyncio.sleep(step)


@dataclass
class Handshake:
    """One opening handshake seen by the server (accepted or rejected)."""

    path: str
    headers: dict[str, str]  # lower-case header names
    rejected: int | None
    at: float  # loop time


@dataclass
class Conn:
    """One accepted connection and the messages it received, in order."""

    index: int
    ws: ServerConnection
    headers: dict[str, str]
    messages: list[dict[str, Any]] = field(default_factory=list)
    closed: bool = False

    def types(self) -> list[str]:
        return [str(m.get("type")) for m in self.messages]


class FakeML:
    """Scriptable vitals_ml stand-in (see module docstring)."""

    def __init__(self, model_version: str = "gru_v1") -> None:
        self.model_version = model_version
        self.scripts: dict[str, Script] = {}
        self.reject_status: int | None = None
        self.handshakes: list[Handshake] = []
        self.connections: list[Conn] = []
        self.received: list[dict[str, Any]] = []
        self.url = ""
        self._server: Server | None = None
        self._cond: asyncio.Condition | None = None

    # ------------------------------------------------------------ lifecycle
    async def __aenter__(self) -> "FakeML":
        self._cond = asyncio.Condition()
        self._server = await serve(
            self._handler,
            "127.0.0.1",
            0,
            process_request=self._process_request,
            ping_interval=None,
            logger=_SERVER_LOG,
        )
        port = self._server.sockets[0].getsockname()[1]
        self.url = f"ws://127.0.0.1:{port}/ws"
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()

    async def close(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(server.wait_closed(), 5.0)

    # ------------------------------------------------------------ scripting helpers
    def hold(self, kind: str) -> None:
        """Never reply to messages of this type (tests reply with `send`)."""
        self.scripts[kind] = lambda msg: None

    def default_reply(self, msg: dict[str, Any]) -> dict[str, Any]:
        kind, msg_id = msg.get("type"), msg.get("msg_id")
        if kind == "ping":
            return {"type": "pong", "msg_id": msg_id, "model_version": self.model_version}
        if kind in ("set_baseline", "reset"):
            return {"type": "ack", "msg_id": msg_id, "astronaut_id": msg.get("astronaut_id")}
        if kind == "reading":
            return {
                "type": "warming_up",
                "msg_id": msg_id,
                "astronaut_id": msg.get("astronaut_id"),
                "timestamp": msg.get("timestamp"),
            }
        return {"type": "error", "msg_id": msg_id, "error": f"unknown type {kind!r}"}

    @property
    def last(self) -> Conn:
        return self.connections[-1]

    def messages(self, kind: str | None = None, astronaut_id: str | None = None) -> list[dict[str, Any]]:
        return [
            m
            for m in self.received
            if (kind is None or m.get("type") == kind)
            and (astronaut_id is None or m.get("astronaut_id") == astronaut_id)
        ]

    async def wait_for(self, predicate: Callable[[], bool], timeout: float = 3.0) -> None:
        """Wait until `predicate()` holds; re-checked on every handshake / message / close."""
        assert self._cond is not None, "server not started"
        async with self._cond:
            await asyncio.wait_for(self._cond.wait_for(predicate), timeout)

    async def wait_messages(self, kind: str, count: int = 1, timeout: float = 3.0) -> list[dict[str, Any]]:
        await self.wait_for(lambda: len(self.messages(kind)) >= count, timeout)
        return self.messages(kind)

    async def wait_connections(self, count: int, timeout: float = 3.0) -> None:
        await self.wait_for(lambda: len(self.connections) >= count, timeout)

    async def send(self, reply: Reply, conn: Conn | None = None) -> None:
        """Push a frame to a connection (default: the latest one)."""
        await self._send((conn or self.last).ws, reply)

    async def drop(self, conn: Conn | None = None) -> None:
        """Close a connection from the server side (default: the latest one)."""
        target = conn or self.last
        with contextlib.suppress(Exception):
            await target.ws.close()
        await self.wait_for(lambda: target.closed)

    # ------------------------------------------------------------ server internals
    async def _notify(self) -> None:
        assert self._cond is not None
        async with self._cond:
            self._cond.notify_all()

    async def _process_request(self, connection: ServerConnection, request: Any) -> Any:
        headers = {str(k).lower(): str(v) for k, v in request.headers.raw_items()}
        loop = asyncio.get_running_loop()
        self.handshakes.append(Handshake(request.path, headers, self.reject_status, loop.time()))
        await self._notify()
        if self.reject_status is not None:
            return connection.respond(self.reject_status, "rejected\n")
        return None

    async def _handler(self, ws: ServerConnection) -> None:
        headers = {str(k).lower(): str(v) for k, v in ws.request.headers.raw_items()}
        conn = Conn(index=len(self.connections), ws=ws, headers=headers)
        self.connections.append(conn)
        await self._notify()
        try:
            async for raw in ws:
                try:
                    msg = json.loads(raw)
                except ValueError:
                    msg = {"type": None, "_raw": raw}
                if not isinstance(msg, dict):
                    msg = {"type": None, "_raw": raw}
                conn.messages.append(msg)
                self.received.append(msg)
                await self._notify()
                script = self.scripts.get(str(msg.get("type")))
                reply = script(msg) if script is not None else self.default_reply(msg)
                if inspect.isawaitable(reply):
                    reply = await reply
                await self._send(ws, reply)
        except ConnectionClosed:
            pass
        finally:
            conn.closed = True
            await self._notify()

    @staticmethod
    async def _send(ws: ServerConnection, reply: Reply) -> None:
        if reply is None:
            return
        frames = reply if isinstance(reply, list) else [reply]
        for frame in frames:
            with contextlib.suppress(ConnectionClosed):
                await ws.send(frame if isinstance(frame, str) else json.dumps(frame))


class ThreadedFakeML:
    """FakeML on its own event loop thread (for TestClient, which runs the app in another loop)."""

    def __init__(self, **kwargs: Any) -> None:
        self.fake = FakeML(**kwargs)
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name="fake-ml", daemon=True)

    def __enter__(self) -> "ThreadedFakeML":
        self._thread.start()
        self.call(self.fake.__aenter__())
        return self

    def __exit__(self, *exc_info: object) -> None:
        try:
            self.call(self.fake.close())
        finally:
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(5.0)
            self._loop.close()

    @property
    def url(self) -> str:
        return self.fake.url

    def call(self, coro: Coroutine[Any, Any, Any], timeout: float = 10.0) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout)

    def wait_for(self, predicate: Callable[[], bool], timeout: float = 5.0) -> None:
        self.call(self.fake.wait_for(predicate, timeout), timeout + 1.0)
