"""
Synthetic 1 Hz vital-sign streams for training and demo.

The CSV we were given has snapshots, not time series, so it only supplies
the *levels*: the space-adapted medians below come from its "Espacio" rows
(signos_vitales_espacio_sintetico.csv). The CSV's between-person spread is
tiny, so the person-to-person spread uses a wider floor to make the model
generalize. All the *dynamics* (noise, drift, events) are ours: the model
learns exactly what is written here, nothing more.

Each subject stream has:
  clean    (T, V) true physiological signal  -> training target
  observed (T, V) clean + sensor noise + artifacts (spikes, NaN dropouts) -> model input
  label    (T,)   event name active at each second ("none" when quiet)
"""
from dataclasses import dataclass
from typing import Dict, List, Optional

import numpy as np

from .config import VITAL_NAMES, N_VITALS

# Medians of the "Espacio" rows of the provided CSV (fc, spo2, pas, fr, temp).
SPACE_MEDIAN = np.array([65.0, 98.0, 112.1, 14.1, 37.7])
EARTH_MEDIAN = np.array([70.0, 97.9, 119.7, 14.0, 36.7])
PERSON_SPREAD = np.array([6.0, 0.8, 8.0, 1.5, 0.25])      # between astronauts
AR_STD = np.array([1.5, 0.35, 2.0, 0.6, 0.03])            # within-person physiological noise
AR_PHI = 0.97
WANDER_AMP = np.array([2.0, 0.2, 2.5, 0.4, 0.05])         # slow oscillation (minutes)
SENSOR_STD = np.array([0.5, 0.15, 1.0, 0.3, 0.01])        # measurement noise

# Event effect at full intensity: (min, max) change per vital, sign included.
EVENTS: Dict[str, Dict[str, tuple]] = {
    # Scenario 2: sepsis / compensated shock, slow crossed trend
    "slow_deterioration": dict(hr=(20, 45), spo2=(-8, -3), sbp=(-30, -10), resp=(4, 10), temp=(0.5, 1.5)),
    # Scenario 3: acute hypoxia, seconds to ~2 min
    "sudden_crisis": dict(hr=(25, 60), spo2=(-20, -10), sbp=(-20, 0), resp=(6, 14), temp=(0, 0)),
    # Benign: EVA / exercise, rises then recovers (teaches "up is not always bad")
    "exertion": dict(hr=(15, 35), spo2=(-1, 0), sbp=(5, 15), resp=(4, 10), temp=(0.2, 0.5)),
}
RAMP_S = {"slow_deterioration": (300, 1200), "sudden_crisis": (30, 120), "exertion": (120, 300)}


def _smoothstep(x: np.ndarray) -> np.ndarray:
    x = np.clip(x, 0, 1)
    return x * x * (3 - 2 * x)


@dataclass
class SubjectStream:
    clean: np.ndarray
    observed: np.ndarray
    label: np.ndarray
    baseline: np.ndarray
    event: str
    onset: Optional[int]


def _event_curve(name: str, T: int, onset: int, rng: np.random.Generator) -> np.ndarray:
    ramp = rng.uniform(*RAMP_S[name])
    t = np.arange(T) - onset
    shape = _smoothstep(t / ramp)
    if name == "exertion":                                   # hold, then recover
        hold = rng.uniform(300, 900)
        shape = shape * (1 - _smoothstep((t - ramp - hold) / ramp))
    effect = np.array([rng.uniform(*EVENTS[name][v]) for v in VITAL_NAMES])
    return shape[:, None] * effect[None, :]


