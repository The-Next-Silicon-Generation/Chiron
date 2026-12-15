"""WS /ws/vitals ingest (T001 I3, item 7). Contract: docs/api/websockets.md §1, §2.1-2.2.

- Exactly one reply per frame (ack or error), in order; the connection stays open after every
  error type (invalid_json, too_large, invalid_message, internal_error).
- Size check first, on UTF-8 bytes: 16384 bytes accepted, 16385 -> too_large (multibyte text).
- Binary frames and too deeply nested JSON (R2) -> invalid_json.
- msg_id echo rules: request msg_id when readable (JSON object, string of 1-64 chars), else null;
  always null for too_large / invalid_json.
- ts_source device / server; ack ts = round(timestamp * 1000).
- D25: reading + triage event persisted atomically; a failure stores nothing and replies
  internal_error (the failure is injected with a SQLite trigger on triage_events).
- Per-astronaut ordering across two ingest connections (ML call order and DB order).
- ML outcomes -> ml.status / mode / source / prob / model_version; ack level == dashboard level.
- Error paths log no traceback and never the ML token.
"""

import json
import logging
import time

import pytest
from fastapi.testclient import TestClient

from app.adapters.ml_client import MLOutcome
from app.config import Settings
from app.logging_setup import JsonFormatter
from app.main import create_app
from app.schemas import LEVEL_NAMES, MAX_MESSAGE_BYTES
from ws_support import (
    ACK_KEYS,
    NORMAL,
    T0,
    WS_ERROR_KEYS,
    StubML,
    count,
    expect_silence,
    install_triage_failure,
    openapi_validate,
    prediction,
    query,
    reading,
    recv_json,
    remove_triage_failure,
    wait_until,
)

MB_NAME = "é" * 64  # 64 chars (max name length), 128 UTF-8 bytes


def send_frame(ws, frame):
    """Send a dict/list as JSON text, a str as raw text, bytes as a binary frame."""
    if isinstance(frame, bytes):
        ws.send_bytes(frame)
    elif isinstance(frame, str):
        ws.send_text(frame)
    else:
        ws.send_text(json.dumps(frame, ensure_ascii=False))


def ask(ws, frame):
    send_frame(ws, frame)
    return recv_json(ws)


def assert_ack(reply, msg_id=None, astronaut_id="A-01"):
    assert set(reply) == ACK_KEYS, reply
    assert reply["type"] == "ack"
    assert reply["msg_id"] == msg_id
    assert reply["astronaut_id"] == astronaut_id
    assert isinstance(reply["ts"], int) and not isinstance(reply["ts"], bool)
    assert reply["level"] in (0, 1, 2)
    assert reply["level_name"] == LEVEL_NAMES[reply["level"]]
    assert reply["source"] in ("ml", "news2")
    return reply


def assert_ws_error(reply, code, msg_id=None):
    assert set(reply) == WS_ERROR_KEYS, reply
    assert reply["type"] == "error"
    assert reply["msg_id"] == msg_id
    assert set(reply["error"]) == {"code", "message", "details"}
    assert reply["error"]["code"] == code
    assert isinstance(reply["error"]["message"], str) and reply["error"]["message"]
    assert "Traceback" not in json.dumps(reply)
    return reply["error"]


def padded_frame(total_bytes: int, msg_id: str = "big") -> str:
    """A valid reading with a multibyte name, padded with trailing spaces to `total_bytes` UTF-8 bytes."""
    base = json.dumps(reading(msg_id=msg_id, name=MB_NAME), ensure_ascii=False)
    frame = base + " " * (total_bytes - len(base.encode("utf-8")))
    assert len(frame.encode("utf-8")) == total_bytes
    assert len(frame) < total_bytes  # fewer characters than bytes: the limit counts bytes
    return frame


NESTED_ARRAY = "[" * 16000  # < 16 KB, deeper than the JSON parser recursion limit (R2)
NESTED_OBJECT = '{"a":' * 3000  # 15000 bytes

ERROR_FRAMES = {
    "not_json": ("not json", "invalid_json"),
    "empty_text": ("", "invalid_json"),
    "truncated_json": ('{"astronaut_id": "A-01", "vitals": {', "invalid_json"),
    "binary": (json.dumps(reading(msg_id="bin")).encode(), "invalid_json"),
    "empty_binary": (b"", "invalid_json"),
    "nested_array": (NESTED_ARRAY, "invalid_json"),
    "nested_object": (NESTED_OBJECT, "invalid_json"),
    "too_large": ("too_large_text", "too_large"),
    "too_large_binary": (b"x" * (MAX_MESSAGE_BYTES + 1), "too_large"),
    "invalid_message": (reading(vitals={"rr": 14}), "invalid_message"),
}


