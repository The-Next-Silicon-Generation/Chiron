"""
Generate synthetic streams, train the GRU, save the checkpoint and metrics.

    python scripts/train.py --subjects 240 --minutes 20 --out models/gru_v1.pt
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import torch  # noqa: E402

from vitals_forecaster import Config, GRUQuantileForecaster  # noqa: E402
from vitals_forecaster.synthetic import generate_dataset  # noqa: E402
from vitals_forecaster.training import WindowDataset, split_subjects, train  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--subjects", type=int, default=240)
    ap.add_argument("--seconds", type=int, default=2400, help="stream length per subject")
    ap.add_argument("--minutes", type=float, default=20, help="training time budget")
    ap.add_argument("--epochs", type=int, default=15)
    ap.add_argument("--stride", type=int, default=20)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--threads", type=int, default=0, help="torch threads (0 = default)")
    ap.add_argument("--out", default="models/gru_v1.pt")
    a = ap.parse_args()
    if a.threads:
        torch.set_num_threads(a.threads)

    cfg = Config()
    streams = generate_dataset(a.subjects, a.seconds, seed=a.seed)
    tr, va, te = split_subjects(streams, seed=a.seed)
    tr_ds = WindowDataset(tr, cfg, stride=a.stride)
    va_ds = WindowDataset(va, cfg, stride=30)
    print(f"subjects train/val/test = {len(tr)}/{len(va)}/{len(te)}  "
          f"windows train/val = {len(tr_ds)}/{len(va_ds)}")

    model = GRUQuantileForecaster(cfg.W, cfg.H, cfg=cfg.model)
    res = train(model, tr_ds, va_ds, epochs=a.epochs, time_budget_s=a.minutes * 60, seed=a.seed)

    os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
    meta = {"data": "synthetic", "subjects": a.subjects, "seconds": a.seconds, "seed": a.seed,
            "split_seed": a.seed, "best_val_pinball": res.best_val_loss, "epochs": res.epochs_run,
            "train_seconds": round(res.seconds, 1)}
    model.save(a.out, extra=meta)
    with open(os.path.splitext(a.out)[0] + "_history.json", "w") as f:
        json.dump({"meta": meta, "history": res.history}, f, indent=2)
    print("saved", a.out, json.dumps(meta))


if __name__ == "__main__":
    main()
