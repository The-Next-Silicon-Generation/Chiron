"""
Alert-zone logic with persistence and hysteresis.

Levels: 0 = normal, 1 = watch, 2 = alert.

- Rising: a signal must score above a higher threshold for
  `persistence_steps` consecutive inference steps before its level goes up.
- Falling: the level drops as soon as the score is below
  threshold * hysteresis (e.g. 80 % of it), so it doesn't flicker.
- Low confidence never hides a zone; it is flagged so the Core can give
  the deterministic NEWS2 verdict priority.
"""
from dataclasses import dataclass
from typing import Dict, List, Tuple

from .config import ZoneConfig, ZoneThresholds, VITAL_NAMES
from .delta import DeltaReport

ZONE_NAMES = ("normal", "watch", "alert")


@dataclass
class _SignalState:
    level: int = 0
    up_count: int = 0


def _raw_level(score: float, th: ZoneThresholds, scale: float = 1.0) -> int:
    if score >= th.alert * scale:
        return 2
    if score >= th.watch * scale:
        return 1
    return 0


class ZoneTracker:
    """Zone state for ONE astronaut."""

    def __init__(self, cfg: ZoneConfig):
        self.cfg = cfg
        self._state: Dict[Tuple[str, str], _SignalState] = {}

    def _update(self, key: Tuple[str, str], score: float, th: ZoneThresholds) -> int:
        st = self._state.setdefault(key, _SignalState())
        raw = _raw_level(score, th)
        if raw > st.level:
            st.up_count += 1
            if st.up_count >= self.cfg.persistence_steps:
                st.level = raw
                st.up_count = 0
        else:
            st.up_count = 0
            keep = _raw_level(score, th, self.cfg.hysteresis)
            if keep < st.level:
                st.level = keep
        return st.level

    def update(self, report: DeltaReport) -> dict:
        c = self.cfg
        per_vital: Dict[str, int] = {}
        reasons: List[dict] = []

        for name in VITAL_NAMES:
            d = report.per_vital[name]
            signals = [
                ("window_delta", d.danger_window, c.window_delta[name]),
                ("session_delta", d.danger_session, c.session_delta[name]),
            ]
            lvl = 0
            # Real data must already show the trend before a prediction may go red.
            observed = max(d.danger_observed, d.danger_observed_session)
            for metric, score, th in signals:
                lv = self._update((name, metric), score, th)
                if lv == 2 and c.alert_requires_observed and observed < th.watch:
                    lv = 1
                if lv > 0:
                    reasons.append({"vital": name, "metric": metric, "zone": ZONE_NAMES[lv],
                                    "score": round(score, 4),
                                    "threshold": th.watch if lv == 1 else th.alert})
                lvl = max(lvl, lv)
            per_vital[name] = lvl

        si_score = max(report.shock_index_delta, 0.0)
        si_lvl = self._update(("shock_index", "delta"), si_score, c.shock_index_delta)
        if si_lvl == 2 and c.alert_requires_observed and \
                report.shock_index_observed < c.shock_index_delta.watch:
            si_lvl = 1
        if si_lvl > 0:
            th = c.shock_index_delta
            reasons.append({"vital": "shock_index", "metric": "delta", "zone": ZONE_NAMES[si_lvl],
                            "score": round(si_score, 4),
                            "threshold": th.watch if si_lvl == 1 else th.alert})

        overall = max([si_lvl, *per_vital.values()])
        low_conf = report.confidence < c.min_confidence
        return {
            "overall": ZONE_NAMES[overall],
            "level": overall,
            "per_vital": {k: ZONE_NAMES[v] for k, v in per_vital.items()},
            "shock_index": ZONE_NAMES[si_lvl],
            "reasons": reasons,
            "low_confidence": low_conf,
            "recommended_source": "deterministic" if low_conf else "ml",
        }

    def reset(self) -> None:
        self._state.clear()
