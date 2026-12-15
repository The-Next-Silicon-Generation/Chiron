"""Structured logging: one JSON object per line on stdout.

Usage:
    log = logging.getLogger(__name__)
    log.warning("ml_auth_failed", extra={"fields": {"url": url}})

The message is the event name; extra key/values go in `fields`.
"""

import json
import logging
import sys
from datetime import UTC, datetime

_HANDLER_NAME = "chiron-json"


class JsonFormatter(logging.Formatter):
    """Render a LogRecord as a single JSON line."""

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, object] = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "event": record.getMessage(),
        }
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            for key, value in fields.items():
                entry.setdefault(str(key), value)
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str, ensure_ascii=False)


def configure_logging(level: str = "INFO") -> None:
    """Install the JSON handler on the root logger (idempotent)."""
    root = logging.getLogger()
    root.setLevel(level)
    # Never let the websockets library log at DEBUG: it prints handshake headers
    # (incl. x-ml-token) and frame payloads (vitals). Pinned to max(INFO, level).
    logging.getLogger("websockets").setLevel(max(logging.INFO, root.level))
    for handler in root.handlers:
        if handler.get_name() == _HANDLER_NAME:
            return
    handler = logging.StreamHandler(sys.stdout)
    handler.set_name(_HANDLER_NAME)
    handler.setFormatter(JsonFormatter())
    root.addHandler(handler)
