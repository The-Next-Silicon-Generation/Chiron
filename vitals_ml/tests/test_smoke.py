"""
Smoke tests for the model stage. No real data and no training: they check
shapes, the delta maths, zone behaviour and the end-to-end stream path.
Run:  python -m pytest -q
"""
import numpy as np
import pytest
import torch

from vitals_forecaster import (
    Config, VITAL_NAMES, N_VITALS, GRUQuantileForecaster, LinearTrendForecaster,
    VitalsPredictor, StreamBuffer, ZoneTracker, compute_deltas, hampel_filter, pinball_loss,
)
from vitals_forecaster.config import ZoneConfig, ZoneThresholds

BASE = np.array([72.0, 98.0, 118.0, 14.0, 36.7])
NOISE = np.array([1.5, 0.3, 2.0, 0.5, 0.03])


def _stream(seconds, drift_per_s=None, seed=0, spike_at=None):
    """Synthetic (T, V) stream; drift_per_s starts after 300 s."""
    rng = np.random.default_rng(seed)
    t = np.arange(seconds)
    x = BASE + rng.normal(0, 1, (seconds, N_VITALS)) * NOISE
    if drift_per_s is not None:
        x += np.clip(t - 300, 0, None)[:, None] * np.asarray(drift_per_s)
    if spike_at is not None:
        x[spike_at, 0] = 190.0
    return x


def _run(pred, x, aid="a1"):
    outs = []
    for t, row in enumerate(x):
        o = pred.step(aid, float(t), dict(zip(VITAL_NAMES, row, strict=False)))
        if o and o["status"] == "ok":
            outs.append(o)
    return outs


# ---------------------------------------------------------------- filter
def test_hampel_removes_isolated_spike_keeps_trend():
    x = np.linspace(70, 90, 100)
    x_spiked = x.copy()
    x_spiked[50] = 190
    y = hampel_filter(x_spiked)
    assert abs(y[50] - x[50]) < 1.0
    assert np.allclose(y[[10, 30, 70, 90]], x[[10, 30, 70, 90]])


# ---------------------------------------------------------------- models
def test_gru_shapes_monotonic_quantiles_and_grad():
    cfg = Config()
    m = GRUQuantileForecaster(cfg.W, cfg.H)
    m.set_scaler(BASE, NOISE * 5)
    x = torch.as_tensor(np.stack([_stream(cfg.W, seed=s) for s in range(4)]), dtype=torch.float32)
    out = m(x)
    assert out.shape == (4, cfg.H, N_VITALS, 3)
    assert (out[..., 1:] >= out[..., :-1]).all()
    y = torch.as_tensor(np.stack([_stream(cfg.H, seed=9)] * 4), dtype=torch.float32)
    loss = pinball_loss(m(x, normalized_output=True), m._norm(y), m.quantiles)
    loss.backward()
    assert all(p.grad is not None for p in m.parameters() if p.requires_grad)


def test_gru_save_load_roundtrip(tmp_path):
    cfg = Config()
    m = GRUQuantileForecaster(cfg.W, cfg.H)
    m.set_scaler(BASE, NOISE * 5)
    w = _stream(cfg.W)
    before = m.forecast(w)
    path = tmp_path / "m.pt"
    m.save(str(path))
    after = GRUQuantileForecaster.load(str(path)).forecast(w)
    assert np.allclose(before, after, atol=1e-5)


def test_linear_baseline_extrapolates_a_line():
    f = LinearTrendForecaster(horizon=20)
    w = np.tile(np.arange(300, dtype=float)[:, None], (1, N_VITALS)) * 0.1 + 50
    fc = f.forecast(w)
    assert fc.shape == (20, N_VITALS, 3)
    assert np.allclose(fc[-1, :, 1], 50 + 0.1 * 319)


