"""Triage classifier: ML reply + NEWS2 -> one verdict (CONV §5 levels).

Pure functions only (no I/O). Contract: docs/api/websockets.md §2.1-2.2 (design round 2 §B/§C).

Confidence gate: the ML verdict is used only when the reply has type == "prediction"
and zone.recommended_source == "ml". The ML service already sets recommended_source to
"deterministic" when delta.confidence < 0.8, so the backend does not re-check 0.8.
Gate passed -> level = max(zone.level, news2_level); otherwise level = news2_level.
"""

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from app.schemas import LEVEL_NAMES, TRIAGE_COLOURS, VITAL_NAMES
from app.services.news2 import News2Result

log = logging.getLogger(__name__)

CONTEXT_VERSION = 1

# ML zone name -> triage colour.
_ZONE_COLOUR = {"normal": "green", "watch": "amber", "alert": "red"}
_COLOUR_RANK = {colour: rank for rank, colour in enumerate(TRIAGE_COLOURS)}

# ML reply type (not "prediction") -> ml.status.
_STATUS_BY_TYPE = {"warming_up": "warming_up", "skipped": "skipped", "error": "error"}


@dataclass(frozen=True)
class TriageResult:
    """Verdict of one reading. Input of the dashboard mapper and the full-context JSON."""

    level: int
    source: str  # "ml" | "news2"
    status: str  # MlStatus
    mode: str  # "ml" | "safe"
    model_version: str | None
    confidence: float | None  # delta.confidence when the gate passed, else None
    flags: dict[str, str] = field(default_factory=dict)  # present vital -> green/amber/red
    news2: News2Result = field(default_factory=lambda: News2Result(total=0))

    @property
    def level_name(self) -> str:
        return LEVEL_NAMES[self.level]

    @property
    def triage(self) -> str:
        return TRIAGE_COLOURS[self.level]


def news2_colour(points: int) -> str:
    """NEWS2 parameter colour: 0 green, 1-2 amber, 3 red."""
    if points >= 3:
        return "red"
    if points >= 1:
        return "amber"
    return "green"


def _worse(a: str, b: str) -> str:
    return a if _COLOUR_RANK[a] >= _COLOUR_RANK[b] else b


def _zone_level(zone: Any) -> int | None:
    """zone.level if it is a valid 0/1/2 int, else None."""
    if not isinstance(zone, Mapping):
        return None
    level = zone.get("level")
    if isinstance(level, bool) or not isinstance(level, int) or level not in (0, 1, 2):
        return None
    return level


def _confidence(reply: Mapping[str, Any]) -> float | None:
    delta = reply.get("delta")
    value = delta.get("confidence") if isinstance(delta, Mapping) else None
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def ml_status(reply: Mapping[str, Any] | None) -> str:
    """ml.status for an ML reply; None = no reply (disconnected or timeout)."""
    if reply is None:
        return "unavailable"
    kind = reply.get("type")
    if kind == "prediction":
        zone = reply.get("zone")
        if _zone_level(zone) is None:
            log.warning("ml_reply_malformed", extra={"fields": {"reason": "zone.level missing or invalid"}})
            return "error"
        return "prediction" if zone.get("recommended_source") == "ml" else "low_confidence"
    status = _STATUS_BY_TYPE.get(kind) if isinstance(kind, str) else None
    if status is None:
        log.warning("ml_reply_unexpected", extra={"fields": {"type": kind}})
        return "error"
    return status


def flags(
    present: Mapping[str, float | None], news2: News2Result, zone_per_vital: Mapping[str, Any] | None
) -> dict[str, str]:
    """Per present vital: worse of the ML zone colour (if given) and the NEWS2 colour (rec. D)."""
    out: dict[str, str] = {}
    for name in VITAL_NAMES:
        if present.get(name) is None:
            continue
        colour = news2_colour(news2.per_vital.get(name, 0))
        if zone_per_vital is not None:
            zone_colour = _ZONE_COLOUR.get(str(zone_per_vital.get(name)))
            if zone_colour is not None:
                colour = _worse(colour, zone_colour)
        out[name] = colour
    return out


def triage(
    vitals: Mapping[str, float | None],
    news2: News2Result,
    reply: Mapping[str, Any] | None,
    *,
    connected: bool,
    pong_model_version: str | None,
) -> TriageResult:
    """Combine the ML reply with NEWS2.

    vitals              the raw reading (null / missing vitals get no flag)
    news2               NEWS2 of the reading (see app/services/news2.py)
    reply               ML reply dict (prediction / warming_up / skipped / error), or None when the
                        ML service did not answer (disconnected, timeout, connection lost)
    connected           ML socket state after the request (mode "ml" / "safe")
    pong_model_version  last pong model_version (used when the gate does not pass)
    """
    status = ml_status(reply)
    news2_lvl = news2.level
    if status == "prediction" and reply is not None:
        zone = reply["zone"]
        per_vital = zone.get("per_vital")
        model_version = reply.get("model_version")
        return TriageResult(
            level=max(zone["level"], news2_lvl),
            source="ml",
            status=status,
            mode="ml",
            model_version=model_version if isinstance(model_version, str) else pong_model_version,
            confidence=_confidence(reply),
            flags=flags(vitals, news2, per_vital if isinstance(per_vital, Mapping) else None),
            news2=news2,
        )
    return TriageResult(
        level=news2_lvl,
        source="news2",
        status=status,
        mode="ml" if connected else "safe",
        model_version=pong_model_version,
        confidence=None,
        flags=flags(vitals, news2, None),
        news2=news2,
    )


def full_context(
    astronaut_id: str,
    timestamp_s: float,
    vitals: Mapping[str, float | None],
    reply: Mapping[str, Any] | None,
    result: TriageResult,
    carried: Mapping[str, Mapping[str, float]] | None = None,
) -> dict[str, Any]:
    """Full-context JSON v1 (ARCH §BACKEND): ML reply + backend triage, input of the contextual model.

    {"version": 1, "astronaut_id", "timestamp" (s), "vitals" (present only, raw reading),
     "ml": <ML reply as received, or null>,
     "triage": {level, level_name, triage, source, status, mode, model_version, confidence,
                flags, news2: {total, per_vital, missing[, carried]}}}

    `carried` (D19): vitals filled by the NEWS2 carry-forward, {vital: {"value", "timestamp"}}.
    The pipeline always passes it (possibly empty), so stored contexts always have
    `triage.news2.carried`; it is omitted only when the argument is None.
    """
    context = {
        "version": CONTEXT_VERSION,
        "astronaut_id": astronaut_id,
        "timestamp": timestamp_s,
        "vitals": {name: vitals[name] for name in VITAL_NAMES if vitals.get(name) is not None},
        "ml": dict(reply) if reply is not None else None,
        "triage": {
            "level": result.level,
            "level_name": result.level_name,
            "triage": result.triage,
            "source": result.source,
            "status": result.status,
            "mode": result.mode,
            "model_version": result.model_version,
            "confidence": result.confidence,
            "flags": dict(result.flags),
            "news2": {
                "total": result.news2.total,
                "per_vital": dict(result.news2.per_vital),
                "missing": list(result.news2.missing),
            },
        },
    }
    if carried is not None:
        context["triage"]["news2"]["carried"] = {
            name: {"value": entry["value"], "timestamp": entry["timestamp"]}
            for name, entry in carried.items()
        }
    return context
