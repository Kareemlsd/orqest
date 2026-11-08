"""Durable SQLite-backed inbox for assistant messages."""

import json
from datetime import datetime, timedelta
from typing import Literal

import aiosqlite

from orqest.assistants._db import from_iso, to_iso
from orqest.assistants.messages import Message, MessageStatus


def _row_to_message(r: aiosqlite.Row) -> Message:
    return Message(
        id=r["id"],
        sender=r["sender"],
        recipient=r["recipient"],
        type=r["type"],
        payload=json.loads(r["payload_json"]),
        reply_to=r["reply_to"],
        status=r["status"],
        attempts=r["attempts"],
        available_at=from_iso(r["available_at"]),
        created_at=from_iso(r["created_at"]),
        last_error=r["last_error"],
    )


class Inbox:
    """Message queue over the ``messages`` table.

    No method commits; callers wrap calls in :func:`orqest.assistants._db.transaction`.

    Args:
        db: Connection from :func:`orqest.assistants._db.open_db`.
    """

    def __init__(self, db: aiosqlite.Connection) -> None:
        self._db = db

    async def enqueue(self, msg: Message) -> str:
        """Insert a message and return its id.

        Assigns the next ``seq`` (``MAX(seq)+1``), which breaks ``created_at``
        ties in enqueue order. Safe because callers enqueue inside a
        ``BEGIN IMMEDIATE`` transaction (single writer).
        """
        await self._db.execute(
            "INSERT INTO messages (id, sender, recipient, type, payload_json, reply_to,"
            " status, attempts, available_at, created_at, last_error, seq)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,"
            " (SELECT COALESCE(MAX(seq), 0) + 1 FROM messages))",
            (
                msg.id,
                msg.sender,
                msg.recipient,
                msg.type,
                json.dumps(msg.payload),
                msg.reply_to,
                msg.status,
                msg.attempts,
                to_iso(msg.available_at),
                to_iso(msg.created_at),
                msg.last_error,
            ),
        )
        return msg.id

    async def claim(self, recipient: str, now: datetime, limit: int = 20) -> list[Message]:
        """Claim due pending messages for ``recipient``, marking them processing.

        Increments ``attempts``. Ordered by ``created_at, seq`` (FIFO).
        """
        cur = await self._db.execute(
            "SELECT * FROM messages WHERE recipient=? AND status='pending'"
            " AND available_at<=? ORDER BY created_at, seq LIMIT ?",
            (recipient, to_iso(now), limit),
        )
        rows = await cur.fetchall()
        for r in rows:
            await self._db.execute(
                "UPDATE messages SET status='processing', attempts=attempts+1 WHERE id=?",
                (r["id"],),
            )
        out = []
        for r in rows:
            m = _row_to_message(r)
            out.append(m.model_copy(update={"status": "processing", "attempts": m.attempts + 1}))
        return out

    async def has_due_retry(self, recipient: str, now: datetime) -> bool:
        """Whether any due pending message for ``recipient`` has been attempted before."""
        cur = await self._db.execute(
            "SELECT 1 FROM messages WHERE recipient=? AND status='pending'"
            " AND available_at<=? AND attempts>0 LIMIT 1",
            (recipient, to_iso(now)),
        )
        return await cur.fetchone() is not None

    async def complete(self, message_id: str) -> None:
        """Mark a message done."""
        await self._db.execute("UPDATE messages SET status='done' WHERE id=?", (message_id,))

    async def fail(
        self,
        message_id: str,
        error: str,
        now: datetime,
        *,
        backoff_base_s: float,
        max_attempts: int,
    ) -> Literal["retry", "dead"]:
        """Record a failure: retry with exponential backoff, or mark failed at the cap."""
        cur = await self._db.execute("SELECT attempts FROM messages WHERE id=?", (message_id,))
        row = await cur.fetchone()
        if row is None:
            raise KeyError(message_id)
        attempts = row["attempts"]
        if attempts >= max_attempts:
            await self._db.execute(
                "UPDATE messages SET status='failed', last_error=? WHERE id=?",
                (error, message_id),
            )
            return "dead"
        available = now + timedelta(seconds=backoff_base_s * 2 ** (attempts - 1))
        await self._db.execute(
            "UPDATE messages SET status='pending', last_error=?, available_at=? WHERE id=?",
            (error, to_iso(available), message_id),
        )
        return "retry"

    async def release(self, message_id: str, *, note: str | None = None) -> None:
        """Return a claimed (``processing``) message to ``pending`` without counting the attempt.

        For a run that was stopped before it could finish through no fault of
        the message (e.g. its assistant's daily token budget ran out). A
        ``note`` is stored as ``last_error`` (kept unchanged when ``None``).

        Raises:
            KeyError: If no ``processing`` message has this id.
        """
        cur = await self._db.execute(
            "UPDATE messages SET status='pending', attempts=MAX(attempts-1, 0),"
            " last_error=COALESCE(?, last_error) WHERE id=? AND status='processing'",
            (note, message_id),
        )
        if cur.rowcount != 1:
            raise KeyError(message_id)

    async def fail_pending(self, recipient: str, error: str) -> int:
        """Mark every ``pending`` message to ``recipient`` failed; return the count."""
        cur = await self._db.execute(
            "UPDATE messages SET status='failed', last_error=?"
            " WHERE recipient=? AND status='pending'",
            (error, recipient),
        )
        return cur.rowcount

    async def fail_exhausted(self, max_attempts: int) -> list[Message]:
        """Dead-letter every unfinished message that has used up its attempts.

        A ``processing`` message with ``attempts >= max_attempts`` was claimed
        for its last attempt and never finished: it crashed the runtime. A
        ``pending`` one can only exist if ``max_attempts`` was lowered. Both
        become ``failed``. Call before :meth:`recover`.

        Returns:
            The dead-lettered messages, with their new status and error.
        """
        cur = await self._db.execute(
            "SELECT * FROM messages WHERE status IN ('pending','processing') AND attempts>=?"
            " ORDER BY created_at, seq",
            (max_attempts,),
        )
        dead = []
        for r in await cur.fetchall():
            m = _row_to_message(r)
            if m.status == "processing":
                error = (
                    f"abandoned after {m.attempts} attempts; the last one crashed the runtime"
                    f" (max_attempts={max_attempts})"
                )
            else:
                error = f"abandoned after {m.attempts} attempts (max_attempts={max_attempts})"
            await self._db.execute(
                "UPDATE messages SET status='failed', last_error=? WHERE id=?", (error, m.id)
            )
            dead.append(m.model_copy(update={"status": "failed", "last_error": error}))
        return dead

    async def recover(self) -> int:
        """Return every ``processing`` message to ``pending``; return the count."""
        cur = await self._db.execute(
            "UPDATE messages SET status='pending' WHERE status='processing'"
        )
        return cur.rowcount

    async def pending_recipients(self, now: datetime) -> list[str]:
        """Distinct recipients that have due pending messages."""
        cur = await self._db.execute(
            "SELECT DISTINCT recipient FROM messages WHERE status='pending'"
            " AND available_at<=? ORDER BY recipient",
            (to_iso(now),),
        )
        return [r["recipient"] for r in await cur.fetchall()]

    async def get(self, message_id: str) -> Message | None:
        """Fetch one message by id."""
        cur = await self._db.execute("SELECT * FROM messages WHERE id=?", (message_id,))
        row = await cur.fetchone()
        return _row_to_message(row) if row else None

    async def list(
        self, *, status: MessageStatus | None = None, recipient: str | None = None
    ) -> list[Message]:
        """List messages, optionally filtered, ordered by ``created_at, seq``."""
        clauses, args = [], []
        if status is not None:
            clauses.append("status=?")
            args.append(status)
        if recipient is not None:
            clauses.append("recipient=?")
            args.append(recipient)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        cur = await self._db.execute(
            f"SELECT * FROM messages{where} ORDER BY created_at, seq", args
        )
        return [_row_to_message(r) for r in await cur.fetchall()]
