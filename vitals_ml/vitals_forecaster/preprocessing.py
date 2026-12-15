"""
Stream preprocessing: fixed-rate resampling, gap handling, artifact
(spike) filtering and the per-astronaut window buffer.
"""
from collections import deque
from typing import Dict, Optional

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from .config import Config, VITALS, VITAL_NAMES, N_VITALS

_MAD_TO_SIGMA = 1.4826  # scales MAD to a standard deviation for normal data


def hampel_filter(x: np.ndarray, half_window: int = 5, n_sigmas: float = 3.0) -> np.ndarray:
    """
    Replace isolated spikes with the local median.

    x: (T, V) array. Each column is filtered independently. A point is an
    outlier if it is more than n_sigmas robust standard deviations from the
    median of its neighbourhood. This is what keeps a 1-second HR spike to
    190 (scenario 4) from inflating delta.
    """
    x = np.asarray(x, dtype=np.float64)
    if x.ndim == 1:
        return hampel_filter(x[:, None], half_window, n_sigmas)[:, 0]
    T = x.shape[0]
    if T < 3:
        return x.copy()
    hw = min(half_window, (T - 1) // 2)
    padded = np.pad(x, ((hw, hw), (0, 0)), mode="edge")
    win = sliding_window_view(padded, 2 * hw + 1, axis=0)          # (T, V, 2hw+1)
    med = np.median(win, axis=-1)
    mad = np.median(np.abs(win - med[..., None]), axis=-1)
    sigma = _MAD_TO_SIGMA * mad
    outlier = np.abs(x - med) > n_sigmas * np.maximum(sigma, 1e-9)
    # A flat neighbourhood has MAD 0: only flag a point there if it really differs.
    outlier &= np.abs(x - med) > 1e-6
    out = x.copy()
    out[outlier] = med[outlier]
    return out


def clean_sample(values: Dict[str, float]) -> np.ndarray:
    """Turn one incoming reading into a vector; missing or impossible values become NaN."""
    vec = np.full(N_VITALS, np.nan)
    for i, spec in enumerate(VITALS):
        v = values.get(spec.name)
        if v is None:
            continue
        try:
            v = float(v)
        except (TypeError, ValueError):
            continue
        lo, hi = spec.valid_range
        if np.isfinite(v) and lo <= v <= hi:
            vec[i] = v
    return vec


class StreamBuffer:
    """
    Rolling window for ONE astronaut.

    - Buckets incoming readings to a fixed sample rate (latest reading in a
      slot wins).
    - Forward-fills short gaps and per-channel dropouts; a gap longer than
      max_gap_s clears the window (the forecast would be meaningless).
    - Captures a personal baseline (median of the first baseline_s seconds)
      that survives window resets.
    """

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.rate = cfg.stream.sample_rate_hz
        self.W = cfg.W
        self._buf: deque = deque(maxlen=self.W)
        self._last_slot: Optional[int] = None
        self._last_valid = np.full(N_VITALS, np.nan)
        self._baseline_samples: list = []
        self._baseline_len = int(cfg.window.baseline_s * self.rate)
        self.baseline: Optional[np.ndarray] = None
        self.resets = 0

    # ------------------------------------------------------------------ input
    def push(self, timestamp_s: float, values: Dict[str, float]) -> None:
        slot = int(round(timestamp_s * self.rate))
        raw = clean_sample(values)
        # Per-channel forward fill for dropped channels.
        filled = np.where(np.isnan(raw), self._last_valid, raw)
        self._last_valid = np.where(np.isnan(raw), self._last_valid, raw)

        if self._last_slot is None:
            self._append(filled)
        elif slot <= self._last_slot:
            # Same (or late) slot: overwrite the most recent sample.
            if self._buf:
                self._buf[-1] = filled
        else:
            gap = slot - self._last_slot
            if gap / self.rate > self.cfg.stream.max_gap_s:
                self._buf.clear()
                self.resets += 1
            else:
                prev = self._buf[-1] if self._buf else filled
                for _ in range(gap - 1):       # fill missing slots with the last sample
                    self._append(prev)
            self._append(filled)
        self._last_slot = slot if self._last_slot is None else max(slot, self._last_slot)

    def _append(self, vec: np.ndarray) -> None:
        self._buf.append(vec.copy())
        if self.baseline is None and not np.isnan(vec).any():
            self._baseline_samples.append(vec.copy())
            if len(self._baseline_samples) >= self._baseline_len:
                self.baseline = np.median(np.stack(self._baseline_samples), axis=0)
                self._baseline_samples = []

    # ----------------------------------------------------------------- output
    @property
    def ready(self) -> bool:
        if self.baseline is None or len(self._buf) < self.W:
            return False
        return not np.isnan(np.stack(self._buf)).any()

    def window(self, filtered: bool = True) -> np.ndarray:
        """(W, V) array of the most recent samples, spike-filtered by default."""
        arr = np.stack(self._buf)
        if filtered:
            s = self.cfg.stream
            arr = hampel_filter(arr, s.hampel_half_window, s.hampel_n_sigmas)
        return arr

    def set_baseline(self, baseline: Dict[str, float]) -> None:
        """Override the baseline, e.g. with a pre-flight value from the flight surgeon."""
        self.baseline = np.array([float(baseline[n]) for n in VITAL_NAMES])
