"""app/services/triage.py — ML reply + NEWS2 -> one verdict (T001 I2, design item 5).

Contract: docs/api/websockets.md §2.1-2.2 (design round 2 §B/§C), CONV §5 level names.
- Gate passed = reply type "prediction" AND zone.recommended_source == "ml" (no 0.8 re-check).
- Gate passed -> level max(zone.level, news2_level), source ml, mode ml, prob = confidence.
- Otherwise -> level news2_level, source news2, mode ml if connected else safe,
  model_version = last pong model_version.
- Malformed prediction / unexpected reply type -> status error + warning log (deviation 2).
- Flags only for present vitals: worse of zone colour (gate passed) and NEWS2 colour (rec. D).
- Full-context JSON v1 shape (D20).
"""

import copy
import json
import logging

import pytest

from app.schemas import LEVEL_NAMES, TRIAGE_COLOURS, VITAL_NAMES
from app.services.news2 import News2Result, score
from app.services.triage import (
    CONTEXT_VERSION,
    TriageResult,
    flags,
    full_context,
    ml_status,
    news2_colour,
    triage,
)

NORMAL = {"hr": 72, "spo2": 98, "sbp": 118, "resp": 14, "temp": 36.7}
ALL_NORMAL_ZONES = dict.fromkeys(VITAL_NAMES, "normal")


def prediction(level=1, source="ml", confidence=0.83, per_vital=None, model_version="gru_v1", **extra):
    reply = {
        "type": "prediction",
        "msg_id": "m1",
        "astronaut_id": "A-01",
        "timestamp": 1731672000.0,
        "model_version": model_version,
        "status": "ok",
        "delta": {"per_vital": {}, "confidence": confidence},
        "zone": {
            "overall": "watch",
            "level": level,
            "per_vital": dict(ALL_NORMAL_ZONES) if per_vital is None else per_vital,
            "recommended_source": source,
            "low_confidence": source != "ml",
        },
    }
    reply.update(extra)
    return reply


def run_triage(vitals=None, reply=None, connected=True, pong="gru_v0"):
    vitals = NORMAL if vitals is None else vitals
    return triage(vitals, score(vitals), reply, connected=connected, pong_model_version=pong)


def events(caplog, name):
    return [r for r in caplog.records if r.getMessage() == name]


# ------------------------------------------------------------------ gate matrix
def test_gate_passed_uses_ml():
    result = run_triage(reply=prediction(level=1, confidence=0.83))
    assert result.level == 1
    assert result.source == "ml"
    assert result.status == "prediction"
    assert result.mode == "ml"
    assert result.model_version == "gru_v1"
    assert result.confidence == 0.83
    assert result.level_name == "Vigilancia"
    assert result.triage == "amber"


def test_gate_passed_mode_is_ml_even_if_connected_flag_false():
    # A prediction was received, so the verdict is ML mode (table §2.1: ML mode -> "ml").
    result = run_triage(reply=prediction(level=0), connected=False)
    assert result.mode == "ml"
    assert result.source == "ml"


@pytest.mark.parametrize(
    ("zone_level", "vitals", "expected"),
    [
        (0, NORMAL, 0),
        (2, NORMAL, 2),  # ML worse than NEWS2
        (0, {**NORMAL, "spo2": 90}, 1),  # NEWS2 single 3 worse than ML
        (1, {"hr": 115, "spo2": 93, "sbp": 118, "resp": 22, "temp": 38.5}, 2),  # NEWS2 7 -> 2
        (2, {"hr": 115, "spo2": 93, "sbp": 118, "resp": 22, "temp": 38.5}, 2),
    ],
)
def test_gate_passed_level_is_max_of_ml_and_news2(zone_level, vitals, expected):
    result = run_triage(vitals=vitals, reply=prediction(level=zone_level))
    assert result.level == expected
    assert result.source == "ml"


def test_low_confidence_defers_to_news2():
    vitals = {**NORMAL, "spo2": 90}
    result = run_triage(vitals=vitals, reply=prediction(level=2, source="deterministic", confidence=0.5))
    assert result.status == "low_confidence"
    assert result.source == "news2"
    assert result.level == 1  # news2_level, the zone level 2 is ignored
    assert result.mode == "ml"
    assert result.confidence is None
    assert result.model_version == "gru_v0"  # last pong, not the reply


