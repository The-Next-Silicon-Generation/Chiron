"""Message and REST models (docs/api/openapi.yaml, docs/api/websockets.md).

Vitals follow the CLAUDE.md glossary: hr (bpm), spo2 (%), sbp (mmHg),
resp (breaths/min), temp (degC).
"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, Strict, model_validator
from pydantic.fields import FieldInfo

ID_PATTERN = r"^[A-Za-z0-9_\-]{1,64}$"

VITAL_NAMES: tuple[str, ...] = ("hr", "spo2", "sbp", "resp", "temp")

# Wide plausibility bounds (D8 / Q15), inclusive. Not clinical ranges.
VITAL_BOUNDS: dict[str, tuple[float, float]] = {
    "hr": (0.0, 300.0),
    "spo2": (0.0, 100.0),
    "sbp": (0.0, 300.0),
    "resp": (0.0, 100.0),
    "temp": (20.0, 45.0),
}

# CONV §5 triage level names, indexed by level 0/1/2.
LEVEL_NAMES: tuple[str, str, str] = ("Rangos normales", "Vigilancia", "Atención inmediata")
TRIAGE_COLOURS: tuple[str, str, str] = ("green", "amber", "red")

MAX_MESSAGE_BYTES = 16 * 1024

AstronautId = Annotated[str, Strict(), Field(pattern=ID_PATTERN)]
MsgId = Annotated[str, Strict(), Field(min_length=1, max_length=64)]
Name = Annotated[str, Strict(), Field(min_length=1, max_length=64)]
# JSON numbers only (strict: no strings, no booleans), finite.
Number = Annotated[float, Strict(), Field(allow_inf_nan=False)]

Level = Literal[0, 1, 2]
LevelName = Literal["Rangos normales", "Vigilancia", "Atención inmediata"]
Triage = Literal["green", "amber", "red"]
Source = Literal["ml", "news2"]
Mode = Literal["ml", "safe"]
MlStatus = Literal["prediction", "warming_up", "skipped", "error", "unavailable", "low_confidence"]
TsSource = Literal["device", "server"]


def _bounds(name: str) -> FieldInfo:
    low, high = VITAL_BOUNDS[name]
    return Field(ge=low, le=high, allow_inf_nan=False)


HrValue = Annotated[float, Strict(), _bounds("hr")]
Spo2Value = Annotated[float, Strict(), _bounds("spo2")]
SbpValue = Annotated[float, Strict(), _bounds("sbp")]
RespValue = Annotated[float, Strict(), _bounds("resp")]
TempValue = Annotated[float, Strict(), _bounds("temp")]


# ------------------------------------------------------------------ ingest (/ws/vitals)
class IngestVitals(BaseModel):
    """Vitals of one reading. null or missing = sensor dropout; at least one must be present."""

    model_config = ConfigDict(extra="forbid")

    hr: HrValue | None = None
    spo2: Spo2Value | None = None
    sbp: SbpValue | None = None
    resp: RespValue | None = None
    temp: TempValue | None = None

    @model_validator(mode="after")
    def _at_least_one(self) -> "IngestVitals":
        if all(getattr(self, name) is None for name in VITAL_NAMES):
            raise ValueError("at least one vital must be a number")
        return self

    def present(self) -> dict[str, float]:
        """Non-null vitals only."""
        return {name: value for name in VITAL_NAMES if (value := getattr(self, name)) is not None}


class IngestMessage(BaseModel):
    """One reading sent by an astronaut device. Unknown keys are rejected."""

    model_config = ConfigDict(extra="forbid")

    msg_id: MsgId | None = None
    astronaut_id: AstronautId
    name: Name | None = None
    timestamp: Annotated[Number, Field(gt=0)] | None = None  # epoch seconds; missing -> server time
    vitals: IngestVitals


class AckMessage(BaseModel):
    """Reply to a valid reading, sent after it was persisted and triaged."""

    type: Literal["ack"] = "ack"
    msg_id: str | None
    astronaut_id: str
    ts: int  # reading time, epoch milliseconds
    level: Level
    level_name: LevelName
    source: Source


class WsErrorBody(BaseModel):
    code: Literal["invalid_json", "invalid_message", "too_large", "internal_error"]
    message: str
    details: object | None = None


class WsErrorMessage(BaseModel):
    """Reply to an invalid ingest message. The connection stays open."""

    type: Literal["error"] = "error"
    msg_id: str | None
    error: WsErrorBody


# ------------------------------------------------------------------ REST error body
class ErrorBody(BaseModel):
    code: str
    message: str
    details: object | None = None


class ErrorResponse(BaseModel):
    error: ErrorBody


# ------------------------------------------------------------------ dashboard (/ws/dashboard, REST)
class News2(BaseModel):
    total: int
    per_vital: dict[str, int]


class DashboardMl(BaseModel):
    """`ml` block of a dashboard message (field-by-field mapping in docs/api/websockets.md)."""

    triage: Triage
    label: LevelName
    prob: float | None
    flags: dict[str, Triage]
    level: Level
    level_name: LevelName
    source: Source
    mode: Mode
    status: MlStatus
    model_version: str | None
    news2: News2
    shock_index: float | None


class DashboardMessage(BaseModel):
    """One reading of one astronaut as the frontend consumes it."""

    astronaut_id: str
    name: str
    ts: int  # epoch milliseconds
    vitals: dict[str, float]  # null / missing vitals omitted
    ml: DashboardMl


# ------------------------------------------------------------------ baseline
class BaselineIn(BaseModel):
    """Flight-surgeon baseline. All five vitals are required (the ML contract requires them)."""

    model_config = ConfigDict(extra="forbid")

    hr: HrValue
    spo2: Spo2Value
    sbp: SbpValue
    resp: RespValue
    temp: TempValue


class BaselineOut(BaseModel):
    astronaut_id: str
    baseline: BaselineIn
    updated_at: int  # epoch milliseconds
    # True only when the ML service acknowledged the set_baseline. False when ML is disconnected or
    # handshaking (D21: the stored baseline is delivered on (re)connect), timed out or replied error.
    applied_to_ml: bool


# ------------------------------------------------------------------ crew
class CrewMember(BaseModel):
    astronaut_id: str
    name: str
    last_seen: int | None  # epoch milliseconds of the latest reading, null if none


# ------------------------------------------------------------------ health
class Health(BaseModel):
    status: Literal["ok"] = "ok"


class ReadyChecks(BaseModel):
    db: Literal["ok", "error"]
    ml: Literal["ok", "unavailable"]


class Ready(BaseModel):
    status: Literal["ok"] = "ok"
    mode: Mode
    checks: ReadyChecks
    model_version: str | None