def _error_frame(key):
    frame, code = ERROR_FRAMES[key]
    if frame == "too_large_text":
        frame = padded_frame(MAX_MESSAGE_BYTES + 1)
    return frame, code


# ------------------------------------------------------------------ ack
def test_valid_reading_ack_exact(client):
    with client.websocket_connect("/ws/vitals") as ws:
        reply = ask(ws, reading(msg_id="r-0001", name="Ares"))
    assert reply == {
        "type": "ack",
        "msg_id": "r-0001",
        "astronaut_id": "A-01",
        "ts": 1731672000000,
        "level": 0,
        "level_name": "Rangos normales",
        "source": "news2",
    }


def test_ack_without_msg_id_has_null_msg_id(client):
    with client.websocket_connect("/ws/vitals") as ws:
        assert_ack(ask(ws, reading()), msg_id=None)


def test_ack_ts_is_rounded_ms_of_device_timestamp(client):
    with client.websocket_connect("/ws/vitals") as ws:
        reply = ask(ws, reading(timestamp=1731672000.1234))
    assert reply["ts"] == 1731672000123


def test_ack_level_reflects_news2(client):
    # spo2 91 scores 3 (single 3 -> level 1); hr 135 -> 3, sbp 85 -> 3: total >= 7 -> level 2
    with client.websocket_connect("/ws/vitals") as ws:
        one = ask(ws, reading(vitals={**NORMAL, "spo2": 91}, timestamp=T0))
        two = ask(ws, reading(vitals={**NORMAL, "hr": 135, "sbp": 85, "spo2": 91}, timestamp=T0 + 1))
    assert (one["level"], one["level_name"]) == (1, "Vigilancia")
    assert (two["level"], two["level_name"]) == (2, "Atención inmediata")


@pytest.mark.parametrize(
    "vitals",
    [
        {"hr": 0},
        {"hr": 300},
        {"spo2": 0},
        {"spo2": 100},
        {"sbp": 0},
        {"sbp": 300},
        {"resp": 0},
        {"resp": 100},
        {"temp": 20},
        {"temp": 45},
        {"hr": 72, "spo2": None, "sbp": None, "resp": None, "temp": None},
    ],
    ids=lambda v: "-".join(f"{k}={v[k]}" for k in v)[:40],
)
def test_inclusive_bounds_and_partial_vitals_are_accepted(client, vitals):
    with client.websocket_connect("/ws/vitals") as ws:
        assert_ack(ask(ws, reading(msg_id="edge", vitals=vitals)), msg_id="edge")


def test_ts_source_device(client, db_path):
    before = time.time()
    with client.websocket_connect("/ws/vitals") as ws:
        assert_ack(ask(ws, reading(msg_id="dev-1", timestamp=T0)), msg_id="dev-1")
    after = time.time()
    [row] = query(db_path, "SELECT * FROM readings WHERE msg_id = 'dev-1'")
    assert row["ts_source"] == "device"
    assert row["ts"] == T0
    assert before - 1 <= row["received_at"] <= after + 1


def test_ts_source_server_when_timestamp_missing(client, db_path):
    before = time.time()
    with client.websocket_connect("/ws/vitals") as ws:
        reply = ask(ws, reading(msg_id="srv-1", timestamp=None))
    after = time.time()
    assert_ack(reply, msg_id="srv-1")
    assert round(before * 1000) - 1 <= reply["ts"] <= round(after * 1000) + 1
    [row] = query(db_path, "SELECT * FROM readings WHERE msg_id = 'srv-1'")
    assert row["ts_source"] == "server"
    assert row["ts"] == row["received_at"]
    assert round(row["ts"] * 1000) == reply["ts"]