def test_gate_does_not_recheck_confidence_threshold():
    # recommended_source "ml" with confidence < 0.8: the backend trusts the ML service (no 0.8 check).
    result = run_triage(reply=prediction(level=1, source="ml", confidence=0.5))
    assert result.status == "prediction"
    assert result.source == "ml"
    assert result.confidence == 0.5


def test_recommended_source_missing_is_low_confidence():
    reply = prediction(level=2)
    del reply["zone"]["recommended_source"]
    result = run_triage(reply=reply)
    assert result.status == "low_confidence"
    assert result.source == "news2"
    assert result.level == 0


@pytest.mark.parametrize(
    ("reply", "status"),
    [
        ({"type": "warming_up", "msg_id": "m1", "astronaut_id": "A-01"}, "warming_up"),
        ({"type": "skipped", "msg_id": "m1", "astronaut_id": "A-01"}, "skipped"),
        ({"type": "error", "msg_id": "m1", "error": "vitals.rr: Extra inputs are not permitted"}, "error"),
        ({"type": "error", "msg_id": "m1", "error": "max sessions reached"}, "error"),
        ({"type": "error", "msg_id": None, "error": "invalid JSON"}, "error"),
    ],
)
@pytest.mark.parametrize("connected", [True, False])
def test_non_prediction_replies_use_news2(reply, status, connected):
    vitals = {**NORMAL, "spo2": 90}
    result = run_triage(vitals=vitals, reply=reply, connected=connected)
    assert result.status == status
    assert result.source == "news2"
    assert result.level == 1
    assert result.mode == ("ml" if connected else "safe")
    assert result.confidence is None
    assert result.model_version == "gru_v0"


def test_max_sessions_error_keeps_mode_ml():
    reply = {"type": "error", "msg_id": "m1", "error": "max sessions reached"}
    result = run_triage(reply=reply, connected=True)
    assert result.status == "error"
    assert result.mode == "ml"


@pytest.mark.parametrize(("connected", "mode"), [(True, "ml"), (False, "safe")])
def test_no_reply_is_unavailable(connected, mode):
    result = run_triage(reply=None, connected=connected, pong=None)
    assert result.status == "unavailable"
    assert result.source == "news2"
    assert result.mode == mode
    assert result.level == 0
    assert result.model_version is None
    assert result.confidence is None


def test_no_reply_keeps_last_pong_model_version():
    assert run_triage(reply=None, connected=True, pong="gru_v1").model_version == "gru_v1"


@pytest.mark.parametrize(
    "zone",
    [
        None,
        "watch",
        [],
        {},
        {"level": None, "recommended_source": "ml"},
        {"level": "1", "recommended_source": "ml"},
        {"level": 3, "recommended_source": "ml"},
        {"level": -1, "recommended_source": "ml"},
        {"level": 1.0, "recommended_source": "ml"},
        {"level": True, "recommended_source": "ml"},
        {"level": False, "recommended_source": "ml"},
    ],
)
def test_malformed_prediction_zone_is_error(zone, caplog):
    caplog.set_level(logging.WARNING)
    reply = prediction()
    if zone is None:
        del reply["zone"]
    else:
        reply["zone"] = zone
    vitals = {**NORMAL, "spo2": 90}
    result = run_triage(vitals=vitals, reply=reply)
    assert result.status == "error"
    assert result.source == "news2"
    assert result.level == 1
    assert result.confidence is None
    assert events(caplog, "ml_reply_malformed")


@pytest.mark.parametrize("kind", ["pong", "ack", "forecast", None, 123, "", "PREDICTION"])
def test_unexpected_reply_type_is_error(kind, caplog):
    caplog.set_level(logging.WARNING)
    result = run_triage(reply={"type": kind, "msg_id": "m1"})
    assert result.status == "error"
    assert result.source == "news2"
    assert events(caplog, "ml_reply_unexpected")


def test_reply_without_type_is_error(caplog):
    caplog.set_level(logging.WARNING)
    assert run_triage(reply={"msg_id": "m1"}).status == "error"
    assert events(caplog, "ml_reply_unexpected")


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (None, "unavailable"),
        (prediction(), "prediction"),
        (prediction(source="deterministic"), "low_confidence"),
        ({"type": "warming_up"}, "warming_up"),
        ({"type": "skipped"}, "skipped"),
        ({"type": "error"}, "error"),
        ({"type": "pong"}, "error"),
    ],
)
def test_ml_status(reply, expected):
    assert ml_status(reply) == expected


