"""app/services/news2.py — deterministic NEWS2 safety net (T001 I2, design item 5).

Contract: docs/api/websockets.md §2.3 (RCP NEWS2 scale 1; consciousness Alert, on air).
Bands are upper-inclusive for decimals (developer deviation 10, accepted by the reviewer):
a real-valued reading falls into the band whose upper bound it does not exceed, so
hr 90.5 -> 1 (91-110 band) and spo2 95.5 -> 0 (>=96 band).
Level: 0 = total 0-4 and no single 3 · 1 = total 5-6 or any single 3 · 2 = total >= 7.
"""

import pytest

from app.schemas import VITAL_NAMES
from app.services.news2 import (
    CARRY_FORWARD_MAX_AGE_S,
    News2Result,
    carry_forward,
    news2_level,
    score,
    score_vital,
)

NORMAL = {"hr": 72, "spo2": 98, "sbp": 118, "resp": 14, "temp": 36.7}


# ------------------------------------------------------------------ per-vital cutoffs
# Every RCP cutoff on both sides, the plausibility extremes, and the gap decimals.
CUTOFFS = {
    "resp": [
        (0, 3), (8, 3), (8.5, 1), (9, 1), (11, 1), (11.5, 0), (12, 0), (20, 0),
        (20.5, 2), (21, 2), (24, 2), (24.5, 3), (25, 3), (100, 3),
    ],
    "spo2": [
        (0, 3), (91, 3), (91.5, 2), (92, 2), (93, 2), (93.5, 1), (94, 1), (95, 1),
        (95.5, 0), (96, 0), (100, 0),
    ],
    "sbp": [
        (0, 3), (90, 3), (90.5, 2), (91, 2), (100, 2), (100.5, 1), (101, 1), (110, 1),
        (110.5, 0), (111, 0), (219, 0), (219.5, 3), (220, 3), (300, 3),
    ],
    "hr": [
        (0, 3), (40, 3), (40.5, 1), (41, 1), (50, 1), (50.5, 0), (51, 0), (90, 0),
        (90.5, 1), (91, 1), (110, 1), (110.5, 2), (111, 2), (130, 2), (130.5, 3), (131, 3), (300, 3),
    ],
    "temp": [
        (20, 3), (35.0, 3), (35.05, 1), (35.1, 1), (36.0, 1), (36.05, 0), (36.1, 0), (38.0, 0),
        (38.05, 1), (38.1, 1), (39.0, 1), (39.05, 2), (39.1, 2), (45, 2),
    ],
}


@pytest.mark.parametrize(
    ("vital", "value", "expected"),
    [(vital, value, expected) for vital, cases in CUTOFFS.items() for value, expected in cases],
)
def test_score_vital_cutoffs(vital, value, expected):
    assert score_vital(vital, value) == expected


@pytest.mark.parametrize(("vital", "value", "expected"), [("hr", 90.5, 1), ("spo2", 95.5, 0)])
def test_gap_decimals_documented_examples(vital, value, expected):
    # The two examples the reviewer asked to document in websockets.md §2.3.
    assert score_vital(vital, value) == expected


def test_score_vital_accepts_int_and_float():
    assert score_vital("hr", 91) == score_vital("hr", 91.0) == 1


def test_score_vital_unknown_vital_raises_key_error():
    with pytest.raises(KeyError):
        score_vital("rr", 12)  # rr is the EKG R-R interval, not resp


def test_every_vital_has_bands():
    for vital in VITAL_NAMES:
        assert isinstance(score_vital(vital, 50), int)


# ------------------------------------------------------------------ score()
def test_score_normal_reading_is_zero():
    result = score(NORMAL)
    assert result.total == 0
    assert result.per_vital == {"hr": 0, "spo2": 0, "sbp": 0, "resp": 0, "temp": 0}
    assert result.missing == ()
    assert result.level == 0


def test_score_sums_parameter_scores():
    result = score({"hr": 115, "spo2": 93, "sbp": 105, "resp": 22, "temp": 38.5})
    assert result.per_vital == {"hr": 2, "spo2": 2, "sbp": 1, "resp": 2, "temp": 1}
    assert result.total == 8


def test_score_maximum_total_is_15():
    result = score({"hr": 150, "spo2": 80, "sbp": 80, "resp": 5, "temp": 34})
    assert result.total == 15
    assert result.level == 2


def test_score_missing_and_null_vitals_score_zero_and_are_listed():
    result = score({"hr": 120, "spo2": None})
    assert result.per_vital == {"hr": 2}
    assert result.total == 2
    assert result.missing == ("spo2", "sbp", "resp", "temp")  # VITAL_NAMES order


def test_score_all_missing():
    for reading in ({}, dict.fromkeys(VITAL_NAMES)):
        result = score(reading)
        assert result.total == 0
        assert result.per_vital == {}
        assert result.missing == VITAL_NAMES
        assert result.level == 0


def test_score_ignores_unknown_keys():
    result = score({**NORMAL, "rr": 2, "glucose": 300})
    assert set(result.per_vital) == set(VITAL_NAMES)
    assert result.total == 0


def test_score_does_not_mutate_input():
    reading = {"hr": 120, "spo2": None}
    score(reading)
    assert reading == {"hr": 120, "spo2": None}


def test_as_dict_is_dashboard_block():
    result = score({"hr": 120, "temp": 36.7})
    assert result.as_dict() == {"total": 2, "per_vital": {"hr": 2, "temp": 0}}
    # a copy: mutating it does not change the result
    result.as_dict()["per_vital"]["hr"] = 0
    assert result.per_vital["hr"] == 2


