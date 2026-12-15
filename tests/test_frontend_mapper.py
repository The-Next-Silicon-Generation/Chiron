"""app/services/frontend_mapper.py — triage verdict -> dashboard message (T001 I2, item 5).

Contract: docs/api/websockets.md §2 / §2.1 field-by-field (design round 2 §C),
validated against app.schemas.DashboardMessage. ts = epoch ms, timestamp = epoch s.
D12: ml.label = ml.level_name (deliberate). Deviation 8: shock_index null when sbp == 0.
"""

import json

import pytest
from pydantic import ValidationError

from app.schemas import VITAL_NAMES, DashboardMessage
from app.services.frontend_mapper import display_name, ml_block, shock_index, to_dashboard, to_ms
from app.services.news2 import News2Result, score
from app.services.triage import TriageResult, triage

NORMAL = {"hr": 72, "spo2": 98, "sbp": 118, "resp": 14, "temp": 36.7}
ML_KEYS = {
    "triage", "label", "prob", "flags", "level", "level_name", "source", "mode", "status",
    "model_version", "news2", "shock_index",
}


def prediction(level=1, source="ml", confidence=0.83, per_vital=None):
    return {
        "type": "prediction",
        "msg_id": "m1",
        "astronaut_id": "A-01",
        "model_version": "gru_v1",
        "delta": {"confidence": confidence},
        "zone": {
            "level": level,
            "per_vital": per_vital or dict.fromkeys(VITAL_NAMES, "normal"),
            "recommended_source": source,
        },
    }


def verdict(vitals=None, reply=None, connected=True, pong=None):
    vitals = NORMAL if vitals is None else vitals
    return triage(vitals, score(vitals), reply, connected=connected, pong_model_version=pong)


def make_result(**overrides):
    params = {
        "level": 0, "source": "news2", "status": "unavailable", "mode": "safe", "model_version": None,
        "confidence": None, "flags": {"hr": "green"}, "news2": News2Result(total=0, per_vital={"hr": 0}),
    }
    params.update(overrides)
    return TriageResult(**params)


# ------------------------------------------------------------------ to_ms
@pytest.mark.parametrize(
    ("seconds", "ms"),
    [
        (1731672000.0, 1731672000000),
        (1731672000, 1731672000000),
        (1731672000.5, 1731672000500),
        (1731672000.123, 1731672000123),
        (1731672000.9996, 1731672001000),
        (0.001, 1),
    ],
)
def test_to_ms(seconds, ms):
    out = to_ms(seconds)
    assert out == ms
    assert isinstance(out, int)


# ------------------------------------------------------------------ shock_index
@pytest.mark.parametrize(
    ("vitals", "expected"),
    [
        ({"hr": 72, "sbp": 118}, 0.61),
        ({"hr": 100, "sbp": 90}, 1.11),
        ({"hr": 120, "sbp": 80}, 1.5),
        ({"hr": 0, "sbp": 120}, 0.0),
        ({"hr": 72, "sbp": None}, None),
        ({"hr": None, "sbp": 118}, None),
        ({"sbp": 118}, None),
        ({"hr": 72}, None),
        ({}, None),
        ({"hr": 72, "sbp": 0}, None),  # deviation 8: no division by zero
        ({"hr": 72, "sbp": 0.0}, None),
    ],
)
def test_shock_index(vitals, expected):
    assert shock_index(vitals) == expected


# ------------------------------------------------------------------ display_name
@pytest.mark.parametrize(
    ("name", "stored", "expected"),
    [
        ("Ares", "Old", "Ares"),
        ("Ares", None, "Ares"),
        (None, "Stored", "Stored"),
        (None, None, "A-01"),
    ],
)
def test_display_name_fallback(name, stored, expected):
    assert display_name("A-01", name, stored) == expected


def test_display_name_defaults_to_id():
    assert display_name("A-01") == "A-01"


# ------------------------------------------------------------------ ml block
def test_ml_block_keys_and_label_equals_level_name():
    block = ml_block(NORMAL, verdict(reply=prediction(level=1)))
    assert set(block) == ML_KEYS
    assert block["label"] == block["level_name"] == "Vigilancia"  # D12
    assert block["triage"] == "amber"
    assert block["level"] == 1


