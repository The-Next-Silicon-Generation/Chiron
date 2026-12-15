"""app/repository/db.py + migrations/001_init.sql (T001 I1, repository item 4).

Every test runs one asyncio.run(...) scenario on a temp database (tmp_path).
Raw SQL is used on purpose: the database CHECK / FK constraints are the last line of
defence and must hold even when the Python layer is bypassed.
"""

import asyncio
import contextlib
import sqlite3
import threading
import time

import pytest

from app.repository.db import MIGRATIONS_DIR, Database, DatabaseError

STATUSES = ("prediction", "warming_up", "skipped", "error", "unavailable", "low_confidence")


def run(coro):
    return asyncio.run(coro)


def migration_files() -> list[str]:
    return sorted(p.name for p in MIGRATIONS_DIR.glob("*.sql"))


async def insert_astronaut(db: Database, astronaut_id: str, name: str = "Ares") -> None:
    await db.execute(
        "INSERT INTO astronauts (id, name, created_at) VALUES (?, ?, ?)", (astronaut_id, name, time.time())
    )


async def insert_reading(db: Database, astronaut_id: str, ts: float = 1.0, ts_source: str = "device") -> int:
    return await db.execute(
        "INSERT INTO readings (astronaut_id, ts, ts_source, received_at, hr) VALUES (?, ?, ?, ?, ?)",
        (astronaut_id, ts, ts_source, time.time(), 72.0),
    )


def insert_b(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO astronauts (id, name, created_at) VALUES ('B', 'B', 0)")


TRIAGE_SQL = (
    "INSERT INTO triage_events (reading_id, astronaut_id, ts, level, level_name, triage, source, mode,"
    " status, model_version, news2_total, prob, ml_json, context_json, created_at)"
    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, NULL, '{}', NULL, ?)"
)


def triage_params(reading_id: int, astronaut_id: str = "A-01", **over):
    row = {
        "level": 0,
        "level_name": "Rangos normales",
        "triage": "green",
        "source": "news2",
        "mode": "safe",
        "status": "unavailable",
    }
    row.update(over)
    return (
        reading_id,
        astronaut_id,
        1.0,
        row["level"],
        row["level_name"],
        row["triage"],
        row["source"],
        row["mode"],
        row["status"],
        time.time(),
    )


# ------------------------------------------------------------------ lifecycle
def test_open_is_idempotent_and_close_twice_is_safe(db_path):
    async def scenario():
        db = Database(db_path)
        assert not db.is_open
        await db.open()
        await db.open()
        assert db.is_open
        await db.ping()
        await db.close()
        await db.close()
        assert not db.is_open

    run(scenario())


def test_run_on_closed_db_raises(db_path):
    async def scenario():
        db = Database(db_path)
        with pytest.raises(DatabaseError):
            await db.ping()
        await db.open()
        await db.close()
        with pytest.raises(DatabaseError):
            await db.fetchone("SELECT 1")

    run(scenario())


def test_open_creates_parent_directories(tmp_path):
    path = tmp_path / "a" / "b" / "chiron.db"

    async def scenario():
        db = Database(str(path))
        await db.open()
        await db.close()

    run(scenario())
    assert path.exists()


def test_sqlite_errors_are_wrapped(db_path):
    async def scenario():
        db = Database(db_path)
        await db.open()
        try:
            with pytest.raises(DatabaseError):
                await db.execute("SELEC 1")
            await db.ping()  # still usable after an error
        finally:
            await db.close()

    run(scenario())


def test_transaction_rolls_back_on_error(open_repo, db_path):
    async def scenario():
        async with open_repo(db_path) as (db, _):

            def _tx(conn):
                conn.execute("INSERT INTO astronauts (id, name, created_at) VALUES ('A-01', 'Ares', 0)")
                raise RuntimeError("abort")

            with pytest.raises(RuntimeError):
                await db.transaction(_tx)
            assert await db.fetchone("SELECT * FROM astronauts") is None
            # A later transaction works (no dangling BEGIN).
            await db.transaction(insert_b)
            assert (await db.fetchone("SELECT count(*) FROM astronauts"))[0] == 1

    run(scenario())


