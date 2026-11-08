"""SQLite schema and transaction helper for the assistants runtime."""

import asyncio
import sqlite3
import weakref
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite

_SCHEMA = """
CREATE TABLE IF NOT EXISTS assistants (
    address TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK(kind IN ('llm','code')),
    status TEXT NOT NULL,
    version INTEGER NOT NULL,
    spec_json TEXT,
    state_schema_json TEXT,
    state_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS assistant_versions (
    address TEXT,
    version INTEGER,
    spec_json TEXT,
    state_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(address, version)
);
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    sender TEXT,
    recipient TEXT,
    type TEXT,
    payload_json TEXT,
    reply_to TEXT,
    status TEXT,
    attempts INTEGER,
    available_at TEXT,
    created_at TEXT,
    last_error TEXT,
    seq INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_status_available
    ON messages(status, available_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_seq ON messages(seq);
CREATE TABLE IF NOT EXISTS wakes (
    id TEXT PRIMARY KEY,
    address TEXT NOT NULL,
    wake_json TEXT NOT NULL,
    source TEXT NOT NULL CHECK(source IN ('spec','once')),
    next_run TEXT,
    active INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS views (
    address TEXT NOT NULL,
    name TEXT NOT NULL,
    spec_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(address, name)
);
CREATE TABLE IF NOT EXISTS view_versions (
    address TEXT NOT NULL,
    version INTEGER NOT NULL,
    name TEXT NOT NULL,
    spec_json TEXT NOT NULL,
    PRIMARY KEY(address, version, name)
);
CREATE TABLE IF NOT EXISTS artifacts (
    artifact_id TEXT NOT NULL,
    address TEXT NOT NULL,
    view_name TEXT NOT NULL,
    intent TEXT NOT NULL,
    title TEXT NOT NULL,
    version INTEGER NOT NULL,
    source_refs_json TEXT NOT NULL,
    allowed_actions_json TEXT NOT NULL,
    approval_requirements_json TEXT NOT NULL,
    a11y_label TEXT NOT NULL,
    freshness TEXT,
    expires_at TEXT,
    status TEXT NOT NULL CHECK(status IN ('active','pinned','dismissed','expired')),
    search_text TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    snapshot TEXT,
    PRIMARY KEY(address, artifact_id)
);
CREATE INDEX IF NOT EXISTS idx_artifacts_status_expires
    ON artifacts(status, expires_at);
CREATE TABLE IF NOT EXISTS usage (
    address TEXT NOT NULL,
    day TEXT NOT NULL,
    tokens INTEGER NOT NULL,
    PRIMARY KEY(address, day)
);
CREATE TABLE IF NOT EXISTS spend (
    day TEXT NOT NULL,
    address TEXT NOT NULL,
    amount REAL NOT NULL,
    PRIMARY KEY(day, address)
);
"""


def to_iso(dt: datetime) -> str:
    """Format a tz-aware datetime as a fixed-width UTC ISO-8601 string.

    The fixed format makes lexical comparison in SQL match chronological order.
    """
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware")
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def from_iso(s: str) -> datetime:
    """Parse a string produced by :func:`to_iso` into a tz-aware UTC datetime."""
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)


SCHEMA_VERSION = 1
"""Stamped into ``PRAGMA user_version``. There is no migration code yet: a
future schema change bumps this and adds the upgrade path. Purely additive
``CREATE ... IF NOT EXISTS`` tables (such as ``views``) need no bump: every
open creates them on existing files."""


async def open_db(path: str | Path) -> aiosqlite.Connection:
    """Open (creating if needed) the assistants database.

    Enables WAL and ``secure_delete`` (so a deleted row's bytes are zeroed whatever the
    SQLite build's default), uses ``aiosqlite.Row`` rows, disables implicit transactions
    so :func:`transaction` controls them explicitly, and stamps
    ``PRAGMA user_version`` with :data:`SCHEMA_VERSION`.
    Idempotent: safe to reopen an existing file.
    """
    db = await aiosqlite.connect(str(path), isolation_level=None)
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA secure_delete=ON")
    await db.execute("PRAGMA journal_mode=WAL")
    await db.executescript(_SCHEMA)
    await db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    return db


_LOCKS: weakref.WeakKeyDictionary[aiosqlite.Connection, asyncio.Lock] = weakref.WeakKeyDictionary()


def _lock_for(db: aiosqlite.Connection) -> asyncio.Lock:
    lock = _LOCKS.get(db)
    if lock is None:
        lock = _LOCKS[db] = asyncio.Lock()
    return lock


async def _rollback_quietly(db: aiosqlite.Connection) -> None:
    try:
        await db.execute("ROLLBACK")
    except sqlite3.OperationalError:
        pass  # no transaction active (SQLite already rolled back)


@asynccontextmanager
async def transaction(db: aiosqlite.Connection) -> AsyncIterator[aiosqlite.Connection]:
    """Run a block in ``BEGIN IMMEDIATE``; commit on success, roll back on any BaseException.

    Transactions on one connection are serialised with a per-connection lock, so
    concurrent tasks sharing a connection never nest ``BEGIN``.
    """
    async with _lock_for(db):
        try:
            # BEGIN sits inside the guard: aiosqlite still runs a queued call
            # whose awaiting task was cancelled, so a cancel landing here must
            # roll back too (the ROLLBACK is queued after the BEGIN).
            await db.execute("BEGIN IMMEDIATE")
            yield db
            await db.execute("COMMIT")
        except BaseException:
            await _rollback_quietly(db)
            raise
