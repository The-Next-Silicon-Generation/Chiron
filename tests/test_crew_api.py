"""Crew REST API (T001 I3, item 7). Contract: docs/api/openapi.yaml (tag crew), D21.

GET  /api/v1/crew                    every astronaut ordered by id; last_seen epoch ms or null
GET  /api/v1/crew/{id}/latest        dashboard message shape; 404 when no triaged reading
GET  /api/v1/crew/{id}/history       404 unknown / [] known; oldest first; limit 1..1000
PUT  /api/v1/crew/{id}/baseline      stored first; applied_to_ml true only on an ML ack
Bad path id -> 422 invalid_id on every {id} route; bodies match openapi.yaml field by field;
500 internal_error without stack trace; error paths never log the ML token.
"""

import json
import logging
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

from app.adapters.ml_client import MLOutcome
from app.config import Settings
from app.logging_setup import JsonFormatter
from app.main import create_app
from ws_support import (
    NORMAL,
    T0,
    StubML,
    count,
    openapi_validate,
    query,
    reading,
    recv_json,
    wait_until,
)

BASELINE = {"hr": 65, "spo2": 98, "sbp": 112, "resp": 14, "temp": 36.8}
BASELINE_F = {k: float(v) for k, v in BASELINE.items()}

ID_ROUTES = [
    ("GET", "/api/v1/crew/{id}/latest"),
    ("GET", "/api/v1/crew/{id}/history"),
    ("PUT", "/api/v1/crew/{id}/baseline"),
]
BAD_IDS = ["A 01", "A.01", "x" * 65, "Ñandú", "A-01;DROP", "A+1"]


def ingest(client, *messages):
    acks = []
    with client.websocket_connect("/ws/vitals") as ws:
        for message in messages:
            ws.send_json(message)
            acks.append(recv_json(ws))
    for ack in acks:
        assert ack["type"] == "ack", ack
    return acks


def assert_error(response, status, code):
    assert response.status_code == status, response.text
    body = response.json()
    openapi_validate(body, "Error")
    assert body["error"]["code"] == code
    assert "Traceback" not in response.text
    return body["error"]


def call(client, method, path, **kwargs):
    if method == "PUT":
        kwargs.setdefault("json", BASELINE)
    return client.request(method, path, **kwargs)


# ------------------------------------------------------------------ GET /api/v1/crew
def test_crew_empty(client):
    r = client.get("/api/v1/crew")
    assert r.status_code == 200
    assert r.json() == []


def test_crew_ordered_by_id_with_last_seen_ms(client):
    ingest(
        client,
        reading("Z-9", timestamp=T0 + 0.5, name="Zed"),
        reading("A-1", timestamp=T0 + 1.25),
        reading("A-1", timestamp=T0),  # older device timestamp: last_seen does not go back
    )
    assert client.put("/api/v1/crew/M-5/baseline", json=BASELINE).status_code == 200
    r = client.get("/api/v1/crew")
    assert r.status_code == 200
    assert r.json() == [
        {"astronaut_id": "A-1", "name": "A-1", "last_seen": 1731672001250},
        {"astronaut_id": "M-5", "name": "M-5", "last_seen": None},
        {"astronaut_id": "Z-9", "name": "Zed", "last_seen": 1731672000500},
    ]
    for member in r.json():
        openapi_validate(member, "CrewMember")


def test_crew_name_follows_latest_ingest_name(client):
    ingest(client, reading("A-1", name="Ares"), reading("A-1", timestamp=T0 + 1, name="Ares II"))
    ingest(client, reading("A-1", timestamp=T0 + 2))  # no name: keeps the stored one
    assert client.get("/api/v1/crew").json()[0]["name"] == "Ares II"


# ------------------------------------------------------------------ GET latest
def test_latest_404_unknown_astronaut(client):
    error = assert_error(client.get("/api/v1/crew/NOPE/latest"), 404, "not_found")
    assert error["details"] is None


def test_latest_404_known_astronaut_without_readings(client):
    assert client.put("/api/v1/crew/B-1/baseline", json=BASELINE).status_code == 200
    assert_error(client.get("/api/v1/crew/B-1/latest"), 404, "not_found")