def test_prediction_without_model_version_falls_back_to_pong():
    reply = prediction()
    del reply["model_version"]
    assert run_triage(reply=reply, pong="gru_v0").model_version == "gru_v0"
    reply["model_version"] = 7
    assert run_triage(reply=reply, pong="gru_v0").model_version == "gru_v0"


@pytest.mark.parametrize(
    "delta", [None, {}, {"confidence": None}, {"confidence": "0.9"}, {"confidence": True}]
)
def test_prediction_with_bad_confidence_has_none(delta):
    reply = prediction(level=1)
    if delta is None:
        del reply["delta"]
    else:
        reply["delta"] = delta
    result = run_triage(reply=reply)
    assert result.source == "ml"
    assert result.confidence is None


def test_confidence_int_is_float():
    result = run_triage(reply=prediction(confidence=1))
    assert result.confidence == 1.0
    assert isinstance(result.confidence, float)


def test_triage_does_not_mutate_reply():
    reply = prediction(level=1)
    before = copy.deepcopy(reply)
    run_triage(reply=reply)
    assert reply == before


@pytest.mark.parametrize("level", [0, 1, 2])
def test_result_level_name_and_colour(level):
    result = TriageResult(level=level, source="news2", status="unavailable", mode="safe",
                          model_version=None, confidence=None)
    assert result.level_name == LEVEL_NAMES[level]
    assert result.triage == TRIAGE_COLOURS[level]


def test_level_names_are_conv_5_strings():
    assert LEVEL_NAMES == ("Rangos normales", "Vigilancia", "Atención inmediata")
    assert TRIAGE_COLOURS == ("green", "amber", "red")


# ------------------------------------------------------------------ flags
@pytest.mark.parametrize(("points", "colour"), [(0, "green"), (1, "amber"), (2, "amber"), (3, "red")])
def test_news2_colour(points, colour):
    assert news2_colour(points) == colour


def test_flags_worse_of_zone_and_news2():
    vitals = {"hr": 72, "spo2": 90, "sbp": 105, "resp": 14, "temp": 36.7}
    # news2: hr 0, spo2 3, sbp 1, resp 0, temp 0
    zones = {"hr": "watch", "spo2": "normal", "sbp": "alert", "resp": "normal", "temp": "watch"}
    result = run_triage(vitals=vitals, reply=prediction(level=1, per_vital=zones))
    assert result.flags == {"hr": "amber", "spo2": "red", "sbp": "red", "resp": "green", "temp": "amber"}


@pytest.mark.parametrize(
    ("zone", "news2_points", "expected"),
    [
        ("normal", 0, "green"), ("normal", 1, "amber"), ("normal", 3, "red"),
        ("watch", 0, "amber"), ("watch", 2, "amber"), ("watch", 3, "red"),
        ("alert", 0, "red"), ("alert", 1, "red"), ("alert", 3, "red"),
    ],
)
def test_flags_worse_of_matrix(zone, news2_points, expected):
    news2 = News2Result(total=news2_points, per_vital={"hr": news2_points})
    assert flags({"hr": 80}, news2, {"hr": zone}) == {"hr": expected}


def test_flags_only_for_present_vitals():
    vitals = {"hr": 72, "spo2": None, "temp": 36.7}
    zones = {**ALL_NORMAL_ZONES, "spo2": "alert", "sbp": "alert"}
    result = run_triage(vitals=vitals, reply=prediction(level=2, per_vital=zones))
    assert set(result.flags) == {"hr", "temp"}
    assert result.flags == {"hr": "green", "temp": "green"}


def test_flags_absent_vitals_in_safe_mode():
    result = run_triage(vitals={"sbp": 85}, reply=None, connected=False)
    assert result.flags == {"sbp": "red"}


def test_flags_without_zone_are_news2_colours():
    vitals = {"hr": 72, "spo2": 90, "sbp": 105, "resp": 22, "temp": 36.7}
    assert run_triage(vitals=vitals, reply=None).flags == {
        "hr": "green", "spo2": "red", "sbp": "amber", "resp": "amber", "temp": "green",
    }


