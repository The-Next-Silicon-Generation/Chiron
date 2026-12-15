"""WS /ws/vitals — astronaut device -> backend ingest (docs/api/websockets.md §1).

- One JSON object per text frame; exactly one reply per frame (ack or error), in order.
- The connection stays open after an error.
- Frames larger than 16 KB (UTF-8 bytes) -> `too_large`; not JSON, binary or unparsable
  (e.g. too deeply nested) -> `invalid_json`;
  JSON that breaks a rule of §1.1 -> `invalid_message` with details [{loc, msg, type}];
  pipeline failure (e.g. database error) -> `internal_error` (logged, no stack trace sent).
"""

import json
import logging
import time
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from pydantic import ValidationError

from app.errors import clean_validation_errors
from app.schemas import MAX_MESSAGE_BYTES, IngestMessage, WsErrorMessage
from app.services.pipeline import Pipeline

log = logging.getLogger(__name__)

router = APIRouter()


def _error(code: str, message: str, msg_id: str | None = None, details: Any = None) -> dict[str, Any]:
    return WsErrorMessage(
        msg_id=msg_id, error={"code": code, "message": message, "details": details}
    ).model_dump()


def _readable_msg_id(obj: Any) -> str | None:
    """Request msg_id for an error reply: a string of 1-64 chars in a JSON object, else None."""
    if isinstance(obj, dict):
        msg_id = obj.get("msg_id")
        if isinstance(msg_id, str) and 1 <= len(msg_id) <= 64:
            return msg_id
    return None


async def handle_frame(pipeline: Pipeline, text: str | None, data: bytes | None) -> dict[str, Any]:
    """Process one frame and return the reply (ack or error)."""
    received_at = time.time()
    size = len(text.encode("utf-8")) if text is not None else len(data or b"")
    if size > MAX_MESSAGE_BYTES:
        return _error("too_large", f"frame larger than {MAX_MESSAGE_BYTES} bytes")
    if text is None:
        return _error("invalid_json", "binary frames are not accepted; send JSON text")
    try:
        obj = json.loads(text)
    except (ValueError, RecursionError):  # RecursionError: deeply nested arrays/objects
        return _error("invalid_json", "frame is not valid JSON")
    except Exception:  # any other parse failure: still exactly one reply
        log.exception("ingest_parse_failed")
        return _error("invalid_json", "frame is not valid JSON")

    msg_id = _readable_msg_id(obj)
    try:
        message = IngestMessage.model_validate(obj)
    except ValidationError as exc:
        details = clean_validation_errors(list(exc.errors()))
        return _error("invalid_message", "message validation failed", msg_id, details)
    except Exception:  # unexpected validator failure (e.g. RecursionError): still exactly one reply
        log.exception("ingest_validate_failed")
        return _error("invalid_message", "message validation failed", msg_id)

    try:
        return await pipeline.process(message, received_at=received_at)
    except Exception:
        log.exception("ingest_failed", extra={"fields": {"astronaut_id": message.astronaut_id}})
        return _error("internal_error", "reading could not be processed", msg_id)


@router.websocket("/ws/vitals")
async def vitals(websocket: WebSocket) -> None:
    """Receive readings, run them through the pipeline, reply once per frame."""
    await websocket.accept()
    pipeline: Pipeline = websocket.app.state.pipeline
    try:
        while True:
            frame = await websocket.receive()
            if frame["type"] == "websocket.disconnect":
                break
            try:
                reply = await handle_frame(pipeline, frame.get("text"), frame.get("bytes"))
            except Exception:  # last resort: every frame still gets exactly one reply
                log.exception("ingest_frame_failed")
                reply = _error("internal_error", "reading could not be processed")
            await websocket.send_text(json.dumps(reply, ensure_ascii=False))
    except WebSocketDisconnect:
        pass