def test_reading_and_triage_event_are_stored(client, db_path):
    with client.websocket_connect("/ws/vitals") as ws:
        ask(ws, reading(msg_id="st-1", name="Ares", vitals={**NORMAL, "spo2": None}))
    [row] = query(db_path, "SELECT * FROM readings WHERE msg_id = 'st-1'")
    assert row["astronaut_id"] == "A-01"
    assert row["spo2"] is None
    assert (row["hr"], row["sbp"], row["resp"], row["temp"]) == (72, 118, 14, 36.7)
    [event] = query(db_path, "SELECT * FROM triage_events WHERE reading_id = ?", (row["id"],))
    assert event["status"] == "unavailable"
    assert event["mode"] == "safe"
    assert event["source"] == "news2"
    assert json.loads(event["context_json"])["version"] == 1
    [astronaut] = query(db_path, "SELECT * FROM astronauts WHERE id = 'A-01'")
    assert astronaut["name"] == "Ares"
    assert astronaut["last_seen"] == T0


# ------------------------------------------------------------------ one reply per frame, in order
def test_valid_frames_replied_in_order(client):
    n = 20
    with client.websocket_connect("/ws/vitals") as ws:
        for i in range(n):
            ws.send_json(reading(msg_id=f"m-{i}", timestamp=T0 + i))
        replies = [recv_json(ws) for _ in range(n)]
        expect_silence(ws)
    assert [r["msg_id"] for r in replies] == [f"m-{i}" for i in range(n)]
    assert [r["ts"] for r in replies] == [round((T0 + i) * 1000) for i in range(n)]


def test_mixed_frames_get_exactly_one_reply_each_in_order(client):
    frames = [
        (reading(msg_id="ok-1", timestamp=T0), ("ack", "ok-1")),
        ("not json", ("invalid_json", None)),
        (reading(msg_id="bad-1", vitals={"rr": 14}), ("invalid_message", "bad-1")),
        (b"\x00\x01", ("invalid_json", None)),
        (padded_frame(MAX_MESSAGE_BYTES + 1, msg_id="huge"), ("too_large", None)),
        (NESTED_ARRAY, ("invalid_json", None)),
        (reading(msg_id="ok-2", timestamp=T0 + 1), ("ack", "ok-2")),
        ([reading(msg_id="arr")], ("invalid_message", None)),
        (reading(msg_id="ok-3", timestamp=T0 + 2), ("ack", "ok-3")),
    ]
    with client.websocket_connect("/ws/vitals") as ws:
        for frame, _ in frames:
            send_frame(ws, frame)
        replies = [recv_json(ws) for _ in frames]
        expect_silence(ws)  # exactly one reply per frame: nothing more
    for reply, (_, (kind, msg_id)) in zip(replies, frames, strict=True):
        if kind == "ack":
            assert_ack(reply, msg_id=msg_id)
        else:
            assert_ws_error(reply, kind, msg_id=msg_id)


@pytest.mark.parametrize("key", list(ERROR_FRAMES))
def test_connection_stays_open_after_each_error_type(client, key):
    frame, code = _error_frame(key)
    with client.websocket_connect("/ws/vitals") as ws:
        assert_ws_error(ask(ws, frame), code)
        assert_ack(ask(ws, reading(msg_id="after")), msg_id="after")
        assert_ws_error(ask(ws, frame), code)  # and again: still one reply per frame
        assert_ack(ask(ws, reading(msg_id="after-2", timestamp=T0 + 1)), msg_id="after-2")


def test_connection_stays_open_after_internal_error(client, db_path):
    install_triage_failure(db_path)
    with client.websocket_connect("/ws/vitals") as ws:
        assert_ws_error(ask(ws, reading(msg_id="f-1")), "internal_error", msg_id="f-1")
        remove_triage_failure(db_path)
        assert_ack(ask(ws, reading(msg_id="f-2", timestamp=T0 + 1)), msg_id="f-2")


# ------------------------------------------------------------------ size (UTF-8 bytes)
def test_16384_bytes_multibyte_frame_is_accepted(client):
    with client.websocket_connect("/ws/vitals") as ws:
        reply = ask(ws, padded_frame(MAX_MESSAGE_BYTES))
    assert_ack(reply, msg_id="big")


def test_16385_bytes_multibyte_frame_is_too_large_with_null_msg_id(client, db_path):
    with client.websocket_connect("/ws/vitals") as ws:
        error = assert_ws_error(ask(ws, padded_frame(MAX_MESSAGE_BYTES + 1)), "too_large", msg_id=None)
    assert error["details"] is None
    assert count(db_path, "readings") == 0


def test_too_large_counts_bytes_not_characters(client):
    # 5462 three-byte characters: 5464 characters but 16388 bytes
    frame = json.dumps("€" * 5462, ensure_ascii=False)
    assert len(frame) < MAX_MESSAGE_BYTES < len(frame.encode("utf-8"))
    with client.websocket_connect("/ws/vitals") as ws:
        assert_ws_error(ask(ws, frame), "too_large")


