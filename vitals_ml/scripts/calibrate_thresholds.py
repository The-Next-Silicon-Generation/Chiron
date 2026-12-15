"""
Put the zone thresholds above the noise floor of NORMAL variability.

Runs stable synthetic streams (random astronauts, sensor artifacts on)
through the full pipeline with the trained model, measures the danger
scores, and sets:
    watch = max(current placeholder, margin * p99.5 of stable danger)
    alert = max(current placeholder, alert_factor * watch)

This only guarantees "no alarms on normal synthetic data". Clinical
meaning is still Laura's call: edit the JSON by hand afterwards if needed.

    python scripts/calibrate_thresholds.py --model models/gru_v1.pt --out models/zone_thresholds.json
"""
import argparse
import json
import os
import sys
from collections import defaultdict

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import numpy as np  # noqa: E402

from vitals_forecaster import Config, GRUQuantileForecaster, VitalsPredictor, VITAL_NAMES  # noqa: E402
from vitals_forecaster.config import ZoneThresholds  # noqa: E402
from vitals_forecaster.synthetic import generate_subject  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="models/gru_v1.pt")
    ap.add_argument("--streams", type=int, default=12)
    ap.add_argument("--seconds", type=int, default=1500)
    ap.add_argument("--quantile", type=float, default=99.5)
    ap.add_argument("--margin", type=float, default=1.2)
    ap.add_argument("--alert-factor", type=float, default=1.8)
    ap.add_argument("--seed", type=int, default=500)
    ap.add_argument("--out", default="models/zone_thresholds.json")
    a = ap.parse_args()

    cfg = Config()
    model = GRUQuantileForecaster.load(a.model)
    rng = np.random.default_rng(a.seed)
    scores = defaultdict(list)
    for k in range(a.streams):
        s = generate_subject(rng, a.seconds, event=None, environment="space" if k % 5 else "earth")
        p = VitalsPredictor(cfg, model, "calib", infer_every_s=2, include_forecast=False)
        for t, row in enumerate(s.observed):
            o = p.step("c", float(t), dict(zip(VITAL_NAMES, row, strict=False)))
            if not o or o["status"] != "ok":
                continue
            for v, d in o["delta"]["per_vital"].items():
                scores[("window_delta", v)].append(d["danger_window"])
                scores[("session_delta", v)].append(d["danger_session"])
            scores[("shock_index", "")].append(max(o["delta"]["shock_index_delta"], 0.0))
        print(f"stream {k + 1}/{a.streams} done")

    z = cfg.zones
    out = z.to_dict()
    noise = {}

    def tune(cur: ZoneThresholds, vals):
        p = float(np.percentile(vals, a.quantile))
        watch = max(cur.watch, round(a.margin * p, 4))
        alert = max(cur.alert, round(a.alert_factor * watch, 4))
        return {"watch": watch, "alert": alert}, round(p, 4)

    for metric in ("window_delta", "session_delta"):
        for v in VITAL_NAMES:
            out[metric][v], noise[f"{metric}.{v}"] = tune(getattr(z, metric)[v], scores[(metric, v)])
    out["shock_index_delta"], noise["shock_index_delta"] = tune(z.shock_index_delta,
                                                               scores[("shock_index", "")])
    out["_calibration"] = {"model": a.model, "streams": a.streams, "seconds": a.seconds,
                           "quantile": a.quantile, "margin": a.margin,
                           "stable_noise_floor": noise,
                           "note": "Synthetic noise floor only. Clinical review pending (Laura)."}
    os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
    with open(a.out, "w") as f:
        json.dump(out, f, indent=2)
    print(json.dumps({k: out[k] for k in ("window_delta", "session_delta", "shock_index_delta")}, indent=1))
    print("noise floor:", noise)


if __name__ == "__main__":
    main()
