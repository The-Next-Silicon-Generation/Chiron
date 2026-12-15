"""Ingest pipeline: one validated reading -> persisted, triaged, broadcast, acknowledged.

Contract: docs/api/websockets.md §1-§2 (design round 2 §B/§C, D19, D20).

Per reading, under a per-astronaut asyncio lock (readings of one astronaut stay in order,
even across several ingest connections):

 1. timestamp: device `timestamp` (ts_source "device"), else server receive time ("server")
 2. ML `reading` via app.state.ml (raw vitals; the ML service forward-fills itself)
 3. NEWS2 on the reading with a 10 s carry-forward of missing vitals (D19). The carry-forward
    is for NEWS2 scoring only: dashboard vitals, flags and shock index use the raw reading.
    Carried vitals are recorded in the full context (`triage.news2.carried`).
 4. triage (confidence gate, max(ML, NEWS2))
 5. full-context JSON v1 -> contextual model (NoopContextual in T001)
 6. persist atomically (D25), one transaction: create/rename the astronaut, insert the raw
    reading, advance last_seen, insert the triage event (ml_json = dashboard `ml` block,
    context_json = full context). On failure nothing is stored and the error propagates
    (the ingest socket replies `internal_error`). The ML service may already have received
    the reading in step 2, so a resend with the same device timestamp gets `skipped` from
    the ML service and is triaged on NEWS2 only.
 7. only after the commit: update the in-memory carry-forward state and the names cache
 8. broadcast the dashboard message
 9. return the ack

The database is checked before step 2 (no repo -> PipelineUnavailable, ML is not called).
The pipeline reads repo / ml / contextual from the app state on every call, so the
lifespan (or a test) can swap them.
"""

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any

from app.schemas import VITAL_NAMES, AckMessage, IngestMessage
from app.services import frontend_mapper, news2, triage
from app.services.broadcaster import Broadcaster

log = logging.getLogger(__name__)


class PipelineUnavailable(RuntimeError):
    """The pipeline cannot run (database not initialised)."""


