"""
Streaming predictor: the object the microservice wraps.

    predictor = VitalsPredictor(cfg, forecaster, model_version="gru-v0")
    out = predictor.step("astro-1", t, {"hr": 72, "spo2": 98, "sbp": 118, "resp": 14, "temp": 36.7})

One call per incoming reading. Returns a JSON-serialisable dict (the
contract for Backend 1) on every inference step, with status
"warming_up" until the window and personal baseline are filled.
"""
from typing import Dict, Optional, Protocol, Sequence

import numpy as np

from .config import Config, VITALS, VITAL_NAMES
from .delta import compute_deltas
from .preprocessing import StreamBuffer
from .zones import ZoneTracker


class Forecaster(Protocol):
    quantiles: Sequence[float]

    def forecast(self, window: np.ndarray) -> np.ndarray:   # (W, V) -> (H, V, Q)
        ...


_LO = np.array([v.valid_range[0] for v in VITALS])
_HI = np.array([v.valid_range[1] for v in VITALS])


def clip_forecast(fc: np.ndarray) -> np.ndarray:
    """Keep every forecast quantile inside physical limits (e.g. SpO2 <= 100)."""
    return np.clip(fc, _LO[None, :, None], _HI[None, :, None])


def _qname(q: float) -> str:
    return f"p{int(round(q * 100))}"


class _Session:
    def __init__(self, cfg: Config):
        self.buffer = StreamBuffer(cfg)
        self.zones = ZoneTracker(cfg.zones)
        self.last_infer_t: Optional[float] = None
        self.last_reset_count = 0


class VitalsPredictor:
    def __init__(self, cfg: Config, forecaster: Forecaster, model_version: str = "unversioned",
                 infer_every_s: float = 1.0, include_forecast: bool = True):
        self.cfg = cfg
        self.forecaster = forecaster
        self.model_version = model_version
        self.infer_every_s = infer_every_s
        self.include_forecast = include_forecast
        self._sessions: Dict[str, _Session] = {}

    def session(self, astronaut_id: str) -> _Session:
        if astronaut_id not in self._sessions:
            self._sessions[astronaut_id] = _Session(self.cfg)
        return self._sessions[astronaut_id]

    def set_baseline(self, astronaut_id: str, baseline: Dict[str, float]) -> None:
        self.session(astronaut_id).buffer.set_baseline(baseline)

    def drop(self, astronaut_id: str) -> None:
        self._sessions.pop(astronaut_id, None)

    def step(self, astronaut_id: str, timestamp_s: float, values: Dict[str, float]) -> Optional[dict]:
        s = self.session(astronaut_id)
        s.buffer.push(timestamp_s, values)

        # A long gap cleared the window: stale zone state must go too.
        if s.buffer.resets != s.last_reset_count:
            s.zones.reset()
            s.last_reset_count = s.buffer.resets

        base = {"astronaut_id": astronaut_id, "timestamp": timestamp_s,
                "model_version": self.model_version}
        if not s.buffer.ready:
            return {**base, "status": "warming_up"}
        if s.last_infer_t is not None and timestamp_s - s.last_infer_t < self.infer_every_s:
            return None
        s.last_infer_t = timestamp_s

        window = s.buffer.window(filtered=True)
        fc = clip_forecast(self.forecaster.forecast(window))     # (H, V, Q)
        qs = tuple(self.forecaster.quantiles)
        report = compute_deltas(window, fc, s.buffer.baseline, qs, self.cfg.window.k_edge)
        zone = s.zones.update(report)

        out = {
            **base,
            "status": "ok",
            "horizon_s": self.cfg.window.horizon_s,
            "sample_rate_hz": self.cfg.stream.sample_rate_hz,
            "baseline": dict(zip(VITAL_NAMES, map(float, s.buffer.baseline), strict=False)),
            "delta": report.as_dict(),
            "zone": zone,
        }
        if self.include_forecast:
            out["forecast"] = {
                name: {_qname(q): fc[:, i, j].round(3).tolist() for j, q in enumerate(qs)}
                for i, name in enumerate(VITAL_NAMES)
            }
        return out
