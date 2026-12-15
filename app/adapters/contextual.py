"""Contextual model adapter (ARCH §Contextual model, future feature).

Out of scope for T001 (TASK §2, D4): interface + no-op stub only. The contextual model
will receive the full-context JSON v1 (app/services/triage.full_context) and decide
whether an alert is a false positive, an error or a real emergency.
"""

from typing import Any, Protocol


class ContextualModel(Protocol):
    """Port of the contextual model (reserved port 8003, D5)."""

    async def evaluate(self, context: dict[str, Any]) -> dict[str, Any] | None:
        """Return the contextual verdict for a full-context JSON, or None if there is none."""
        ...


class NoopContextual:
    """Stub used in T001: never calls anything, never returns a verdict."""

    async def evaluate(self, context: dict[str, Any]) -> dict[str, Any] | None:
        return None