def test_latest_body_field_by_field(client):
    ingest(client, reading("A-1", name="Ares", timestamp=T0))
    r = client.get("/api/v1/crew/A-1/latest")
    assert r.status_code == 200
    body = r.json()
    openapi_validate(body, "DashboardMessage")
    assert body == {
        "astronaut_id": "A-1",
        "name": "Ares",
        "ts": 1731672000000,
        "vitals": {"hr": 72, "spo2": 98, "sbp": 118, "resp": 14, "temp": 36.7},
        "ml": {
            "triage": "green",
            "label": "Rangos normales",
            "prob": None,
            "flags": dict.fromkeys(NORMAL, "green"),
            "level": 0,
            "level_name": "Rangos normales",
            "source": "news2",
            "mode": "safe",
            "status": "unavailable",
            "model_version": None,
            "news2": {"total": 0, "per_vital": dict.fromkeys(NORMAL, 0)},
            "shock_index": 0.61,
        },
    }


def test_latest_is_newest_device_timestamp(client):
    ingest(client, reading("A-1", timestamp=T0 + 5), reading("A-1", timestamp=T0 + 1))
    assert client.get("/api/v1/crew/A-1/latest").json()["ts"] == round((T0 + 5) * 1000)


def test_latest_omits_null_vitals_and_shock_index_null(client):
    ingest(client, reading("A-1", vitals={"hr": 80, "spo2": None, "sbp": None, "resp": 14, "temp": None}))
    body = client.get("/api/v1/crew/A-1/latest").json()
    assert body["vitals"] == {"hr": 80, "resp": 14}
    assert body["ml"]["shock_index"] is None
    assert set(body["ml"]["flags"]) == {"hr", "resp"}


# ------------------------------------------------------------------ GET history
def test_history_404_unknown_astronaut(client):
    assert_error(client.get("/api/v1/crew/NOPE/history"), 404, "not_found")


def test_history_empty_for_known_astronaut_without_readings(client):
    assert client.put("/api/v1/crew/B-1/baseline", json=BASELINE).status_code == 200
    r = client.get("/api/v1/crew/B-1/history")
    assert r.status_code == 200
    assert r.json() == []


def test_history_oldest_first_and_limit(client):
    ingest(client, *[reading("A-1", timestamp=T0 + s) for s in (3, 1, 2)], reading("B-2", timestamp=T0 + 9))
    full = client.get("/api/v1/crew/A-1/history")
    assert full.status_code == 200
    assert [m["ts"] for m in full.json()] == [round((T0 + s) * 1000) for s in (1, 2, 3)]
    for message in full.json():
        openapi_validate(message, "DashboardMessage")
        assert message["astronaut_id"] == "A-1"
    two = client.get("/api/v1/crew/A-1/history", params={"limit": 2}).json()
    assert [m["ts"] for m in two] == [round((T0 + s) * 1000) for s in (2, 3)]  # most recent 2, oldest first
    one = client.get("/api/v1/crew/A-1/history", params={"limit": 1}).json()
    assert [m["ts"] for m in one] == [round((T0 + 3) * 1000)]
    assert client.get("/api/v1/crew/A-1/history", params={"limit": 1000}).status_code == 200


def test_history_default_limit_is_100(client):
    ingest(client, *[reading("A-1", timestamp=T0 + i) for i in range(101)])
    body = client.get("/api/v1/crew/A-1/history").json()
    assert len(body) == 100
    assert body[0]["ts"] == round((T0 + 1) * 1000)
    assert body[-1]["ts"] == round((T0 + 100) * 1000)


@pytest.mark.parametrize("limit", ["0", "1001", "-1", "abc", "1.5"])
def test_history_bad_limit_is_validation_error(client, limit):
    ingest(client, reading("A-1"))
    error = assert_error(
        client.get(f"/api/v1/crew/A-1/history?limit={limit}"), 422, "validation_error"
    )
    assert isinstance(error["details"], list) and error["details"]
    assert any(d["loc"][:2] == ["query", "limit"] for d in error["details"])


def test_history_bad_limit_on_unknown_astronaut_is_still_422(client):
    assert_error(client.get("/api/v1/crew/NOPE/history?limit=0"), 422, "validation_error")


# ------------------------------------------------------------------ invalid_id
@pytest.mark.parametrize("bad_id", BAD_IDS, ids=["space", "dot", "65", "non-ascii", "semicolon", "plus"])
@pytest.mark.parametrize(("method", "route"), ID_ROUTES, ids=["latest", "history", "baseline"])
def test_bad_path_id_is_invalid_id(client, db_path, method, route, bad_id):
    error = assert_error(call(client, method, route.format(id=bad_id)), 422, "invalid_id")
    assert any(d["loc"][:2] == ["path", "astronaut_id"] for d in error["details"])
    assert count(db_path, "astronauts") == 0


