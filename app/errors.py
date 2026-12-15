"""Standard REST error body and exception handlers.

Every REST error response has the shape (docs/api/openapi.yaml, Error):
    {"error": {"code": str, "message": str, "details": object | null}}

Codes:
    invalid_id          422  path astronaut id does not match ID_PATTERN
    validation_error    422  any other request validation failure (body, query)
    not_found           404  unknown route or resource
    method_not_allowed  405
    db_unavailable      503  database check failed (/ready)
    http_error          other HTTP errors raised by the framework
    internal_error      500  unhandled exception (logged, no stack trace in the body)
"""

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.schemas import ID_PATTERN

log = logging.getLogger(__name__)

_HTTP_CODES = {404: "not_found", 405: "method_not_allowed"}


class ApiError(Exception):
    """An error with an HTTP status and a machine-readable code."""

    def __init__(self, status_code: int, code: str, message: str, details: Any = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details


def error_body(code: str, message: str, details: Any = None) -> dict[str, Any]:
    """Build the standard error body."""
    return {"error": {"code": code, "message": message, "details": details}}


def clean_validation_errors(errors: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep only JSON-safe fields of pydantic errors (drop raw input and ctx)."""
    return [
        {
            "loc": [str(part) for part in err.get("loc", ())],
            "msg": str(err.get("msg", "")),
            "type": err.get("type"),
        }
        for err in errors
    ]


async def _api_error_handler(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, ApiError)  # noqa: S101 - registered for ApiError only
    return JSONResponse(status_code=exc.status_code, content=error_body(exc.code, exc.message, exc.details))


async def _validation_handler(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)  # noqa: S101 - registered for this type only
    details = clean_validation_errors(list(exc.errors()))
    if any(d["loc"][:2] == ["path", "astronaut_id"] for d in details):
        return JSONResponse(
            status_code=422,
            content=error_body("invalid_id", f"astronaut_id must match {ID_PATTERN}", details),
        )
    return JSONResponse(
        status_code=422, content=error_body("validation_error", "request validation failed", details)
    )


async def _http_handler(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, StarletteHTTPException)  # noqa: S101 - registered for this type only
    code = _HTTP_CODES.get(exc.status_code, "http_error")
    message = exc.detail if isinstance(exc.detail, str) else code
    return JSONResponse(
        status_code=exc.status_code, content=error_body(code, message), headers=getattr(exc, "headers", None)
    )


async def _unhandled_handler(request: Request, exc: Exception) -> JSONResponse:
    log.error("unhandled_exception", exc_info=exc, extra={"fields": {"path": request.url.path}})
    return JSONResponse(status_code=500, content=error_body("internal_error", "internal server error"))


def install_error_handlers(app: FastAPI) -> None:
    """Register the handlers that produce the standard error body."""
    app.add_exception_handler(ApiError, _api_error_handler)
    app.add_exception_handler(RequestValidationError, _validation_handler)
    app.add_exception_handler(StarletteHTTPException, _http_handler)
    app.add_exception_handler(Exception, _unhandled_handler)
