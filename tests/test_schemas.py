"""app/schemas.py (T001 I1, contracts item 2): ingest message rules of docs/api/websockets.md §1.1,
baseline body of docs/api/openapi.yaml, and the dashboard / ready models.

The 16 KB frame limit (MAX_MESSAGE_BYTES) is enforced by the ingest endpoint (I3); here only the
constant and the per-field length limits are checked.
"""

import math
import typing

import pytest
from pydantic import ValidationError

from app.schemas import (
    ID_PATTERN,
    LEVEL_NAMES,
    MAX_MESSAGE_BYTES,
    TRIAGE_COLOURS,
    VITAL_BOUNDS,
    VITAL_NAMES,
    AckMessage,
    BaselineIn,
    DashboardMessage,
    DashboardMl,
    IngestMessage,
    IngestVitals,
    LevelName,
    MlStatus,
    Ready,
    Triage,
    WsErrorMessage,
)

FULL = {"hr": 72, "spo2": 98, "sbp": 118, "resp": 14, "temp": 36.7}
VALID = {
    "msg_id": "r-0001",
    "astronaut_id": "A-01",
    "name": "Ares",
    "timestamp": 1731672000.0,
    "vitals": FULL,
}

_DROP = object()  # marker: remove the key from the message


def msg(**over):
    data = {**VALID, **over}
    return {k: v for k, v in data.items() if v is not _DROP}


def rejects(data, model=IngestMessage):
    with pytest.raises(ValidationError) as info:
        model.model_validate(data)
    return info.value.errors()


# ------------------------------------------------------------------ constants
def test_constants():
    assert VITAL_NAMES == ("hr", "spo2", "sbp", "resp", "temp")
    assert MAX_MESSAGE_BYTES == 16 * 1024
    assert LEVEL_NAMES == ("Rangos normales", "Vigilancia", "Atención inmediata")
    assert TRIAGE_COLOURS == ("green", "amber", "red")
    assert ID_PATTERN == r"^[A-Za-z0-9_\-]{1,64}$"
    assert VITAL_BOUNDS == {
        "hr": (0.0, 300.0),
        "spo2": (0.0, 100.0),
        "sbp": (0.0, 300.0),
        "resp": (0.0, 100.0),
        "temp": (20.0, 45.0),
    }


def test_literals_match_constants():
    assert typing.get_args(LevelName) == LEVEL_NAMES
    assert typing.get_args(Triage) == TRIAGE_COLOURS
    assert set(typing.get_args(MlStatus)) == {
        "prediction", "warming_up", "skipped", "error", "unavailable", "low_confidence",
    }


# ------------------------------------------------------------------ ingest: valid
def test_valid_full_message():
    m = IngestMessage.model_validate(VALID)
    assert m.astronaut_id == "A-01"
    assert m.msg_id == "r-0001"
    assert m.name == "Ares"
    assert m.timestamp == 1731672000.0
    assert m.vitals.present() == {k: float(v) for k, v in FULL.items()}


def test_minimal_message():
    m = IngestMessage.model_validate({"astronaut_id": "A-01", "vitals": {"hr": 72}})
    assert m.msg_id is None and m.name is None and m.timestamp is None
    assert m.vitals.present() == {"hr": 72.0}


def test_null_and_missing_vitals_are_dropouts():
    m = IngestMessage.model_validate(msg(vitals={"hr": 72, "spo2": None}))
    assert m.vitals.spo2 is None and m.vitals.sbp is None
    assert m.vitals.present() == {"hr": 72.0}


def test_integers_accepted_as_numbers():
    m = IngestMessage.model_validate(msg(timestamp=1731672000))
    assert m.timestamp == 1731672000.0
    assert isinstance(m.vitals.hr, float)


def test_validate_from_json_text():
    text = (
        '{"msg_id":"r-1","astronaut_id":"A-01","timestamp":1731672000.25,'
        '"vitals":{"hr":72,"spo2":98.5,"sbp":null}}'
    )
    m = IngestMessage.model_validate_json(text)
    assert m.vitals.present() == {"hr": 72.0, "spo2": 98.5}


@pytest.mark.parametrize("name", VITAL_NAMES)
def test_bounds_are_inclusive(name):
    low, high = VITAL_BOUNDS[name]
    for value in (low, high):
        m = IngestMessage.model_validate(msg(vitals={name: value}))
        assert getattr(m.vitals, name) == value


