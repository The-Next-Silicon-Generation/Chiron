"""
Delta: the coefficient of change. It is CALCULATED from the forecast in code; the
model is never trained on it.

Notation (per vital v):
    first_obs  = mean of the first k observed samples in the window
    last_obs   = mean of the last  k observed samples in the window
    last_pred  = mean of the last  k predicted samples (median quantile)
    baseline   = the astronaut's personal baseline

    window_delta   = (last_pred - first_obs) / baseline   # acute, predicted
    observed_delta = (last_obs  - first_obs) / baseline   # acute, real data only
    session_delta  = (last_pred - baseline)  / baseline   # slow drift, predicted

Deltas are signed. The *danger score* projects a delta onto the vital's
dangerous direction ("up", "down" or "both"), so a falling SpO2 scores
positive and a rising SpO2 scores 0. Zones are decided on danger scores.

Shock index (HR / SBP) delta is a combined multi-vital signal for
crossed trends (scenario 2). Rising is dangerous.
"""
from dataclasses import dataclass, field
from typing import Dict, Sequence

import numpy as np

from .config import VITALS, VITAL_NAMES

_EPS = 1e-9


def danger_score(delta: float, direction: str) -> float:
    if direction == "up":
        return max(delta, 0.0)
    if direction == "down":
        return max(-delta, 0.0)
    return abs(delta)


@dataclass
class VitalDelta:
    window: float          # predicted, median trajectory
    window_lo: float       # predicted, lowest quantile trajectory
    window_hi: float       # predicted, highest quantile trajectory
    observed: float
    session: float
    danger_window: float
    danger_session: float
    danger_observed: float
    danger_observed_session: float   # (last_obs - baseline) / baseline, projected
    confidence: float     # 1 = narrow forecast band, 0 = band >= max_band_width


@dataclass
class DeltaReport:
    per_vital: Dict[str, VitalDelta] = field(default_factory=dict)
    shock_index_delta: float = 0.0
    shock_index_observed: float = 0.0
    confidence: float = 0.0             # min over vitals (most conservative)

    def as_dict(self) -> dict:
        return {
            "per_vital": {k: vars(v) for k, v in self.per_vital.items()},
            "shock_index_delta": self.shock_index_delta,
            "shock_index_observed": self.shock_index_observed,
            "confidence": self.confidence,
        }


def compute_deltas(window: np.ndarray, forecast: np.ndarray, baseline: np.ndarray,
                   quantiles: Sequence[float], k: int = 10) -> DeltaReport:
    """
    window:   (W, V) observed, already spike-filtered
    forecast: (H, V, Q) predicted
    baseline: (V,)
    """
    window = np.asarray(window, dtype=np.float64)
    forecast = np.asarray(forecast, dtype=np.float64)
    baseline = np.asarray(baseline, dtype=np.float64)
    q = list(quantiles)
    qi_med = int(np.argmin(np.abs(np.asarray(q) - 0.5)))
    k_w = max(1, min(k, window.shape[0]))
    k_f = max(1, min(k, forecast.shape[0]))

    first_obs = window[:k_w].mean(0)
    last_obs = window[-k_w:].mean(0)
    tail = forecast[-k_f:]                                # (k, V, Q)
    last_pred = tail[..., qi_med].mean(0)
    last_lo = tail[..., 0].mean(0)
    last_hi = tail[..., -1].mean(0)
    band = last_hi - last_lo

    base = np.where(np.abs(baseline) < _EPS, _EPS, baseline)
    w_delta = (last_pred - first_obs) / base
    w_lo = (last_lo - first_obs) / base
    w_hi = (last_hi - first_obs) / base
    o_delta = (last_obs - first_obs) / base
    s_delta = (last_pred - baseline) / base
    os_delta = (last_obs - baseline) / base

    report = DeltaReport()
    confs = []
    for i, spec in enumerate(VITALS):
        conf = float(np.clip(1.0 - band[i] / spec.max_band_width, 0.0, 1.0))
        confs.append(conf)
        report.per_vital[spec.name] = VitalDelta(
            window=float(w_delta[i]), window_lo=float(w_lo[i]), window_hi=float(w_hi[i]),
            observed=float(o_delta[i]), session=float(s_delta[i]),
            danger_window=danger_score(float(w_delta[i]), spec.danger_direction),
            danger_session=danger_score(float(s_delta[i]), spec.danger_direction),
            danger_observed=danger_score(float(o_delta[i]), spec.danger_direction),
            danger_observed_session=danger_score(float(os_delta[i]), spec.danger_direction),
            confidence=conf,
        )
    report.confidence = float(min(confs))

    hr, sbp = VITAL_NAMES.index("hr"), VITAL_NAMES.index("sbp")
    si_base = baseline[hr] / max(baseline[sbp], _EPS)
    si_first = first_obs[hr] / max(first_obs[sbp], _EPS)
    si_pred = last_pred[hr] / max(last_pred[sbp], _EPS)
    si_obs = last_obs[hr] / max(last_obs[sbp], _EPS)
    report.shock_index_delta = float((si_pred - si_first) / max(si_base, _EPS))
    report.shock_index_observed = float((si_obs - si_first) / max(si_base, _EPS))
    return report
