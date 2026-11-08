"""SQLite-backed storage for assistant records, state and spec versions."""

import json
import sqlite3
from datetime import UTC, datetime
from typing import Any, Literal

import aiosqlite
from loguru import logger
from pydantic import BaseModel

from orqest.assistants._db import to_iso
from orqest.assistants.spec import AssistantSpec

type AssistantStatus = Literal["active", "paused", "retired"]


class AssistantRecord(BaseModel):
    """A stored assistant.

    Attributes:
        address: Unique assistant address.
        kind: ``"llm"`` (spec-driven) or ``"code"`` (registered handler).
        status: Lifecycle status.
        version: Current spec version.
        spec: The spec for llm assistants; ``None`` for code assistants.
        state: Current persistent state.
        state_schema: JSON Schema for ``state`` (mirrors ``spec.state_schema``
            for llm assistants); ``None`` means any dict is accepted.
    """

    address: str
    kind: Literal["llm", "code"]
    status: AssistantStatus
    version: int
    spec: AssistantSpec | None = None
    state: dict[str, Any]
    state_schema: dict[str, Any] | None = None

    def with_spec(self, spec: AssistantSpec, state: dict[str, Any]) -> "AssistantRecord":
        """This record as stored after ``spec`` and ``state`` replaced its own."""
        fields = {"version": spec.version, "spec": spec, "state_schema": spec.state_schema}
        return self.model_copy(update={**fields, "state": state})


def _dump_spec(spec: AssistantSpec | None) -> str | None:
    return None if spec is None else spec.model_dump_json()


def _load_spec(raw: str | None) -> AssistantSpec | None:
    return None if raw is None else AssistantSpec.model_validate_json(raw)


def _now() -> str:
    return to_iso(datetime.now(UTC))


def _row_to_record(r: aiosqlite.Row) -> AssistantRecord:
    schema = r["state_schema_json"]
    return AssistantRecord(
        address=r["address"],
        kind=r["kind"],
        status=r["status"],
        version=r["version"],
        spec=_load_spec(r["spec_json"]),
        state=json.loads(r["state_json"]),
        state_schema=None if schema is None else json.loads(schema),
    )


class AssistantStore:
    """Records, state and versions over the ``assistants`` tables.

    No method commits; callers wrap calls in :func:`orqest.assistants._db.transaction`.

    Args:
        db: Connection from :func:`orqest.assistants._db.open_db`.
    """

    def __init__(self, db: aiosqlite.Connection) -> None:
        self._db = db
        self._reported_corrupt: set[str] = set()

    async def insert(self, record: AssistantRecord) -> None:
        """Insert a record.

        Raises:
            ValueError: If the address already exists.
        """
        now = _now()
        try:
            await self._db.execute(
                "INSERT INTO assistants (address, kind, status, version, spec_json,"
                " state_schema_json, state_json, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    record.address,
                    record.kind,
                    record.status,
                    record.version,
                    _dump_spec(record.spec),
                    None if record.state_schema is None else json.dumps(record.state_schema),
                    json.dumps(record.state),
                    now,
                    now,
                ),
            )
        except sqlite3.IntegrityError as e:
            raise ValueError(f"assistant {record.address!r} already exists") from e

    async def get(self, address: str) -> AssistantRecord | None:
        """Fetch one record by address."""
        cur = await self._db.execute("SELECT * FROM assistants WHERE address=?", (address,))
        row = await cur.fetchone()
        return _row_to_record(row) if row else None

    async def get_decodable(self, address: str) -> AssistantRecord | None:
        """Like :meth:`get`, but an undecodable record is logged once and read as ``None``.

        For the runtime's per-tick reads: one corrupt row must not stop every tick.
        """
        cur = await self._db.execute("SELECT * FROM assistants WHERE address=?", (address,))
        row = await cur.fetchone()
        return None if row is None else self._decode_or_report(row)

    async def get_status(self, address: str) -> AssistantStatus | None:
        """An assistant's status without decoding its record, or ``None`` if absent."""
        cur = await self._db.execute("SELECT status FROM assistants WHERE address=?", (address,))
        row = await cur.fetchone()
        return None if row is None else row["status"]

    async def list(self, *, status: AssistantStatus | None = None) -> list[AssistantRecord]:
        """List records ordered by address, optionally filtered by status.

        Records that fail to decode are skipped (logged once per address).
        """
        if status is None:
            cur = await self._db.execute("SELECT * FROM assistants ORDER BY address")
        else:
            cur = await self._db.execute(
                "SELECT * FROM assistants WHERE status=? ORDER BY address", (status,)
            )
        records = [self._decode_or_report(r) for r in await cur.fetchall()]
        return [r for r in records if r is not None]

    def _decode_or_report(self, row: aiosqlite.Row) -> AssistantRecord | None:
        try:
            return _row_to_record(row)
        except (ValueError, TypeError) as exc:  # bad JSON, failed pydantic validation
            address = row["address"]
            if address not in self._reported_corrupt:
                self._reported_corrupt.add(address)
                logger.error(
                    "assistant record {a!r} could not be decoded; skipped: {e}", a=address, e=exc
                )
            return None

    async def _update(self, address: str, assignments: str, args: tuple[Any, ...]) -> None:
        cur = await self._db.execute(
            f"UPDATE assistants SET {assignments}, updated_at=? WHERE address=?",
            (*args, _now(), address),
        )
        if cur.rowcount == 0:
            raise KeyError(address)

    async def set_state(self, address: str, state: dict[str, Any]) -> None:
        """Replace an assistant's state."""
        await self._update(address, "state_json=?", (json.dumps(state),))

    async def set_status(self, address: str, status: AssistantStatus) -> None:
        """Set an assistant's lifecycle status."""
        await self._update(address, "status=?", (status,))

    async def replace_spec(self, address: str, spec: AssistantSpec, state: dict[str, Any]) -> None:
        """Swap in a new spec and state; ``version`` becomes ``spec.version``."""
        await self._update(
            address,
            "spec_json=?, state_schema_json=?, state_json=?, version=?",
            (
                spec.model_dump_json(),
                json.dumps(spec.state_schema),
                json.dumps(state),
                spec.version,
            ),
        )

    async def save_version(
        self, address: str, version: int, spec: AssistantSpec | None, state: dict[str, Any]
    ) -> None:
        """Snapshot a spec and state under ``(address, version)``; history is append-only.

        Raises:
            ValueError: If that version is already saved.
        """
        try:
            await self._db.execute(
                "INSERT INTO assistant_versions"
                " (address, version, spec_json, state_json, created_at) VALUES (?,?,?,?,?)",
                (address, version, _dump_spec(spec), json.dumps(state), _now()),
            )
        except sqlite3.IntegrityError as e:
            raise ValueError(f"{address!r} version {version} already saved") from e

    async def get_version(
        self, address: str, version: int
    ) -> tuple[AssistantSpec | None, dict[str, Any]] | None:
        """Fetch a saved snapshot, or ``None`` if absent."""
        cur = await self._db.execute(
            "SELECT spec_json, state_json FROM assistant_versions WHERE address=? AND version=?",
            (address, version),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        return _load_spec(row["spec_json"]), json.loads(row["state_json"])
