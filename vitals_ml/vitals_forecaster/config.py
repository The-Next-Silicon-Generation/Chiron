"""
Central configuration for the vital-sign forecaster.

Everything the team still has to decide lives here, so nobody has to dig
through the code to change it. Values marked  # TODO(Laura)  are clinical
placeholders: they are NOT validated and must be replaced by the team's
emergency doctor before any demo claim is made.
"""
from dataclasses import dataclass, field
from typing import Dict, List, Literal, Tuple

Direction = Literal["up", "down", "both"]


@dataclass(frozen=True)
class VitalSpec:
    name: str
    unit: str
    # Which change is dangerous: "up" (only increases), "down" (only
    # decreases) or "both".
    danger_direction: Direction
    # Physically plausible range; anything outside is treated as a sensor
    # artifact and dropped before the model sees it.
    valid_range: Tuple[float, float]
    # Width of the p10–p90 forecast band (in the vital's own unit) at which
    # confidence drops to 0. Narrower band → higher confidence.
    max_band_width: float


# Order matters: it defines the channel order of every tensor in the package.
VITALS: List[VitalSpec] = [
    VitalSpec("hr",   "bpm",  "both", (20, 250),  40.0),   # TODO(Laura): direction
    VitalSpec("spo2", "%",    "down", (50, 100),  8.0),
    VitalSpec("sbp",  "mmHg", "down", (40, 260),  40.0),
    VitalSpec("resp", "rpm",  "both", (3, 60),    12.0),   # TODO(Laura): direction
    VitalSpec("temp", "°C",   "both", (30, 43),   1.5),
]
VITAL_NAMES = [v.name for v in VITALS]
N_VITALS = len(VITALS)


@dataclass
class StreamConfig:
    sample_rate_hz: float = 1.0      # every stream is resampled to this rate
    max_gap_s: float = 10.0          # forward-fill gaps up to this; longer gap → buffer reset
    hampel_half_window: int = 5      # samples each side for the spike filter
    hampel_n_sigmas: float = 3.0


@dataclass
class WindowConfig:
    window_s: int = 300              # W: history the model reads (5 min)
    horizon_s: int = 120             # H: how far ahead it predicts (2 min)
    k_edge: int = 10                 # samples averaged at each end when computing delta
    baseline_s: int = 120            # first N seconds of a session = personal baseline

    def window_len(self, rate: float) -> int:
        return int(self.window_s * rate)

    def horizon_len(self, rate: float) -> int:
        return int(self.horizon_s * rate)


@dataclass
class ModelConfig:
    hidden_size: int = 64
    num_layers: int = 2
    dropout: float = 0.1
    quantiles: Tuple[float, ...] = (0.1, 0.5, 0.9)


@dataclass
class ZoneThresholds:
    watch: float
    alert: float


@dataclass
class ZoneConfig:
    # Thresholds are applied to the *danger score* = delta projected onto the
    # dangerous direction, as a fraction of the personal baseline
    # (0.10 = 10 % change).
    # TODO(Laura): every number below is a placeholder.
    window_delta: Dict[str, ZoneThresholds] = field(default_factory=lambda: {
        "hr":   ZoneThresholds(0.10, 0.20),
        "spo2": ZoneThresholds(0.02, 0.05),
        "sbp":  ZoneThresholds(0.08, 0.15),
        "resp": ZoneThresholds(0.15, 0.30),
        "temp": ZoneThresholds(0.01, 0.02),
    })
    session_delta: Dict[str, ZoneThresholds] = field(default_factory=lambda: {
        "hr":   ZoneThresholds(0.15, 0.30),
        "spo2": ZoneThresholds(0.03, 0.07),
        "sbp":  ZoneThresholds(0.10, 0.20),
        "resp": ZoneThresholds(0.20, 0.40),
        "temp": ZoneThresholds(0.015, 0.03),
    })
    # Combined index: change of shock index (HR / SBP). TODO(Laura)
    shock_index_delta: ZoneThresholds = field(default_factory=lambda: ZoneThresholds(0.15, 0.30))

    persistence_steps: int = 5       # consecutive steps above a threshold before the zone rises
    hysteresis: float = 0.8          # zone drops only when score < threshold * hysteresis
    min_confidence: float = 0.8      # below this, the output is flagged so the Core prefers NEWS2
    # A predicted trend can raise "watch" on its own, but "alert" also needs the
    # observed (real-data) danger score to have crossed the watch threshold.
    alert_requires_observed: bool = True

    def to_dict(self) -> dict:
        from dataclasses import asdict
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "ZoneConfig":
        th = lambda m: {k: ZoneThresholds(**v) for k, v in m.items()}
        return cls(window_delta=th(d["window_delta"]), session_delta=th(d["session_delta"]),
                   shock_index_delta=ZoneThresholds(**d["shock_index_delta"]),
                   persistence_steps=d["persistence_steps"], hysteresis=d["hysteresis"],
                   min_confidence=d["min_confidence"],
                   alert_requires_observed=d.get("alert_requires_observed", True))


@dataclass
class Config:
    stream: StreamConfig = field(default_factory=StreamConfig)
    window: WindowConfig = field(default_factory=WindowConfig)
    model: ModelConfig = field(default_factory=ModelConfig)
    zones: ZoneConfig = field(default_factory=ZoneConfig)

    @property
    def W(self) -> int:
        return self.window.window_len(self.stream.sample_rate_hz)

    @property
    def H(self) -> int:
        return self.window.horizon_len(self.stream.sample_rate_hz)
