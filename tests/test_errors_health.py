"""/health, /ready and the standard REST error body (T001 I1, skeleton item 3).

Contract: docs/api/openapi.yaml (Health, Ready, Error) and app/errors.py codes.
The crew routes with an {astronaut_id} path arrive in I3, so the invalid_id /
validation_error / internal_error handlers are exercised on a small probe app that
installs the same handlers (install_error_handlers) with a path pattern = ID_PATTERN.
"""

import sqlite3
from typing import Annotated

import pytest
from fastapi import FastAPI, HTTPException, Path, Query
from fastapi.testclient import TestClient

from app.adapters.contextual import NoopContextual
from app.adapters.ml_client import WsMLClient
from app.config import Settings
from app.errors import ApiError, error_body, install_error_handlers
from app.main import MLPlaceholder, create_app
from app.repository.db import Database
from app.repository.repo import Repository
from app.schemas import ID_PATTERN, BaselineIn

ERROR_KEYS = {"code", "message", "details"}


def assert_error(response, status: int, code: str):
    assert response.status_code == status
    body = response.json()
    assert set(body) == {"error"}
    assert set(body["error"]) == ERROR_KEYS
    assert body["error"]["code"] == code
    assert isinstance(body["error"]["message"], str) and body["error"]["message"]
    return body["error"]


