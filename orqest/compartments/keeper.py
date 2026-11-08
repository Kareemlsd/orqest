"""The keeper: code, not a model, and the only way into a compartment."""

import asyncio
import hashlib
import json
import re
import secrets
import sqlite3
import unicodedata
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
from orqest.sandbox._identifiers import is_valid_identifier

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
    spent_at TEXT
);
CREATE TABLE IF NOT EXISTS audit (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    actor TEXT,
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
_MALFORMED = "malformed name"
_RECORD_ID = re.compile(r"[0-9a-f]{32}")
# What the ciphertext vouches for, beside the value.
_BOUND_COLUMNS = ("record_id", "compartment", "label", "created_at", "created_by")
_BUSY_TIMEOUT_S = 5.0
_TRUNCATE_WAIT_S = 0.1  # short: a held reader must not stall every call behind the keeper's lock
_OPEN_RETRY_DELAYS_S = (0.05, 0.1, 0.2, 0.4, 0.8, 1.6)


class _UnknownRecord(KeyError):
    """A refusal for a record that is not there. Private, so a stray KeyError still rolls back."""


# Raised after their audit row is written, so the transaction commits them.
# Nothing else is written before a refusal, so the audit row is all that commits.
_REFUSALS = (CompartmentDenied, CompartmentCorrupt, TicketInvalid, _UnknownRecord)


@dataclass(frozen=True)
class _Attempt:
    actor: str | None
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


def _is_record_id(name: object) -> bool:
    return isinstance(name, str) and _RECORD_ID.fullmatch(name) is not None


def _well_formed_only(attempt: _Attempt) -> _Attempt:
    """``attempt`` with every name the keeper could not have issued blanked out.

    A malformed name may be anything a caller typed, a secret included, so it
    goes no further: not to the audit, the logs or an error.
    """
    return replace(
        attempt,
        actor=attempt.actor if is_valid_identifier(attempt.actor) else None,
        compartment=attempt.compartment if is_valid_identifier(attempt.compartment) else None,
        record_id=attempt.record_id if _is_record_id(attempt.record_id) else None,
    )


def _envelope(bound: dict[str, str], value: dict[str, Any]) -> bytes | None:
    """``value`` as JSON beside the row's own columns, which the cipher then vouches for.

    A non-string key or a tuple would come back changed, so anything that does
    not survive the round trip is refused rather than coerced.
    """
    try:
        text = json.dumps({**bound, "value": value}, allow_nan=False)
        return text.encode() if json.loads(text)["value"] == value else None
    except (TypeError, ValueError, RecursionError):
        return None


def _encrypt(cipher_for: Callable[[str], Cipher], compartment: str, plain: bytes) -> bytes | None:
    """``plain`` encrypted, or ``None`` when the cipher fails or returns it unchanged."""
    try:
        sealed = cipher_for(compartment).encrypt(plain)
    except Exception as e:
        logger.warning("compartment {!r}: cipher failed: {}", compartment, type(e).__name__)
        return None
    return sealed if isinstance(sealed, bytes) and sealed != plain else None


def _unseal(cipher_for: Callable[[str], Cipher], row: aiosqlite.Row) -> dict[str, Any] | None:
    """The record's value, or ``None`` when it cannot be decrypted intact.

    These helpers return ``None`` instead of raising, and log only an exception's
    type. The caller raises afterwards, outside any ``except`` block and on a line
    that does not name the data, so neither an error's text nor its ``__context__``
    can carry a value.
    """
    try:
        envelope = json.loads(cipher_for(row["compartment"]).decrypt(row["sealed"]))
        if all(envelope[c] == row[c] for c in _BOUND_COLUMNS) and isinstance(
            envelope["value"], dict
        ):
            return envelope["value"]
    except Exception as e:
        logger.warning("record {!r}: cannot unseal: {}", row["record_id"], type(e).__name__)
    return None


def _normalized(text: str) -> str:
    """Compatibility form, case and spacing removed from the comparison."""
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _matchable_strings(value: dict[str, Any], *, keys: bool) -> set[str]:
    """Every string value in ``value``, nested ones included, normalized.

    With ``keys``, dict keys as well. Strings still shorter than the minimum after
    normalizing are left out.
    """
    found: set[str] = set()
    stack: list[Any] = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            normalized = _normalized(item)
            if len(normalized) >= _MIN_LEAK_CHARS:
                found.add(normalized)
        elif isinstance(item, dict):
            if keys:
                stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return found


def _parse_time(raw: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return parsed if parsed.utcoffset() is not None else None


def _pointer(row: aiosqlite.Row | dict[str, str]) -> Pointer:
    created_at = _parse_time(row["created_at"])
    if created_at is None:
        raise CompartmentCorrupt(f"record {row['record_id']!r} has a bad timestamp")
    return Pointer(
        record_id=row["record_id"],
        compartment=row["compartment"],
        label=row["label"],
        created_at=created_at,
        created_by=row["created_by"],
    )


def _grant(row: aiosqlite.Row) -> Grant:
    at = _parse_time(row["at"])
    if at is None:
        raise CompartmentCorrupt(
            f"the grant of {row['compartment']!r} to {row['assistant']!r} has a bad timestamp"
        )
    return Grant(
        assistant=row["assistant"],
        compartment=row["compartment"],
        access=row["access"],
        approved_by=row["approved_by"],
        at=at,
    )


def _event(row: aiosqlite.Row) -> AccessEvent:
    at = _parse_time(row["at"])
    if at is None:
        raise CompartmentCorrupt(f"audit event {row['seq']} has a bad timestamp")
    return AccessEvent(
        at=at,
        actor=row["actor"],
        action=row["action"],
        compartment=row["compartment"],
        record_id=row["record_id"],
        allowed=bool(row["allowed"]),
        reason=row["reason"],
    )


async def _prepare(db: aiosqlite.Connection) -> None:
    """Set the connection up, and the file on first use. Idempotent."""
    cur = await db.execute("PRAGMA user_version")
    [version] = await cur.fetchone()  # type: ignore[misc]
    if version > SCHEMA_VERSION:
        raise RuntimeError(
            f"this file has schema version {version}; this keeper knows up to {SCHEMA_VERSION}"
        )
    await db.execute("PRAGMA secure_delete=ON")
    await db.execute("PRAGMA journal_mode=WAL")
    await db.executescript(_SCHEMA)
    if version < SCHEMA_VERSION:
        await db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


async def _prepare_retrying(db: aiosqlite.Connection) -> None:
    """Retry while another opener holds the file: switching to WAL can skip the busy timeout."""
    for delay in _OPEN_RETRY_DELAYS_S:
        try:
            await _prepare(db)
            return
        except sqlite3.OperationalError as e:
            if e.sqlite_errorcode & 0xFF not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
        await asyncio.sleep(delay)
    await _prepare(db)


async def _rollback_quietly(db: aiosqlite.Connection) -> None:
    try:
        await db.execute("ROLLBACK")
    except sqlite3.OperationalError:
        pass  # no transaction active


class Keeper:
    """Grants, encrypted records, an audit trail and single-use release tickets.

    Every failure raises. Every refusal is audited in the same transaction that
    decides it, before the error reaches the caller. Logs name records and
    actors; values, labels and ticket ids never reach them. Assistant and
    compartment names must fit the identifier grammar, and a record id the shape
    the keeper issues; anything else is refused without being repeated anywhere.

    The keeper takes every actor name on trust, and does not verify
    ``approved_by`` or ``confirmed_by``. Actor names must come from the runtime,
    and ``grant``, ``revoke``, ``redeem`` and ``audit`` must never be model tools.

    Args:
        db_path: The SQLite file.
        cipher_for: Returns the cipher for a compartment. Required: there is no
            plaintext default.
        is_owner_turn: Says whether a turn id is the owner's turn in progress. It
            must refuse anything else: the keeper does not check freshness, so a
            callback that accepts any past owner message accepts a stale turn.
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
        self._purge_pending = False

    async def __aenter__(self) -> Self:
        if self._db is not None:
            raise RuntimeError("Keeper is already open")
        path = Path(self._db_path)
        path.touch(mode=0o600, exist_ok=True)
        path.chmod(0o600)  # SQLite gives the WAL and shared-memory files the same mode
        db = await aiosqlite.connect(str(path), isolation_level=None, timeout=_BUSY_TIMEOUT_S)
        try:
            db.row_factory = aiosqlite.Row
            await _prepare_retrying(db)
        except BaseException:
            await db.close()
            raise
        self._db = db
        # Pending purges live in memory, so whatever a crash left behind goes now.
        await self._truncate_wal()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        async with self._lock:  # in-flight work finishes first
            db, self._db = self._db, None
            if db is not None:
                await db.close()

    # Grants

    async def grant(
        self, assistant: str, compartment: str, access: Access, *, approved_by: str
    ) -> Grant:
        """Give ``assistant`` access to ``compartment``, replacing any earlier grant.

        A replacement without read access spends the assistant's open tickets on
        this compartment.

        Raises:
            CompartmentDenied: If ``assistant`` or ``compartment`` is malformed.
            ValueError: If ``approved_by`` is blank or ``access`` is unknown.
        """
        if not approved_by.strip():
            raise ValueError("approved_by must not be blank")
        grant = Grant(
            assistant=assistant,
            compartment=compartment,
            access=access,
            approved_by=approved_by,
            at=self._now(),
        )
        attempt = _Attempt(approved_by, "grant", compartment)
        async with self._transaction() as db:
            if not (is_valid_identifier(assistant) and is_valid_identifier(compartment)):
                await self._refuse(db, attempt, _MALFORMED, CompartmentDenied(_MALFORMED))
            await db.execute(
                "INSERT OR REPLACE INTO grants (assistant, compartment, access, approved_by, at)"
                " VALUES (?,?,?,?,?)",
                (assistant, compartment, access, approved_by, grant.at.isoformat()),
            )
            if access not in _READS:
                await self._spend_tickets_of(db, assistant, compartment)
            await self._audit(db, attempt, allowed=True, reason=f"{access} for {assistant!r}")
        return grant

    async def revoke(self, assistant: str, compartment: str) -> None:
        """Remove a grant and spend the assistant's open tickets on this compartment.

        Effective for the next call, and a later grant does not revive the
        tickets. No grant to remove is not an error.

        Raises:
            CompartmentDenied: If a name is malformed.
        """
        attempt = _Attempt(assistant, "revoke", compartment)
        async with self._transaction() as db:
            await self._require_well_formed(db, attempt)
            cur = await db.execute(
                "DELETE FROM grants WHERE assistant=? AND compartment=?", (assistant, compartment)
            )
            if cur.rowcount:
                await self._spend_tickets_of(db, assistant, compartment)
                await self._audit(db, attempt, allowed=True, reason="grant revoked")
            else:
                # Neither name has been shown to be real, so neither is recorded as given.
                safe = await self._known_only(db, replace(attempt, actor=None))
                await self._audit(db, safe, allowed=True, reason="no grant to revoke")

    async def grants_for(self, assistant: str) -> list[Grant]:
        """The grants ``assistant`` holds, by compartment name.

        Raises:
            CompartmentDenied: If ``assistant`` is malformed, so that an empty list
                always means a real name holding nothing.
        """
        async with self._transaction() as db:
            await self._require_well_formed(db, _Attempt(assistant, "grants_for", None))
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
            label: A plaintext name, visible without any grant. A label holding
                one of the value's matchable strings is refused.
            value: Strict-JSON data with string keys, encrypted before it is stored.

        Raises:
            CompartmentDenied: Without a write grant, for a malformed name, or if
                the label holds a string from the value.
            TypeError: If ``value`` is not a dict.
            ValueError: If ``label`` is blank or ``value`` is not strict JSON.
            RuntimeError: If the cipher fails or does not encrypt.
        """
        attempt = _Attempt(assistant, "write", compartment)
        async with self._transaction() as db:
            await self._require_well_formed(db, attempt)
            await self._require(db, attempt, _WRITES, "write")
            normalized_label = _normalized(label)
            if not normalized_label:
                raise ValueError("label must not be blank")
            if not isinstance(value, dict):
                raise TypeError("value must be a dict")
            bound = {
                "record_id": uuid4().hex,
                "compartment": compartment,
                "label": label,
                "created_at": self._now().isoformat(),
                "created_by": assistant,
            }
            plain = _envelope(bound, value)
            if plain is None:
                raise ValueError("value must be strict JSON with string keys")
            if any(s in normalized_label for s in _matchable_strings(value, keys=False)):
                error = CompartmentDenied("the label holds a string from the value, in plaintext")
                await self._refuse(db, attempt, "label holds a stored value", error)
            sealed = _encrypt(self._cipher_for, compartment, plain)
            if sealed is None:
                raise RuntimeError(f"the cipher for compartment {compartment!r} did not encrypt")
            await db.execute(
                "INSERT INTO records (record_id, compartment, label, created_at, created_by,"
                " sealed) VALUES (?,?,?,?,?,?)",
                (*(bound[c] for c in _BOUND_COLUMNS), sealed),
            )
            await self._audit(
                db,
                replace(attempt, record_id=bound["record_id"]),
                allowed=True,
                reason="write grant",
            )
        if self._purge_pending:
            await self._truncate_wal()
        return _pointer(bound)

    async def read(
        self, assistant: str, compartment: str, *, record_id: str | None = None, limit: int = 20
    ) -> list[Record]:
        """Working access: an assistant's own use of a compartment, newest first.

        One corrupt record fails the whole read. Each record returned gets its
        own audit event.

        Raises:
            CompartmentDenied: Without a read grant, or for a malformed name.
            KeyError: If ``record_id`` is not in this compartment.
            CompartmentCorrupt: If a record cannot be decrypted.
            ValueError: If ``limit`` is below 1.
        """
        if limit < 1:
            raise ValueError("limit must be at least 1")
        attempt = _Attempt(assistant, "read", compartment, record_id)
        async with self._transaction() as db:
            await self._require_well_formed(db, attempt)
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
                    error = _UnknownRecord("no such record")
                    await self._refuse(db, attempt, "no such record", error)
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
        compartment holds something is allowed by design. Only a refusal is audited.

        Raises:
            CompartmentDenied: If ``compartment`` is malformed, so that an empty list
                always means a real name holding nothing.
            CompartmentCorrupt: If a stored timestamp cannot be read. Nothing else is
                checked here: an altered label shows only on a read through the cipher.
        """
        async with self._transaction() as db:
            await self._require_well_formed(db, _Attempt(None, "pointers", compartment))
            cur = await db.execute(
                "SELECT record_id, compartment, label, created_at, created_by FROM records"
                " WHERE compartment=? ORDER BY seq DESC",
                (compartment,),
            )
            return [_pointer(row) for row in await cur.fetchall()]

    async def delete(self, actor: str, record_id: str) -> None:
        """Remove a record for real. Needs a write grant on its compartment.

        Spends any open ticket on the record, overwrites the freed space
        (``secure_delete``) and truncates the write-ahead log, so neither the label
        nor the ciphertext stays on disk. The audit trail keeps the record's id.

        Another connection reading the file can keep the log from being truncated.
        The record is gone and this still returns, but its bytes stay in the log
        until the next truncating checkpoint: a later ``delete`` (one that finds no
        such record included), the next ``write``, the next keeper opened on the file,
        or the last connection closing. An ordinary checkpoint does not remove them.
        The audit trail says the purge is pending, and a warning names the record.

        Raises:
            CompartmentDenied: Without a write grant, or for a malformed name.
            KeyError: If there is no such record.
        """
        attempt = _Attempt(actor, "delete", None, record_id)
        try:
            async with self._transaction() as db:
                await self._require_well_formed(db, attempt)
                cur = await db.execute(
                    "SELECT compartment FROM records WHERE record_id=?", (record_id,)
                )
                row = await cur.fetchone()
                if row is None:
                    await self._refuse(
                        db, attempt, "no such record", _UnknownRecord("no such record")
                    )
                attempt = replace(attempt, compartment=row["compartment"])
                await self._require(db, attempt, _WRITES, "write")
                await db.execute("DELETE FROM records WHERE record_id=?", (record_id,))
                await db.execute(
                    "UPDATE tickets SET spent_at=? WHERE record_id=? AND spent_at IS NULL",
                    (self._now().isoformat(), record_id),
                )
                await self._audit(db, attempt, allowed=True, reason="write grant")
        except _UnknownRecord:
            await self._truncate_wal()  # a caller retrying a delete wants the bytes gone
            raise
        if await self._truncate_wal():
            return
        logger.warning(
            "record {!r} deleted; purge pending: its bytes stay in the log until a"
            " truncating checkpoint",
            record_id,
        )
        try:
            async with self._transaction() as db:
                await self._audit(
                    db, attempt, allowed=True, reason="deleted; purge pending: log is in use"
                )
        except (sqlite3.Error, RuntimeError) as e:  # committed: the delete itself succeeded
            logger.warning(
                "record {!r}: could not audit the pending purge: {}", record_id, type(e).__name__
            )

    # Release

    async def prepare_release(
        self, requester: str, compartment: str, record_id: str, *, owner_turn_id: str
    ) -> ReleaseTicket:
        """Prepare a release to the owner. No value is touched here.

        The keeper only stores ``owner_turn_id`` and asks ``is_owner_turn`` about it.
        It does not check freshness: refusing anything but the turn in progress is
        the callback's job, and the caller must take the id from the triggering
        message, never from a model.

        Args:
            requester: The assistant asking. Needs a read grant.
            compartment: The record's compartment.
            record_id: The record.
            owner_turn_id: The turn that asked; ``is_owner_turn`` must accept it.
                A refusal's audit reason names it if it fits the identifier grammar.

        Raises:
            CompartmentDenied: Without a read grant, for a malformed name, or if
                this is not an owner turn.
            KeyError: If the record is not in this compartment.
        """
        attempt = _Attempt(requester, "prepare_release", compartment, record_id)
        turn = f" (turn {owner_turn_id})" if is_valid_identifier(owner_turn_id) else ""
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
            await self._require_well_formed(db, attempt)
            await self._require(db, attempt, _READS, "read", note=turn)
            if not is_owner:
                error = CompartmentDenied("a release needs the owner's current turn")
                await self._refuse(db, attempt, f"not an owner turn{turn}", error)
            if await self._record_row(db, compartment, record_id) is None:
                missing = _UnknownRecord("no such record")
                await self._refuse(db, attempt, f"no such record{turn}", missing)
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
            await self._audit(db, attempt, allowed=True, reason=f"read grant and owner turn{turn}")
        return ticket

    async def refuse_release(self, requester: str, compartment: str, record_id: str) -> None:
        """Audit a release refused before :meth:`prepare_release`: no owner message at all.

        Records the attempt and does nothing else: no ticket, no grant check, no
        error. A malformed or unknown name is blanked as in any other refusal, and the
        reason is the keeper's own, so nothing a model typed reaches the audit or logs.
        """
        attempt = _Attempt(requester, "prepare_release", compartment, record_id)
        async with self._transaction() as db:
            safe = await self._known_only(db, _well_formed_only(attempt))
            await self._audit(db, safe, allowed=False, reason="no owner message")

    async def redeem(self, ticket_id: str, *, confirmed_by: str) -> Record:
        """Release a record. The caller must send it to the screen, never to a model.

        The ticket id is a bearer credential and ``confirmed_by`` is taken on trust:
        the keeper verifies neither who holds the id nor who confirmed. The
        application must verify the owner first, and call this only from its own
        verified channel. Never expose this as a model tool.

        A release spends the ticket in the same transaction as its audit event, so a
        crash after the commit loses that one release. A refusal for a blank
        confirmation or a corrupt record leaves the ticket usable until it expires.
        ``revoke``, a grant without read access and ``delete`` also spend tickets.

        Args:
            ticket_id: From :meth:`prepare_release`.
            confirmed_by: Who confirmed, as the channel verified it.

        Raises:
            TicketInvalid: If the ticket is unknown, spent or expired, the
                confirmation is blank, or the requester's grant is gone.
            CompartmentCorrupt: If the record or ticket cannot be read intact.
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
            expires_at = _parse_time(ticket["expires_at"])
            if expires_at is None:
                error = CompartmentCorrupt(
                    f"the release ticket for record {record_id!r} has a bad timestamp"
                )
                await self._refuse(db, attempt, "corrupt ticket", error, issued=True)
            problem = await self._ticket_problem(
                db, ticket, expired=now >= expires_at, confirmed=confirmed
            )
            row = None if problem else await self._record_row(db, compartment, record_id)
            if row is None:
                reason = problem or "record is gone"
                error = TicketInvalid(f"release ticket refused: {reason}")
                await self._refuse(db, attempt, reason, error, issued=True)
            record = await self._open(db, attempt, row)
            await db.execute(
                "UPDATE tickets SET spent_at=? WHERE ticket_hash=?",
                (now.isoformat(), ticket_hash),
            )
            await self._audit(
                db, attempt, allowed=True, reason=f"confirmed; asked by {ticket['requester']!r}"
            )
        return record

    # Checks

    async def leak_check(self, assistant: str, text: str, *, match_keys: bool = True) -> list[str]:
        """Labels whose stored strings appear in ``text``.

        Looks only in compartments ``assistant`` can read, at string values and
        dict keys of six characters or more. Both sides are compared in NFKC form,
        casefolded, with runs of whitespace collapsed. Each stored string must
        appear whole: a fragment of a longer value passes, as do paraphrases and
        numbers. A short common value also hits inside a longer word, so ``active``
        refuses ``inactive``. A hit is audited against its record. A corrupt record
        raises rather than passing the text.

        Args:
            assistant: Whose compartments to look in.
            text: The text to check.
            match_keys: Whether a record's dict keys count as stored strings. Leave
                this on for anything crossing to someone else. Off suits a text full
                of structural words, where a record's ``status`` key would refuse
                every ``status`` field; a key alone then goes unmatched.

        Raises:
            CompartmentDenied: If ``assistant`` is malformed, so that an empty list
                always means a real name with nothing found.
            CompartmentCorrupt: If a record cannot be decrypted.
        """
        normalized = _normalized(text)
        labels: set[str] = set()
        async with self._transaction() as db:
            await self._require_well_formed(db, _Attempt(assistant, "leak_check", None))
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
                if any(s in normalized for s in _matchable_strings(record.value, keys=match_keys)):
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
        async with self._lock:
            db = self._db
            if db is None:
                raise RuntimeError("Keeper is not open: use 'async with Keeper(...)'")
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
        self,
        db: aiosqlite.Connection,
        attempt: _Attempt,
        reason: str,
        error: Exception,
        *,
        issued: bool = False,
    ) -> NoReturn:
        """Audit the refusal, then raise ``error``.

        With ``issued``, the attempt's names come from the keeper's own rows rather
        than from a caller, so they are recorded even if the record has since gone.
        """
        safe = attempt if issued else await self._known_only(db, attempt)
        await self._audit(db, safe, allowed=False, reason=reason)
        raise error

    async def _known_only(self, db: aiosqlite.Connection, attempt: _Attempt) -> _Attempt:
        """``attempt`` without a compartment or record that does not exist.

        A well-formed name can still be a secret a model typed in the wrong place.
        Only names the keeper knows are worth recording. A record id given beside a
        compartment must be in that compartment; given alone, it must just exist.
        """
        compartment, record_id = attempt.compartment, attempt.record_id
        if record_id is not None:
            cur = await db.execute(
                "SELECT compartment FROM records WHERE record_id=?", (record_id,)
            )
            row = await cur.fetchone()
            if row is None or compartment not in (None, row["compartment"]):
                record_id = None
        if compartment is not None:
            cur = await db.execute(
                "SELECT 1 FROM grants WHERE compartment=?"
                " UNION ALL SELECT 1 FROM records WHERE compartment=? LIMIT 1",
                (compartment, compartment),
            )
            if await cur.fetchone() is None:
                compartment = None
        return replace(attempt, compartment=compartment, record_id=record_id)

    async def _require_well_formed(self, db: aiosqlite.Connection, attempt: _Attempt) -> None:
        safe = _well_formed_only(attempt)
        if safe != attempt:
            await self._refuse(db, safe, _MALFORMED, CompartmentDenied(_MALFORMED))

    async def _can(
        self,
        db: aiosqlite.Connection,
        assistant: str | None,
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
        self,
        db: aiosqlite.Connection,
        attempt: _Attempt,
        accesses: frozenset[str],
        kind: str,
        *,
        note: str = "",
    ) -> None:
        if not await self._can(db, attempt.actor, attempt.compartment, accesses):
            error = CompartmentDenied(f"{attempt.actor!r} has no {kind} grant for that compartment")
            await self._refuse(db, attempt, f"no {kind} grant{note}", error)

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
        value = _unseal(self._cipher_for, row)
        if value is None:
            record_id = row["record_id"]
            error = CompartmentCorrupt(
                f"record {record_id!r} in compartment {row['compartment']!r} cannot be"
                " decrypted (wrong key or corrupted data)"
            )
            await self._refuse(db, replace(attempt, record_id=record_id), "corrupt record", error)
        return Record(pointer=_pointer(row), value=value)

    async def _spend_tickets_of(
        self, db: aiosqlite.Connection, assistant: str, compartment: str
    ) -> None:
        await db.execute(
            "UPDATE tickets SET spent_at=?"
            " WHERE requester=? AND compartment=? AND spent_at IS NULL",
            (self._now().isoformat(), assistant, compartment),
        )

    async def _truncate_wal(self) -> bool:
        """Empty the write-ahead log, and note whether a purge is still pending.

        ``False`` if another connection kept it in use, or the keeper is closed.
        Waits only briefly, because this holds the keeper's lock.
        """
        async with self._lock:
            db = self._db
            if db is None:
                return False
            row = None
            try:
                await db.execute(f"PRAGMA busy_timeout = {int(_TRUNCATE_WAIT_S * 1000)}")
                cur = await db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                row = await cur.fetchone()
            except sqlite3.Error:
                pass
            finally:
                await db.execute(f"PRAGMA busy_timeout = {int(_BUSY_TIMEOUT_S * 1000)}")
            done = row is not None and row[0] == 0
            self._purge_pending = not done
            return done

    async def _owner_turn_holds(self, owner_turn_id: str) -> bool:
        try:
            return await self._is_owner_turn(owner_turn_id) is True
        except Exception as e:
            logger.warning("compartment owner-turn check failed: {}", type(e).__name__)
            return False

    async def _ticket_problem(
        self, db: aiosqlite.Connection, ticket: aiosqlite.Row, *, expired: bool, confirmed: bool
    ) -> str | None:
        if ticket["spent_at"] is not None:
            return "ticket spent"
        if expired:
            return "expired"
        if not confirmed:
            return "no confirmation"
        if not await self._can(db, ticket["requester"], ticket["compartment"], _READS):
            return "read grant gone"
        return None