def generate_subject(rng: np.random.Generator, T: int = 2400, event: Optional[str] = None,
                     onset: Optional[int] = None, environment: str = "space",
                     artifact_rate_per_min: float = 0.2, baseline: Optional[np.ndarray] = None
                     ) -> SubjectStream:
    med = SPACE_MEDIAN if environment == "space" else EARTH_MEDIAN
    if baseline is None:
        baseline = med + rng.normal(0, 1, N_VITALS) * PERSON_SPREAD
        baseline[1] = min(baseline[1], 99.5)
    t = np.arange(T)

    # Physiological noise: AR(1) + slow wander
    innov = rng.normal(0, 1, (T, N_VITALS)) * AR_STD * np.sqrt(1 - AR_PHI ** 2)
    ar = np.zeros((T, N_VITALS))
    ar[0] = rng.normal(0, 1, N_VITALS) * AR_STD
    for i in range(1, T):
        ar[i] = AR_PHI * ar[i - 1] + innov[i]
    period = rng.uniform(600, 2400, N_VITALS)
    phase = rng.uniform(0, 2 * np.pi, N_VITALS)
    wander = WANDER_AMP * np.sin(2 * np.pi * t[:, None] / period + phase)
    clean = baseline + ar + wander

    label = np.array(["none"] * T, dtype=object)
    if event is not None and event != "none":
        if onset is None:
            onset = int(rng.uniform(0.25, 0.7) * T)
        curve = _event_curve(event, T, onset, rng)
        clean = clean + curve
        active = np.abs(curve).max(1) > 1e-6
        label[active] = event
    # Physiological bounds
    clean[:, 1] = np.minimum(clean[:, 1], 100.0)

    observed = clean + rng.normal(0, 1, (T, N_VITALS)) * SENSOR_STD
    observed[:, 1] = np.minimum(observed[:, 1], 100.0)

    # Artifacts: spikes (HR jump or SpO2 dip, 1–3 s) and channel dropouts (2–8 s)
    n_art = rng.poisson(artifact_rate_per_min * T / 60)
    for _ in range(n_art):
        s = int(rng.integers(0, T - 10))
        kind = rng.choice(["hr_spike", "spo2_dip", "dropout"])
        if kind == "hr_spike":
            observed[s:s + rng.integers(1, 4), 0] = rng.uniform(150, 200)
        elif kind == "spo2_dip":
            observed[s:s + rng.integers(1, 4), 1] = rng.uniform(70, 85)
        else:
            observed[s:s + rng.integers(2, 9), rng.integers(0, N_VITALS)] = np.nan
    return SubjectStream(clean, observed, label, baseline, event or "none", onset)


def generate_dataset(n_subjects: int, T: int = 2400, seed: int = 0,
                     mix: Optional[Dict[str, float]] = None) -> List[SubjectStream]:
    mix = mix or {"none": 0.35, "slow_deterioration": 0.25, "sudden_crisis": 0.15, "exertion": 0.25}
    names, probs = list(mix), np.array(list(mix.values()), dtype=float)
    probs /= probs.sum()
    rng = np.random.default_rng(seed)
    out = []
    for _ in range(n_subjects):
        ev = rng.choice(names, p=probs)
        env = "space" if rng.random() < 0.8 else "earth"
        out.append(generate_subject(rng, T, event=ev, environment=env))
    return out


# ------------------------------------------------------------- demo scenarios
def demo_scenario(case: int, seed: int = 0, T: int = 1500, onset: int = 600) -> SubjectStream:
    """
    The plan's 4 mandatory clinical cases, reproducible:
      1 stable, 2 slow deterioration, 3 sudden crisis, 4 artifact (HR 190 for 1 s, otherwise stable)
    Onset is at `onset` seconds so warm-up (window + baseline) is complete.
    """
    rng = np.random.default_rng(seed)
    base = SPACE_MEDIAN.copy()
    if case == 1:
        return generate_subject(rng, T, None, baseline=base, artifact_rate_per_min=0)
    if case == 2:
        return generate_subject(rng, T, "slow_deterioration", onset, baseline=base, artifact_rate_per_min=0)
    if case == 3:
        return generate_subject(rng, T, "sudden_crisis", onset, baseline=base, artifact_rate_per_min=0)
    if case == 4:
        s = generate_subject(rng, T, None, baseline=base, artifact_rate_per_min=0)
        s.observed[onset, 0] = 190.0
        s.label[onset] = "artifact"
        return s
    raise ValueError("case must be 1..4")
