"""Chiron backend-core service (FastAPI, CONV §2).

App factory + lifespan:
  startup  -> JSON logging, open SQLite (WAL), apply migrations, start the ML adapter
              (background connect; never blocks or fails when ML is unreachable)
  shutdown -> stop the ML adapter, close the database

Contracts: docs/api/openapi.yaml (REST), docs/api/websockets.md (websockets).
Run with a single worker: `uvicorn app.main:app --host 0.0.0.0 --port 8001 --workers 1`.
"""

import logging
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass

from fastapi import FastAPI

from app.adapters.contextual import NoopContextual
from app.adapters.ml_client import MLOutcome, WsMLClient
from app.config import Settings
from app.errors import install_error_handlers
from app.logging_setup import configure_logging
from app.repository.db import Database
from app.repository.repo import Repository
from app.routers import crew, dashboard, health, ingest
from app.services.broadcaster import Broadcaster
from app.services.pipeline import Pipeline

log = logging.getLogger(__name__)


@dataclass
class MLPlaceholder:
    """Disconnected stand-in for the ML adapter outside the lifespan (before startup / after shutdown).

    The lifespan replaces it with WsMLClient (app/adapters/ml_client.py).
    """

    connected: bool = False
    model_version: str | None = None

    async def send_reading(
        self, astronaut_id: str, timestamp: float, vitals: Mapping[str, float | None]
    ) -> MLOutcome:
        return MLOutcome(None, "disconnected")

    async def set_baseline(self, astronaut_id: str, baseline: Mapping[str, float]) -> MLOutcome:
        return MLOutcome(None, "disconnected")


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the FastAPI application. `settings` defaults to the environment."""
    settings = Settings.from_env() if settings is None else settings

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging(settings.log_level)
        db = Database(settings.db_path)
        await db.open()
        try:
            applied = await db.migrate()
            log.info("startup", extra={"fields": {"settings": repr(settings), "migrations_applied": applied}})
            repo = Repository(db)
            app.state.db = db
            app.state.repo = repo

            async def stored_baselines() -> list[tuple[str, dict[str, float]]]:
                return [(b.astronaut_id, b.values) for b in await repo.list_baselines()]

            ml = WsMLClient.from_settings(settings, baseline_provider=stored_baselines)
            app.state.ml = ml
            app.state.contextual = NoopContextual()
            await ml.start()
            try:
                yield
            finally:
                app.state.broadcaster.close_all()
                await ml.stop()
                app.state.ml = MLPlaceholder()
        finally:
            app.state.repo = None
            await db.close()
            app.state.db = None
            log.info("shutdown")

    app = FastAPI(title="Chiron backend", version="1.0.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.db = None
    app.state.repo = None
    app.state.ml = MLPlaceholder()
    app.state.contextual = NoopContextual()
    app.state.broadcaster = Broadcaster()
    # The pipeline reads repo / ml / contextual from app.state on every reading.
    app.state.pipeline = Pipeline(app.state, app.state.broadcaster)
    install_error_handlers(app)
    app.include_router(health.router)
    app.include_router(crew.router)
    app.include_router(ingest.router)
    app.include_router(dashboard.router)
    return app


app = create_app()