@pytest.mark.parametrize(("method", "route"), ID_ROUTES, ids=["latest", "history", "baseline"])
def test_64_char_id_is_valid(client, method, route):
    r = call(client, method, route.format(id="a" * 64))
    assert r.status_code in (200, 404)
    if r.status_code == 404:
        assert r.json()["error"]["code"] == "not_found"


def test_bad_id_on_put_with_bad_body_is_still_invalid_id(client):
    assert_error(client.put("/api/v1/crew/A.01/baseline", json={"hr": 500}), 422, "invalid_id")


# ------------------------------------------------------------------ PUT baseline
def test_put_baseline_ml_down_is_stored_not_applied(client, db_path):
    before = time.time()
    r = client.put("/api/v1/crew/A-01/baseline", json=BASELINE)
    after = time.time()
    assert r.status_code == 200
    body = r.json()
    openapi_validate(body, "BaselineOut")
    assert set(body) == {"astronaut_id", "baseline", "updated_at", "applied_to_ml"}
    assert body["astronaut_id"] == "A-01"
    assert body["baseline"] == BASELINE_F
    assert body["applied_to_ml"] is False
    assert isinstance(body["updated_at"], int)
    assert round(before * 1000) - 1 <= body["updated_at"] <= round(after * 1000) + 1
    [row] = query(db_path, "SELECT * FROM baselines")
    assert row["astronaut_id"] == "A-01"
    assert {k: row[k] for k in BASELINE} == BASELINE_F
    assert round(row["updated_at"] * 1000) == body["updated_at"]


def test_put_baseline_creates_unknown_astronaut_named_by_id(client):
    client.put("/api/v1/crew/NEW-7/baseline", json=BASELINE)
    expected = [{"astronaut_id": "NEW-7", "name": "NEW-7", "last_seen": None}]
    assert client.get("/api/v1/crew").json() == expected


def test_put_baseline_keeps_existing_name_and_last_seen(client):
    ingest(client, reading("A-1", name="Ares", timestamp=T0))
    client.put("/api/v1/crew/A-1/baseline", json=BASELINE)
    assert client.get("/api/v1/crew").json() == [
        {"astronaut_id": "A-1", "name": "Ares", "last_seen": round(T0 * 1000)}
    ]


def test_put_baseline_twice_overwrites(client, db_path):
    first = client.put("/api/v1/crew/A-1/baseline", json=BASELINE).json()
    second = client.put("/api/v1/crew/A-1/baseline", json={**BASELINE, "hr": 70.5}).json()
    assert second["baseline"]["hr"] == 70.5
    assert second["updated_at"] >= first["updated_at"]
    rows = query(db_path, "SELECT hr FROM baselines")
    assert rows == [{"hr": 70.5}]


BAD_BODIES = {
    "missing_temp": {k: v for k, v in BASELINE.items() if k != "temp"},
    "extra_rr": {**BASELINE, "rr": 14},
    "hr_301": {**BASELINE, "hr": 301},
    "spo2_negative": {**BASELINE, "spo2": -1},
    "temp_19_9": {**BASELINE, "temp": 19.9},
    "temp_45_1": {**BASELINE, "temp": 45.1},
    "string_number": {**BASELINE, "hr": "65"},
    "boolean": {**BASELINE, "hr": True},
    "null_vital": {**BASELINE, "hr": None},
    "empty_object": {},
    "array": [BASELINE],
}


@pytest.mark.parametrize("key", list(BAD_BODIES))
def test_put_baseline_bad_body_is_422_and_stores_nothing(client, db_path, key):
    stub = StubML(baseline_outcome=MLOutcome({"type": "ack"}))
    client.app.state.ml = stub
    r = client.put("/api/v1/crew/A-1/baseline", json=BAD_BODIES[key])
    error = assert_error(r, 422, "validation_error")
    assert isinstance(error["details"], list) and error["details"]
    for item in error["details"]:
        assert set(item) == {"loc", "msg", "type"}
    assert count(db_path, "baselines") == 0
    assert count(db_path, "astronauts") == 0
    assert stub.baselines == []