def test_size_check_runs_before_json_parsing(client):
    with client.websocket_connect("/ws/vitals") as ws:
        assert_ws_error(ask(ws, "x" * (MAX_MESSAGE_BYTES + 1)), "too_large")
        assert_ws_error(ask(ws, b"\xff" * (MAX_MESSAGE_BYTES + 1)), "too_large")


# ------------------------------------------------------------------ invalid_json
def test_binary_frame_with_valid_json_is_invalid_json(client, db_path):
    with client.websocket_connect("/ws/vitals") as ws:
        error = assert_ws_error(ask(ws, json.dumps(reading(msg_id="bin")).encode()), "invalid_json")
    assert error["details"] is None
    assert count(db_path, "readings") == 0


@pytest.mark.parametrize("frame", [NESTED_ARRAY, NESTED_OBJECT], ids=["array", "object"])
def test_deeply_nested_json_is_invalid_json(client, frame):
    assert len(frame.encode()) < MAX_MESSAGE_BYTES
    with client.websocket_connect("/ws/vitals") as ws:
        assert_ws_error(ask(ws, frame), "invalid_json", msg_id=None)
        assert_ack(ask(ws, reading(msg_id="alive")), msg_id="alive")


def test_balanced_deep_array_is_one_reply(client):
    # Balanced (valid JSON text) but far too deep for the parser: still exactly one reply.
    depth = MAX_MESSAGE_BYTES // 2 - 10
    frame = "[" * depth + "]" * depth
    with client.websocket_connect("/ws/vitals") as ws:
        reply = ask(ws, frame)
        assert reply["type"] == "error"
        assert reply["error"]["code"] in ("invalid_json", "invalid_message")
        assert reply["msg_id"] is None
        expect_silence(ws)


# ------------------------------------------------------------------ invalid_message
INVALID_MESSAGES = {
    "extra_top_level_key": {**reading(), "rr": 14},
    "rr_typo_in_vitals": reading(vitals={"hr": 72, "rr": 14}),
    "string_number": reading(vitals={"hr": "72"}),
    "boolean_vital": reading(vitals={"hr": True}),
    "nan": '{"astronaut_id": "A-01", "vitals": {"hr": NaN}}',
    "infinity": '{"astronaut_id": "A-01", "vitals": {"hr": Infinity}}',
    "hr_above_bound": reading(vitals={"hr": 300.01}),
    "spo2_below_bound": reading(vitals={"spo2": -0.1}),
    "temp_below_bound": reading(vitals={"temp": 19.99}),
    "temp_above_bound": reading(vitals={"temp": 45.01}),
    "all_null_vitals": reading(vitals=dict.fromkeys(NORMAL)),
    "empty_vitals": reading(vitals={}),
    "vitals_not_object": {"astronaut_id": "A-01", "vitals": [72]},
    "missing_vitals": {"astronaut_id": "A-01"},
    "missing_astronaut_id": {"vitals": NORMAL},
    "astronaut_id_space": reading("A 01"),
    "astronaut_id_dot": reading("A.01"),
    "astronaut_id_empty": reading(""),
    "astronaut_id_65": reading("x" * 65),
    "astronaut_id_number": {"astronaut_id": 1, "vitals": NORMAL},
    "timestamp_zero": reading(timestamp=0),
    "timestamp_negative": reading(timestamp=-1.0),
    "timestamp_string": reading(timestamp="1731672000"),
    "timestamp_bool": {**reading(timestamp=None), "timestamp": True},
    "name_empty": reading(name=""),
    "name_65": reading(name="n" * 65),
    "name_number": {**reading(), "name": 7},
    "top_level_array": [reading()],
    "top_level_number": "42",
    "top_level_string": '"hello"',
    "top_level_null": "null",
}


@pytest.mark.parametrize("key", list(INVALID_MESSAGES))
def test_invalid_message_details(client, db_path, key):
    with client.websocket_connect("/ws/vitals") as ws:
        error = assert_ws_error(ask(ws, INVALID_MESSAGES[key]), "invalid_message")
    details = error["details"]
    assert isinstance(details, list) and details
    for item in details:
        assert set(item) == {"loc", "msg", "type"}
        assert isinstance(item["loc"], list) and all(isinstance(p, str) for p in item["loc"])
        assert isinstance(item["msg"], str)
        assert isinstance(item["type"], str)
    assert count(db_path, "readings") == 0


