"""SQLite access: one connection, WAL, guarded by an asyncio lock, run in a worker thread.

The service runs with a single uvicorn worker, so one connection serialised by
an asyncio.Lock is enough. Every call goes through asyncio.to_thread so the
event loop is never blocked by disk I/O.
"""

import asyncio
import logging
import re
import sqlite3
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, TypeVar

log = logging.getLogger(__name__)

T = TypeVar("T")

MIGRATIONS_DIR = Path(__file__).with_name("migrations")
_MIGRATION_NAME = re.compile(r"^(\d+)_[A-Za-z0-9_]+\.sql$")


class DatabaseError(RuntimeError):
    """The database is not open or a query failed."""


class Database:
    """Async facade over one sqlite3 connection."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._conn: sqlite3.Connection | None = None
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------ lifecycle
    async def open(self) -> None:
        """Open the connection and set the pragmas (WAL, foreign keys)."""
        if self._conn is not None:
            return
        self._conn = await asyncio.to_thread(self._connect)
        log.info("db_opened", extra={"fields": {"path": self.path}})

    def _connect(self) -> sqlite3.Connection:
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None: autocommit; transactions are explicit (see transaction()).
        conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    async def close(self) -> None:
        if self._conn is None:
            return
        async with self._lock:
            conn, self._conn = self._conn, None
            await _to_thread_uncancellable(conn.close)
        log.info("db_closed", extra={"fields": {"path": self.path}})

    @property
    def is_open(self) -> bool:
        return self._conn is not None

    # ------------------------------------------------------------ core
    async def run(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """Run fn(conn) in a worker thread while holding the lock."""
        async with self._lock:
            conn = self._conn
            if conn is None:
                raise DatabaseError("database is not open")
            try:
                return await _to_thread_uncancellable(fn, conn)
            except sqlite3.Error as exc:
                raise DatabaseError(str(exc)) from exc

    async def transaction(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """Run fn(conn) inside BEGIN IMMEDIATE ... COMMIT (ROLLBACK on error)."""

        def _tx(conn: sqlite3.Connection) -> T:
            conn.execute("BEGIN IMMEDIATE")
            try:
                result = fn(conn)
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
            return result

        return await self.run(_tx)

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        """Execute one statement; return lastrowid (INSERT) or rowcount."""

        def _exec(conn: sqlite3.Connection) -> int:
            cur = conn.execute(sql, params)
            return cur.lastrowid if sql.lstrip().upper().startswith("INSERT") else cur.rowcount

        return await self.run(_exec)

    async def fetchone(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
        return await self.run(lambda conn: conn.execute(sql, params).fetchone())

    async def fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        return await self.run(lambda conn: conn.execute(sql, params).fetchall())

    async def ping(self) -> None:
        """Readiness check: raises DatabaseError if the database is unusable."""
        row = await self.fetchone("SELECT 1")
        if row is None or row[0] != 1:
            raise DatabaseError("unexpected reply to SELECT 1")

    # ------------------------------------------------------------ migrations
    async def migrate(self, migrations_dir: Path = MIGRATIONS_DIR) -> list[int]:
        """Apply pending NNN_name.sql migrations in order. Idempotent. Returns applied versions."""
        return await self.run(lambda conn: _apply_migrations(conn, migrations_dir))


async def _to_thread_uncancellable(fn: Callable[..., T], *args: Any) -> T:
    """Run fn(*args) in a worker thread; on cancellation, wait for the thread to finish.

    A cancelled asyncio.to_thread does not stop the thread. If the caller holds
    Database._lock, leaving early would release the lock while the thread still
    uses the connection. So the thread future is shielded and awaited to
    completion (ignoring further cancellations); the CancelledError is re-raised
    afterwards, so callers still see the cancellation.
    """
    fut = asyncio.ensure_future(asyncio.to_thread(fn, *args))
    try:
        return await asyncio.shield(fut)
    except asyncio.CancelledError:
        while not fut.done():
            try:
                await asyncio.shield(fut)
            except asyncio.CancelledError:
                continue
            except BaseException:  # noqa: BLE001 - result is discarded, we are cancelling
                break
        if not fut.cancelled():
            fut.exception()  # mark retrieved so asyncio does not log "never retrieved"
        raise


def _discover(migrations_dir: Path) -> list[tuple[int, str, Path]]:
    found: dict[int, tuple[int, str, Path]] = {}
    for path in sorted(migrations_dir.glob("*.sql")):
        match = _MIGRATION_NAME.match(path.name)
        if match is None:
            raise DatabaseError(f"bad migration file name: {path.name} (expected NNN_name.sql)")
        version = int(match.group(1))
        if version in found:
            raise DatabaseError(f"duplicate migration version {version}: {path.name}")
        found[version] = (version, path.name, path)
    return [found[v] for v in sorted(found)]


def _apply_migrations(conn: sqlite3.Connection, migrations_dir: Path) -> list[int]:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        " version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at REAL NOT NULL)"
    )
    applied = {row[0] for row in conn.execute("SELECT version FROM schema_migrations")}
    done: list[int] = []
    for version, name, path in _discover(migrations_dir):
        if version in applied:
            continue
        sql = path.read_text(encoding="utf-8")
        try:
            # executescript runs the whole file; BEGIN makes the file + bookkeeping atomic.
            conn.executescript("BEGIN IMMEDIATE;\n" + sql)
            conn.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                (version, name, time.time()),
            )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        log.info("db_migration_applied", extra={"fields": {"version": version, "name": name}})
        done.append(version)
    return done