@pytest.mark.parametrize(
    "body",
    [b"not json", b"", b'{"hr": NaN, "spo2": 98, "sbp": 112, "resp": 14, "temp": 36.8}'],
    ids=["text", "empty", "nan"],
)
def test_put_baseline_unparsable_body_is_422(client, db_path, body):
    r = client.put("/api/v1/crew/A-1/baseline", content=body, headers={"content-type": "application/json"})
    assert_error(r, 422, "validation_error")
    assert count(db_path, "baselines") == 0


def test_put_baseline_inclusive_bounds_accepted(client):
    low = {"hr": 0, "spo2": 0, "sbp": 0, "resp": 0, "temp": 20}
    high = {"hr": 300, "spo2": 100, "sbp": 300, "resp": 100, "temp": 45}
    for body in (low, high):
        r = client.put("/api/v1/crew/A-1/baseline", json=body)
        assert r.status_code == 200, r.text


@pytest.mark.parametrize(
    ("outcome", "applied"),
    [
        (MLOutcome({"type": "ack", "msg_id": "m", "astronaut_id": "A-1"}), True),
        (MLOutcome({"type": "error", "msg_id": "m", "error": "bad baseline"}), False),
        (MLOutcome(None, "timeout"), False),
        (MLOutcome(None, "disconnected"), False),
        (MLOutcome(None, "connection_lost"), False),
        (MLOutcome({"type": "pong", "msg_id": "m"}), False),
    ],
    ids=["ack", "error", "timeout", "disconnected", "connection_lost", "unexpected"],
)
def test_put_baseline_applied_to_ml_only_on_ack(client, db_path, outcome, applied):
    stub = StubML(baseline_outcome=outcome)
    client.app.state.ml = stub
    r = client.put("/api/v1/crew/A-1/baseline", json=BASELINE)
    assert r.status_code == 200
    assert r.json()["applied_to_ml"] is applied
    assert stub.baselines == [("A-1", BASELINE_F)]
    assert count(db_path, "baselines") == 1  # stored in every case


def test_put_baseline_ml_raising_is_not_applied_but_stored(client, db_path):
    stub = StubML()
    stub.raise_on_baseline = True
    client.app.state.ml = stub
    r = client.put("/api/v1/crew/A-1/baseline", json=BASELINE)
    assert r.status_code == 200
    assert r.json()["applied_to_ml"] is False
    assert count(db_path, "baselines") == 1


def test_put_baseline_is_stored_before_ml_is_called(client, db_path):
    seen = {}

    class CheckingML(StubML):
        async def set_baseline(self, astronaut_id, baseline):
            seen["rows"] = query(db_path, "SELECT * FROM baselines WHERE astronaut_id = ?", (astronaut_id,))
            return await super().set_baseline(astronaut_id, baseline)

    client.app.state.ml = CheckingML(baseline_outcome=MLOutcome({"type": "ack"}))
    assert client.put("/api/v1/crew/A-1/baseline", json=BASELINE).json()["applied_to_ml"] is True
    assert len(seen["rows"]) == 1


# ------------------------------------------------------------------ PUT baseline vs fake ML (real client)
def _fake_ml_app(threaded, db_path, timeout_s=0.3):
    settings = Settings(db_path=db_path, ml_url=threaded.url, ml_timeout_s=timeout_s)
    return TestClient(create_app(settings))


@pytest.mark.parametrize("mode", ["ack", "error", "timeout"])
def test_put_baseline_with_fake_ml(threaded_fake_ml, db_path, mode):
    fake = threaded_fake_ml.fake
    if mode == "error":
        fake.scripts["set_baseline"] = lambda m: {"type": "error", "msg_id": m["msg_id"], "error": "bad"}
    elif mode == "timeout":
        fake.hold("set_baseline")
    with _fake_ml_app(threaded_fake_ml, db_path) as c:
        wait_until(lambda: c.get("/ready").json()["mode"] == "ml")
        r = c.put("/api/v1/crew/A-1/baseline", json=BASELINE)
    assert r.status_code == 200
    assert r.json()["applied_to_ml"] is (mode == "ack")
    [sent] = fake.messages("set_baseline", "A-1")
    assert sent["baseline"] == BASELINE_F
    assert count(db_path, "baselines") == 1