def test_rr_typo_details_point_at_the_key(client):
    with client.websocket_connect("/ws/vitals") as ws:
        error = assert_ws_error(ask(ws, reading(vitals={"hr": 72, "rr": 14})), "invalid_message")
    assert {"loc": ["vitals", "rr"], "msg": "Extra inputs are not permitted", "type": "extra_forbidden"} in (
        error["details"]
    )


# ------------------------------------------------------------------ msg_id echo rules
@pytest.mark.parametrize(
    ("frame", "expected"),
    [
        (reading(msg_id="x-1", vitals={"rr": 1}), "x-1"),
        (reading(msg_id="m" * 64, vitals={"rr": 1}), "m" * 64),
        (reading(msg_id="é" * 64, vitals={"rr": 1}), "é" * 64),
        (reading(msg_id="m" * 65), None),
        (reading(msg_id=""), None),
        ({**reading(), "msg_id": 7}, None),
        ({**reading(), "msg_id": None, "vitals": {"rr": 1}}, None),
        ({**reading(), "msg_id": ["x"]}, None),
        ([reading(msg_id="in-array")], None),
    ],
    ids=["readable", "64", "64-multibyte", "65", "empty", "int", "null", "list", "array"],
)
def test_invalid_message_msg_id_echo(client, frame, expected):
    with client.websocket_connect("/ws/vitals") as ws:
        assert_ws_error(ask(ws, frame), "invalid_message", msg_id=expected)


def test_msg_id_64_chars_echoed_in_ack(client):
    with client.websocket_connect("/ws/vitals") as ws:
        assert_ack(ask(ws, reading(msg_id="k" * 64)), msg_id="k" * 64)


@pytest.mark.parametrize("key", ["not_json", "binary", "nested_array", "too_large"])
def test_msg_id_always_null_for_too_large_and_invalid_json(client, key):
    frame, code = _error_frame(key)
    with client.websocket_connect("/ws/vitals") as ws:
        assert_ws_error(ask(ws, frame), code, msg_id=None)


# ------------------------------------------------------------------ D25 atomicity
def test_failed_triage_insert_stores_nothing(client, db_path):
    with client.websocket_connect("/ws/vitals") as ws:
        assert_ack(ask(ws, reading(msg_id="ok", name="Ares", timestamp=T0)), msg_id="ok")
        install_triage_failure(db_path)
        try:
            reply = ask(ws, reading(msg_id="boom", name="Renamed", timestamp=T0 + 5))
        finally:
            remove_triage_failure(db_path)
        error = assert_ws_error(reply, "internal_error", msg_id="boom")
        assert error["details"] is None
        assert "injected" not in json.dumps(reply)  # no internal detail leaks to the device
        assert count(db_path, "readings") == 1
        assert count(db_path, "triage_events") == 1
        assert query(db_path, "SELECT msg_id FROM readings") == [{"msg_id": "ok"}]
        [astronaut] = query(db_path, "SELECT * FROM astronauts WHERE id = 'A-01'")
        assert astronaut["last_seen"] == T0  # unchanged
        assert astronaut["name"] == "Ares"  # rename rolled back
        # the connection is still usable and the next reading is stored normally
        assert_ack(ask(ws, reading(msg_id="after", timestamp=T0 + 6)), msg_id="after")
    assert count(db_path, "readings") == 2
    assert count(db_path, "triage_events") == 2


def test_failed_first_reading_does_not_create_the_astronaut(client, db_path):
    install_triage_failure(db_path)
    with client.websocket_connect("/ws/vitals") as ws:
        assert_ws_error(ask(ws, reading("NEW-1", msg_id="n1", name="Nova")), "internal_error", msg_id="n1")
    assert query(db_path, "SELECT * FROM astronauts") == []
    assert count(db_path, "readings") == 0
    assert client.get("/api/v1/crew").json() == []