@pytest.mark.parametrize(
    ("confidence", "prob"),
    [(0.83, 0.83), (0.8349, 0.83), (0.8351, 0.84), (1, 1.0), (0.999, 1.0), (0.004, 0.0)],
)
def test_prob_is_confidence_rounded_to_2dp(confidence, prob):
    block = ml_block(NORMAL, verdict(reply=prediction(confidence=confidence)))
    assert block["prob"] == prob


def test_prob_null_when_confidence_missing_in_ml_mode():
    reply = prediction()
    del reply["delta"]
    block = ml_block(NORMAL, verdict(reply=reply))
    assert block["source"] == "ml"
    assert block["prob"] is None


@pytest.mark.parametrize(
    "reply",
    [
        None,
        prediction(source="deterministic"),
        {"type": "warming_up"},
        {"type": "skipped"},
        {"type": "error"},
    ],
)
def test_prob_null_when_gate_fails(reply):
    assert ml_block(NORMAL, verdict(reply=reply))["prob"] is None


def test_prob_null_for_news2_source_even_with_confidence():
    result = make_result(source="news2", confidence=0.9)
    assert ml_block({"hr": 72}, result)["prob"] is None


def test_ml_block_news2_and_shock_index():
    vitals = {"hr": 120, "sbp": 80, "spo2": None}
    block = ml_block(vitals, verdict(vitals=vitals, reply=None, connected=False))
    assert block["news2"] == {"total": 5, "per_vital": {"hr": 2, "sbp": 3}}
    assert block["shock_index"] == 1.5
    assert block["mode"] == "safe"
    assert block["status"] == "unavailable"
    assert block["source"] == "news2"
    assert block["model_version"] is None


# ------------------------------------------------------------------ to_dashboard
def test_to_dashboard_ml_mode_field_by_field():
    vitals = {"hr": 72, "spo2": 98, "sbp": 118, "resp": 14, "temp": 36.7}
    zones = {**dict.fromkeys(VITAL_NAMES, "normal"), "hr": "watch"}
    result = verdict(reply=prediction(level=1, per_vital=zones))
    msg = to_dashboard("A-01", 1731672000.0, vitals, result, "Ares")
    assert msg == {
        "astronaut_id": "A-01",
        "name": "Ares",
        "ts": 1731672000000,
        "vitals": {"hr": 72, "spo2": 98, "sbp": 118, "resp": 14, "temp": 36.7},
        "ml": {
            "triage": "amber",
            "label": "Vigilancia",
            "prob": 0.83,
            "flags": {"hr": "amber", "spo2": "green", "sbp": "green", "resp": "green", "temp": "green"},
            "level": 1,
            "level_name": "Vigilancia",
            "source": "ml",
            "mode": "ml",
            "status": "prediction",
            "model_version": "gru_v1",
            "news2": {"total": 0, "per_vital": {"hr": 0, "spo2": 0, "sbp": 0, "resp": 0, "temp": 0}},
            "shock_index": 0.61,
        },
    }
    DashboardMessage.model_validate(msg)
    json.dumps(msg, allow_nan=False)


def test_to_dashboard_safe_mode_field_by_field():
    vitals = {"hr": 72, "spo2": 90, "sbp": None, "resp": None, "temp": 36.7}
    msg = to_dashboard("A-02", 1731672000.25, vitals, verdict(vitals=vitals, reply=None, connected=False),
                       stored_name="Bellatrix")
    assert msg == {
        "astronaut_id": "A-02",
        "name": "Bellatrix",
        "ts": 1731672000250,
        "vitals": {"hr": 72, "spo2": 90, "temp": 36.7},
        "ml": {
            "triage": "amber",
            "label": "Vigilancia",
            "prob": None,
            "flags": {"hr": "green", "spo2": "red", "temp": "green"},
            "level": 1,
            "level_name": "Vigilancia",
            "source": "news2",
            "mode": "safe",
            "status": "unavailable",
            "model_version": None,
            "news2": {"total": 3, "per_vital": {"hr": 0, "spo2": 3, "temp": 0}},
            "shock_index": None,
        },
    }


