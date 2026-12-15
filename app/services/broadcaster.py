"""In-memory fan-out of dashboard messages to the /ws/dashboard clients.

Contract: docs/api/websockets.md §2.

- Every client gets its own bounded queue; `broadcast()` only enqueues (never awaits a slow
  socket), so one slow dashboard cannot stall ingest. The router pumps the queue to the socket.
- A client whose queue is full (slow consumer) is dropped: its queue is emptied and the
  `CLOSE` sentinel tells the router to close the socket. A client whose send fails is
  unregistered by the router.
- Snapshot on connect: `register()` loads the snapshot and enqueues it as the first frame
  while holding the same lock `broadcast()` takes, so a new client misses no message that
  is broadcast while its snapshot is being loaded (it may get the newest one twice: once in
  the snapshot and once live, which is harmless).
- Single uvicorn worker (design §1): clients live in this process only.
"""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

log = logging.getLogger(__name__)

DEFAULT_QUEUE_SIZE = 256

# Sentinel put in a client queue to ask the router to close the socket.
CLOSE: str | None = None

SnapshotLoader = Callable[[], Awaitable[list[dict[str, Any]]]]


class DashboardClient:
    """One connected dashboard: a bounded queue of serialised JSON frames."""

    def __init__(self, queue_size: int = DEFAULT_QUEUE_SIZE) -> None:
        self.queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize=queue_size)
        self.dropped = False

    def offer(self, frame: str) -> bool:
        """Enqueue a frame. False (and the client is marked dropped) when the queue is full."""
        if self.dropped:
            return False
        try:
            self.queue.put_nowait(frame)
        except asyncio.QueueFull:
            self.drop()
            return False
        return True

    def drop(self) -> None:
        """Discard pending frames and enqueue the CLOSE sentinel."""
        self.dropped = True
        while not self.queue.empty():
            self.queue.get_nowait()
        self.queue.put_nowait(CLOSE)


class Broadcaster:
    """Set of dashboard clients; broadcast JSON to all, drop slow ones."""

    def __init__(self, queue_size: int = DEFAULT_QUEUE_SIZE) -> None:
        self._queue_size = queue_size
        self._clients: set[DashboardClient] = set()
        self._lock = asyncio.Lock()

    @property
    def client_count(self) -> int:
        return len(self._clients)

    async def register(self, snapshot: SnapshotLoader) -> DashboardClient:
        """Create a client whose first frame is the snapshot array, then live messages.

        If loading the snapshot fails the client still gets `[]` and live messages (logged).
        """
        client = DashboardClient(self._queue_size)
        async with self._lock:
            try:
                messages = await snapshot()
            except Exception:
                log.exception("dashboard_snapshot_failed")
                messages = []
            client.offer(json.dumps(messages, ensure_ascii=False))
            self._clients.add(client)
        log.info("dashboard_connected", extra={"fields": {"clients": len(self._clients)}})
        return client

    def unregister(self, client: DashboardClient) -> None:
        if client in self._clients:
            self._clients.discard(client)
            log.info("dashboard_disconnected", extra={"fields": {"clients": len(self._clients)}})

    async def broadcast(self, message: dict[str, Any]) -> int:
        """Enqueue one message for every client. Returns how many clients got it."""
        frame = json.dumps(message, ensure_ascii=False)
        delivered = 0
        async with self._lock:
            for client in list(self._clients):
                if client.offer(frame):
                    delivered += 1
                else:
                    self._clients.discard(client)
                    log.warning("dashboard_client_dropped", extra={"fields": {"reason": "slow_consumer"}})
        return delivered

    def close_all(self) -> None:
        """Ask every client to close (shutdown)."""
        for client in list(self._clients):
            client.drop()
        self._clients.clear()
