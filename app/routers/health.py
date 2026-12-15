"""Liveness (/health) and readiness (/ready) probes."""

import logging

from fastapi import APIRouter, Request

from app.errors import ApiError
from app.schemas import ErrorResponse, Health, Ready, ReadyChecks

log = logging.getLogger(__name__)

router = APIRouter(tags=["health"])


@router.get("/health", response_model=Health)
def health() -> Health:
    """Liveness: the process is up. Never touches the database or the ML service."""
    return Health()


@router.get("/ready", response_model=Ready, responses={503: {"model": ErrorResponse}})
async def ready(request: Request) -> Ready:
    """Readiness: 200 when the database works (also in safe mode); 503 db_unavailable otherwise."""
    ml = getattr(request.app.state, "ml", None)
    ml_ok = bool(getattr(ml, "connected", False))
    checks = ReadyChecks(db="ok", ml="ok" if ml_ok else "unavailable")

    db = getattr(request.app.state, "db", None)
    try:
        if db is None:
            raise RuntimeError("database not initialised")
        await db.ping()
    except Exception as exc:
        log.warning("ready_db_failed", extra={"fields": {"error": str(exc)}})
        checks.db = "error"
        raise ApiError(
            503, "db_unavailable", "database unavailable", {"checks": checks.model_dump()}
        ) from exc

    return Ready(
        mode="ml" if ml_ok else "safe",
        checks=checks,
        model_version=getattr(ml, "model_version", None) if ml_ok else None,
    )
