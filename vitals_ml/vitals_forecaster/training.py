"""
Training stage: windowing, subject-wise split, scaler, training loop.

Input  = observed stream (forward-filled + spike-filtered, same as inference)
Target = clean future trajectory (the model learns to see through sensor noise)
"""
import time
from dataclasses import dataclass
from typing import List, Sequence, Tuple

import numpy as np
import torch
from torch.utils.data import DataLoader, Dataset

from .config import Config
from .model import GRUQuantileForecaster, pinball_loss
from .preprocessing import hampel_filter
from .synthetic import SubjectStream


def ffill(x: np.ndarray) -> np.ndarray:
    """Forward-fill NaN per column (back-fill a leading NaN)."""
    x = x.copy()
    for j in range(x.shape[1]):
        col = x[:, j]
        mask = np.isnan(col)
        if mask.all():
            continue
        idx = np.where(~mask, np.arange(len(col)), 0)
        np.maximum.accumulate(idx, out=idx)
        col[:] = col[idx]
        first = np.argmax(~mask)
        col[:first] = col[first]
    return x


def prepare_observed(observed: np.ndarray, cfg: Config) -> np.ndarray:
    s = cfg.stream
    return hampel_filter(ffill(observed), s.hampel_half_window, s.hampel_n_sigmas)


class WindowDataset(Dataset):
    """Lazy sliding windows over a list of subject streams."""

    def __init__(self, streams: Sequence[SubjectStream], cfg: Config, stride: int = 10):
        self.W, self.H = cfg.W, cfg.H
        self.x = [prepare_observed(s.observed, cfg).astype(np.float32) for s in streams]
        self.y = [s.clean.astype(np.float32) for s in streams]
        self.index: List[Tuple[int, int]] = []
        for i, xs in enumerate(self.x):
            for start in range(0, len(xs) - self.W - self.H + 1, stride):
                self.index.append((i, start))

    def __len__(self):
        return len(self.index)

    def __getitem__(self, n):
        i, s = self.index[n]
        return (torch.from_numpy(self.x[i][s:s + self.W]),
                torch.from_numpy(self.y[i][s + self.W:s + self.W + self.H]))

    def scaler(self) -> Tuple[np.ndarray, np.ndarray]:
        allx = np.concatenate(self.x)
        return allx.mean(0), allx.std(0)


def split_subjects(streams: Sequence[SubjectStream], seed: int = 0,
                   frac: Tuple[float, float] = (0.7, 0.15)):
    """Split by subject (never by window) so test astronauts are unseen."""
    idx = np.random.default_rng(seed).permutation(len(streams))
    a = int(frac[0] * len(streams))
    b = a + int(frac[1] * len(streams))
    pick = lambda ids: [streams[i] for i in ids]
    return pick(idx[:a]), pick(idx[a:b]), pick(idx[b:])


@dataclass
class TrainResult:
    best_val_loss: float
    epochs_run: int
    seconds: float
    history: list


@torch.no_grad()
def evaluate_loss(model: GRUQuantileForecaster, loader: DataLoader) -> float:
    model.eval()
    tot, n = 0.0, 0
    for x, y in loader:
        pred = model(x, normalized_output=True)
        tot += pinball_loss(pred, model._norm(y), model.quantiles).item() * len(x)
        n += len(x)
    return tot / max(n, 1)


def train(model: GRUQuantileForecaster, train_ds: WindowDataset, val_ds: WindowDataset,
          epochs: int = 15, batch_size: int = 128, lr: float = 1e-3, patience: int = 3,
          time_budget_s: float = 1500, seed: int = 0, log=print) -> TrainResult:
    torch.manual_seed(seed)
    mean, std = train_ds.scaler()
    model.set_scaler(mean, std)
    tl = DataLoader(train_ds, batch_size=batch_size, shuffle=True, drop_last=True)
    vl = DataLoader(val_ds, batch_size=256)
    opt = torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=1e-4)
    sched = torch.optim.lr_scheduler.ReduceLROnPlateau(opt, factor=0.5, patience=1)

    best, best_state, bad, hist = float("inf"), None, 0, []
    t0 = time.time()
    ep = 0
    for ep in range(1, epochs + 1):
        model.train()
        run, nb = 0.0, 0
        for x, y in tl:
            opt.zero_grad()
            loss = pinball_loss(model(x, normalized_output=True), model._norm(y), model.quantiles)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            opt.step()
            run += loss.item()
            nb += 1
            if time.time() - t0 > time_budget_s:
                break
        val = evaluate_loss(model, vl)
        sched.step(val)
        hist.append({"epoch": ep, "train_loss": run / max(nb, 1), "val_loss": val,
                     "lr": opt.param_groups[0]["lr"], "elapsed_s": round(time.time() - t0, 1)})
        log(f"epoch {ep:2d}  train {run / max(nb, 1):.4f}  val {val:.4f}  ({time.time() - t0:.0f}s)")
        if val < best - 1e-4:
            best, bad = val, 0
            best_state = {k: v.clone() for k, v in model.state_dict().items()}
        else:
            bad += 1
            if bad >= patience:
                log("early stop")
                break
        if time.time() - t0 > time_budget_s:
            log("time budget reached")
            break
    if best_state is not None:
        model.load_state_dict(best_state)
    model.eval()
    return TrainResult(best, ep, time.time() - t0, hist)