# ------------------------------------------------------------------ pragmas
def test_wal_and_foreign_keys_on(open_repo, db_path):
    async def scenario():
        async with open_repo(db_path) as (db, _):
            assert (await db.fetchone("PRAGMA journal_mode"))[0].lower() == "wal"
            assert (await db.fetchone("PRAGMA foreign_keys"))[0] == 1

    run(scenario())


# ------------------------------------------------------------------ migrations
def test_migrations_idempotent(db_path):
    async def scenario():
        db = Database(db_path)
        await db.open()
        try:
            first = await db.migrate()
            second = await db.migrate()
            rows = await db.fetchall("SELECT version, name FROM schema_migrations ORDER BY version")
        finally:
            await db.close()
        return first, second, rows

    first, second, rows = run(scenario())
    files = migration_files()
    assert 1 in first
    assert len(first) == len(files)
    assert second == []
    assert [r["name"] for r in rows] == files
    assert rows[0]["version"] == 1 and rows[0]["name"] == "001_init.sql"


def test_migrations_idempotent_across_reopen(db_path):
    async def scenario():
        for expected_new in (True, False):
            db = Database(db_path)
            await db.open()
            try:
                applied = await db.migrate()
                assert bool(applied) is expected_new
            finally:
                await db.close()

    run(scenario())
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT count(*) FROM schema_migrations").fetchone()[0] == len(migration_files())
    finally:
        conn.close()


def test_schema_tables_exist(open_repo, db_path):
    async def scenario():
        async with open_repo(db_path) as (db, _):
            rows = await db.fetchall("SELECT name FROM sqlite_master WHERE type = 'table'")
            return {r["name"] for r in rows}

    tables = run(scenario())
    assert {"schema_migrations", "astronauts", "baselines", "readings", "triage_events"} <= tables


def test_migrations_apply_in_order_and_failed_one_rolls_back(tmp_path, db_path):
    mig = tmp_path / "mig"
    mig.mkdir()
    (mig / "002_second.sql").write_text("CREATE TABLE t2 (x INTEGER);\n")
    (mig / "001_first.sql").write_text("CREATE TABLE t1 (x INTEGER);\n")
    (mig / "003_broken.sql").write_text("CREATE TABLE t3 (x INTEGER);\nSELEC broken;\n")

    async def scenario():
        db = Database(db_path)
        await db.open()
        try:
            with pytest.raises(DatabaseError):
                await db.migrate(mig)
            rows = await db.fetchall("SELECT version FROM schema_migrations ORDER BY version")
            versions = [r[0] for r in rows]
            tables = {r[0] for r in await db.fetchall("SELECT name FROM sqlite_master WHERE type='table'")}
            await db.ping()  # connection not left inside a transaction
            # Fix the broken file -> only 003 is applied now.
            (mig / "003_broken.sql").write_text("CREATE TABLE t3 (x INTEGER);\n")
            again = await db.migrate(mig)
        finally:
            await db.close()
        return versions, tables, again

    versions, tables, again = run(scenario())
    assert versions == [1, 2]
    assert {"t1", "t2"} <= tables
    assert "t3" not in tables
    assert again == [3]


@pytest.mark.parametrize(
    "files",
    [["init.sql"], ["001-init.sql"], ["001_init.sql", "1_dup.sql"]],
    ids=["no-number", "bad-separator", "duplicate-version"],
)
def test_bad_migration_files_raise(tmp_path, db_path, files):
    mig = tmp_path / "mig"
    mig.mkdir()
    for name in files:
        (mig / name).write_text("CREATE TABLE IF NOT EXISTS t (x INTEGER);\n")

    async def scenario():
        db = Database(db_path)
        await db.open()
        try:
            with pytest.raises(DatabaseError):
                await db.migrate(mig)
        finally:
            await db.close()

    run(scenario())


