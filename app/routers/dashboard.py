"""WS /ws/dashboard — backend -> frontend push (docs/api/websockets.md §2).

On connect: one snapshot frame (JSON array, latest message of every astronaut with a triaged
reading, `[]` if none), then one JSON object per triaged reading. Server -> client only:
inbound frames are read and ignored (reading them is how a disconnect is detected).
A slow client (full queue, or one send taking longer than SEND_TIMEOUT_S) is closed with
code 1013 (try again later).
"""

import asyncio
import contextlib
import logging
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from pydantic import ValidationError

from app.services import frontend_mapper
from app.services.broadcaster import CLOSE, Broadcaster, DashboardClient

log = logging.getLogger(__name__)

router = APIRouter()

CLOSE_SLOW_CONSUMER = 1013
SEND_TIMEOUT_S = 5.0  # a send that takes longer closes the client (same code as a full queue)


async def snapshot(state: Any) -> list[dict[str, Any]]:
    """Latest dashboard message of every astronaut (stored records that break the contract are skipped)."""
    repo = getattr(state, "repo", None)
    if repo is None:
        return []
    messages: list[dict[str, Any]] = []
    for record in await repo.latest_all():
        try:
            messages.append(frontend_mapper.from_record(record))
        except ValidationError:
            log.warning(
                "dashboard_snapshot_record_invalid", extra={"fields": {"reading_id": record.reading_id}}
            )
    return messages


async def _pump(websocket: WebSocket, client: DashboardClient) -> None:
    """Send queued frames until the CLOSE sentinel or a send failure."""
    while True:
        frame = await client.queue.get()
        if frame is CLOSE:
            with contextlib.suppress(Exception):
                await websocket.close(code=CLOSE_SLOW_CONSUMER)
            return
        try:
            await asyncio.wait_for(websocket.send_text(frame), timeout=SEND_TIMEOUT_S)
        except TimeoutError:
            log.warning("dashboard_send_timeout", extra={"fields": {"timeout_s": SEND_TIMEOUT_S}})
            with contextlib.suppress(Exception):
                await asyncio.wait_for(websocket.close(code=CLOSE_SLOW_CONSUMER), timeout=SEND_TIMEOUT_S)
            return


async def _drain(websocket: WebSocket) -> None:
    """Read and ignore inbound frames; return on disconnect."""
    while True:
        frame = await websocket.receive()
        if frame["type"] == "websocket.disconnect":
            return


@router.websocket("/ws/dashboard")
async def dashboard(websocket: WebSocket) -> None:
    await websocket.accept()
    state = websocket.app.state
    broadcaster: Broadcaster = state.broadcaster
    client = await broadcaster.register(lambda: snapshot(state))
    pump = asyncio.create_task(_pump(websocket, client), name="dashboard-pump")
    drain = asyncio.create_task(_drain(websocket), name="dashboard-drain")
    try:
        done, pending = await asyncio.wait({pump, drain}, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        for task in done:
            if task.cancelled():
                continue
            exc = task.exception()
            if exc is not None and not isinstance(exc, WebSocketDisconnect | OSError | RuntimeError):
                log.warning(
                    "dashboard_client_error", extra={"fields": {"error": f"{type(exc).__name__}: {exc}"}}
                )
    finally:
        for task in (pump, drain):
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        broadcaster.unregister(client)
