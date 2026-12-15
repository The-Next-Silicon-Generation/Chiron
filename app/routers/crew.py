"""Crew REST endpoints (docs/api/openapi.yaml, tag crew).

GET  /api/v1/crew                       every known astronaut, ordered by id
GET  /api/v1/crew/{id}/latest           latest triaged reading (dashboard message shape)
GET  /api/v1/crew/{id}/history?limit    last `limit` triaged readings, oldest first
PUT  /api/v1/crew/{id}/baseline         flight-surgeon baseline: persist first, then ML set_baseline

Path ids not matching ID_PATTERN -> 422 `invalid_id` (app/errors.py). Times are epoch ms.
"""

import logging
from typing import Annotated, Any

from fastapi import APIRouter, Path, Query, Request
from pydantic import ValidationError

from app.errors import ApiError
from app.schemas import (
    ID_PATTERN,
    BaselineIn,
    BaselineOut,
    CrewMember,
    DashboardMessage,
    ErrorResponse,
)
from app.services import frontend_mapper

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/crew", tags=["crew"])

AstronautIdPath = Annotated[str, Path(pattern=ID_PATTERN, description="Astronaut id")]

_ERRORS: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
    500: {"model": ErrorResponse},
}


def _repo(request: Request) -> Any:
    repo = getattr(request.app.state, "repo", None)
    if repo is None:
        raise RuntimeError("database not initialised")  # -> 500 internal_error
    return repo


def _message(record: Any) -> dict[str, Any]:
    try:
        return frontend_mapper.from_record(record)
    except ValidationError as exc:
        raise RuntimeError(f"stored reading {record.reading_id} breaks the dashboard contract") from exc


@router.get("", response_model=list[CrewMember], responses={500: {"model": ErrorResponse}})
async def list_crew(request: Request) -> list[CrewMember]:
    astronauts = await _repo(request).list_astronauts()
    return [
        CrewMember(
            astronaut_id=a.id,
            name=a.name,
            last_seen=frontend_mapper.to_ms(a.last_seen) if a.last_seen is not None else None,
        )
        for a in astronauts
    ]


@router.get("/{astronaut_id}/latest", response_model=DashboardMessage, responses=_ERRORS)
async def latest(request: Request, astronaut_id: AstronautIdPath) -> dict[str, Any]:
    record = await _repo(request).latest(astronaut_id)
    if record is None:
        raise ApiError(404, "not_found", f"no triaged reading for astronaut {astronaut_id}")
    return _message(record)


@router.get("/{astronaut_id}/history", response_model=list[DashboardMessage], responses=_ERRORS)
async def history(
    request: Request,
    astronaut_id: AstronautIdPath,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
) -> list[dict[str, Any]]:
    repo = _repo(request)
    if await repo.get_astronaut(astronaut_id) is None:
        raise ApiError(404, "not_found", f"unknown astronaut {astronaut_id}")
    return [_message(r) for r in await repo.history(astronaut_id, limit)]


@router.put(
    "/{astronaut_id}/baseline",
    response_model=BaselineOut,
    responses={422: {"model": ErrorResponse}, 500: {"model": ErrorResponse}},
)
async def put_baseline(request: Request, astronaut_id: AstronautIdPath, body: BaselineIn) -> BaselineOut:
    values = body.model_dump()
    stored = await _repo(request).set_baseline(astronaut_id, values)  # persist first
    applied = await _send_baseline(request.app.state, astronaut_id, stored.values)
    return BaselineOut(
        astronaut_id=astronaut_id,
        baseline=BaselineIn(**stored.values),
        updated_at=frontend_mapper.to_ms(stored.updated_at),
        applied_to_ml=applied,
    )


async def _send_baseline(state: Any, astronaut_id: str, values: dict[str, float]) -> bool:
    """Forward the stored baseline to the ML service. True only on an ML `ack` (D21)."""
    send = getattr(getattr(state, "ml", None), "set_baseline", None)
    if send is None:
        return False
    try:
        outcome = await send(astronaut_id, values)
    except Exception:
        log.exception("ml_set_baseline_failed", extra={"fields": {"astronaut_id": astronaut_id}})
        return False
    reply = getattr(outcome, "reply", None)
    applied = isinstance(reply, dict) and reply.get("type") == "ack"
    if not applied:
        log.info(
            "baseline_not_applied_to_ml",
            extra={
                "fields": {
                    "astronaut_id": astronaut_id,
                    "reason": getattr(outcome, "reason", None),
                    "reply_type": reply.get("type") if isinstance(reply, dict) else None,
                }
            },
        )
    return applied