def test_failed_reading_is_not_broadcast_and_caches_unchanged(client, db_path):
    with (
        client.websocket_connect("/ws/dashboard") as dash,
        client.websocket_connect("/ws/vitals") as ws,
    ):
        assert recv_json(dash) == []
        ask(ws, reading(msg_id="ok", name="Ares", timestamp=T0, vitals={**NORMAL, "spo2": 98}))
        recv_json(dash)
        install_triage_failure(db_path)
        try:
            bad = reading(msg_id="x", name="Renamed", timestamp=T0 + 2, vitals={**NORMAL, "spo2": 85})
            reply = ask(ws, bad)
        finally:
            remove_triage_failure(db_path)
        assert_ws_error(reply, "internal_error", msg_id="x")
        expect_silence(dash)  # nothing pushed for the failed reading
        # spo2 missing: carried from the last *stored* reading (98 at T0), not the failed one (85)
        ask(ws, reading(msg_id="next", timestamp=T0 + 3, vitals={**NORMAL, "spo2": None}))
        live = recv_json(dash)
    assert live["name"] == "Ares"  # name cache not updated by the failed reading
    assert live["ml"]["news2"]["per_vital"]["spo2"] == 0  # 98 -> 0 (85 would score 3)
    assert "spo2" not in live["vitals"]
    [event] = query(
        db_path,
        "SELECT t.context_json FROM triage_events t JOIN readings r ON r.id = t.reading_id "
        "WHERE r.msg_id = 'next'",
    )
    carried = json.loads(event["context_json"])["triage"]["news2"]["carried"]
    assert carried == {"spo2": {"value": 98, "timestamp": T0}}


def test_no_database_replies_internal_error_and_ml_not_called(client):
    stub = StubML()
    client.app.state.ml = stub
    repo = client.app.state.repo
    client.app.state.repo = None
    try:
        with client.websocket_connect("/ws/vitals") as ws:
            assert_ws_error(ask(ws, reading(msg_id="nodb")), "internal_error", msg_id="nodb")
            client.app.state.repo = repo
            assert_ack(ask(ws, reading(msg_id="db-back")), msg_id="db-back")
    finally:
        client.app.state.repo = repo
    assert [r[1] for r in stub.readings] == [T0]  # only the reading processed with a database


# ------------------------------------------------------------------ ordering across connections
def test_same_astronaut_ordered_across_two_connections(client, db_path):
    stub = StubML(lambda a, t, v: MLOutcome({"type": "warming_up", "msg_id": "x", "astronaut_id": a}))
    stub.hold_ts = {T0}
    client.app.state.ml = stub
    with (
        client.websocket_connect("/ws/vitals") as ws1,
        client.websocket_connect("/ws/vitals") as ws2,
        client.websocket_connect("/ws/vitals") as ws3,
    ):
        ws1.send_json(reading(msg_id="first", timestamp=T0))
        wait_until(lambda: len(stub.readings) == 1)
        ws2.send_json(reading(msg_id="second", timestamp=T0 + 1))
        # another astronaut is not blocked by A-01's lock
        assert_ack(ask(ws3, reading("B-02", msg_id="other", timestamp=T0 + 1)), "other", "B-02")
        expect_silence(ws2)  # waits behind "first"
        assert [r[1] for r in stub.readings if r[0] == "A-01"] == [T0]  # ML not called for "second" yet
        client.portal.call(stub.release)
        assert_ack(recv_json(ws1), msg_id="first")
        assert_ack(recv_json(ws2), msg_id="second")
    assert [r[1] for r in stub.readings if r[0] == "A-01"] == [T0, T0 + 1]
    rows = query(db_path, "SELECT msg_id, ts FROM readings WHERE astronaut_id = 'A-01' ORDER BY id")
    assert rows == [{"msg_id": "first", "ts": T0}, {"msg_id": "second", "ts": T0 + 1}]
    events = query(
        db_path, "SELECT reading_id FROM triage_events WHERE astronaut_id = 'A-01' ORDER BY id"
    )
    reading_ids = query(db_path, "SELECT id FROM readings WHERE astronaut_id = 'A-01' ORDER BY id")
    assert [e["reading_id"] for e in events] == [r["id"] for r in reading_ids]


# ------------------------------------------------------------------ ML outcomes (stub ML)
PONG = "pong-v9"  # last pong model_version (stub), distinct from the reply model_version


def _reply(kind):
    def fn(astronaut_id, ts, vitals):
        base = {"msg_id": "m", "astronaut_id": astronaut_id, "timestamp": ts}
        if kind == "prediction":
            zones = {**dict.fromkeys(NORMAL, "normal"), "hr": "watch"}
            return MLOutcome(prediction(level=1, per_vital=zones))
        if kind == "prediction_level_0":
            return MLOutcome(prediction(level=0))
        if kind == "low_confidence":
            return MLOutcome(prediction(level=2, source="deterministic", confidence=0.5))
        if kind in ("warming_up", "skipped"):
            return MLOutcome({"type": kind, **base})
        if kind == "error":
            return MLOutcome({"type": "error", "msg_id": "m", "error": "max sessions reached"})
        if kind == "timeout":
            return MLOutcome(None, "timeout")
        if kind == "connection_lost":
            return MLOutcome(None, "connection_lost")
        return MLOutcome(None, "disconnected")

    return fn