# ------------------------------------------------------------------ CHECK constraints
@pytest.mark.parametrize(
    "bad_id",
    ["bad id", "", "a" * 65, "ñ", "A.01", "A/01", "A-01\n", "A*", "[x]"],
    ids=["space", "empty", "65-chars", "n-tilde", "dot", "slash", "newline", "glob-star", "brackets"],
)
def test_astronaut_id_check_rejects(open_repo, db_path, bad_id):
    async def scenario():
        async with open_repo(db_path) as (db, _):
            with pytest.raises(DatabaseError):
                await insert_astronaut(db, bad_id)
            assert (await db.fetchone("SELECT count(*) FROM astronauts"))[0] == 0

    run(scenario())


@pytest.mark.parametrize("good_id", ["A-01", "a_b", "Z9", "a" * 64, "-", "_"])
def test_astronaut_id_check_accepts(open_repo, db_path, good_id):
    async def scenario():
        async with open_repo(db_path) as (db, _):
            await insert_astronaut(db, good_id)
            assert (await db.fetchone("SELECT id FROM astronauts"))[0] == good_id

    run(scenario())


@pytest.mark.parametrize("bad_name", ["", "n" * 65])
def test_astronaut_name_check_rejects(open_repo, db_path, bad_name):
    async def scenario():
        async with open_repo(db_path) as (db, _):
            with pytest.raises(DatabaseError):
                await insert_astronaut(db, "A-01", bad_name)

    run(scenario())


def test_astronaut_name_null_rejected(open_repo, db_path):
    async def scenario():
        async with open_repo(db_path) as (db, _):
            with pytest.raises(DatabaseError):
                await db.execute("INSERT INTO astronauts (id, name, created_at) VALUES ('A-01', NULL, 0)")

    run(scenario())


@pytest.mark.parametrize("bad_source", ["gps", "", "DEVICE", None])
def test_ts_source_check_rejects(open_repo, db_path, bad_source):
    async def scenario():
        async with open_repo(db_path) as (db, _):
            await insert_astronaut(db, "A-01")
            with pytest.raises(DatabaseError):
                await insert_reading(db, "A-01", ts_source=bad_source)

    run(scenario())


@pytest.mark.parametrize("source", ["device", "server"])
def test_ts_source_check_accepts(open_repo, db_path, source):
    async def scenario():
        async with open_repo(db_path) as (db, _):
            await insert_astronaut(db, "A-01")
            assert await insert_reading(db, "A-01", ts_source=source) > 0

    run(scenario())


@pytest.mark.parametrize("status", STATUSES)
def test_triage_status_check_accepts_every_ml_status(open_repo, db_path, status):
    async def scenario():
        async with open_repo(db_path) as (db, _):
            await insert_astronaut(db, "A-01")
            rid = await insert_reading(db, "A-01")
            await db.execute(TRIAGE_SQL, triage_params(rid, status=status))

    run(scenario())


@pytest.mark.parametrize(
    "override",
    [
        {"status": "bogus"},
        {"status": ""},
        {"status": "PREDICTION"},
        {"status": "ok"},
        {"level": 3},
        {"level": -1},
        {"level_name": "Normal"},
        {"triage": "blue"},
        {"source": "deterministic"},
        {"mode": "degraded"},
    ],
    ids=lambda o: f"{next(iter(o))}={next(iter(o.values()))!r}",
)
def test_triage_event_checks_reject(open_repo, db_path, override):
    async def scenario():
        async with open_repo(db_path) as (db, _):
            await insert_astronaut(db, "A-01")
            rid = await insert_reading(db, "A-01")
            with pytest.raises(DatabaseError):
                await db.execute(TRIAGE_SQL, triage_params(rid, **override))
            assert (await db.fetchone("SELECT count(*) FROM triage_events"))[0] == 0

    run(scenario())


def test_one_triage_event_per_reading(open_repo, db_path):
    async def scenario():
        async with open_repo(db_path) as (db, _):
            await insert_astronaut(db, "A-01")
            rid = await insert_reading(db, "A-01")
            await db.execute(TRIAGE_SQL, triage_params(rid))
            with pytest.raises(DatabaseError):
                await db.execute(TRIAGE_SQL, triage_params(rid))

    run(scenario())


# ------------------------------------------------------------------ foreign keys
def test_fk_reading_needs_astronaut(open_repo, db_path):
    async def scenario():
        async with open_repo(db_path) as (db, _):
            with pytest.raises(DatabaseError):
                await insert_reading(db, "GHOST")

    run(scenario())