# ---------------------------------------------------------------- delta
def test_delta_formulas_and_danger_direction():
    W, H = 300, 120
    window = np.tile(BASE, (W, 1))
    fc_med = np.tile(BASE, (H, 1)).astype(float)
    fc_med[:, 0] = 79.2       # HR  +10 %
    fc_med[:, 1] = 96.04      # SpO2 -2 %
    fc_med[:, 2] = 129.8      # SBP +10 % (not dangerous: direction "down")
    fc = np.stack([fc_med - 0.1, fc_med, fc_med + 0.1], axis=-1)
    r = compute_deltas(window, fc, BASE, (0.1, 0.5, 0.9), k=10)
    assert r.per_vital["hr"].window == pytest.approx(0.10)
    assert r.per_vital["spo2"].window == pytest.approx(-0.02)
    assert r.per_vital["spo2"].danger_window == pytest.approx(0.02)
    assert r.per_vital["sbp"].danger_window == 0.0
    assert r.per_vital["hr"].observed == pytest.approx(0.0)
    assert r.per_vital["hr"].session == pytest.approx(0.10)
    # Overall confidence = min over vitals; temp has the tightest max band (1.5 °C).
    assert r.confidence == pytest.approx(1 - 0.2 / 1.5)


# ---------------------------------------------------------------- zones
def _report(hr_danger):
    W, H = 300, 120
    window = np.tile(BASE, (W, 1))
    fc_med = np.tile(BASE, (H, 1)).astype(float)
    fc_med[:, 0] = BASE[0] * (1 + hr_danger)
    fc = np.stack([fc_med, fc_med, fc_med], axis=-1)
    return compute_deltas(window, fc, BASE, (0.1, 0.5, 0.9), k=10)


def test_zone_persistence_and_hysteresis():
    zc = ZoneConfig(persistence_steps=3, hysteresis=0.8)
    zc.shock_index_delta = ZoneThresholds(10, 20)        # isolate HR for the test
    z = ZoneTracker(zc)
    # HR watch threshold is 0.10. Two steps above: not yet.
    assert z.update(_report(0.12))["overall"] == "normal"
    assert z.update(_report(0.12))["overall"] == "normal"
    assert z.update(_report(0.12))["overall"] == "watch"
    # 0.09 is below 0.10 but above 0.08 (= 0.10 * 0.8): stays watch.
    assert z.update(_report(0.09))["overall"] == "watch"
    # 0.05 is below the hysteresis band: drops.
    assert z.update(_report(0.05))["overall"] == "normal"


# ---------------------------------------------------------------- buffer
def test_buffer_gap_fill_reset_and_invalid_values():
    cfg = Config()
    b = StreamBuffer(cfg)
    for t in range(cfg.W):
        b.push(float(t), dict(zip(VITAL_NAMES, BASE, strict=False)))
    assert b.ready and b.baseline is not None
    b.push(float(cfg.W + 3), {"hr": 999, "spo2": 98, "sbp": 118, "resp": 14, "temp": 36.7})
    assert b.ready and b.window(filtered=False)[-1, 0] == BASE[0]   # 999 rejected, HR forward-filled
    b.push(float(cfg.W + 100), dict(zip(VITAL_NAMES, BASE, strict=False)))       # 96 s gap > max_gap_s
    assert not b.ready and b.resets == 1 and b.baseline is not None


# ---------------------------------------------------------------- end to end
@pytest.fixture
def predictor():
    cfg = Config()
    return VitalsPredictor(cfg, LinearTrendForecaster(cfg.H, fit_last=120),
                           model_version="linear-baseline", include_forecast=False)


def test_e2e_stable_stays_normal(predictor):
    outs = _run(predictor, _stream(900))
    assert outs and all(o["zone"]["overall"] == "normal" for o in outs)


def test_e2e_isolated_spike_no_alarm(predictor):
    outs = _run(predictor, _stream(900, spike_at=600))
    assert all(o["zone"]["overall"] == "normal" for o in outs)


def test_e2e_slow_deterioration_raises_before_values_are_extreme(predictor):
    # Scenario 2 shape: over 10 min HR +30, SpO2 -6, SBP -20
    x = _stream(1200, drift_per_s=[30 / 600, -6 / 600, -20 / 600, 0, 0])
    outs = _run(predictor, x)
    levels = [o["zone"]["level"] for o in outs]
    assert max(levels) == 2
    first_watch = next(o for o in outs if o["zone"]["level"] >= 1)
    hr_now = x[int(first_watch["timestamp"]), 0]
    assert hr_now < 95, f"watch fired late (HR already {hr_now:.0f})"
    assert first_watch["zone"]["reasons"]
