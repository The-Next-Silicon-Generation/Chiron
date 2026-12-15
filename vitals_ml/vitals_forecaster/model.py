"""
Neural forecaster: multivariate GRU encoder -> multi-horizon quantile head.

Input : window  (B, W, V)  in physical units
Output: forecast (B, H, V, Q) in physical units, quantiles non-decreasing

Design choices:
- All vitals go in together, so the model can learn crossed trends
  (HR up while SpO2 and SBP go down — scenario 2).
- Direct multi-horizon: the whole trajectory in one pass, no autoregressive
  loop (fast, no error accumulation).
- Predicts the change from the last observed value (residual), which makes
  "no change" the easy default and speeds up training.
- Quantiles are built as base + cumulative softplus, so p10 <= p50 <= p90
  always holds; the band width drives the confidence score.
"""
from dataclasses import asdict
from typing import Sequence

import numpy as np
import torch
from torch import nn
import torch.nn.functional as F

from .config import ModelConfig, N_VITALS, VITAL_NAMES


class GRUQuantileForecaster(nn.Module):
    def __init__(self, window: int, horizon: int, n_vitals: int = N_VITALS,
                 cfg: ModelConfig = ModelConfig()):
        super().__init__()
        self.W, self.H, self.V = window, horizon, n_vitals
        self.cfg = cfg
        self.quantiles = tuple(cfg.quantiles)
        self.Q = len(self.quantiles)
        if list(self.quantiles) != sorted(self.quantiles):
            raise ValueError("quantiles must be sorted ascending")

        # Normalisation statistics. Placeholders until the training stage
        # calls set_scaler() with statistics from the training split.
        self.register_buffer("x_mean", torch.zeros(n_vitals))
        self.register_buffer("x_std", torch.ones(n_vitals))

        self.encoder = nn.GRU(
            input_size=n_vitals,
            hidden_size=cfg.hidden_size,
            num_layers=cfg.num_layers,
            dropout=cfg.dropout if cfg.num_layers > 1 else 0.0,
            batch_first=True,
        )
        self.head = nn.Sequential(
            nn.Linear(cfg.hidden_size + n_vitals, cfg.hidden_size),
            nn.ReLU(),
            nn.Dropout(cfg.dropout),
            nn.Linear(cfg.hidden_size, horizon * n_vitals * self.Q),
        )

    # -------------------------------------------------------------- scaling
    def set_scaler(self, mean: Sequence[float], std: Sequence[float]) -> None:
        self.x_mean.copy_(torch.as_tensor(mean, dtype=torch.float32))
        self.x_std.copy_(torch.clamp(torch.as_tensor(std, dtype=torch.float32), min=1e-6))

    def _norm(self, x: torch.Tensor) -> torch.Tensor:
        return (x - self.x_mean) / self.x_std

    def _denorm(self, x: torch.Tensor) -> torch.Tensor:
        # x: (..., V, Q) -> scale along V
        return x * self.x_std[:, None] + self.x_mean[:, None]

    # -------------------------------------------------------------- forward
    def forward(self, x: torch.Tensor, normalized_output: bool = False) -> torch.Tensor:
        """
        x: (B, W, V) physical units.
        Returns (B, H, V, Q) — physical units, or normalized units when
        normalized_output=True (used by the loss during training).
        """
        xn = self._norm(x)
        _, h = self.encoder(xn)                      # h: (layers, B, hidden)
        last = xn[:, -1, :]                          # (B, V)
        raw = self.head(torch.cat([h[-1], last], dim=-1))
        raw = raw.view(-1, self.H, self.V, self.Q)

        base = raw[..., :1]
        steps = F.softplus(raw[..., 1:])
        q = torch.cat([base, base + torch.cumsum(steps, dim=-1)], dim=-1)
        q = q + last[:, None, :, None]               # residual on last observed value
        return q if normalized_output else self._denorm(q)

    @torch.no_grad()
    def forecast(self, window: np.ndarray) -> np.ndarray:
        """Single-window inference: (W, V) numpy -> (H, V, Q) numpy."""
        was_training = self.training
        self.eval()
        x = torch.as_tensor(np.asarray(window, dtype=np.float32))[None]
        out = self(x)[0].cpu().numpy().astype(np.float64)
        if was_training:
            self.train()
        return out

    # ------------------------------------------------------------- persist
    def save(self, path: str, extra: dict | None = None) -> None:
        torch.save({
            "state_dict": self.state_dict(),
            "window": self.W, "horizon": self.H, "n_vitals": self.V,
            "vital_names": VITAL_NAMES,
            "model_cfg": asdict(self.cfg),
            "extra": extra or {},
        }, path)

    @classmethod
    def load(cls, path: str, map_location: str = "cpu") -> "GRUQuantileForecaster":
        ckpt = torch.load(path, map_location=map_location, weights_only=False)
        if ckpt["vital_names"] != VITAL_NAMES:
            raise ValueError(f"checkpoint vitals {ckpt['vital_names']} != config {VITAL_NAMES}")
        mc = dict(ckpt["model_cfg"])
        mc["quantiles"] = tuple(mc["quantiles"])
        model = cls(ckpt["window"], ckpt["horizon"], ckpt["n_vitals"], ModelConfig(**mc))
        model.load_state_dict(ckpt["state_dict"])
        model.eval()
        return model


def pinball_loss(pred: torch.Tensor, target: torch.Tensor,
                 quantiles: Sequence[float]) -> torch.Tensor:
    """
    Quantile (pinball) loss.
    pred: (B, H, V, Q), target: (B, H, V) — both in the same units
    (use normalized units during training so every vital weighs the same).
    """
    q = torch.as_tensor(quantiles, dtype=pred.dtype, device=pred.device)
    err = target[..., None] - pred
    return torch.maximum(q * err, (q - 1) * err).mean()