# ------------------------------------------------------------------ ingest: rejections
@pytest.mark.parametrize("key", ["ts", "rr", "type", "ml", "extra"])
def test_unknown_top_level_key_rejected(key):
    errors = rejects({**VALID, key: 1})
    assert any(e["type"] == "extra_forbidden" and e["loc"] == (key,) for e in errors)


@pytest.mark.parametrize("key", ["rr", "urine", "bv", "HR", "bp", "respiration"])
def test_unknown_vital_key_rejected(key):
    errors = rejects(msg(vitals={**FULL, key: 16}))
    assert any(e["type"] == "extra_forbidden" and e["loc"] == ("vitals", key) for e in errors)


def test_legacy_frontend_message_rejected():
    legacy = {
        "astronaut_id": "A-01",
        "name": "Ares",
        "ts": 1731700000000,
        "vitals": {"spo2": 97, "hr": 74, "rr": 16, "urine": 52, "bv": 98},
    }
    rejects(legacy)


@pytest.mark.parametrize("name", VITAL_NAMES)
@pytest.mark.parametrize("value", [True, False, "72", "", [72], {"v": 72}])
def test_non_number_vital_rejected(name, value):
    rejects(msg(vitals={**FULL, name: value}))


@pytest.mark.parametrize("name", VITAL_NAMES)
@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
def test_non_finite_vital_rejected(name, value):
    rejects(msg(vitals={**FULL, name: value}))


@pytest.mark.parametrize("name", VITAL_NAMES)
def test_out_of_bounds_vital_rejected(name):
    low, high = VITAL_BOUNDS[name]
    rejects(msg(vitals={**FULL, name: low - 0.1}))
    rejects(msg(vitals={**FULL, name: high + 0.1}))


@pytest.mark.parametrize(
    "vitals",
    [{}, {"hr": None}, dict.fromkeys(("hr", "spo2", "sbp", "resp", "temp"))],
    ids=["empty", "one-null", "all-null"],
)
def test_no_vital_present_rejected(vitals):
    rejects(msg(vitals=vitals))


@pytest.mark.parametrize("vitals", [None, [], "hr=72", 72])
def test_vitals_not_an_object_rejected(vitals):
    rejects(msg(vitals=vitals))


def test_vitals_required():
    rejects(msg(vitals=_DROP))


def test_astronaut_id_required():
    rejects(msg(astronaut_id=_DROP))


@pytest.mark.parametrize(
    "bad_id",
    ["bad id", "", "a" * 65, "ñ", "A.01", "A/01", "A-01\n", " A-01", 123, None, True],
    ids=["space", "empty", "65-chars", "n-tilde", "dot", "slash", "trailing-newline", "leading-space",
         "int", "null", "bool"],
)
def test_bad_astronaut_id_rejected(bad_id):
    rejects(msg(astronaut_id=bad_id))


@pytest.mark.parametrize("good_id", ["A-01", "a" * 64, "x", "under_score", "-", "0"])
def test_good_astronaut_id_accepted(good_id):
    assert IngestMessage.model_validate(msg(astronaut_id=good_id)).astronaut_id == good_id


@pytest.mark.parametrize(
    "ts", [0, 0.0, -1, -1731672000.0, math.nan, math.inf, -math.inf, True, "1731672000"],
    ids=["zero", "zero-float", "neg", "neg-big", "nan", "inf", "-inf", "bool", "string"],
)
def test_bad_timestamp_rejected(ts):
    rejects(msg(timestamp=ts))


def test_timestamp_null_means_server_time():
    assert IngestMessage.model_validate(msg(timestamp=None)).timestamp is None


@pytest.mark.parametrize("msg_id", ["", "m" * 65, 123, True])
def test_bad_msg_id_rejected(msg_id):
    rejects(msg(msg_id=msg_id))


def test_msg_id_64_chars_accepted():
    assert IngestMessage.model_validate(msg(msg_id="m" * 64)).msg_id == "m" * 64


@pytest.mark.parametrize("name", ["", "n" * 65, 42, False])
def test_bad_name_rejected(name):
    rejects(msg(name=name))


def test_name_64_chars_accepted():
    assert IngestMessage.model_validate(msg(name="n" * 64)).name == "n" * 64


def test_oversized_fields_rejected():
    rejects(msg(name="n" * MAX_MESSAGE_BYTES, msg_id="m" * MAX_MESSAGE_BYTES))


@pytest.mark.parametrize("payload", [[VALID], "text", 42, None])
def test_non_object_message_rejected(payload):
    rejects(payload)


