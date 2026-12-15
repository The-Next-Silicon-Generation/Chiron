# vitals_forecaster — model stage

Predictive-only model for astronaut vital signs. It forecasts the trajectory,
**delta is calculated in code from that forecast**, and the alert zone is decided from delta.

```
stream → resample + Hampel spike filter → window W → forecaster → (H, V, Q) trajectory
       → delta (code) → danger score → zones (persistence + hysteresis) → JSON for Core
```

Vitals (channel order): `hr, spo2, sbp, resp, temp` (resp = respiratory rate, not the EKG R-R interval).

## Files

| File | What it does |
|---|---|
| `config.py` | Every tunable value. `# TODO(Laura)` = clinical placeholder, not validated. |
| `preprocessing.py` | `StreamBuffer` (per astronaut: fixed-rate buckets, forward fill, long-gap reset, personal baseline) and `hampel_filter`. |
| `baseline.py` | `LinearTrendForecaster`: no training, the bar to beat, and a fallback. |
| `model.py` | `GRUQuantileForecaster`: multivariate GRU → H-step p10/p50/p90 forecasts that never cross; `pinball_loss`; `save/load`. |
| `delta.py` | `compute_deltas`: window / observed / session delta, danger score, shock-index delta, confidence. |
| `zones.py` | `ZoneTracker`: normal / watch / alert with persistence and hysteresis, low-confidence flag. |
| `predictor.py` | `VitalsPredictor.step(id, t, values)`: one call per reading, returns the JSON contract. |

## Delta

For each vital, with k = `k_edge` samples averaged at each end:

```
window_delta   = (mean last k predicted p50 − mean first k observed) / baseline
observed_delta = (mean last k observed      − mean first k observed) / baseline
session_delta  = (mean last k predicted p50 − baseline)              / baseline
danger score   = delta projected onto the dangerous direction (up / down / both)
```

Shock-index delta = change of HR/SBP, normalized by the baseline shock index.

## Defaults (team to confirm)

1 Hz · W = 300 s · H = 120 s · k = 10 · baseline = first 120 s of the session ·
persistence = 5 steps · hysteresis = 0.8 · min confidence = 0.8.

## Run

```bash
pip install -r requirements.txt
python -m pytest -q
```

```python
from vitals_forecaster import Config, VitalsPredictor, LinearTrendForecaster
cfg = Config()
p = VitalsPredictor(cfg, LinearTrendForecaster(cfg.H), model_version="linear-baseline")
out = p.step("astro-1", t, {"hr": 72, "spo2": 98, "sbp": 118, "resp": 14, "temp": 36.7})
```

To use the GRU after training: `VitalsPredictor(cfg, GRUQuantileForecaster.load("model.pt"), "gru-v1")`.

## Training pipeline (synthetic data)

The provided CSVs are snapshots, not time series, so training uses synthetic 1 Hz streams
(`synthetic.py`). Levels come from the CSV's "Espacio" rows; the noise, drift and events are ours.
Events: `slow_deterioration` (case 2), `sudden_crisis` (case 3), `exertion` (benign EVA rise and
recovery), plus sensor artifacts (spikes, dropouts). Input = observed stream; target = clean signal.

```bash
python scripts/train.py --subjects 240 --minutes 20 --out models/gru_v1.pt     # ~15 min on 2 CPUs
python scripts/calibrate_thresholds.py --model models/gru_v1.pt                 # -> models/zone_thresholds.json
python scripts/evaluate.py --model models/gru_v1.pt --seeds 5                   # -> models/eval_report.json
```

Load the trained model + calibrated thresholds:

```python
import json
from vitals_forecaster import Config, GRUQuantileForecaster, VitalsPredictor
from vitals_forecaster.config import ZoneConfig
cfg = Config()
cfg.zones = ZoneConfig.from_dict(json.load(open("models/zone_thresholds.json")))
p = VitalsPredictor(cfg, GRUQuantileForecaster.load("models/gru_v1.pt"), model_version="gru-v1")
```

Zone rule: a predicted trend alone can raise **watch**; **alert** also needs the observed
(real-data) delta to have crossed watch (`alert_requires_observed`). See `RESULTS.md`.