# (kind, vitals, connected, expected: status, mode, source, prob, model_version, level)
OUTCOMES = [
    ("prediction", NORMAL, True, ("prediction", "ml", "ml", 0.83, "gru_v1", 1)),
    ("prediction_level_0", {**NORMAL, "hr": 135}, True, ("prediction", "ml", "ml", 0.83, "gru_v1", 1)),
    ("low_confidence", NORMAL, True, ("low_confidence", "ml", "news2", None, PONG, 0)),
    ("warming_up", NORMAL, True, ("warming_up", "ml", "news2", None, PONG, 0)),
    ("skipped", NORMAL, True, ("skipped", "ml", "news2", None, PONG, 0)),
    ("error", NORMAL, True, ("error", "ml", "news2", None, PONG, 0)),
    ("timeout", NORMAL, True, ("unavailable", "ml", "news2", None, PONG, 0)),
    ("connection_lost", NORMAL, False, ("unavailable", "safe", "news2", None, PONG, 0)),
    ("disconnected", NORMAL, False, ("unavailable", "safe", "news2", None, None, 0)),
]


@pytest.mark.parametrize(("kind", "vitals", "connected", "expected"), OUTCOMES, ids=[o[0] for o in OUTCOMES])
def test_ml_outcome_maps_to_dashboard_and_ack(client, db_path, kind, vitals, connected, expected):
    status, mode, source, prob, model_version, level = expected
    stub = StubML(_reply(kind), connected=connected, model_version=None if kind == "disconnected" else PONG)
    client.app.state.ml = stub
    with (
        client.websocket_connect("/ws/dashboard") as dash,
        client.websocket_connect("/ws/vitals") as ws,
    ):
        assert recv_json(dash) == []
        ack = assert_ack(ask(ws, reading(msg_id="o-1", vitals=vitals)), msg_id="o-1")
        live = recv_json(dash)
    openapi_validate(live, "DashboardMessage")
    ml = live["ml"]
    assert (ml["status"], ml["mode"], ml["source"]) == (status, mode, source)
    assert ml["prob"] == prob
    assert ml["model_version"] == model_version
    assert ml["level"] == level
    # ack verdict == dashboard verdict
    assert (ack["level"], ack["level_name"], ack["source"]) == (ml["level"], ml["level_name"], ml["source"])
    assert ml["label"] == ml["level_name"]
    assert ack["ts"] == live["ts"]
    [event] = query(db_path, "SELECT status, mode, source, level, prob, model_version FROM triage_events")
    assert (event["status"], event["mode"], event["source"], event["level"]) == (status, mode, source, level)
    assert stub.readings == [("A-01", T0, dict(vitals))]


def test_ml_send_raising_falls_back_to_news2(client):
    stub = StubML(connected=True, model_version=PONG)
    stub.raise_on_reading = True
    client.app.state.ml = stub
    with (
        client.websocket_connect("/ws/dashboard") as dash,
        client.websocket_connect("/ws/vitals") as ws,
    ):
        recv_json(dash)
        ack = assert_ack(ask(ws, reading(msg_id="r")), msg_id="r")
        live = recv_json(dash)
    assert ack["source"] == "news2"
    assert live["ml"]["status"] == "unavailable"


def test_prediction_flags_take_worse_of_zone_and_news2(client):
    client.app.state.ml = StubML(_reply("prediction"), model_version=PONG)
    with (
        client.websocket_connect("/ws/dashboard") as dash,
        client.websocket_connect("/ws/vitals") as ws,
    ):
        recv_json(dash)
        ask(ws, reading(vitals={**NORMAL, "temp": None}))
        live = recv_json(dash)
    assert live["ml"]["flags"] == {"hr": "amber", "spo2": "green", "sbp": "green", "resp": "green"}


