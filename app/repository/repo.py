"""Queries used by the backend (astronauts, baselines, readings, triage_events).

All times stored and returned here are epoch seconds (float); conversion to
the milliseconds used by the public contracts happens in the API layer.
"""

import json
import sqlite3
import time
from dataclasses import dataclass
from typing import Any

from app.repository.db import Database
from app.schemas import VITAL_NAMES

# Literal SQL (vital columns follow VITAL_NAMES: hr, spo2, sbp, resp, temp). Values always use "?".
_RECORD_SELECT = """
SELECT r.id AS reading_id, r.astronaut_id, a.name, r.ts, r.ts_source,
       r.hr, r.spo2, r.sbp, r.resp, r.temp, t.level, t.source, t.ml_json
FROM readings r
JOIN triage_events t ON t.reading_id = r.id
JOIN astronauts a ON a.id = r.astronaut_id
"""
_SQL_LATEST = _RECORD_SELECT + "WHERE r.astronaut_id = ? ORDER BY r.ts DESC, r.id DESC LIMIT 1"
_SQL_HISTORY = _RECORD_SELECT + "WHERE r.astronaut_id = ? ORDER BY r.ts DESC, r.id DESC LIMIT ?"
_SQL_LATEST_ALL = """
SELECT r.id AS reading_id, r.astronaut_id, a.name, r.ts, r.ts_source,
       r.hr, r.spo2, r.sbp, r.resp, r.temp, t.level, t.source, t.ml_json
FROM readings r
JOIN triage_events t ON t.reading_id = r.id
JOIN astronauts a ON a.id = r.astronaut_id
WHERE r.id = (
    SELECT r2.id FROM readings r2 JOIN triage_events t2 ON t2.reading_id = r2.id
    WHERE r2.astronaut_id = r.astronaut_id ORDER BY r2.ts DESC, r2.id DESC LIMIT 1)
ORDER BY r.astronaut_id
"""
_SQL_INSERT_READING = """
INSERT INTO readings (astronaut_id, msg_id, ts, ts_source, received_at, hr, spo2, sbp, resp, temp)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""
_SQL_UPSERT_BASELINE = """
INSERT INTO baselines (astronaut_id, hr, spo2, sbp, resp, temp, updated_at)
VALUES (?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(astronaut_id) DO UPDATE SET
    hr = excluded.hr, spo2 = excluded.spo2, sbp = excluded.sbp,
    resp = excluded.resp, temp = excluded.temp, updated_at = excluded.updated_at
"""
_SQL_INSERT_TRIAGE = """
INSERT INTO triage_events (reading_id, astronaut_id, ts, level, level_name, triage, source, mode,
                           status, model_version, news2_total, prob, ml_json, context_json, created_at)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


@dataclass(frozen=True)
class Astronaut:
    id: str
    name: str
    created_at: float
    last_seen: float | None


@dataclass(frozen=True)
class Baseline:
    astronaut_id: str
    values: dict[str, float]
    updated_at: float


@dataclass(frozen=True)
class TriageRecord:
    """A reading joined with its triage event (input for dashboard/REST messages)."""

    reading_id: int
    astronaut_id: str
    name: str
    ts: float
    ts_source: str
    vitals: dict[str, float]  # non-null vitals only
    level: int
    source: str
    ml: dict[str, Any]  # dashboard `ml` block as stored


def _astronaut(row: sqlite3.Row) -> Astronaut:
    return Astronaut(id=row["id"], name=row["name"], created_at=row["created_at"], last_seen=row["last_seen"])


def _triage_record(row: sqlite3.Row) -> TriageRecord:
    return TriageRecord(
        reading_id=row["reading_id"],
        astronaut_id=row["astronaut_id"],
        name=row["name"],
        ts=row["ts"],
        ts_source=row["ts_source"],
        vitals={v: row[v] for v in VITAL_NAMES if row[v] is not None},
        level=row["level"],
        source=row["source"],
        ml=json.loads(row["ml_json"]),
    )


def _upsert_astronaut(conn: sqlite3.Connection, astronaut_id: str, name: str | None, now: float) -> None:
    """Create the astronaut if unknown (name defaults to the id); update the name when given."""
    conn.execute(
        "INSERT INTO astronauts (id, name, created_at, last_seen) VALUES (?, ?, ?, NULL)"
        " ON CONFLICT(id) DO NOTHING",
        (astronaut_id, name or astronaut_id, now),
    )
    if name:
        conn.execute("UPDATE astronauts SET name = ? WHERE id = ? AND name <> ?", (name, astronaut_id, name))


def _insert_reading(
    conn: sqlite3.Connection,
    astronaut_id: str,
    ts: float,
    ts_source: str,
    vitals: dict[str, float | None],
    name: str | None,
    msg_id: str | None,
    received: float,
) -> int:
    """Create/rename the astronaut, insert the reading, advance last_seen. Returns the reading id."""
    _upsert_astronaut(conn, astronaut_id, name, received)
    cur = conn.execute(
        _SQL_INSERT_READING,
        (astronaut_id, msg_id, ts, ts_source, received, *(vitals.get(v) for v in VITAL_NAMES)),
    )
    conn.execute(
        "UPDATE astronauts SET last_seen = ? WHERE id = ? AND (last_seen IS NULL OR last_seen < ?)",
        (ts, astronaut_id, ts),
    )
    return int(cur.lastrowid)


def _triage_params(
    reading_id: int, astronaut_id: str, ts: float, ml: dict[str, Any], context: dict[str, Any] | None
) -> tuple[Any, ...]:
    return (
        reading_id,
        astronaut_id,
        ts,
        ml["level"],
        ml["level_name"],
        ml["triage"],
        ml["source"],
        ml["mode"],
        ml["status"],
        ml.get("model_version"),
        ml["news2"]["total"],
        ml.get("prob"),
        json.dumps(ml, ensure_ascii=False),
        json.dumps(context, ensure_ascii=False) if context is not None else None,
        time.time(),
    )


class Repository:
    """Data access for the backend. One instance per Database."""

    def __init__(self, db: Database) -> None:
        self.db = db

    # ------------------------------------------------------------ astronauts
    async def upsert_astronaut(self, astronaut_id: str, name: str | None = None) -> Astronaut:
        now = time.time()

        def _tx(conn: sqlite3.Connection) -> Astronaut:
            _upsert_astronaut(conn, astronaut_id, name, now)
            return _astronaut(
                conn.execute("SELECT * FROM astronauts WHERE id = ?", (astronaut_id,)).fetchone()
            )

        return await self.db.transaction(_tx)

    async def get_astronaut(self, astronaut_id: str) -> Astronaut | None:
        row = await self.db.fetchone("SELECT * FROM astronauts WHERE id = ?", (astronaut_id,))
        return _astronaut(row) if row else None

    async def list_astronauts(self) -> list[Astronaut]:
        rows = await self.db.fetchall("SELECT * FROM astronauts ORDER BY id")
        return [_astronaut(r) for r in rows]

    # ------------------------------------------------------------ baselines
    async def set_baseline(self, astronaut_id: str, values: dict[str, float]) -> Baseline:
        """Store the flight-surgeon baseline (all five vitals). Creates the astronaut if unknown."""
        missing = [v for v in VITAL_NAMES if v not in values]
        if missing:
            raise ValueError(f"baseline missing vitals: {missing}")
        now = time.time()
        params = (astronaut_id, *(float(values[v]) for v in VITAL_NAMES), now)

        def _tx(conn: sqlite3.Connection) -> None:
            _upsert_astronaut(conn, astronaut_id, None, now)
            conn.execute(_SQL_UPSERT_BASELINE, params)

        await self.db.transaction(_tx)
        return Baseline(
            astronaut_id=astronaut_id, values={v: float(values[v]) for v in VITAL_NAMES}, updated_at=now
        )

    async def get_baseline(self, astronaut_id: str) -> Baseline | None:
        row = await self.db.fetchone("SELECT * FROM baselines WHERE astronaut_id = ?", (astronaut_id,))
        return self._baseline(row) if row else None

    async def list_baselines(self) -> list[Baseline]:
        """Every stored baseline (re-sent to the ML service after each (re)connect)."""
        rows = await self.db.fetchall("SELECT * FROM baselines ORDER BY astronaut_id")
        return [self._baseline(r) for r in rows]

    @staticmethod
    def _baseline(row: sqlite3.Row) -> Baseline:
        return Baseline(
            astronaut_id=row["astronaut_id"],
            values={v: row[v] for v in VITAL_NAMES},
            updated_at=row["updated_at"],
        )

    # ------------------------------------------------------------ readings
    async def insert_reading(
        self,
        astronaut_id: str,
        ts: float,
        ts_source: str,
        vitals: dict[str, float | None],
        name: str | None = None,
        msg_id: str | None = None,
        received_at: float | None = None,
    ) -> int:
        """Persist one reading (creating/renaming the astronaut, updating last_seen). Returns its id."""
        received = time.time() if received_at is None else received_at

        def _tx(conn: sqlite3.Connection) -> int:
            return _insert_reading(conn, astronaut_id, ts, ts_source, vitals, name, msg_id, received)

        return await self.db.transaction(_tx)

    # ------------------------------------------------------------ triage events
    async def insert_triage_event(
        self,
        reading_id: int,
        astronaut_id: str,
        ts: float,
        ml: dict[str, Any],
        context: dict[str, Any] | None = None,
    ) -> int:
        """Persist the triage verdict of a reading. `ml` is the dashboard `ml` block."""
        params = _triage_params(reading_id, astronaut_id, ts, ml, context)
        return await self.db.execute(_SQL_INSERT_TRIAGE, params)

    async def save_triaged_reading(
        self,
        astronaut_id: str,
        ts: float,
        ts_source: str,
        vitals: dict[str, float | None],
        ml: dict[str, Any],
        context: dict[str, Any] | None = None,
        *,
        name: str | None = None,
        msg_id: str | None = None,
        received_at: float | None = None,
    ) -> int:
        """Persist a reading and its triage event atomically (D25). Returns the reading id.

        One transaction: create/rename the astronaut, insert the reading, advance last_seen,
        insert the triage event (`ml` = dashboard `ml` block, `context` = full context).
        Any failure rolls back everything: nothing is stored.
        """
        received = time.time() if received_at is None else received_at

        def _tx(conn: sqlite3.Connection) -> int:
            reading_id = _insert_reading(conn, astronaut_id, ts, ts_source, vitals, name, msg_id, received)
            conn.execute(_SQL_INSERT_TRIAGE, _triage_params(reading_id, astronaut_id, ts, ml, context))
            return reading_id

        return await self.db.transaction(_tx)

    async def latest(self, astronaut_id: str) -> TriageRecord | None:
        """Latest triaged reading of one astronaut."""
        row = await self.db.fetchone(_SQL_LATEST, (astronaut_id,))
        return _triage_record(row) if row else None

    async def latest_all(self) -> list[TriageRecord]:
        """Latest triaged reading of every astronaut (dashboard snapshot)."""
        rows = await self.db.fetchall(_SQL_LATEST_ALL)
        return [_triage_record(r) for r in rows]

    async def history(self, astronaut_id: str, limit: int = 100) -> list[TriageRecord]:
        """The last `limit` triaged readings of one astronaut, oldest first."""
        if limit < 1:
            raise ValueError("limit must be >= 1")
        rows = await self.db.fetchall(_SQL_HISTORY, (astronaut_id, limit))
        return [_triage_record(r) for r in reversed(rows)]
