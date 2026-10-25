"""Connection handling and numbered SQL migrations for the decision log."""

from __future__ import annotations

import os
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from tradingagents.fork.paths import fork_home

DB_ENV = "TRADINGAGENTS_FORK_DB"
DB_NAME = "decisions.db"
BUSY_TIMEOUT_MS = 10_000
MIGRATIONS_DIR = Path(__file__).parent / "migrations"
_MIGRATION_NAME = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")


def db_path(path: str | os.PathLike | None = None) -> Path:
    """Explicit arg > ``TRADINGAGENTS_FORK_DB`` > ``<fork home>/decisions.db``."""
    if path:
        return Path(path).expanduser()
    configured = os.environ.get(DB_ENV, "").strip()
    return Path(configured).expanduser() if configured else fork_home() / DB_NAME


def now_iso() -> str:
    """UTC timestamp, second precision, sortable as text."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S")


def _configure(conn: sqlite3.Connection) -> None:
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")


def connect(path: str | os.PathLike | None = None, *, migrate_db: bool = True) -> sqlite3.Connection:
    """Open the store (creating and migrating it). One connection per thread.

    Autocommit mode (``isolation_level=None``): single statements commit at once and
    multi-statement writes use ``transaction()``. One writer plus any number of readers
    (the dashboard) is safe under WAL.
    """
    target = db_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None)
    conn.row_factory = sqlite3.Row
    _configure(conn)
    if migrate_db:
        migrate(conn)
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """``BEGIN IMMEDIATE`` ... commit, or roll back on any exception."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def migration_files() -> list[tuple[int, Path]]:
    found = []
    for item in sorted(MIGRATIONS_DIR.glob("*.sql")):
        match = _MIGRATION_NAME.match(item.name)
        if match:
            found.append((int(match.group(1)), item))
    return found


def _statements(script: str) -> Iterator[str]:
    buffer = ""
    for line in script.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            if buffer.strip():
                yield buffer
            buffer = ""
    if buffer.strip() and any(not part.strip().startswith("--") for part in buffer.splitlines() if part.strip()):
        raise ValueError("migration ends with an incomplete statement")


def schema_version(conn: sqlite3.Connection) -> int:
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_version'").fetchone()
    if not exists:
        return 0
    return conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_version").fetchone()[0]


BACKUPS_KEPT = 3


def _backup_before_migration(conn: sqlite3.Connection, current: int) -> None:
    """Copy the live DB to ``<db>.v{current}.bak`` (same dir); keep the newest few. No-op for in-memory DBs."""
    row = conn.execute("PRAGMA database_list").fetchone()
    file = row[2] if row else ""
    if not file:
        return
    src = Path(file)
    dest = src.with_name(f"{src.name}.v{current}.bak")
    target = sqlite3.connect(dest)
    try:
        conn.backup(target)
    finally:
        target.close()
    pattern = re.compile(rf"^{re.escape(src.name)}\.v(\d+)\.bak$")
    found = sorted(
        ((int(m.group(1)), p) for p in src.parent.iterdir() if (m := pattern.match(p.name))),
        reverse=True,
    )
    for _, old in found[BACKUPS_KEPT:]:
        old.unlink(missing_ok=True)


def migrate(conn: sqlite3.Connection) -> int:
    """Apply every pending numbered migration once; returns the resulting version. Idempotent.

    An existing DB (version >= 1) is backed up first, so a bad migration is recoverable.
    """
    current = schema_version(conn)
    latest = max((n for n, _ in migration_files()), default=0)
    if current >= latest:
        return current
    if current >= 1:
        _backup_before_migration(conn, current)
    with transaction(conn):
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_version "
            "(version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
        )
        current = schema_version(conn)   # re-read under the write lock: a racing process may have migrated
        for number, item in migration_files():
            if number <= current:
                continue
            for statement in _statements(item.read_text(encoding="utf-8")):
                conn.execute(statement)
            conn.execute(
                "INSERT INTO schema_version (version, name, applied_at) VALUES (?, ?, ?)",
                (number, item.name, now_iso()),
            )
    return schema_version(conn)
