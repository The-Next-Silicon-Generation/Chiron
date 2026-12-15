"""
Baseline forecaster: per-vital linear trend.

Two jobs:
  1. The number the GRU must beat in the training stage.
  2. A fallback that works with zero training (also handy for UI and Core
     integration before the model is trained).

Same interface as the neural model: forecast(window) -> (H, V, Q).
"""
from typing import Sequence

import numpy as np

# z-scores of the standard normal for common quantiles (avoids a scipy dependency)
_Z = {0.05: -1.6449, 0.1: -1.2816, 0.25: -0.6745, 0.5: 0.0,
      0.75: 0.6745, 0.9: 1.2816, 0.95: 1.6449}


class LinearTrendForecaster:
    def __init__(self, horizon: int, quantiles: Sequence[float] = (0.1, 0.5, 0.9),
                 fit_last: int = 60):
        missing = [q for q in quantiles if q not in _Z]
        if missing:
            raise ValueError(f"unsupported quantiles {missing}; use one of {sorted(_Z)}")
        self.H = horizon
        self.quantiles = tuple(quantiles)
        self.fit_last = fit_last

    def forecast(self, window: np.ndarray) -> np.ndarray:
        """window: (W, V) -> (H, V, Q) in physical units."""
        y = np.asarray(window, dtype=np.float64)[-self.fit_last:]
        L, V = y.shape
        t = np.arange(L, dtype=np.float64)
        t_mean = t.mean()
        tc = t - t_mean
        denom = (tc ** 2).sum()
        slope = (tc[:, None] * (y - y.mean(0))).sum(0) / denom           # (V,)
        intercept = y.mean(0) - slope * t_mean
        resid = y - (intercept + slope * t[:, None])
        sigma = resid.std(0, ddof=2) if L > 2 else np.zeros(V)

        future_t = np.arange(L, L + self.H, dtype=np.float64)              # (H,)
        mean = intercept + slope * future_t[:, None]                       # (H, V)
        # Prediction-interval width grows with distance from the fit window.
        se = sigma * np.sqrt(1 + 1 / L + (future_t[:, None] - t_mean) ** 2 / denom)
        z = np.array([_Z[q] for q in self.quantiles])
        return mean[..., None] + se[..., None] * z                         # (H, V, Q)
