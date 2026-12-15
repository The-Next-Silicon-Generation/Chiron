"""NEWS2 — deterministic early-warning score (safety net that works without ML).

RCP NEWS2 (2017), SpO2 scale 1, on the five Chiron vitals (CLAUDE.md glossary):
resp, spo2, sbp, hr, temp. Consciousness is assumed Alert (0) and the astronaut is
assumed on air (0), so the maximum total here is 15.

Pure functions only (no I/O). Contract: docs/api/websockets.md §2.3.
TODO(clinical review): band cutoffs and the level mapping (H7).
"""

from collections.abc import Mapping
from dataclasses import dataclass, field

from app.schemas import VITAL_NAMES

# Upper-inclusive bands per vital: (upper bound, score), checked in order; the last
# entry catches everything above. Values are the RCP NEWS2 chart cutoffs; real-valued
# readings fall into the band whose upper bound they do not exceed.
# TODO(clinical review): RCP NEWS2 scale 1 cutoffs (H7).
_BANDS: dict[str, tuple[tuple[float, int], ...]] = {
    # breaths/min: <=8 -> 3, 9-11 -> 1, 12-20 -> 0, 21-24 -> 2, >=25 -> 3
    "resp": ((8.0, 3), (11.0, 1), (20.0, 0), (24.0, 2), (float("inf"), 3)),
    # % (scale 1): <=91 -> 3, 92-93 -> 2, 94-95 -> 1, >=96 -> 0
    "spo2": ((91.0, 3), (93.0, 2), (95.0, 1), (float("inf"), 0)),
    # mmHg: <=90 -> 3, 91-100 -> 2, 101-110 -> 1, 111-219 -> 0, >=220 -> 3
    "sbp": ((90.0, 3), (100.0, 2), (110.0, 1), (219.0, 0), (float("inf"), 3)),
    # bpm: <=40 -> 3, 41-50 -> 1, 51-90 -> 0, 91-110 -> 1, 111-130 -> 2, >=131 -> 3
    "hr": ((40.0, 3), (50.0, 1), (90.0, 0), (110.0, 1), (130.0, 2), (float("inf"), 3)),
    # degC: <=35.0 -> 3, 35.1-36.0 -> 1, 36.1-38.0 -> 0, 38.1-39.0 -> 1, >=39.1 -> 2
    "temp": ((35.0, 3), (36.0, 1), (38.0, 0), (39.0, 1), (float("inf"), 2)),
}

# Default carry-forward window for a missing vital (design: last value within 10 s).
CARRY_FORWARD_MAX_AGE_S = 10.0


@dataclass(frozen=True)
class News2Result:
    """NEWS2 of one reading. `per_vital` holds scored (present) vitals only."""

    total: int
    per_vital: dict[str, int] = field(default_factory=dict)
    missing: tuple[str, ...] = ()

    @property
    def level(self) -> int:
        return news2_level(self)

    def as_dict(self) -> dict[str, object]:
        """Dashboard `ml.news2` block: {total, per_vital}."""
        return {"total": self.total, "per_vital": dict(self.per_vital)}


def score_vital(name: str, value: float) -> int:
    """NEWS2 parameter score (0-3) of one vital. Raises KeyError for an unknown vital."""
    for upper, points in _BANDS[name]:
        if value <= upper:
            return points
    return _BANDS[name][-1][1]  # unreachable: last band is +inf


def score(vitals: Mapping[str, float | None]) -> News2Result:
    """Score a reading. Missing / null vitals score 0 and are listed in `missing`.

    Unknown keys are ignored. Carry-forward of missing vitals is the caller's job
    (see `carry_forward`); this function scores exactly what it is given.
    """
    per_vital: dict[str, int] = {}
    missing: list[str] = []
    for name in VITAL_NAMES:
        value = vitals.get(name)
        if value is None:
            missing.append(name)
            continue
        per_vital[name] = score_vital(name, float(value))
    return News2Result(total=sum(per_vital.values()), per_vital=per_vital, missing=tuple(missing))


def news2_level(result: News2Result) -> int:
    """Triage level from NEWS2. TODO(clinical review): mapping (H7).

    0 = total 0-4 and no single parameter scoring 3
    1 = total 5-6, or any single parameter scoring 3
    2 = total >= 7
    """
    if result.total >= 7:
        return 2
    if result.total >= 5 or any(points == 3 for points in result.per_vital.values()):
        return 1
    return 0


def carry_forward(
    vitals: Mapping[str, float | None],
    last_known: Mapping[str, tuple[float, float]],
    now_s: float,
    max_age_s: float = CARRY_FORWARD_MAX_AGE_S,
) -> dict[str, float | None]:
    """Fill missing vitals with the last known value if it is at most `max_age_s` old.

    `last_known` maps vital -> (value, timestamp in s). Returns a new dict with every
    vital name; vitals with no recent value stay None. Only for NEWS2 scoring: the
    dashboard and the database keep the raw reading.
    """
    filled: dict[str, float | None] = {}
    for name in VITAL_NAMES:
        value = vitals.get(name)
        if value is None and name in last_known:
            last_value, last_ts = last_known[name]
            if 0.0 <= now_s - last_ts <= max_age_s:
                value = last_value
        filled[name] = value
    return filled
