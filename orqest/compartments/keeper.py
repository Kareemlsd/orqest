"""The keeper: code, not a model, and the only way into a compartment."""

import asyncio
import hashlib
import json
import secrets
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import TracebackType
from typing import Any, NoReturn, Self
from uuid import uuid4

import aiosqlite
from loguru import logger

from orqest.compartments.models import (
    Access,
    AccessEvent,
    Cipher,
    CompartmentCorrupt,
    CompartmentDenied,
    Grant,
    Pointer,
    Record,
    ReleaseTicket,
    TicketInvalid,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS grants (
    assistant TEXT NOT NULL,
    compartment TEXT NOT NULL,
    access TEXT NOT NULL CHECK(access IN ('read','write','read_write')),
    approved_by TEXT NOT NULL,
    at TEXT NOT NULL,
    PRIMARY KEY(assistant, compartment)
);
CREATE TABLE IF NOT EXISTS records (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    record_id TEXT NOT NULL UNIQUE,
    compartment TEXT NOT NULL,
    label TEXT NOT NULL,
    sealed BLOB NOT NULL,
    created_at TEXT NOT NULL,
    created_by TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_records_compartment ON records(compartment, seq);
CREATE TABLE IF NOT EXISTS tickets (
    ticket_hash TEXT PRIMARY KEY,
    compartment TEXT NOT NULL,
    record_id TEXT NOT NULL,
    requester TEXT NOT NULL,
    owner_turn_id TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    redeemed_at TEXT
);
CREATE TABLE IF NOT EXISTS audit (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    compartment TEXT,
    record_id TEXT,
    allowed INTEGER NOT NULL,
    reason TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_compartment ON audit(compartment, seq);
"""

SCHEMA_VERSION = 1
"""Stamped into ``PRAGMA user_version``."""

_READS = frozenset({"read", "read_write"})
_WRITES = frozenset({"write", "read_write"})
_MIN_LEAK_CHARS = 6

# Raised after their audit row is written, so the transaction commits them.
# Nothing else is written before a refusal, so the audit row is all that commits.
_REFUSALS = (CompartmentDenied, CompartmentCorrupt, TicketInvalid, KeyError)


@dataclass(frozen=True)
class _Attempt:
    actor: str
    action: str
    compartment: str | None
    record_id: str | None = None


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _ticket_hash(ticket_id: str) -> str:
    # Only the hash is stored and compared. The lookup's timing can at most say
    # something about a hash of the guess, which does not help guess the ticket,
    # and a copy of the database holds no ticket that can be redeemed.
    return hashlib.sha256(ticket_id.encode("utf-8", "surrogatepass")).hexdigest()


def _envelope(compartment: str, record_id: str, value: dict[str, Any]) -> bytes | None:
    """``value`` as JSON, bound to its record so swapped ciphertexts are detected."""
    try:
        envelope = {"record_id": record_id, "compartment": compartment, "value": value}
        return json.dumps(envelope, allow_nan=False).encode()
    except (TypeError, ValueError, RecursionError):
        return None


def _encrypt(cipher_for: Callable[[str], Cipher], compartment: str, plain: bytes) -> bytes | None:
    """``plain`` encrypted, or ``None`` when the cipher fails or returns it unchanged."""
    try:
        sealed = cipher_for(compartment).encrypt(plain)
    except Exception:
        return None
    return sealed if isinstance(sealed, bytes) and sealed != plain else None


def _unseal(
    cipher_for: Callable[[str], Cipher], compartment: str, record_id: str, sealed: bytes
) -> dict[str, Any] | None:
    """The record's value, or ``None`` when it cannot be decrypted intact.

    These helpers return ``None`` instead of raising. The caller raises afterwards,
    outside any ``except`` block and on a line that does not name the data, so
    neither an error's text nor its ``__context__`` can carry a value.
    """
    try:
        envelope = json.loads(cipher_for(compartment).decrypt(sealed))
        if (
            envelope["record_id"] == record_id
            and envelope["compartment"] == compartment
            and isinstance(envelope["value"], dict)
        ):
            return envelope["value"]
    except Exception:
        pass
    return None


def _matchable_strings(value: dict[str, Any]) -> set[str]:
    """Every string value long enough to look for, nested ones included, casefolded."""
    found: set[str] = set()
    stack: list[Any] = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            core = item.strip()
            if len(core) >= _MIN_LEAK_CHARS:
                found.add(core.casefold())
        elif isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return found


def _pointer(row: aiosqlite.Row) -> Pointer:
    return Pointer(
        record_id=row["record_id"],
        compartment=row["compartment"],
        label=row["label"],
        created_at=datetime.fromisoformat(row["created_at"]),
        created_by=row["created_by"],
    )


def _grant(row: aiosqlite.Row) -> Grant:
    return Grant(
        assistant=row["assistant"],
        compartment=row["compartment"],
        access=row["access"],
        approved_by=row["approved_by"],
        at=datetime.fromisoformat(row["at"]),
    )


def _event(row: aiosqlite.Row) -> AccessEvent:
    return AccessEvent(
        at=datetime.fromisoformat(row["at"]),
        actor=row["actor"],
        action=row["action"],
        compartment=row["compartment"],
        record_id=row["record_id"],
        allowed=bool(row["allowed"]),
        reason=row["reason"],
    )


async def _rollback_quietly(db: aiosqlite.Connection) -> None:
    try:
        await db.execute("ROLLBACK")
    except sqlite3.OperationalError:
        pass  # no transaction active


class Keeper:
    """Grants, encrypted records, an audit trail and single-use release tickets.

    Every failure raises. Every refusal is audited in the same transaction that
    decides it, before the error reaches the caller. Logs name records and
    actors; values, labels and ticket ids never reach them.

    Args:
        db_path: The SQLite file.
        cipher_for: Returns the cipher for a compartment. Required: there is no
            plaintext default.
        is_owner_turn: Says whether a turn id is the owner's current turn.
            Anything but a literal ``True``, or an exception, is a refusal.
        clock: Returns the current time, timezone-aware.
        ticket_ttl_s: How long a release ticket works.

    Raises:
        TypeError: If ``cipher_for`` or ``is_owner_turn`` is not callable.
        ValueError: If ``ticket_ttl_s`` is not positive.
    """

    def __init__(
        self,
        db_path: str | Path,
        *,
        cipher_for: Callable[[str], Cipher],
        is_owner_turn: Callable[[str], Awaitable[bool]],
        clock: Callable[[], datetime] = _utc_now,
        ticket_ttl_s: float = 300,
    ) -> None:
        if not callable(cipher_for):
            raise TypeError("cipher_for must be callable: compartments have no plaintext mode")
        if not callable(is_owner_turn):
            raise TypeError("is_owner_turn must be callable")
        if ticket_ttl_s <= 0:
            raise ValueError("ticket_ttl_s must be positive")
        self._db_path = db_path
        self._cipher_for = cipher_for
        self._is_owner_turn = is_owner_turn
        self._clock = clock
        self._ticket_ttl = timedelta(seconds=ticket_ttl_s)
        self._db: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    async def __aenter__(self) -> Self:
        if self._db is not None:
            raise RuntimeError("Keeper is already open")
        db = await aiosqlite.connect(str(self._db_path), isolation_level=None)
        try:
            db.row_factory = aiosqlite.Row
            await db.execute("PRAGMA journal_mode=WAL")
            await db.executescript(_SCHEMA)
            await db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        except BaseException:
            await db.close()
            raise
        self._db = db
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        db, self._db = self._db, None
        if db is not None:
            await db.close()

    # Grants

    async def grant(
        self, assistant: str, compartment: str, access: Access, *, approved_by: str
    ) -> Grant:
        """Give ``assistant`` access to ``compartment``, replacing any earlier grant.

        Raises:
            ValueError: If a name is blank or ``access`` is unknown.
        """
        if not (assistant.strip() and compartment.strip() and approved_by.strip()):
            raise ValueError("assistant, compartment and approved_by must not be blank")
        grant = Grant(
            assistant=assistant,
            compartment=compartment,
            access=access,
            approved_by=approved_by,
            at=self._now(),
        )
        async with self._transaction() as db:
            await db.execute(
                "INSERT OR REPLACE INTO grants (assistant, compartment, access, approved_by, at)"
                " VALUES (?,?,?,?,?)",
                (assistant, compartment, access, approved_by, grant.at.isoformat()),
            )
            await self._audit(
                db,
                _Attempt(approved_by, "grant", compartment),
                allowed=True,
                reason=f"{access} for {assistant!r}",
            )
        return grant

    async def revoke(self, assistant: str, compartment: str) -> None:
        """Remove a grant, effective for the next call. No grant is not an error."""
        async with self._transaction() as db:
            cur = await db.execute(
                "DELETE FROM grants WHERE assistant=? AND compartment=?", (assistant, compartment)
            )
            await self._audit(
                db,
                _Attempt(assistant, "revoke", compartment),
                allowed=True,
                reason="grant revoked" if cur.rowcount else "no grant to revoke",
            )

    async def grants_for(self, assistant: str) -> list[Grant]:
        """The grants ``assistant`` holds, by compartment name."""
        async with self._transaction() as db:
            cur = await db.execute(
                "SELECT * FROM grants WHERE assistant=? ORDER BY compartment", (assistant,)
            )
            return [_grant(row) for row in await cur.fetchall()]

    # Records

    async def write(
        self, assistant: str, compartment: str, label: str, value: dict[str, Any]
    ) -> Pointer:
        """Store a new record. Needs a write grant.

        Args:
            assistant: The writer.
            compartment: Where to store it.
            label: A plaintext name, visible without any grant. It must not
                contain the secret.
            value: Strict-JSON data, encrypted before it is stored.

        Raises:
            CompartmentDenied: Without a write grant.
            TypeError: If ``value`` is not a dict.
            ValueError: If ``label`` is blank or ``value`` is not strict JSON.
            RuntimeError: If the cipher fails or does not encrypt.
        """
        attempt = _Attempt(assistant, "write", compartment)
        record_id = uuid4().hex
        async with self._transaction() as db:
            await self._require(db, attempt, _WRITES, "write")
            if not label.strip():
                raise ValueError("label must not be blank")
            if not isinstance(value, dict):
                raise TypeError("value must be a dict")
            plain = _envelope(compartment, record_id, value)
            if plain is None:
                raise ValueError("value must be strict JSON")
            sealed = _encrypt(self._cipher_for, compartment, plain)
            if sealed is None:
                raise RuntimeError(f"the cipher for compartment {compartment!r} did not encrypt")
            pointer = Pointer(
                record_id=record_id,
                compartment=compartment,
                label=label,
                created_at=self._now(),
                created_by=assistant,
            )
            await db.execute(
                "INSERT INTO records (record_id, compartment, label, sealed, created_at,"
                " created_by) VALUES (?,?,?,?,?,?)",
                (
                    record_id,
                    compartment,
                    label,
                    sealed,
                    pointer.created_at.isoformat(),
                    assistant,
                ),
            )
            await self._audit(
                db, replace(attempt, record_id=record_id), allowed=True, reason="write grant"
            )
        return pointer

    async def read(
        self, assistant: str, compartment: str, *, record_id: str | None = None, limit: int = 20
    ) -> list[Record]:
        """Working access: an assistant's own use of a compartment, newest first.

        One corrupt record fails the whole read. Each record returned gets its
        own audit event.

        Raises:
            CompartmentDenied: Without a read grant.
            KeyError: If ``record_id`` is not in this compartment.
            CompartmentCorrupt: If a record cannot be decrypted.
            ValueError: If ``limit`` is below 1.
        """
        if limit < 1:
            raise ValueError("limit must be at least 1")
        attempt = _Attempt(assistant, "read", compartment, record_id)
        async with self._transaction() as db:
            await self._require(db, attempt, _READS, "read")
            if record_id is None:
                cur = await db.execute(
                    "SELECT * FROM records WHERE compartment=? ORDER BY seq DESC LIMIT ?",
                    (compartment, limit),
                )
                rows = await cur.fetchall()
            else:
                row = await self._record_row(db, compartment, record_id)
                if row is None:
                    await self._refuse(db, attempt, "no such record", KeyError(record_id))
                rows = [row]
            records = [await self._open(db, attempt, row) for row in rows]
            for record in records:
                await self._audit(
                    db,
                    replace(attempt, record_id=record.pointer.record_id),
                    allowed=True,
                    reason="read grant",
                )
            if not records:
                await self._audit(db, attempt, allowed=True, reason="no records")
        return records

    async def pointers(self, compartment: str) -> list[Pointer]:
        """Labels only, newest first. Needs no grant, and is not audited.

        There is no actor to name and no value is touched: knowing that a
        compartment holds something is allowed by design.
        """
        async with self._transaction() as db:
            cur = await db.execute(
                "SELECT record_id, compartment, label, created_at, created_by FROM records"
                " WHERE compartment=? ORDER BY seq DESC",
                (compartment,),
            )
            return [_pointer(row) for row in await cur.fetchall()]

    # Release

    async def prepare_release(
        self, requester: str, compartment: str, record_id: str, *, owner_turn_id: str
    ) -> ReleaseTicket:
        """Prepare a release to the owner. No value is touched here.

        Args:
            requester: The assistant asking. Needs a read grant.
            compartment: The record's compartment.
            record_id: The record.
            owner_turn_id: The turn that asked; ``is_owner_turn`` must accept it.

        Raises:
            CompartmentDenied: Without a read grant, or if this is not an owner turn.
            KeyError: If the record is not in this compartment.
        """
        attempt = _Attempt(requester, "prepare_release", compartment, record_id)
        # Outside the transaction: the check is the caller's code and may be slow.
        is_owner = await self._owner_turn_holds(owner_turn_id)
        ticket_id = secrets.token_urlsafe(32)
        ticket = ReleaseTicket(
            ticket_id=ticket_id,
            compartment=compartment,
            record_id=record_id,
            requester=requester,
            owner_turn_id=owner_turn_id,
            expires_at=self._now() + self._ticket_ttl,
        )
        async with self._transaction() as db:
            await self._require(db, attempt, _READS, "read")
            if not is_owner:
                error = CompartmentDenied("a release needs the owner's current turn")
                await self._refuse(db, attempt, "not an owner turn", error)
            if await self._record_row(db, compartment, record_id) is None:
                await self._refuse(db, attempt, "no such record", KeyError(record_id))
            await db.execute(
                "INSERT INTO tickets (ticket_hash, compartment, record_id, requester,"
                " owner_turn_id, expires_at) VALUES (?,?,?,?,?,?)",
                (
                    _ticket_hash(ticket_id),
                    compartment,
                    record_id,
                    requester,
                    owner_turn_id,
                    ticket.expires_at.isoformat(),
                ),
            )
            await self._audit(db, attempt, allowed=True, reason="read grant and owner turn")
        return ticket

    async def redeem(self, ticket_id: str, *, confirmed_by: str) -> Record:
        """Release a record. The caller must send it to the screen, never to a model.

        Call this only from the application's own verified channel, after the
        owner has confirmed there. A ticket is spent only when the record is
        released, in the same transaction as its audit event, so a refusal
        leaves it usable and a crash after the commit loses that one release.

        Args:
            ticket_id: From :meth:`prepare_release`.
            confirmed_by: Who confirmed, as the channel verified it.

        Raises:
            TicketInvalid: If the ticket is unknown, spent or expired, the
                confirmation is blank, or the requester's grant is gone.
            CompartmentCorrupt: If the record cannot be decrypted.
        """
        confirmed = bool(confirmed_by and confirmed_by.strip())
        ticket_hash = _ticket_hash(ticket_id)
        async with self._transaction() as db:
            now = self._now()
            cur = await db.execute("SELECT * FROM tickets WHERE ticket_hash=?", (ticket_hash,))
            ticket = await cur.fetchone()
            if ticket is None:
                actor = confirmed_by if confirmed else "unknown"
                await self._refuse(
                    db,
                    _Attempt(actor, "redeem", None),
                    "unknown ticket",
                    TicketInvalid("unknown release ticket"),
                )
            compartment, record_id = ticket["compartment"], ticket["record_id"]
            actor = confirmed_by if confirmed else ticket["requester"]
            attempt = _Attempt(actor, "redeem", compartment, record_id)
            problem = await self._ticket_problem(db, ticket, confirmed=confirmed, now=now)
            row = None if problem else await self._record_row(db, compartment, record_id)
            if row is None:
                reason = problem or "record is gone"
                await self._refuse(
                    db, attempt, reason, TicketInvalid(f"release ticket refused: {reason}")
                )
            record = await self._open(db, attempt, row)
            await db.execute(
                "UPDATE tickets SET redeemed_at=? WHERE ticket_hash=?",
                (now.isoformat(), ticket_hash),
            )
            await self._audit(
                db, attempt, allowed=True, reason=f"confirmed; asked by {ticket['requester']!r}"
            )
        return record

    # Checks

    async def leak_check(self, assistant: str, text: str) -> list[str]:
        """Labels whose stored string values appear literally in ``text``.

        Looks only in compartments ``assistant`` can read, at string values of
        six characters or more, ignoring case and surrounding whitespace.
        Paraphrases, numbers and short strings are not caught. A hit is audited
        against its record. A corrupt record raises rather than passing the text.

        Raises:
            CompartmentCorrupt: If a record cannot be decrypted.
        """
        folded = text.casefold()
        labels: set[str] = set()
        async with self._transaction() as db:
            cur = await db.execute(
                "SELECT r.*, g.access FROM records r"
                " JOIN grants g ON g.compartment = r.compartment WHERE g.assistant=?",
                (assistant,),
            )
            for row in await cur.fetchall():
                if row["access"] not in _READS:
                    continue
                attempt = _Attempt(assistant, "leak_check", row["compartment"], row["record_id"])
                record = await self._open(db, attempt, row)
                if any(s in folded for s in _matchable_strings(record.value)):
                    labels.add(record.pointer.label)
                    await self._audit(
                        db, attempt, allowed=False, reason="text holds a stored value"
                    )
        return sorted(labels)

    async def audit(self, *, compartment: str | None = None, limit: int = 100) -> list[AccessEvent]:
        """Audited attempts, newest first, optionally for one compartment.

        Raises:
            ValueError: If ``limit`` is below 1.
        """
        if limit < 1:
            raise ValueError("limit must be at least 1")
        async with self._transaction() as db:
            if compartment is None:
                cur = await db.execute("SELECT * FROM audit ORDER BY seq DESC LIMIT ?", (limit,))
            else:
                cur = await db.execute(
                    "SELECT * FROM audit WHERE compartment=? ORDER BY seq DESC LIMIT ?",
                    (compartment, limit),
                )
            return [_event(row) for row in await cur.fetchall()]

    # Internals

    def _now(self) -> datetime:
        now = self._clock()
        if now.utcoffset() is None:
            raise ValueError("clock must return a timezone-aware datetime")
        return now.astimezone(UTC)

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        """``BEGIN IMMEDIATE``, serialised per keeper, with one twist on the way out.

        A refusal commits (its audit row must outlive the error) and then
        propagates. Any other exception rolls back. Reads use this too, so they
        never see another task's uncommitted writes on the shared connection.

        Not :func:`orqest.assistants._db.transaction`: that twist is ours, and
        importing it would load the assistants runtime, which depends on this battery.
        """
        db = self._db
        if db is None:
            raise RuntimeError("Keeper is not open: use 'async with Keeper(...)'")
        async with self._lock:
            try:
                await db.execute("BEGIN IMMEDIATE")
                try:
                    yield db
                except _REFUSALS:
                    await db.execute("COMMIT")
                    raise
                await db.execute("COMMIT")
            except BaseException:
                await _rollback_quietly(db)
                raise

    async def _audit(
        self, db: aiosqlite.Connection, attempt: _Attempt, *, allowed: bool, reason: str
    ) -> None:
        await db.execute(
            "INSERT INTO audit (at, actor, action, compartment, record_id, allowed, reason)"
            " VALUES (?,?,?,?,?,?,?)",
            (
                self._now().isoformat(),
                attempt.actor,
                attempt.action,
                attempt.compartment,
                attempt.record_id,
                int(allowed),
                reason,
            ),
        )
        log = logger.debug if allowed else logger.warning
        log(
            "compartment {}: actor={!r} compartment={!r} record={!r} allowed={} reason={!r}",
            attempt.action,
            attempt.actor,
            attempt.compartment,
            attempt.record_id,
            allowed,
            reason,
        )

    async def _refuse(
        self, db: aiosqlite.Connection, attempt: _Attempt, reason: str, error: Exception
    ) -> NoReturn:
        await self._audit(db, attempt, allowed=False, reason=reason)
        raise error

    async def _can(
        self,
        db: aiosqlite.Connection,
        assistant: str,
        compartment: str | None,
        accesses: frozenset[str],
    ) -> bool:
        cur = await db.execute(
            "SELECT access FROM grants WHERE assistant=? AND compartment=?",
            (assistant, compartment),
        )
        row = await cur.fetchone()
        return row is not None and row["access"] in accesses

    async def _require(
        self, db: aiosqlite.Connection, attempt: _Attempt, accesses: frozenset[str], kind: str
    ) -> None:
        if not await self._can(db, attempt.actor, attempt.compartment, accesses):
            error = CompartmentDenied(
                f"{attempt.actor!r} has no {kind} grant for compartment {attempt.compartment!r}"
            )
            await self._refuse(db, attempt, f"no {kind} grant", error)

    async def _record_row(
        self, db: aiosqlite.Connection, compartment: str, record_id: str
    ) -> aiosqlite.Row | None:
        cur = await db.execute(
            "SELECT * FROM records WHERE record_id=? AND compartment=?", (record_id, compartment)
        )
        return await cur.fetchone()

    async def _open(
        self, db: aiosqlite.Connection, attempt: _Attempt, row: aiosqlite.Row
    ) -> Record:
        pointer = _pointer(row)
        value = _unseal(self._cipher_for, pointer.compartment, pointer.record_id, row["sealed"])
        if value is None:
            error = CompartmentCorrupt(
                f"record {pointer.record_id!r} in compartment {pointer.compartment!r} cannot be"
                " decrypted (wrong key or corrupted data)"
            )
            corrupt = replace(attempt, record_id=pointer.record_id)
            await self._refuse(db, corrupt, "corrupt record", error)
        return Record(pointer=pointer, value=value)

    async def _owner_turn_holds(self, owner_turn_id: str) -> bool:
        try:
            return await self._is_owner_turn(owner_turn_id) is True
        except Exception as e:
            logger.warning("compartment owner-turn check failed: {}", type(e).__name__)
            return False

    async def _ticket_problem(
        self, db: aiosqlite.Connection, ticket: aiosqlite.Row, *, confirmed: bool, now: datetime
    ) -> str | None:
        if ticket["redeemed_at"] is not None:
            return "already redeemed"
        if now >= datetime.fromisoformat(ticket["expires_at"]):
            return "expired"
        if not confirmed:
            return "no confirmation"
        if not await self._can(db, ticket["requester"], ticket["compartment"], _READS):
            return "read grant revoked"
        return None
