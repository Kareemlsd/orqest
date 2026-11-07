"""SQLite schema and transaction helper for the assistants runtime."""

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
    last_error TEXT
);
CREATE INDEX IF NOT EXISTS idx_messages_status_available
    ON messages(status, available_at);
CREATE TABLE IF NOT EXISTS wakes (
    id TEXT PRIMARY KEY,
    address TEXT NOT NULL,
    wake_json TEXT NOT NULL,
    source TEXT NOT NULL CHECK(source IN ('spec','once')),
    next_run TEXT,
    active INTEGER NOT NULL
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


async def open_db(path: str | Path) -> aiosqlite.Connection:
    """Open (creating if needed) the assistants database.

    Enables WAL, uses ``aiosqlite.Row`` rows, and disables implicit
    transactions so :func:`transaction` controls them explicitly.
    Idempotent: safe to reopen an existing file.
    """
    db = await aiosqlite.connect(str(path), isolation_level=None)
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA journal_mode=WAL")
    await db.executescript(_SCHEMA)
    return db


@asynccontextmanager
async def transaction(db: aiosqlite.Connection) -> AsyncIterator[aiosqlite.Connection]:
    """Run a block in ``BEGIN IMMEDIATE``; commit on success, roll back on any BaseException."""
    await db.execute("BEGIN IMMEDIATE")
    try:
        yield db
    except BaseException:
        await db.execute("ROLLBACK")
        raise
    else:
        await db.execute("COMMIT")
