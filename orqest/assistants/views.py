"""Persisted assistant views: the ``views`` table and its validation error."""

from datetime import UTC, datetime

import aiosqlite
from loguru import logger

from orqest.assistants._db import to_iso
from orqest.ui.view import ViewSpec

ARTIFACT_VIEW_PREFIX = "art-"
"""Views with this prefix belong to artifacts; ``publish_view`` refuses the names."""


class ViewValidationError(ValueError):
    """A published view has structural problems (unknown block type, invalid data).

    Attributes:
        problems: One line per problem, as reported by
            :func:`orqest.ui.view.validate_view`.

    Args:
        name: The view's name.
        problems: The problem lines (non-empty).
    """

    def __init__(self, name: str, problems: list[str]) -> None:
        self.problems = list(problems)
        super().__init__(f"view {name!r} is invalid: " + "; ".join(self.problems))


class ViewStore:
    """Named views per assistant over the ``views`` table.

    No method commits; callers wrap calls in :func:`orqest.assistants._db.transaction`.
    Rows that fail to decode are skipped and logged once per ``(address, name)``.

    Args:
        db: Connection from :func:`orqest.assistants._db.open_db`.
    """

    def __init__(self, db: aiosqlite.Connection) -> None:
        self._db = db
        self._reported_corrupt: set[tuple[str, str]] = set()

    async def put(self, address: str, spec: ViewSpec) -> None:
        """Insert or replace ``address``'s view named ``spec.name``."""
        await self._db.execute(
            "INSERT INTO views (address, name, spec_json, updated_at) VALUES (?,?,?,?)"
            " ON CONFLICT(address, name) DO UPDATE"
            " SET spec_json=excluded.spec_json, updated_at=excluded.updated_at",
            (address, spec.name, spec.model_dump_json(), to_iso(datetime.now(UTC))),
        )

    async def delete(self, address: str, name: str) -> None:
        """Remove ``address``'s view named ``name`` (a no-op if absent)."""
        await self._db.execute("DELETE FROM views WHERE address=? AND name=?", (address, name))

    async def get(self, address: str, name: str) -> ViewSpec | None:
        """Fetch one view, or ``None`` if absent or undecodable."""
        cur = await self._db.execute(
            "SELECT address, name, spec_json FROM views WHERE address=? AND name=?",
            (address, name),
        )
        row = await cur.fetchone()
        return None if row is None else self._decode_or_report(row)

    async def list(self, address: str) -> list[ViewSpec]:
        """All of ``address``'s decodable views, ordered by name."""
        cur = await self._db.execute(
            "SELECT address, name, spec_json FROM views WHERE address=? ORDER BY name",
            (address,),
        )
        views = [self._decode_or_report(r) for r in await cur.fetchall()]
        return [v for v in views if v is not None]

    async def snapshot(self, address: str, version: int) -> None:
        """Copy ``address``'s current views under ``version`` (replacing its rows).

        Artifact views (``art-*``) are not copied: artifacts have their own lifecycle,
        and a rollback must not undo or resurrect them.
        """
        await self._db.execute(
            "DELETE FROM view_versions WHERE address=? AND version=?", (address, version)
        )
        await self._db.execute(
            "INSERT INTO view_versions (address, version, name, spec_json)"
            " SELECT address, ?, name, spec_json FROM views"
            " WHERE address=? AND substr(name, 1, ?) != ?",
            (version, address, len(ARTIFACT_VIEW_PREFIX), ARTIFACT_VIEW_PREFIX),
        )

    async def restore(self, address: str, version: int) -> bool:
        """Replace ``address``'s current views with ``version``'s snapshot.

        Undecodable snapshot rows are dropped (logged once), so they are not restored.
        Returns ``False`` and changes nothing when no decodable row exists for ``version``.
        """
        cur = await self._db.execute(
            "SELECT address, name, spec_json FROM view_versions"
            " WHERE address=? AND version=? ORDER BY name",
            (address, version),
        )
        decoded = [self._decode_or_report(r) for r in await cur.fetchall()]
        specs = [v for v in decoded if v is not None]
        if not specs:
            return False
        await self._db.execute(
            "DELETE FROM views WHERE address=? AND substr(name, 1, ?) != ?",
            (address, len(ARTIFACT_VIEW_PREFIX), ARTIFACT_VIEW_PREFIX),
        )
        for spec in specs:
            if spec.name.startswith(ARTIFACT_VIEW_PREFIX):
                continue
            await self.put(address, spec)
        return True

    def _decode_or_report(self, row: aiosqlite.Row) -> ViewSpec | None:
        try:
            return ViewSpec.model_validate_json(row["spec_json"])
        except (ValueError, TypeError) as exc:  # bad JSON, failed pydantic validation
            key = (row["address"], row["name"])
            if key not in self._reported_corrupt:
                self._reported_corrupt.add(key)
                logger.error(
                    "view {n!r} of {a!r} could not be decoded; skipped: {e}",
                    n=key[1],
                    a=key[0],
                    e=exc,
                )
            return None
