import json
import os

import pytest
from fastapi.testclient import TestClient

HERE = os.path.dirname(__file__)
MODELS = os.path.join(HERE, "..", "models")

BASE = {"hr": 65.0, "spo2": 98.0, "sbp": 112.0, "resp": 14.0, "temp": 37.7}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("ML_MODEL_PATH", os.path.join(MODELS, "gru_v1.pt"))
    monkeypatch.setenv("ML_ZONES_PATH", os.path.join(MODELS, "zone_thresholds.json"))
    monkeypatch.setenv("ML_INCLUDE_FORECAST", "false")
    monkeypatch.delenv("ML_TOKEN", raising=False)
    from service.app import app
    with TestClient(app) as c:
        yield c


def test_health_and_info(client):
    h = client.get("/health").json()
    assert h["status"] == "ok" and h["model_version"] == "gru_v1"
    assert client.get("/info").json()["vitals"] == ["hr", "spo2", "sbp", "resp", "temp"]


def test_ping_errors_and_acks(client):
    with client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps({"type": "ping", "msg_id": "1"}))
        assert ws.receive_json()["type"] == "pong"
        ws.send_text("not json")
        assert ws.receive_json()["type"] == "error"
        ws.send_text(json.dumps({"type": "reading", "msg_id": "2", "astronaut_id": "A1",
                                 "timestamp": 0, "vitals": {"rr": 14}}))
        err = ws.receive_json()
        assert err["type"] == "error" and err["msg_id"] == "2" and "rr" in err["error"]
        ws.send_text(json.dumps({"type": "set_baseline", "astronaut_id": "A1", "baseline": BASE}))
        assert ws.receive_json()["type"] == "ack"
        ws.send_text(json.dumps({"type": "reset", "astronaut_id": "A1"}))
        assert ws.receive_json()["type"] == "ack"


def test_stream_warms_up_then_predicts(client):
    with client.websocket_connect("/ws") as ws:
        kinds = []
        for t in range(310):
            ws.send_text(json.dumps({"type": "reading", "msg_id": str(t), "astronaut_id": "A1",
                                     "timestamp": t, "vitals": BASE}))
            kinds.append(ws.receive_json())
        assert kinds[0]["type"] == "warming_up"
        last = kinds[-1]
        assert last["type"] == "prediction" and last["msg_id"] == "309"
        assert last["zone"]["overall"] == "normal"
        assert set(last["delta"]["per_vital"]) == set(BASE)


def test_token_required_when_set(monkeypatch):
    monkeypatch.setenv("ML_MODEL_PATH", os.path.join(MODELS, "gru_v1.pt"))
    monkeypatch.setenv("ML_TOKEN", "s3cret")
    from service.app import app
    from starlette.websockets import WebSocketDisconnect
    with TestClient(app) as c:
        with pytest.raises(WebSocketDisconnect):
            with c.websocket_connect("/ws") as ws:
                ws.receive_json()
        with c.websocket_connect("/ws", headers={"x-ml-token": "s3cret"}) as ws:
            ws.send_text(json.dumps({"type": "ping"}))
            assert ws.receive_json()["type"] == "pong"