def test_result_is_frozen():
    result = score(NORMAL)
    with pytest.raises(AttributeError):
        result.total = 3  # type: ignore[misc]


# ------------------------------------------------------------------ level mapping
@pytest.mark.parametrize(
    ("reading", "total", "level"),
    [
        (NORMAL, 0, 0),
        # total 4, no single 3 -> 0
        ({"hr": 95, "spo2": 98, "sbp": 118, "resp": 22, "temp": 38.5}, 4, 0),
        # total 5 -> 1
        ({"hr": 95, "spo2": 95, "sbp": 118, "resp": 22, "temp": 38.5}, 5, 1),
        # total 6 -> 1
        ({"hr": 115, "spo2": 94, "sbp": 118, "resp": 22, "temp": 38.5}, 6, 1),
        # total 7 -> 2
        ({"hr": 115, "spo2": 93, "sbp": 118, "resp": 22, "temp": 38.5}, 7, 2),
        # single parameter 3 with total 3 -> 1
        ({"hr": 72, "spo2": 90, "sbp": 118, "resp": 14, "temp": 36.7}, 3, 1),
        # single 3 alone, the rest missing -> 1
        ({"sbp": 85}, 3, 1),
        # three 3s -> total 9 -> 2
        ({"hr": 72, "spo2": 85, "sbp": 85, "resp": 30, "temp": 36.7}, 9, 2),
    ],
)
def test_level_from_reading(reading, total, level):
    result = score(reading)
    assert result.total == total
    assert result.level == level
    assert news2_level(result) == level


@pytest.mark.parametrize(
    ("total", "per_vital", "level"),
    [
        (0, {}, 0),
        (4, {"hr": 2, "resp": 2}, 0),
        (4, {"hr": 1, "spo2": 3}, 1),  # total 0-4 but a single 3
        (5, {"hr": 2, "resp": 2, "temp": 1}, 1),
        (6, {"hr": 2, "resp": 2, "spo2": 2}, 1),
        (6, {"hr": 3, "spo2": 3}, 1),
        (7, {"hr": 2, "resp": 2, "spo2": 2, "temp": 1}, 2),
        (7, {"hr": 3, "resp": 3, "temp": 1}, 2),
        (15, dict.fromkeys(VITAL_NAMES, 3), 2),
    ],
)
def test_news2_level_boundaries(total, per_vital, level):
    assert news2_level(News2Result(total=total, per_vital=per_vital)) == level


def test_level_property_equals_news2_level():
    result = News2Result(total=5, per_vital={"hr": 2, "resp": 3})
    assert result.level == news2_level(result) == 1


# ------------------------------------------------------------------ carry_forward
def test_carry_forward_default_window_is_10_s():
    assert CARRY_FORWARD_MAX_AGE_S == 10.0


def test_carry_forward_fills_recent_missing_vital():
    out = carry_forward({"hr": 72, "spo2": None}, {"spo2": (97.0, 95.0)}, now_s=100.0)
    assert out["spo2"] == 97.0
    assert out["hr"] == 72


def test_carry_forward_fills_absent_key():
    out = carry_forward({"hr": 72}, {"temp": (36.9, 99.0)}, now_s=100.0)
    assert out["temp"] == 36.9


def test_carry_forward_age_exactly_max_is_filled():
    out = carry_forward({}, {"hr": (80.0, 90.0)}, now_s=100.0)
    assert out["hr"] == 80.0


def test_carry_forward_too_old_is_not_filled():
    out = carry_forward({}, {"hr": (80.0, 89.99)}, now_s=100.0)
    assert out["hr"] is None


def test_carry_forward_future_timestamp_is_not_filled():
    out = carry_forward({}, {"hr": (80.0, 100.5)}, now_s=100.0)
    assert out["hr"] is None


def test_carry_forward_same_instant_is_filled():
    out = carry_forward({}, {"hr": (80.0, 100.0)}, now_s=100.0)
    assert out["hr"] == 80.0


def test_carry_forward_never_overwrites_present_value():
    out = carry_forward({"hr": 72}, {"hr": (150.0, 99.0)}, now_s=100.0)
    assert out["hr"] == 72


def test_carry_forward_custom_window():
    last = {"hr": (80.0, 70.0)}
    assert carry_forward({}, last, now_s=100.0)["hr"] is None
    assert carry_forward({}, last, now_s=100.0, max_age_s=30.0)["hr"] == 80.0


def test_carry_forward_returns_every_vital_and_drops_unknown_keys():
    out = carry_forward({"hr": 72, "rr": 3}, {}, now_s=100.0)
    assert list(out) == list(VITAL_NAMES)
    assert out == {"hr": 72, "spo2": None, "sbp": None, "resp": None, "temp": None}


def test_carry_forward_does_not_mutate_inputs():
    vitals = {"hr": None}
    last = {"hr": (80.0, 99.0)}
    carry_forward(vitals, last, now_s=100.0)
    assert vitals == {"hr": None}
    assert last == {"hr": (80.0, 99.0)}


def test_carry_forward_then_score():
    filled = carry_forward({"hr": 72, "spo2": None}, {"spo2": (90.0, 95.0)}, now_s=100.0)
    result = score(filled)
    assert result.per_vital["spo2"] == 3
    assert result.level == 1
    assert result.missing == ("sbp", "resp", "temp")