def test_error_details_are_json_safe_for_ws_error():
    """websockets.md §1.2: details = list of {loc, msg, type}; loc of a typo is ['vitals', 'rr']."""
    errors = rejects(msg(vitals={**FULL, "rr": 16}))
    err = next(e for e in errors if e["type"] == "extra_forbidden")
    assert [str(p) for p in err["loc"]] == ["vitals", "rr"]


def test_ingest_vitals_standalone():
    assert IngestVitals.model_validate({"temp": 36.6}).present() == {"temp": 36.6}
    rejects({"hr": None, "spo2": None}, IngestVitals)


# ------------------------------------------------------------------ baseline body
BASELINE = {"hr": 65, "spo2": 98, "sbp": 112, "resp": 14, "temp": 36.8}


def test_baseline_valid():
    b = BaselineIn.model_validate(BASELINE)
    assert b.model_dump() == {k: float(v) for k, v in BASELINE.items()}


@pytest.mark.parametrize("missing", list(BASELINE))
def test_baseline_requires_all_five(missing):
    rejects({k: v for k, v in BASELINE.items() if k != missing}, BaselineIn)


@pytest.mark.parametrize("missing", list(BASELINE))
def test_baseline_rejects_null(missing):
    rejects({**BASELINE, missing: None}, BaselineIn)


def test_baseline_rejects_unknown_key():
    rejects({**BASELINE, "rr": 14}, BaselineIn)


@pytest.mark.parametrize("value", [True, "65", math.nan, math.inf, -1, 301])
def test_baseline_rejects_bad_hr(value):
    rejects({**BASELINE, "hr": value}, BaselineIn)


@pytest.mark.parametrize("temp", [19.9, 45.1])
def test_baseline_rejects_out_of_bounds_temp(temp):
    rejects({**BASELINE, "temp": temp}, BaselineIn)


# ------------------------------------------------------------------ outgoing models
def _ml(**over):
    base = {
        "triage": "amber",
        "label": "Vigilancia",
        "prob": 0.83,
        "flags": {"hr": "amber", "spo2": "green"},
        "level": 1,
        "level_name": "Vigilancia",
        "source": "ml",
        "mode": "ml",
        "status": "prediction",
        "model_version": "gru_v1",
        "news2": {"total": 1, "per_vital": {"hr": 0, "temp": 1}},
        "shock_index": 0.61,
    }
    base.update(over)
    return base


def test_dashboard_ml_valid_and_safe_mode():
    DashboardMl.model_validate(_ml())
    DashboardMl.model_validate(
        _ml(
            prob=None,
            source="news2",
            mode="safe",
            status="unavailable",
            model_version=None,
            shock_index=None,
        )
    )


@pytest.mark.parametrize(
    "override",
    [
        {"triage": "blue"},
        {"label": "Normal"},
        {"level": 3},
        {"level_name": "Alert"},
        {"source": "deterministic"},
        {"mode": "degraded"},
        {"status": "bogus"},
        {"flags": {"hr": "yellow"}},
    ],
    ids=lambda o: next(iter(o)),
)
def test_dashboard_ml_rejects_out_of_contract_values(override):
    rejects(_ml(**override), DashboardMl)


@pytest.mark.parametrize("field", list(_ml()))
def test_dashboard_ml_every_field_required(field):
    data = _ml()
    del data[field]
    rejects(data, DashboardMl)


def test_dashboard_message_valid():
    m = DashboardMessage.model_validate(
        {"astronaut_id": "A-01", "name": "Ares", "ts": 1731672000000, "vitals": {"hr": 72.0}, "ml": _ml()}
    )
    assert m.ts == 1731672000000


def test_ack_and_ws_error_shapes():
    ack = AckMessage(
        msg_id=None, astronaut_id="A-01", ts=1, level=0, level_name="Rangos normales", source="news2"
    )
    assert ack.model_dump() == {
        "type": "ack", "msg_id": None, "astronaut_id": "A-01", "ts": 1,
        "level": 0, "level_name": "Rangos normales", "source": "news2",
    }
    err = WsErrorMessage.model_validate(
        {"msg_id": "r-1", "error": {"code": "too_large", "message": "frame too large"}}
    )
    assert err.model_dump() == {
        "type": "error",
        "msg_id": "r-1",
        "error": {"code": "too_large", "message": "frame too large", "details": None},
    }
    rejects({"msg_id": None, "error": {"code": "other", "message": "x"}}, WsErrorMessage)


def test_ready_model_rejects_unknown_mode():
    rejects({"mode": "degraded", "checks": {"db": "ok", "ml": "ok"}, "model_version": None}, Ready)