# ------------------------------------------------------------------ real WsMLClient vs fake ML
def test_end_to_end_with_fake_ml(threaded_fake_ml, db_path):
    fake = threaded_fake_ml.fake
    settings = Settings(db_path=db_path, ml_url=threaded_fake_ml.url, ml_timeout_s=0.3)
    with TestClient(create_app(settings)) as c:
        wait_until(lambda: c.get("/ready").json()["mode"] == "ml")
        with c.websocket_connect("/ws/dashboard") as dash, c.websocket_connect("/ws/vitals") as ws:
            assert recv_json(dash) == []

            # 1. default fake reply: warming_up -> NEWS2, mode ml, model_version from pong
            ack = ask(ws, reading(msg_id="w", timestamp=T0, vitals={**NORMAL, "spo2": None}))
            live = recv_json(dash)
            assert (ack["source"], live["ml"]["status"], live["ml"]["mode"]) == ("news2", "warming_up", "ml")
            assert live["ml"]["model_version"] == "gru_v1"
            [sent] = fake.messages("reading")
            assert sent["astronaut_id"] == "A-01"
            assert sent["timestamp"] == T0
            assert sent["vitals"] == {k: v for k, v in NORMAL.items() if k != "spo2"}  # non-null only
            assert isinstance(sent["msg_id"], str) and len(sent["msg_id"]) == 32

            # 2. prediction passing the gate -> source ml, level max(zone, news2)
            fake.scripts["reading"] = lambda m: prediction(level=2, msg_id=m["msg_id"])
            ack = ask(ws, reading(msg_id="p", timestamp=T0 + 1))
            live = recv_json(dash)
            assert (ack["source"], ack["level"]) == ("ml", 2)
            assert (live["ml"]["status"], live["ml"]["prob"], live["ml"]["level"]) == ("prediction", 0.83, 2)

            # 3. no reply -> timeout -> NEWS2, unavailable, still mode ml
            fake.hold("reading")
            ack = ask(ws, reading(msg_id="t", timestamp=T0 + 2))
            live = recv_json(dash)
            assert ack["source"] == "news2"
            assert (live["ml"]["status"], live["ml"]["mode"]) == ("unavailable", "ml")

            # 4. ML service gone -> safe mode
            threaded_fake_ml.call(fake.close())
            wait_until(lambda: c.get("/ready").json()["mode"] == "safe")
            ack = ask(ws, reading(msg_id="s", timestamp=T0 + 3))
            live = recv_json(dash)
            assert ack["source"] == "news2"
            assert (live["ml"]["status"], live["ml"]["mode"]) == ("unavailable", "safe")
            assert ack["level"] == live["ml"]["level"]
    assert count(db_path, "triage_events") == 4


# ------------------------------------------------------------------ logging
def _formatted(caplog):
    formatter = JsonFormatter()
    return [formatter.format(r) for r in caplog.records]


def test_client_error_paths_log_no_traceback_and_no_token(db_path, unreachable_ml_url, caplog):
    token = "tok-SECRET-4f9a"  # noqa: S105 - test secret
    settings = Settings(db_path=db_path, ml_url=unreachable_ml_url, ml_token=token, log_level="DEBUG")
    caplog.set_level(logging.DEBUG)
    with TestClient(create_app(settings)) as c, c.websocket_connect("/ws/vitals") as ws:
        for key in ERROR_FRAMES:
            frame, code = _error_frame(key)
            assert_ws_error(ask(ws, frame), code)
        assert_ack(ask(ws, reading(msg_id="ok")), msg_id="ok")
    for record in caplog.records:
        if record.name.startswith("app"):
            assert record.exc_info is None, f"traceback logged: {record.name} {record.getMessage()}"
    lines = _formatted(caplog)
    assert not [line for line in lines if token in line]
    assert not [line for line in lines if "Traceback" in line]


def test_internal_error_reply_has_no_traceback_and_token_not_logged(db_path, unreachable_ml_url, caplog):
    token = "tok-SECRET-77ab"  # noqa: S105 - test secret
    settings = Settings(db_path=db_path, ml_url=unreachable_ml_url, ml_token=token, log_level="DEBUG")
    caplog.set_level(logging.DEBUG)
    with TestClient(create_app(settings)) as c, c.websocket_connect("/ws/vitals") as ws:
        install_triage_failure(db_path)
        reply = ask(ws, reading(msg_id="ie"))
    assert_ws_error(reply, "internal_error", msg_id="ie")
    assert reply["error"]["details"] is None
    assert [r for r in caplog.records if r.getMessage() == "ingest_failed"]  # logged server side
    assert not [line for line in _formatted(caplog) if token in line]