# ------------------------------------------------------------------ /health
def test_health_ok(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_health_without_lifespan(settings):
    r = TestClient(create_app(settings)).get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_health_does_not_touch_db(client):
    client.app.state.db = Database("/nonexistent/never-opened.db")  # not open -> ping would fail
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


# ------------------------------------------------------------------ /ready
def test_ready_safe_mode(client):
    r = client.get("/ready")
    assert r.status_code == 200
    assert r.json() == {
        "status": "ok",
        "mode": "safe",
        "checks": {"db": "ok", "ml": "unavailable"},
        "model_version": None,
    }


def test_ready_ml_connected(client):
    client.app.state.ml = MLPlaceholder(connected=True, model_version="gru_v1")
    r = client.get("/ready")
    assert r.status_code == 200
    assert r.json() == {
        "status": "ok",
        "mode": "ml",
        "checks": {"db": "ok", "ml": "ok"},
        "model_version": "gru_v1",
    }


def test_ready_hides_model_version_when_disconnected(client):
    client.app.state.ml = MLPlaceholder(connected=False, model_version="gru_v1")
    body = client.get("/ready").json()
    assert body["mode"] == "safe"
    assert body["model_version"] is None


def test_ready_without_ml_object_is_safe_mode(client):
    client.app.state.ml = None
    r = client.get("/ready")
    assert r.status_code == 200
    assert r.json()["mode"] == "safe"
    assert r.json()["checks"]["ml"] == "unavailable"


DB_UNAVAILABLE = {
    "error": {
        "code": "db_unavailable",
        "message": "database unavailable",
        "details": {"checks": {"db": "error", "ml": "unavailable"}},
    }
}


def test_ready_503_without_lifespan(settings):
    r = TestClient(create_app(settings)).get("/ready")
    assert r.status_code == 503
    assert r.json() == DB_UNAVAILABLE


def test_ready_503_db_not_open(client, tmp_path):
    client.app.state.db = Database(str(tmp_path / "never-opened.db"))
    r = client.get("/ready")
    assert r.status_code == 503
    assert r.json() == DB_UNAVAILABLE


def test_ready_503_ping_raises(client):
    class BrokenDb:
        async def ping(self):
            raise sqlite3.OperationalError("disk I/O error")

    client.app.state.db = BrokenDb()
    r = client.get("/ready")
    assert r.status_code == 503
    assert r.json() == DB_UNAVAILABLE
    assert "disk I/O error" not in r.text  # no internals leaked


def test_ready_503_reports_ml_ok_when_connected(client):
    client.app.state.db = None
    client.app.state.ml = MLPlaceholder(connected=True, model_version="gru_v1")
    r = client.get("/ready")
    assert r.status_code == 503
    assert r.json()["error"]["details"] == {"checks": {"db": "error", "ml": "ok"}}


# ------------------------------------------------------------------ lifespan
def test_lifespan_sets_and_clears_state(db_path, unreachable_ml_url):
    # Explicit unreachable ML (nothing listens on that port): the lifespan must start in safe mode.
    app = create_app(Settings(db_path=db_path, ml_url=unreachable_ml_url))
    assert app.state.db is None
    assert isinstance(app.state.ml, MLPlaceholder)
    with TestClient(app) as c:
        assert isinstance(app.state.db, Database)
        assert app.state.db.is_open
        assert isinstance(app.state.repo, Repository)
        assert isinstance(app.state.ml, WsMLClient)
        assert isinstance(app.state.contextual, NoopContextual)
        assert app.state.ml.connected is False
        assert c.get("/ready").json()["mode"] == "safe"
    assert app.state.db is None
    assert isinstance(app.state.ml, MLPlaceholder)
    assert app.state.ml.connected is False


def test_lifespan_creates_db_at_env_path(monkeypatch, tmp_path, unreachable_ml_url):
    path = tmp_path / "nested" / "dir" / "chiron.db"
    monkeypatch.setenv("DB_PATH", str(path))
    monkeypatch.setenv("ML_URL", unreachable_ml_url)
    with TestClient(create_app()) as c:
        assert c.get("/ready").status_code == 200
    assert path.exists()


def test_lifespan_fails_fast_on_unopenable_db(tmp_path):
    # db_path is a directory: sqlite cannot open it -> startup must fail, not serve a broken app.
    app = create_app(Settings(db_path=str(tmp_path)))
    # Broad on purpose: the sqlite error may surface wrapped by the TestClient/anyio lifespan runner.
    with pytest.raises(Exception):  # noqa: B017
        with TestClient(app):
            pass


def test_lifespan_twice_on_same_db_keeps_one_migration_row(db_path, unreachable_ml_url):
    for _ in range(2):
        with TestClient(create_app(Settings(db_path=db_path, ml_url=unreachable_ml_url))) as c:
            assert c.get("/ready").status_code == 200
    from app.repository.db import MIGRATIONS_DIR

    expected = len(list(MIGRATIONS_DIR.glob("*.sql")))
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute("SELECT version FROM schema_migrations").fetchall()
    finally:
        conn.close()
    assert len(rows) == expected


# ------------------------------------------------------------------ 404 / 405 on the real app
@pytest.mark.parametrize("path", ["/does-not-exist", "/health/extra", "/api/v0/nothing"])
def test_404_standard_body(client, path):
    err = assert_error(client.get(path), 404, "not_found")
    assert err["details"] is None


@pytest.mark.parametrize(("method", "path"), [("post", "/health"), ("put", "/ready"), ("delete", "/health")])
def test_405_standard_body(client, method, path):
    err = assert_error(getattr(client, method)(path), 405, "method_not_allowed")
    assert err["details"] is None


def test_404_without_lifespan(settings):
    assert_error(TestClient(create_app(settings)).get("/nope"), 404, "not_found")


# ------------------------------------------------------------------ handlers on a probe app
def _probe_app() -> FastAPI:
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/crew/{astronaut_id}/history")
    def history(
        astronaut_id: Annotated[str, Path(pattern=ID_PATTERN)],
        limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    ) -> dict:
        return {"astronaut_id": astronaut_id, "limit": limit}

    @app.put("/crew/{astronaut_id}/baseline")
    def baseline(astronaut_id: Annotated[str, Path(pattern=ID_PATTERN)], body: BaselineIn) -> dict:
        return {"astronaut_id": astronaut_id}

    @app.get("/api-error")
    def api_error() -> dict:
        raise ApiError(409, "conflict_code", "custom message", {"k": [1, 2]})

    @app.get("/http-403")
    def http_403() -> dict:
        raise HTTPException(status_code=403, detail="forbidden here")

    @app.get("/http-dict-detail")
    def http_dict_detail() -> dict:
        raise HTTPException(status_code=400, detail={"x": 1})

    @app.get("/boom")
    def boom() -> dict:
        raise RuntimeError("secret internal state /etc/passwd")

    return app


@pytest.fixture
def probe():
    return TestClient(_probe_app(), raise_server_exceptions=False)


def test_probe_valid_id_passes(probe):
    r = probe.get("/crew/A-01/history?limit=5")
    assert r.status_code == 200
    assert r.json() == {"astronaut_id": "A-01", "limit": 5}


@pytest.mark.parametrize(
    "raw_id",
    ["bad%20id", "a" * 65, "%C3%B1", "A.01", "A%2B01", "A-01%0A"],
    ids=["space", "65-chars", "n-tilde", "dot", "plus", "trailing-newline"],
)
def test_422_invalid_id(probe, raw_id):
    err = assert_error(probe.get(f"/crew/{raw_id}/history"), 422, "invalid_id")
    assert isinstance(err["details"], list) and err["details"]
    assert err["details"][0]["loc"][:2] == ["path", "astronaut_id"]


def test_64_char_id_accepted(probe):
    assert probe.get(f"/crew/{'a' * 64}/history").status_code == 200


def test_invalid_id_wins_over_other_errors(probe):
    # Bad id and bad body at once -> still invalid_id.
    err = assert_error(probe.put("/crew/bad%20id/baseline", json={"hr": "x"}), 422, "invalid_id")
    assert any(d["loc"][:2] == ["path", "astronaut_id"] for d in err["details"])


@pytest.mark.parametrize("query", ["limit=0", "limit=1001", "limit=abc", "limit=1.5"])
def test_422_validation_error_query(probe, query):
    err = assert_error(probe.get(f"/crew/A-01/history?{query}"), 422, "validation_error")
    assert err["details"][0]["loc"][:2] == ["query", "limit"]


@pytest.mark.parametrize(
    "body",
    [
        {"hr": 65, "spo2": 98, "sbp": 112, "resp": 14},  # missing temp
        {"hr": 65, "spo2": 98, "sbp": 112, "resp": 14, "temp": 36.8, "rr": 14},  # unknown key
        {"hr": "65", "spo2": 98, "sbp": 112, "resp": 14, "temp": 36.8},  # string number
        {"hr": True, "spo2": 98, "sbp": 112, "resp": 14, "temp": 36.8},  # bool
        {"hr": 65, "spo2": 101, "sbp": 112, "resp": 14, "temp": 36.8},  # out of bounds
    ],
    ids=["missing", "unknown-key", "string", "bool", "out-of-bounds"],
)
def test_422_validation_error_body(probe, body):
    assert_error(probe.put("/crew/A-01/baseline", json=body), 422, "validation_error")


def test_422_malformed_json_body(probe):
    r = probe.put("/crew/A-01/baseline", content=b"{not json", headers={"content-type": "application/json"})
    assert_error(r, 422, "validation_error")


def test_validation_details_are_clean_and_json_safe(probe):
    err = assert_error(probe.get("/crew/A-01/history?limit=0"), 422, "validation_error")
    for detail in err["details"]:
        assert set(detail) == {"loc", "msg", "type"}
        assert all(isinstance(part, str) for part in detail["loc"])
        assert isinstance(detail["msg"], str)
        assert isinstance(detail["type"], str)


def test_api_error_body(probe):
    r = probe.get("/api-error")
    assert r.status_code == 409
    assert r.json() == {
        "error": {"code": "conflict_code", "message": "custom message", "details": {"k": [1, 2]}}
    }


def test_other_http_error(probe):
    r = probe.get("/http-403")
    assert r.status_code == 403
    assert r.json() == {"error": {"code": "http_error", "message": "forbidden here", "details": None}}


def test_http_error_with_non_string_detail(probe):
    err = assert_error(probe.get("/http-dict-detail"), 400, "http_error")
    assert err["message"] == "http_error"


def test_500_internal_error_hides_internals(probe):
    r = probe.get("/boom")
    assert r.status_code == 500
    assert r.json() == {
        "error": {"code": "internal_error", "message": "internal server error", "details": None}
    }
    assert "passwd" not in r.text
    assert "Traceback" not in r.text


def test_error_body_helper():
    assert error_body("c", "m") == {"error": {"code": "c", "message": "m", "details": None}}
    assert error_body("c", "m", [1]) == {"error": {"code": "c", "message": "m", "details": [1]}}