def test_put_baseline_during_handshake_is_queued_d21(threaded_fake_ml, db_path):
    fake = threaded_fake_ml.fake
    fake.hold("ping")  # the client stays in its handshake (socket open, waiting for pong)
    with _fake_ml_app(threaded_fake_ml, db_path, timeout_s=5.0) as c:
        threaded_fake_ml.wait_for(lambda: len(fake.messages("ping")) >= 1)
        r = c.put("/api/v1/crew/H-1/baseline", json=BASELINE)
        assert r.status_code == 200
        assert r.json()["applied_to_ml"] is False  # D21
        assert c.get("/ready").json()["mode"] == "safe"
        assert fake.messages("set_baseline") == []  # not sent directly
        ping = fake.messages("ping")[0]
        pong = {"type": "pong", "msg_id": ping["msg_id"], "model_version": "gru_v1"}
        threaded_fake_ml.call(fake.send(pong))
        threaded_fake_ml.wait_for(lambda: len(fake.messages("set_baseline", "H-1")) >= 1)
        wait_until(lambda: c.get("/ready").json()["mode"] == "ml")
    for sent in fake.messages("set_baseline", "H-1"):
        assert sent["baseline"] == BASELINE_F
    assert count(db_path, "baselines") == 1


# ------------------------------------------------------------------ 500 internal_error
def _no_raise_client(settings):
    return TestClient(create_app(settings), raise_server_exceptions=False)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/v1/crew"),
        ("GET", "/api/v1/crew/A-1/latest"),
        ("GET", "/api/v1/crew/A-1/history"),
        ("PUT", "/api/v1/crew/A-1/baseline"),
    ],
    ids=["crew", "latest", "history", "baseline"],
)
def test_no_database_is_500_internal_error(settings, method, path):
    with _no_raise_client(settings) as c:
        repo = c.app.state.repo
        c.app.state.repo = None
        try:
            r = call(c, method, path)
        finally:
            c.app.state.repo = repo
    error = assert_error(r, 500, "internal_error")
    assert error == {"code": "internal_error", "message": "internal server error", "details": None}


def test_corrupt_stored_record_is_500_internal_error(settings, db_path):
    with _no_raise_client(settings) as c:
        ingest(c, reading("A-1"))
        conn = sqlite3.connect(db_path, timeout=5.0)
        try:
            conn.execute("UPDATE triage_events SET ml_json = '{\"level\": 9}'")
            conn.commit()
        finally:
            conn.close()
        latest = c.get("/api/v1/crew/A-1/latest")
        history = c.get("/api/v1/crew/A-1/history")
    for r in (latest, history):
        error = assert_error(r, 500, "internal_error")
        assert error["message"] == "internal server error"
        assert "reading" not in json.dumps(error)


# ------------------------------------------------------------------ logging on error paths
def test_rest_error_paths_log_no_traceback_and_no_token(db_path, unreachable_ml_url, caplog):
    token = "tok-SECRET-rest-91"  # noqa: S105 - test secret
    settings = Settings(db_path=db_path, ml_url=unreachable_ml_url, ml_token=token, log_level="DEBUG")
    caplog.set_level(logging.DEBUG)
    with TestClient(create_app(settings)) as c:
        assert c.get("/api/v1/crew/NOPE/latest").status_code == 404
        assert c.get("/api/v1/crew/NOPE/history").status_code == 404
        assert c.get("/api/v1/crew/A.01/latest").status_code == 422
        assert c.get("/api/v1/crew/A-1/history?limit=0").status_code == 422
        assert c.put("/api/v1/crew/A-1/baseline", json={"hr": 1}).status_code == 422
        r = c.put("/api/v1/crew/A-1/baseline", json=BASELINE)  # ML down: not applied
        assert r.json()["applied_to_ml"] is False
        c.app.state.ml = StubML(baseline_outcome=MLOutcome(None, "timeout"))
        assert c.put("/api/v1/crew/A-1/baseline", json=BASELINE).json()["applied_to_ml"] is False
    for record in caplog.records:
        if record.name.startswith("app"):
            assert record.exc_info is None, f"traceback logged: {record.name} {record.getMessage()}"
    formatter = JsonFormatter()
    lines = [formatter.format(r) for r in caplog.records]
    assert not [line for line in lines if token in line]
    assert not [line for line in lines if "Traceback" in line]
    assert [r for r in caplog.records if r.getMessage() == "baseline_not_applied_to_ml"]