@pytest.mark.parametrize(
    ("reply", "connected", "status", "mode"),
    [
        (prediction(), True, "prediction", "ml"),
        (prediction(source="deterministic"), True, "low_confidence", "ml"),
        ({"type": "warming_up"}, True, "warming_up", "ml"),
        ({"type": "skipped"}, True, "skipped", "ml"),
        ({"type": "error", "error": "max sessions reached"}, True, "error", "ml"),
        (None, True, "unavailable", "ml"),
        (None, False, "unavailable", "safe"),
        ({"type": "pong"}, True, "error", "ml"),
    ],
)
def test_to_dashboard_every_status_validates(reply, connected, status, mode):
    msg = to_dashboard("A-01", 1731672000.0, NORMAL, verdict(reply=reply, connected=connected, pong="gru_v1"))
    DashboardMessage.model_validate(msg)
    assert msg["ml"]["status"] == status
    assert msg["ml"]["mode"] == mode
    assert msg["ml"]["model_version"] == "gru_v1"


@pytest.mark.parametrize("level", [0, 1, 2])
def test_to_dashboard_level_triage_label_consistent(level):
    vitals = {
        0: NORMAL,
        1: {**NORMAL, "spo2": 90},
        2: {"hr": 115, "spo2": 93, "sbp": 118, "resp": 22, "temp": 38.5},
    }[level]
    msg = to_dashboard("A-01", 1.0, vitals, verdict(vitals=vitals, reply=None))
    ml = msg["ml"]
    assert ml["level"] == level
    assert ml["triage"] == ("green", "amber", "red")[level]
    assert ml["level_name"] == ("Rangos normales", "Vigilancia", "Atención inmediata")[level]
    assert ml["label"] == ml["level_name"]


def test_to_dashboard_omits_null_and_missing_vitals():
    vitals = {"hr": 72, "spo2": None}
    msg = to_dashboard("A-01", 1.0, vitals, verdict(vitals=vitals))
    assert msg["vitals"] == {"hr": 72}
    assert set(msg["ml"]["flags"]) == {"hr"}
    assert msg["ml"]["news2"]["per_vital"] == {"hr": 0}


def test_to_dashboard_ignores_unknown_vital_keys():
    vitals = {**NORMAL, "rr": 3}
    msg = to_dashboard("A-01", 1.0, vitals, verdict(vitals=vitals))
    assert set(msg["vitals"]) == set(VITAL_NAMES)


@pytest.mark.parametrize(
    ("name", "stored", "expected"),
    [("Ares", "Old", "Ares"), (None, "Old", "Old"), (None, None, "A-01")],
)
def test_to_dashboard_name_fallback(name, stored, expected):
    msg = to_dashboard("A-01", 1.0, NORMAL, verdict(), name=name, stored_name=stored)
    assert msg["name"] == expected


def test_to_dashboard_ts_is_ms_int():
    msg = to_dashboard("A-01", 1731672000.123, NORMAL, verdict())
    assert msg["ts"] == 1731672000123
    assert isinstance(msg["ts"], int)


def test_to_dashboard_does_not_alias_result_flags():
    result = verdict()
    msg = to_dashboard("A-01", 1.0, NORMAL, result)
    msg["ml"]["flags"]["hr"] = "red"
    msg["ml"]["news2"]["per_vital"]["hr"] = 3
    assert result.flags["hr"] == "green"
    assert result.news2.per_vital["hr"] == 0


# ------------------------------------------------------------------ DashboardMessage validation
@pytest.mark.parametrize(
    "overrides",
    [
        {"status": "bogus"},
        {"mode": "offline"},
        {"source": "contextual"},
        {"flags": {"hr": "purple"}},
        {"model_version": 3},
    ],
)
def test_to_dashboard_rejects_contract_violations(overrides):
    with pytest.raises(ValidationError):
        to_dashboard("A-01", 1.0, {"hr": 72}, make_result(**overrides))
