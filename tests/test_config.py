"""app/config.py and app/logging_setup.py (T001 I1, skeleton item 3)."""

import dataclasses
import json
import logging

import pytest

from app.config import ConfigError, Settings
from app.logging_setup import JsonFormatter, configure_logging


# ------------------------------------------------------------------ defaults
def test_defaults():
    s = Settings()
    assert s.db_path == "/data/chiron.db"
    assert s.ml_url == "ws://vitals_ml:8002/ws"
    assert s.ml_token == ""
    assert s.ml_timeout_s == 2.0
    assert s.ml_ping_interval_s == 10.0
    assert s.ml_reconnect_max_s == 15.0
    assert s.log_level == "INFO"


def test_empty_env_gives_defaults():
    assert Settings.from_env({}) == Settings()


def test_blank_values_fall_back_to_defaults():
    env = {k: "   " for k in ("DB_PATH", "ML_URL", "LOG_LEVEL", "ML_TIMEOUT_S", "ML_PING_INTERVAL_S",
                                 "ML_RECONNECT_MAX_S", "ML_TOKEN")}
    assert Settings.from_env(env) == Settings()


def test_reads_every_variable():
    env = {
        "DB_PATH": "/srv/chiron/x.db",
        "ML_URL": "wss://ml.example:9000/ws",
        "ML_TOKEN": "  s3cret  ",  # noqa: S105 - test value
        "ML_TIMEOUT_S": "0.5",
        "ML_PING_INTERVAL_S": "3",
        "ML_RECONNECT_MAX_S": "30",
        "LOG_LEVEL": "debug",
    }
    s = Settings.from_env(env)
    assert s.db_path == "/srv/chiron/x.db"
    assert s.ml_url == "wss://ml.example:9000/ws"
    assert s.ml_token == "s3cret"  # noqa: S105 - stripped test value
    assert s.ml_timeout_s == 0.5
    assert s.ml_ping_interval_s == 3.0
    assert s.ml_reconnect_max_s == 30.0
    assert s.log_level == "DEBUG"  # upper-cased


def test_from_env_defaults_to_os_environ(monkeypatch, tmp_path):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "env.db"))
    monkeypatch.setenv("LOG_LEVEL", "warning")
    s = Settings.from_env()
    assert s.db_path == str(tmp_path / "env.db")
    assert s.log_level == "WARNING"


def test_settings_are_frozen():
    with pytest.raises(dataclasses.FrozenInstanceError):
        Settings().db_path = "/elsewhere.db"  # type: ignore[misc]


# ------------------------------------------------------------------ invalid values
@pytest.mark.parametrize("url", ["http://vitals_ml:8002/ws", "vitals_ml:8002", "ftp://x"])
def test_invalid_ml_url_raises(url):
    with pytest.raises(ConfigError):
        Settings.from_env({"ML_URL": url})


@pytest.mark.parametrize("level", ["verbose", "trace", "1", "warn"])
def test_invalid_log_level_raises(level):
    with pytest.raises(ConfigError):
        Settings.from_env({"LOG_LEVEL": level})


@pytest.mark.parametrize("name", ["ML_TIMEOUT_S", "ML_PING_INTERVAL_S", "ML_RECONNECT_MAX_S"])
@pytest.mark.parametrize("raw", ["abc", "0", "-1", "-0.0", "inf", "Infinity", "nan", "1,5"])
def test_invalid_positive_float_raises(name, raw):
    with pytest.raises(ConfigError):
        Settings.from_env({name: raw})


def test_config_error_is_value_error():
    assert issubclass(ConfigError, ValueError)


def test_create_app_fails_fast_on_invalid_env(monkeypatch):
    from app.main import create_app

    monkeypatch.setenv("ML_URL", "http://not-a-websocket")
    with pytest.raises(ConfigError):
        create_app()


def test_create_app_reads_db_path_from_env(monkeypatch, tmp_path):
    from app.main import create_app

    monkeypatch.setenv("DB_PATH", str(tmp_path / "from_env.db"))
    app = create_app()
    assert app.state.settings.db_path == str(tmp_path / "from_env.db")


# ------------------------------------------------------------------ secret masking
def test_repr_masks_token():
    s = Settings(ml_token="s3cret-token")  # noqa: S106 - test value
    text = repr(s)
    assert "s3cret-token" not in text
    assert "***" in text
    assert "s3cret-token" not in str(s)
    assert "s3cret-token" not in f"{s}"


def test_repr_masks_token_read_from_env():
    s = Settings.from_env({"ML_TOKEN": "env-secret"})  # noqa: S105 - test value
    assert s.ml_token == "env-secret"  # noqa: S105 - test value
    assert "env-secret" not in repr(s)


def test_repr_without_token_shows_empty():
    text = repr(Settings())
    assert "ml_token=''" in text
    assert "***" not in text


def test_repr_keeps_non_secret_fields():
    text = repr(Settings(db_path="/x/y.db", ml_token="t"))  # noqa: S106 - test value
    for part in ("/x/y.db", "ws://vitals_ml:8002/ws", "INFO", "2.0", "10.0", "15.0"):
        assert part in text


# ------------------------------------------------------------------ logging
def _record(msg="event_name", fields=None, exc_info=None):
    record = logging.LogRecord("chiron.test", logging.WARNING, __file__, 1, msg, None, exc_info)
    if fields is not None:
        record.fields = fields
    return record


def test_json_formatter_single_line_json():
    line = JsonFormatter().format(_record(fields={"url": "ws://x", "count": 3, "name": "Atención"}))
    assert "\n" not in line
    entry = json.loads(line)
    assert entry["event"] == "event_name"
    assert entry["level"] == "WARNING"
    assert entry["logger"] == "chiron.test"
    assert entry["url"] == "ws://x"
    assert entry["count"] == 3
    assert entry["name"] == "Atención"
    assert "ts" in entry


def test_json_formatter_fields_do_not_override_core_keys():
    entry = json.loads(JsonFormatter().format(_record(fields={"event": "spoofed", "level": "DEBUG"})))
    assert entry["event"] == "event_name"
    assert entry["level"] == "WARNING"


def test_json_formatter_non_serialisable_field():
    entry = json.loads(JsonFormatter().format(_record(fields={"obj": object()})))
    assert isinstance(entry["obj"], str)


def test_json_formatter_exception():
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        import sys

        line = JsonFormatter().format(_record(exc_info=sys.exc_info()))
    entry = json.loads(line)
    assert "RuntimeError" in entry["exc"]


def test_configure_logging_is_idempotent():
    configure_logging("INFO")
    configure_logging("DEBUG")
    root = logging.getLogger()
    assert sum(1 for h in root.handlers if h.get_name() == "chiron-json") == 1
    assert root.level == logging.DEBUG
