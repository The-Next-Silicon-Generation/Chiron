"""Backend configuration: environment variables -> frozen dataclass.

Every variable has a default so the service starts with an empty environment;
`.env.example` documents them. Invalid values fail fast at startup.
"""

import os
from collections.abc import Mapping
from dataclasses import dataclass

_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


class ConfigError(ValueError):
    """Raised when an environment variable has an invalid value."""


def _positive_float(env: Mapping[str, str], name: str, default: float) -> float:
    raw = env.get(name, "").strip()
    if raw == "":
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from exc
    if not value > 0 or value == float("inf"):
        raise ConfigError(f"{name} must be a finite number > 0, got {raw!r}")
    return value


@dataclass(frozen=True)
class Settings:
    """Runtime settings of the backend service."""

    db_path: str = "/data/chiron.db"
    ml_url: str = "ws://vitals_ml:8002/ws"
    ml_token: str = ""
    ml_timeout_s: float = 2.0
    ml_ping_interval_s: float = 10.0
    ml_reconnect_max_s: float = 15.0
    log_level: str = "INFO"

    def __repr__(self) -> str:  # never print the shared secret
        token = "***" if self.ml_token else ""
        return (
            f"Settings(db_path={self.db_path!r}, ml_url={self.ml_url!r}, ml_token={token!r}, "
            f"ml_timeout_s={self.ml_timeout_s}, ml_ping_interval_s={self.ml_ping_interval_s}, "
            f"ml_reconnect_max_s={self.ml_reconnect_max_s}, log_level={self.log_level!r})"
        )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        """Build settings from `env` (defaults to os.environ)."""
        env = os.environ if env is None else env
        defaults = cls()

        db_path = env.get("DB_PATH", "").strip() or defaults.db_path
        ml_url = env.get("ML_URL", "").strip() or defaults.ml_url
        if not ml_url.startswith(("ws://", "wss://")):
            raise ConfigError(f"ML_URL must start with ws:// or wss://, got {ml_url!r}")

        log_level = (env.get("LOG_LEVEL", "").strip() or defaults.log_level).upper()
        if log_level not in _LOG_LEVELS:
            raise ConfigError(f"LOG_LEVEL must be one of {', '.join(_LOG_LEVELS)}, got {log_level!r}")

        return cls(
            db_path=db_path,
            ml_url=ml_url,
            ml_token=env.get("ML_TOKEN", "").strip(),
            ml_timeout_s=_positive_float(env, "ML_TIMEOUT_S", defaults.ml_timeout_s),
            ml_ping_interval_s=_positive_float(env, "ML_PING_INTERVAL_S", defaults.ml_ping_interval_s),
            ml_reconnect_max_s=_positive_float(env, "ML_RECONNECT_MAX_S", defaults.ml_reconnect_max_s),
            log_level=log_level,
        )