def test_flags_ignore_zone_when_gate_fails():
    zones = dict.fromkeys(VITAL_NAMES, "alert")
    result = run_triage(reply=prediction(level=2, source="deterministic", per_vital=zones))
    assert result.flags == dict.fromkeys(VITAL_NAMES, "green")


@pytest.mark.parametrize("bad", ["weird", None, 2, "ALERT"])
def test_flags_unknown_zone_value_falls_back_to_news2(bad):
    news2 = News2Result(total=1, per_vital={"hr": 1})
    assert flags({"hr": 95}, news2, {"hr": bad}) == {"hr": "amber"}


def test_flags_zone_missing_vital_falls_back_to_news2():
    news2 = News2Result(total=3, per_vital={"spo2": 3})
    assert flags({"spo2": 90}, news2, {"hr": "alert"}) == {"spo2": "red"}


@pytest.mark.parametrize("per_vital", [None, "watch", ["watch"]])
def test_prediction_with_bad_per_vital_uses_news2_flags(per_vital):
    reply = prediction(level=1)
    if per_vital is None:
        del reply["zone"]["per_vital"]
    else:
        reply["zone"]["per_vital"] = per_vital
    result = run_triage(vitals={**NORMAL, "spo2": 94}, reply=reply)
    assert result.status == "prediction"
    assert result.flags == {"hr": "green", "spo2": "amber", "sbp": "green", "resp": "green", "temp": "green"}


# ------------------------------------------------------------------ full-context JSON v1 (D20)
TRIAGE_KEYS = {
    "level", "level_name", "triage", "source", "status", "mode", "model_version", "confidence",
    "flags", "news2",
}


def test_full_context_v1_shape_ml_mode():
    vitals = {"hr": 72, "spo2": None, "sbp": 118, "resp": 14, "temp": 36.7}
    reply = prediction(level=1, per_vital={**ALL_NORMAL_ZONES, "hr": "watch"})
    result = run_triage(vitals=vitals, reply=reply)
    ctx = full_context("A-01", 1731672000.5, vitals, reply, result)

    assert CONTEXT_VERSION == 1
    assert set(ctx) == {"version", "astronaut_id", "timestamp", "vitals", "ml", "triage"}
    assert ctx["version"] == 1
    assert ctx["astronaut_id"] == "A-01"
    assert ctx["timestamp"] == 1731672000.5  # seconds, unchanged
    assert ctx["vitals"] == {"hr": 72, "sbp": 118, "resp": 14, "temp": 36.7}
    assert ctx["ml"] == reply
    assert set(ctx["triage"]) == TRIAGE_KEYS
    assert ctx["triage"] == {
        "level": 1,
        "level_name": "Vigilancia",
        "triage": "amber",
        "source": "ml",
        "status": "prediction",
        "mode": "ml",
        "model_version": "gru_v1",
        "confidence": 0.83,
        "flags": {"hr": "amber", "sbp": "green", "resp": "green", "temp": "green"},
        "news2": {
            "total": 0,
            "per_vital": {"hr": 0, "sbp": 0, "resp": 0, "temp": 0},
            "missing": ["spo2"],
        },
    }
    json.dumps(ctx)  # JSON-serialisable


def test_full_context_v1_safe_mode():
    result = run_triage(vitals={"sbp": 85}, reply=None, connected=False, pong=None)
    ctx = full_context("A-02", 1.0, {"sbp": 85}, None, result)
    assert ctx["ml"] is None
    assert ctx["vitals"] == {"sbp": 85}
    assert ctx["triage"]["status"] == "unavailable"
    assert ctx["triage"]["mode"] == "safe"
    assert ctx["triage"]["source"] == "news2"
    assert ctx["triage"]["confidence"] is None
    assert ctx["triage"]["model_version"] is None
    assert ctx["triage"]["level"] == 1
    assert ctx["triage"]["news2"]["missing"] == ["hr", "spo2", "resp", "temp"]
    json.dumps(ctx)


def test_full_context_copies_inputs():
    reply = prediction()
    result = run_triage(reply=reply)
    ctx = full_context("A-01", 1.0, NORMAL, reply, result)
    ctx["ml"]["type"] = "changed"
    ctx["triage"]["flags"]["hr"] = "red"
    ctx["triage"]["news2"]["per_vital"]["hr"] = 3
    assert reply["type"] == "prediction"
    assert result.flags["hr"] == "green"
    assert result.news2.per_vital["hr"] == 0
