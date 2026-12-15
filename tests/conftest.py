"""Shared fixtures for the backend tests (T001).

- Every database lives under pytest's tmp_path: tests never write a DB into the repo.
- `client` runs the app lifespan (open SQLite, migrations) with `with TestClient(...)`.
- The JSON log handler installed by the lifespan is removed after each test so it never
  keeps a reference to a stdout that pytest has already closed.
"""

import logging
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
for _path in (ROOT, TESTS_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from fake_ml import FakeML, ThreadedFakeML, closed_port_url  # noqa: E402

_JSON_HANDLER = "chiron-json"  # app/logging_setup.py _HANDLER_NAME
# Loggers whose level configure_logging() / the ML client change (restored after each test).
_PINNED_LOGGERS = ("websockets", "app.adapters.ml_client.websockets")


@pytest.fixture(autouse=True)
def _reset_json_logging():
    root = logging.getLogger()
    level = root.level
    pinned = {name: logging.getLogger(name).level for name in _PINNED_LOGGERS}
    yield
    for handler in list(root.handlers):
        if handler.get_name() == _JSON_HANDLER:
            root.removeHandler(handler)
    root.setLevel(level)
    for name, pinned_level in pinned.items():
        logging.getLogger(name).setLevel(pinned_level)


@pytest.fixture
def db_path(tmp_path) -> str:
    return str(tmp_path / "chiron.db")


@pytest.fixture
def unreachable_ml_url() -> str:
    """ML_URL on 127.0.0.1 where nothing listens: the app stays in safe mode, no DNS lookups."""
    return closed_port_url()


@pytest.fixture
def settings(db_path, unreachable_ml_url):
    from app.config import Settings

    return Settings(db_path=db_path, ml_url=unreachable_ml_url)


@pytest.fixture
def fake_ml():
    """Factory of the scriptable fake ML server (tests/fake_ml.py).

    Use inside one asyncio.run(...) scenario: `async with fake_ml() as fake: ... fake.url`.
    """
    return FakeML


@pytest.fixture
def threaded_fake_ml():
    """A running fake ML server on its own loop thread (for TestClient lifespans)."""
    with ThreadedFakeML() as server:
        yield server


@pytest.fixture
def client(settings):
    """TestClient with the lifespan running (DB opened + migrated, ML placeholder = safe mode)."""
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app(settings)) as c:
        yield c


@pytest.fixture
def open_repo():
    """Async context manager factory: `async with open_repo(path) as (db, repo): ...`.

    Use it inside one `asyncio.run(...)` per test (the Database lock belongs to one loop).
    """
    from app.repository.db import Database
    from app.repository.repo import Repository

    @asynccontextmanager
    async def _open(path: str):
        db = Database(path)
        await db.open()
        try:
            await db.migrate()
            yield db, Repository(db)
        finally:
            await db.close()

    return _open


@pytest.fixture
def make_ml():
    """Factory for a valid dashboard `ml` block (docs/api/websockets.md §2)."""
    from app.schemas import LEVEL_NAMES, TRIAGE_COLOURS

    def _make(level: int = 0, status: str = "unavailable", **overrides):
        ml = {
            "triage": TRIAGE_COLOURS[level],
            "label": LEVEL_NAMES[level],
            "prob": None,
            "flags": {"hr": TRIAGE_COLOURS[level]},
            "level": level,
            "level_name": LEVEL_NAMES[level],
            "source": "news2",
            "mode": "safe",
            "status": status,
            "model_version": None,
            "news2": {"total": 0, "per_vital": {"hr": 0}},
            "shock_index": None,
        }
        ml.update(overrides)
        return ml

    return _make
