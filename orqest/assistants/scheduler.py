"""Persisted wake-ups that turn into ``wake`` messages in the inbox."""

from __future__ import annotations

from datetime import datetime
from uuid import uuid4

import aiosqlite
from loguru import logger

from orqest.assistants._db import from_iso, to_iso
from orqest.assistants.inbox import Inbox
from orqest.assistants.messages import Message
from orqest.assistants.schedule import Wake, next_fire
from orqest.assistants.store import AssistantStore


class Scheduler:
    """Stores wakes and delivers due ones as ``wake`` messages.

    No method opens or commits a transaction; callers wrap calls in
    :func:`orqest.assistants._db.transaction` (transactions do not nest).

    Args:
        db: Connection from :func:`orqest.assistants._db.open_db`.
        inbox: Inbox that receives the ``wake`` messages.
        store: Assistant store, consulted for status when firing.
    """

    def __init__(self, db: aiosqlite.Connection, inbox: Inbox, store: AssistantStore) -> None:
        self._db = db
        self._inbox = inbox
        self._store = store

    async def sync_spec_wakes(self, address: str, wakes: list[Wake], now: datetime) -> None:
        """Replace all spec-sourced wakes of ``address`` with ``wakes``."""
        await self._db.execute("DELETE FROM wakes WHERE address=? AND source='spec'", (address,))
        for wake in wakes:
            nxt = next_fire(wake, now)
            await self._insert(address, wake, "spec", nxt)

    async def deactivate(self, address: str) -> None:
        """Stop every wake of ``address`` from firing."""
        await self._db.execute("UPDATE wakes SET active=0 WHERE address=?", (address,))

    async def add_once(self, address: str, wake: Wake, now: datetime) -> str:
        """Persist a one-shot wake and return its id.

        A wake whose instant is already past is due immediately (fires on the
        next :meth:`fire_due`) rather than being dropped.
        """
        if wake.kind != "once" or wake.at is None:
            raise ValueError("add_once requires a 'once' wake")
        return await self._insert(address, wake, "once", wake.at)

    async def _insert(
        self, address: str, wake: Wake, source: str, next_run: datetime | None
    ) -> str:
        wake_id = uuid4().hex
        await self._db.execute(
            "INSERT INTO wakes (id, address, wake_json, source, next_run, active)"
            " VALUES (?,?,?,?,?,?)",
            (
                wake_id,
                address,
                wake.model_dump_json(),
                source,
                to_iso(next_run) if next_run is not None else None,
                1 if next_run is not None else 0,
            ),
        )
        return wake_id

    async def fire_due(self, now: datetime) -> int:
        """Deliver every due wake once; return the number of messages enqueued.

        Missed occurrences collapse: ``next_run`` jumps to the first fire time
        after ``now``, so any number of missed firings yield one message.
        A paused assistant's recurring wakes are skipped (advanced, no message);
        its ``once`` wakes are still enqueued and wait in the inbox until
        resume. Wakes of retired assistants, and rows that cannot be decoded
        (logged), go inactive.
        """
        cur = await self._db.execute(
            "SELECT id, address, wake_json, next_run FROM wakes"
            " WHERE active=1 AND next_run<=? ORDER BY next_run, id",
            (to_iso(now),),
        )
        rows = await cur.fetchall()
        enqueued = 0
        for r in rows:
            try:
                wake = Wake.model_validate_json(r["wake_json"])
                scheduled_for = from_iso(r["next_run"])
            except ValueError as exc:  # one bad row must not stop every tick
                logger.error(
                    "wake {w} of {a!r} could not be decoded; deactivated: {e}",
                    w=r["id"],
                    a=r["address"],
                    e=exc,
                )
                await self._db.execute("UPDATE wakes SET active=0 WHERE id=?", (r["id"],))
                continue
            status = await self._store.get_status(r["address"])
            if status is None or status == "retired":
                await self._db.execute("UPDATE wakes SET active=0 WHERE id=?", (r["id"],))
                continue
            if status == "active" or wake.kind == "once":
                await self._inbox.enqueue(
                    Message(
                        sender="scheduler",
                        recipient=r["address"],
                        type="wake",
                        payload={
                            "reason": wake.reason,
                            "wake_id": r["id"],
                            "scheduled_for": scheduled_for.isoformat(),
                        },
                        created_at=now,
                        available_at=now,
                    )
                )
                enqueued += 1
            nxt = next_fire(wake, now) if wake.kind != "once" else None
            await self._db.execute(
                "UPDATE wakes SET next_run=?, active=? WHERE id=?",
                (to_iso(nxt) if nxt is not None else None, 1 if nxt is not None else 0, r["id"]),
            )
        return enqueued