def test_fk_baseline_needs_astronaut(open_repo, db_path):
    async def scenario():
        async with open_repo(db_path) as (db, _):
            with pytest.raises(DatabaseError):
                await db.execute(
                    "INSERT INTO baselines (astronaut_id, hr, spo2, sbp, resp, temp, updated_at)"
                    " VALUES ('GHOST', 65, 98, 112, 14, 36.8, 0)"
                )

    run(scenario())


def test_fk_triage_needs_reading_and_astronaut(open_repo, db_path):
    async def scenario():
        async with open_repo(db_path) as (db, _):
            await insert_astronaut(db, "A-01")
            with pytest.raises(DatabaseError):
                await db.execute(TRIAGE_SQL, triage_params(9999))
            rid = await insert_reading(db, "A-01")
            with pytest.raises(DatabaseError):
                await db.execute(TRIAGE_SQL, triage_params(rid, astronaut_id="GHOST"))

    run(scenario())


def test_fk_cascade_on_astronaut_delete(open_repo, db_path):
    async def scenario():
        async with open_repo(db_path) as (db, repo):
            await repo.set_baseline("A-01", {"hr": 65, "spo2": 98, "sbp": 112, "resp": 14, "temp": 36.8})
            rid = await insert_reading(db, "A-01")
            await db.execute(TRIAGE_SQL, triage_params(rid))
            await db.execute("DELETE FROM astronauts WHERE id = 'A-01'")
            counts = [
                (await db.fetchone(f"SELECT count(*) FROM {t}"))[0]  # noqa: S608 - fixed table names
                for t in ("baselines", "readings", "triage_events")
            ]
            assert counts == [0, 0, 0]

    run(scenario())


# ------------------------------------------------------------------ cancellation safety
def test_cancelled_call_does_not_release_connection_early(open_repo, db_path):
    """Reviewer I1 item 4: cancelling a caller must not let a second call use the connection
    while the first worker thread is still running on it."""

    async def scenario():
        async with open_repo(db_path) as (db, _):
            started = threading.Event()
            release = threading.Event()
            first_running = threading.Event()
            seen_overlap: list[bool] = []

            def slow(conn):
                first_running.set()
                started.set()
                release.wait(timeout=2.0)
                conn.execute("SELECT 1").fetchone()
                first_running.clear()

            def second(conn):
                seen_overlap.append(first_running.is_set())
                return conn.execute("SELECT 1").fetchone()[0]

            t1 = asyncio.create_task(db.run(slow))
            for _ in range(200):
                if started.is_set():
                    break
                await asyncio.sleep(0.01)
            assert started.is_set()
            t1.cancel()
            await asyncio.sleep(0)  # let the cancellation be delivered
            t2 = asyncio.create_task(db.run(second))
            await asyncio.sleep(0.2)  # give t2 the chance to (wrongly) start while slow() still runs
            release.set()
            assert await asyncio.wait_for(t2, timeout=5.0) == 1
            with contextlib.suppress(asyncio.CancelledError):
                await t1
            assert seen_overlap == [False]
            await db.ping()

    run(scenario())


def test_cancelled_transaction_does_not_leave_open_transaction(open_repo, db_path):
    async def scenario():
        async with open_repo(db_path) as (db, _):
            started = threading.Event()
            release = threading.Event()

            def slow_tx(conn):
                conn.execute("INSERT INTO astronauts (id, name, created_at) VALUES ('A-01', 'Ares', 0)")
                started.set()
                release.wait(timeout=2.0)

            t1 = asyncio.create_task(db.transaction(slow_tx))
            for _ in range(200):
                if started.is_set():
                    break
                await asyncio.sleep(0.01)
            t1.cancel()
            await asyncio.sleep(0)
            release.set()
            with contextlib.suppress(asyncio.CancelledError):
                await t1
            # The next transaction must be able to BEGIN
            # (no "cannot start a transaction within a transaction").
            await asyncio.wait_for(db.transaction(insert_b), timeout=5.0)
            ids = {r[0] for r in await db.fetchall("SELECT id FROM astronauts")}
            assert "B" in ids

    run(scenario())