class Pipeline:
    """Ingest pipeline. One instance per app (single uvicorn worker)."""

    def __init__(
        self,
        state: Any,
        broadcaster: Broadcaster,
        *,
        carry_forward_s: float = news2.CARRY_FORWARD_MAX_AGE_S,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._state = state  # needs .repo, .ml, .contextual (starlette State or any object)
        self._broadcaster = broadcaster
        self._carry_forward_s = carry_forward_s
        self._clock = clock
        self._locks: dict[str, asyncio.Lock] = {}
        # astronaut_id -> vital -> (value, timestamp s): last known raw value, for carry-forward.
        self._last_known: dict[str, dict[str, tuple[float, float]]] = {}
        # astronaut_id -> stored display name (all renames go through this pipeline).
        self._names: dict[str, str] = {}

    def _lock_for(self, astronaut_id: str) -> asyncio.Lock:
        lock = self._locks.get(astronaut_id)
        if lock is None:
            lock = self._locks[astronaut_id] = asyncio.Lock()
        return lock

    async def process(self, message: IngestMessage, received_at: float | None = None) -> dict[str, Any]:
        """Run one validated reading through the pipeline and return the ack (dict).

        Raises PipelineUnavailable when the database is not initialised; any other exception
        (e.g. a database error) propagates to the caller, which replies with an error.
        """
        received = self._clock() if received_at is None else received_at
        if message.timestamp is not None:
            ts, ts_source = message.timestamp, "device"
        else:
            ts, ts_source = received, "server"
        astronaut_id = message.astronaut_id
        raw: dict[str, float | None] = {v: getattr(message.vitals, v) for v in VITAL_NAMES}

        async with self._lock_for(astronaut_id):
            repo = getattr(self._state, "repo", None)
            if repo is None:
                raise PipelineUnavailable("database not initialised")

            stored_name = await self._stored_name(repo, astronaut_id, message.name)

            # 2. ML
            ml = getattr(self._state, "ml", None)
            reply = await self._ml_reply(ml, astronaut_id, ts, raw)

            # 3. NEWS2 with carry-forward (scoring only)
            scoring, carried = self._carry_forward(astronaut_id, raw, ts)
            news2_result = news2.score(scoring)

            # 4. triage
            result = triage.triage(
                raw,
                news2_result,
                reply,
                connected=bool(getattr(ml, "connected", False)),
                pong_model_version=getattr(ml, "model_version", None),
            )

            # 5. full context -> contextual model
            context = triage.full_context(astronaut_id, ts, raw, reply, result, carried=carried)
            await self._contextual(context)

            # 6. persist reading + triage event atomically (D25)
            dashboard = frontend_mapper.to_dashboard(
                astronaut_id, ts, raw, result, name=message.name, stored_name=stored_name
            )
            await repo.save_triaged_reading(
                astronaut_id,
                ts,
                ts_source,
                raw,
                dashboard["ml"],
                context,
                name=message.name,
                msg_id=message.msg_id,
                received_at=received,
            )

            # 7. in-memory state, only after the commit
            self._remember(astronaut_id, raw, ts)
            # stored name after the commit: the given name, else the existing one, else the id
            self._names[astronaut_id] = stored_name or astronaut_id

            # 8. broadcast
            try:
                await self._broadcaster.broadcast(dashboard)
            except Exception:
                log.exception("dashboard_broadcast_failed", extra={"fields": {"astronaut_id": astronaut_id}})

        # 9. ack
        return AckMessage(
            msg_id=message.msg_id,
            astronaut_id=astronaut_id,
            ts=frontend_mapper.to_ms(ts),
            level=result.level,
            level_name=result.level_name,
            source=result.source,
        ).model_dump()

    # ------------------------------------------------------------ steps
    async def _stored_name(self, repo: Any, astronaut_id: str, name: str | None) -> str | None:
        """Display name after this reading is stored (the cache is updated by the caller after commit)."""
        if name:
            return name
        cached = self._names.get(astronaut_id)
        if cached is None:
            astronaut = await repo.get_astronaut(astronaut_id)
            if astronaut is not None:
                cached = astronaut.name
        return cached

    async def _ml_reply(
        self, ml: Any, astronaut_id: str, ts: float, raw: dict[str, float | None]
    ) -> dict[str, Any] | None:
        """ML reply dict, or None when the ML service did not answer (any reason)."""
        send = getattr(ml, "send_reading", None)
        if send is None:
            return None
        try:
            outcome = await send(astronaut_id, ts, raw)
        except Exception:
            log.exception("ml_send_failed", extra={"fields": {"astronaut_id": astronaut_id}})
            return None
        reply = getattr(outcome, "reply", None)
        return reply if isinstance(reply, dict) else None

    async def _contextual(self, context: dict[str, Any]) -> None:
        contextual = getattr(self._state, "contextual", None)
        if contextual is None:
            return
        try:
            await contextual.evaluate(context)  # T001: NoopContextual, verdict not used yet (D4)
        except Exception:
            log.exception(
                "contextual_failed", extra={"fields": {"astronaut_id": context.get("astronaut_id")}}
            )

    def _carry_forward(
        self, astronaut_id: str, raw: dict[str, float | None], ts: float
    ) -> tuple[dict[str, float | None], dict[str, dict[str, float]]]:
        """Vitals to score (raw + carried) and the carried ones {vital: {value, timestamp}}."""
        last = self._last_known.get(astronaut_id, {})
        scoring = news2.carry_forward(raw, last, ts, self._carry_forward_s)
        carried = {
            name: {"value": last[name][0], "timestamp": last[name][1]}
            for name in VITAL_NAMES
            if raw.get(name) is None and scoring.get(name) is not None
        }
        return scoring, carried

    def _remember(self, astronaut_id: str, raw: dict[str, float | None], ts: float) -> None:
        """Update the last known raw value of every present vital (newest timestamp wins)."""
        last = self._last_known.setdefault(astronaut_id, {})
        for name in VITAL_NAMES:
            value = raw.get(name)
            if value is None:
                continue
            previous = last.get(name)
            if previous is None or ts >= previous[1]:
                last[name] = (value, ts)
