"""SQLite helpers shared by the batteries that promise to remove what they delete."""

from __future__ import annotations

import sqlite3

import aiosqlite

TRUNCATE_WAIT_S = 0.1
"""How long a truncating checkpoint waits for other connections: short, so a held reader
can't stall the caller."""


async def truncate_wal(db: aiosqlite.Connection) -> bool:
    """Empty ``db``'s write-ahead log; whether it did.

    ``False`` if another connection kept the log in use or SQLite failed, so the caller
    decides what a purge still pending means. ``True`` for a database not in WAL mode, which
    has no log to empty. The connection's busy timeout is restored. Call it with no
    transaction open on ``db``, holding whatever keeps other tasks from starting one.
    """
    row = None
    try:
        cur = await db.execute("PRAGMA busy_timeout")
        previous = int((await cur.fetchone())[0])
        await db.execute(f"PRAGMA busy_timeout = {int(TRUNCATE_WAIT_S * 1000)}")
        try:
            cur = await db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            row = await cur.fetchone()
        finally:
            await db.execute(f"PRAGMA busy_timeout = {previous}")
    except sqlite3.Error:
        pass
    return row is not None and row[0] == 0
