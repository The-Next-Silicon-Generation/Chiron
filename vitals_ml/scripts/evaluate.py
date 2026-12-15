"""
Evaluate a trained checkpoint.

1. Forecast quality on unseen test subjects: MAE of the median at 30/60/120 s
   for GRU vs linear-trend baseline vs "last value" persistence, plus
   p10–p90 coverage (ideal = 80 %).
2. The plan's 4 clinical cases through the full streaming pipeline:
   time of first watch/alert after onset, lead time vs a classic static
   threshold (NEWS2-style 3-point limits), and false alarms.

    python scripts/evaluate.py --model models/gru_v1.pt
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import numpy as np  # noqa: E402
import torch  # noqa: E402

from vitals_forecaster import (Config, GRUQuantileForecaster, LinearTrendForecaster,  # noqa: E402
                               VitalsPredictor, VITAL_NAMES)
from vitals_forecaster.synthetic import demo_scenario, generate_dataset  # noqa: E402
from vitals_forecaster.training import WindowDataset, split_subjects  # noqa: E402


# Classic static "red" limits used as the comparison point (NEWS2 3-point bands).
def classic_red(row) -> bool:
    hr, spo2, sbp, resp, temp = row
    return hr >= 131 or hr <= 40 or spo2 <= 91 or sbp <= 90 or resp >= 25 or resp <= 8 \
        or temp <= 35.0 or temp >= 39.1


def forecast_quality(model, cfg, test_streams, stride=60):
    ds = WindowDataset(test_streams, cfg, stride=stride)
    lin = LinearTrendForecaster(cfg.H, fit_last=120)
    horizons = [h for h in (30, 60, 120) if h <= cfg.H]
    err = {k: {h: [] for h in horizons} for k in ("gru", "linear", "last_value")}
    covered = []
    with torch.no_grad():
        for start in range(0, len(ds), 256):
            items = [ds[i] for i in range(start, min(start + 256, len(ds)))]
            x = torch.stack([a for a, _ in items])
            y = torch.stack([b for _, b in items]).numpy()
            g = model(x).numpy()
            lin_fc = np.stack([lin.forecast(xx.numpy()) for xx in x])
            last = x[:, -1, :].numpy()
            for h in horizons:
                i = h - 1
                err["gru"][h].append(np.abs(g[:, i, :, 1] - y[:, i]))
                err["linear"][h].append(np.abs(lin_fc[:, i, :, 1] - y[:, i]))
                err["last_value"][h].append(np.abs(last - y[:, i]))
            covered.append((y >= g[..., 0]) & (y <= g[..., -1]))
    out = {}
    for k, d in err.items():
        out[k] = {f"{h}s": dict(zip(VITAL_NAMES, np.concatenate(v).mean(0).round(3).tolist(), strict=False))
                  for h, v in d.items()}
    cov = np.concatenate(covered)
    out["gru_p10_p90_coverage"] = dict(zip(VITAL_NAMES, cov.mean((0, 1)).round(3).tolist(), strict=False))
    out["n_windows"] = len(ds)
    return out


def run_case(forecaster, cfg, case, seed, version, onset=600):
    s = demo_scenario(case, seed=seed, onset=onset)
    p = VitalsPredictor(cfg, forecaster, version, include_forecast=False)
    first = {1: None, 2: None}
    low_conf = n_ok = 0
    for t, row in enumerate(s.observed):
        o = p.step("eval", float(t), dict(zip(VITAL_NAMES, row, strict=False)))
        if not o or o["status"] != "ok":
            continue
        n_ok += 1
        low_conf += o["zone"]["low_confidence"]
        lvl = o["zone"]["level"]
        for L in (1, 2):
            if lvl >= L and first[L] is None:
                first[L] = t
    red = next((t for t, row in enumerate(s.clean) if classic_red(row)), None)
    rel = lambda t: None if t is None else t - onset
    return {"case": case, "seed": seed,
            "first_watch_s_after_onset": rel(first[1]), "first_alert_s_after_onset": rel(first[2]),
            "classic_red_s_after_onset": rel(red),
            "lead_vs_classic_s": None if (red is None or first[1] is None) else red - first[1],
            "low_confidence_frac": round(low_conf / max(n_ok, 1), 3)}


def summarize(rows):
    out = {}
    for case in (1, 2, 3, 4):
        r = [x for x in rows if x["case"] == case]
        fa = sum(x["first_watch_s_after_onset"] is not None for x in r)
        med = lambda k, r=r: (None if not [x[k] for x in r if x[k] is not None]
                         else float(np.median([x[k] for x in r if x[k] is not None])))
        out[case] = {"runs": len(r), "runs_with_any_watch": fa,
                     "median_first_watch_s": med("first_watch_s_after_onset"),
                     "median_first_alert_s": med("first_alert_s_after_onset"),
                     "median_classic_red_s": med("classic_red_s_after_onset"),
                     "median_lead_vs_classic_s": med("lead_vs_classic_s"),
                     "mean_low_confidence_frac": float(np.mean([x["low_confidence_frac"] for x in r]))}
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="models/gru_v1.pt")
    ap.add_argument("--seeds", type=int, default=3)
    ap.add_argument("--out", default="models/eval_report.json")
    ap.add_argument("--zones", default="models/zone_thresholds.json",
                    help="calibrated thresholds JSON (skipped if missing)")
    a = ap.parse_args()
    cfg = Config()
    if a.zones and os.path.exists(a.zones):
        from vitals_forecaster.config import ZoneConfig
        cfg.zones = ZoneConfig.from_dict(json.load(open(a.zones)))
        print("using zone thresholds from", a.zones)
    model = GRUQuantileForecaster.load(a.model)
    meta = torch.load(a.model, weights_only=False)["extra"]

    streams = generate_dataset(meta["subjects"], meta["seconds"], seed=meta["seed"])
    _, _, test = split_subjects(streams, seed=meta["split_seed"])
    print(f"forecast quality on {len(test)} unseen test subjects ...")
    fq = forecast_quality(model, cfg, test)

    lin = LinearTrendForecaster(cfg.H, fit_last=120)
    cases = {"gru": [], "linear": []}
    for case in (1, 2, 3, 4):
        for seed in range(100, 100 + a.seeds):
            cases["gru"].append(run_case(model, cfg, case, seed, "gru"))
            cases["linear"].append(run_case(lin, cfg, case, seed, "linear"))
            print("case", case, "seed", seed, "gru:", cases["gru"][-1])
    report = {"model": a.model, "meta": meta, "zones": cfg.zones.to_dict(), "forecast_quality": fq,
              "scenarios": {k: summarize(v) for k, v in cases.items()},
              "scenario_runs": cases}
    with open(a.out, "w") as f:
        json.dump(report, f, indent=2)
    print(json.dumps({"forecast_quality": fq, "scenarios": report["scenarios"]}, indent=1))


if __name__ == "__main__":
    main()
