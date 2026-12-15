"""Triage verdict -> dashboard message (/ws/dashboard, /api/v1/crew/{id}/latest|history).

Pure functions only (no I/O). Field-by-field mapping: docs/api/websockets.md §2.1
(design round 2 §C). The result is validated against app.schemas.DashboardMessage.
"""

from collections.abc import Mapping
from typing import Any

from app.schemas import VITAL_NAMES, DashboardMessage
from app.services.triage import TriageResult


def to_ms(timestamp_s: float) -> int:
    """Epoch seconds -> epoch milliseconds (ts rule: ts = ms, timestamp = s)."""
    return round(timestamp_s * 1000)


def shock_index(vitals: Mapping[str, float | None]) -> float | None:
    """hr / sbp rounded to 2 dp; None if either is missing (or sbp is 0)."""
    hr, sbp = vitals.get("hr"), vitals.get("sbp")
    if hr is None or sbp is None or sbp == 0:
        return None
    return round(hr / sbp, 2)


def display_name(astronaut_id: str, name: str | None = None, stored_name: str | None = None) -> str:
    """Ingest name, else stored name, else the astronaut id."""
    return name or stored_name or astronaut_id


def ml_block(vitals: Mapping[str, float | None], result: TriageResult) -> dict[str, Any]:
    """Dashboard `ml` block (also what the repository stores as ml_json)."""
    level_name = result.level_name
    return {
        "triage": result.triage,
        "label": level_name,  # D12: label = level_name, deliberate
        "prob": round(result.confidence, 2)
        if result.source == "ml" and result.confidence is not None
        else None,
        "flags": dict(result.flags),
        "level": result.level,
        "level_name": level_name,
        "source": result.source,
        "mode": result.mode,
        "status": result.status,
        "model_version": result.model_version,
        "news2": result.news2.as_dict(),
        "shock_index": shock_index(vitals),
    }


def to_dashboard(
    astronaut_id: str,
    timestamp_s: float,
    vitals: Mapping[str, float | None],
    result: TriageResult,
    name: str | None = None,
    stored_name: str | None = None,
) -> dict[str, Any]:
    """Build one dashboard message. Raises pydantic.ValidationError if it breaks the contract."""
    message = {
        "astronaut_id": astronaut_id,
        "name": display_name(astronaut_id, name, stored_name),
        "ts": to_ms(timestamp_s),
        "vitals": {v: vitals[v] for v in VITAL_NAMES if vitals.get(v) is not None},
        "ml": ml_block(vitals, result),
    }
    DashboardMessage.model_validate(message)
    return message


def from_record(record: Any) -> dict[str, Any]:
    """Rebuild a dashboard message from a stored reading + its stored `ml` block (snapshot, REST).

    `record` is a repository TriageRecord (astronaut_id, name, ts s, vitals, ml).
    Raises pydantic.ValidationError if the stored data breaks the contract.
    """
    vitals: Mapping[str, float | None] = record.vitals
    message = {
        "astronaut_id": record.astronaut_id,
        "name": display_name(record.astronaut_id, None, record.name),
        "ts": to_ms(record.ts),
        "vitals": {v: vitals[v] for v in VITAL_NAMES if vitals.get(v) is not None},
        "ml": dict(record.ml),
    }
    DashboardMessage.model_validate(message)
    return message
