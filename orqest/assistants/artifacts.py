"""Artifact lifecycle over views: show, update, pin, dismiss and expire generated screens.

An artifact is an ordinary view named ``art-<artifact_id>`` plus a row of
lifecycle metadata in the assistants database. The row is written in the same
transaction as the wake that showed it, so a failed wake shows nothing. The view
keeps rendering after the artifact is dismissed or expired; only its status
changes.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Literal

import aiosqlite
from pydantic import BaseModel, Field

from orqest.assistants._db import from_iso, to_iso
from orqest.assistants.views import ViewStore
from orqest.sandbox._identifiers import check_identifier
from orqest.ui.view import ViewNode, ViewSpec

ARTIFACT_VIEW_PREFIX = "art-"
"""Views with this prefix belong to artifacts; ``publish_view`` refuses the names."""

MAX_ARTIFACT_ID_CHARS = 64 - len(ARTIFACT_VIEW_PREFIX)
"""Longest id: the view name ``art-<id>`` must itself be a valid identifier."""

MAX_TEXT_CHARS = 500
MAX_LIST_ITEMS = 20
MAX_ITEM_CHARS = 200
MAX_EXPIRY_S = 10 * 365 * 24 * 3600

type ArtifactStatus = Literal["active", "pinned", "dismissed", "expired"]


class UnknownArtifact(LookupError):
    """No artifact has this id."""


class ArtifactConflict(ValueError):
    """An artifact id belongs to another assistant, or collides with one of its views."""


class ArtifactMeta(BaseModel):
    """Lifecycle metadata of one artifact (its screen is the view ``view_name``)."""

    artifact_id: str
    address: str
    view_name: str
    intent: str
    title: str
    version: int
    source_refs: list[str] = Field(default_factory=list)
    allowed_actions: list[str] = Field(default_factory=list)
    approval_requirements: list[str] = Field(default_factory=list)
    a11y_label: str
    freshness: datetime | None = None
    expires_at: datetime | None = None
    status: ArtifactStatus
    search_text: str
    created_at: datetime
    updated_at: datetime


class ArtifactShow(BaseModel):
    """One buffered ``show_artifact``: what a wake wants on the screen."""

    artifact_id: str
    intent: str
    title: str
    a11y_label: str
    root: ViewNode
    allowed_actions: list[str] = Field(default_factory=list)
    approval_requirements: list[str] = Field(default_factory=list)
    source_refs: list[str] = Field(default_factory=list)
    freshness: datetime
    expires_at: datetime | None = None


class ArtifactChange(BaseModel):
    """A committed change, for the event emitted after the commit."""

    event_type: str
    meta: ArtifactMeta
    spec: ViewSpec | None = None


def view_name_for(artifact_id: str) -> str:
    """The view that holds ``artifact_id``'s tree."""
    return f"{ARTIFACT_VIEW_PREFIX}{artifact_id}"


def check_artifact_id(artifact_id: str) -> None:
    """Raise ``ValueError`` unless ``artifact_id`` is a valid identifier short enough to name a view."""
    check_identifier(artifact_id, kind="artifact id")
    if len(artifact_id) > MAX_ARTIFACT_ID_CHARS:
        raise ValueError(f"artifact id is longer than {MAX_ARTIFACT_ID_CHARS} characters")


def _text(value: Any, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{what} must be a non-empty string")
    if len(value) > MAX_TEXT_CHARS:
        raise ValueError(f"{what} is longer than {MAX_TEXT_CHARS} characters")
    return value


def _strings(values: Any, what: str) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, list | tuple) or len(values) > MAX_LIST_ITEMS:
        raise ValueError(f"{what} must be a list of at most {MAX_LIST_ITEMS} strings")
    for item in values:
        if not isinstance(item, str) or not item or len(item) > MAX_ITEM_CHARS:
            raise ValueError(
                f"{what} items must be non-empty strings of at most {MAX_ITEM_CHARS} characters"
            )
    return list(dict.fromkeys(values))


def checked_fields(
    *,
    artifact_id: str,
    intent: str,
    title: str,
    a11y_label: str,
    allowed_actions: Any,
    source_refs: Any,
    approval_requirements: Any,
) -> dict[str, Any]:
    """Validate the descriptive fields of a ``show_artifact``; return them normalised.

    Raises:
        ValueError: If any field is malformed.
    """
    check_artifact_id(artifact_id)
    return {
        "artifact_id": artifact_id,
        "intent": _text(intent, "intent"),
        "title": _text(title, "title"),
        "a11y_label": _text(a11y_label, "a11y_label"),
        "allowed_actions": _strings(allowed_actions, "allowed_actions"),
        "source_refs": _strings(source_refs, "source_refs"),
        "approval_requirements": _strings(approval_requirements, "approval_requirements"),
    }


def leak_text(spec: ViewSpec, shown: dict[str, Any]) -> list[Any]:
    """The words a ``show_artifact`` puts on the owner's screen besides its tree."""
    return [
        shown["title"],
        shown["intent"],
        shown["a11y_label"],
        shown["source_refs"],
        shown["allowed_actions"],
    ]


_COLUMNS = (
    "artifact_id, address, view_name, intent, title, version, source_refs_json,"
    " allowed_actions_json, approval_requirements_json, a11y_label, freshness,"
    " expires_at, status, search_text, created_at, updated_at"
)


def _meta(row: aiosqlite.Row) -> ArtifactMeta:
    return ArtifactMeta(
        artifact_id=row["artifact_id"],
        address=row["address"],
        view_name=row["view_name"],
        intent=row["intent"],
        title=row["title"],
        version=row["version"],
        source_refs=json.loads(row["source_refs_json"]),
        allowed_actions=json.loads(row["allowed_actions_json"]),
        approval_requirements=json.loads(row["approval_requirements_json"]),
        a11y_label=row["a11y_label"],
        freshness=from_iso(row["freshness"]) if row["freshness"] else None,
        expires_at=from_iso(row["expires_at"]) if row["expires_at"] else None,
        status=row["status"],
        search_text=row["search_text"],
        created_at=from_iso(row["created_at"]),
        updated_at=from_iso(row["updated_at"]),
    )


def _like(term: str) -> str:
    return "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


class ArtifactStore:
    """Artifact rows over the ``artifacts`` table.

    No method commits; callers wrap calls in :func:`orqest.assistants._db.transaction`.

    Args:
        db: Connection from :func:`orqest.assistants._db.open_db`.
        views: Where the artifacts' trees live.
    """

    def __init__(self, db: aiosqlite.Connection, views: ViewStore) -> None:
        self._db = db
        self._views = views

    async def get(self, artifact_id: str) -> ArtifactMeta | None:
        """One artifact, or ``None``."""
        cur = await self._db.execute(
            f"SELECT {_COLUMNS} FROM artifacts WHERE artifact_id=?", (artifact_id,)
        )
        row = await cur.fetchone()
        return None if row is None else _meta(row)

    async def list(self, *, status: set[str] | None = None) -> list[ArtifactMeta]:
        """Artifacts newest-updated first, optionally only those with a status in ``status``."""
        sql, args = f"SELECT {_COLUMNS} FROM artifacts", []
        if status is not None:
            if not status:
                return []
            sql += f" WHERE status IN ({','.join('?' * len(status))})"
            args = sorted(status)
        cur = await self._db.execute(sql + " ORDER BY updated_at DESC, artifact_id", args)
        return [_meta(r) for r in await cur.fetchall()]

    async def search(self, query: str, *, limit: int = 20) -> list[ArtifactMeta]:
        """Artifacts whose title and intent contain every word of ``query`` (any status)."""
        terms = query.split()
        if not terms or limit <= 0:
            return []
        where = " AND ".join("search_text LIKE ? ESCAPE '\\'" for _ in terms)
        cur = await self._db.execute(
            f"SELECT {_COLUMNS} FROM artifacts WHERE {where}"
            " ORDER BY updated_at DESC, artifact_id LIMIT ?",
            [*(_like(t) for t in terms), limit],
        )
        return [_meta(r) for r in await cur.fetchall()]

    async def apply(
        self, address: str, ops: dict[str, ArtifactShow | None], now: datetime
    ) -> list[ArtifactChange]:
        """Commit a wake's buffered shows (``ArtifactShow``) and dismissals (``None``).

        Raises:
            ArtifactConflict: If an id belongs to another assistant, or names a view
                of ``address`` that is not an artifact's.
        """
        changes: list[ArtifactChange] = []
        for artifact_id, op in ops.items():
            row = await self.get(artifact_id)
            if row is not None and row.address != address:
                raise ArtifactConflict(f"artifact id {artifact_id!r} belongs to another assistant")
            if op is None:
                if row is not None and row.status in ("active", "pinned"):
                    await self._set_status(artifact_id, "dismissed", now)
                    changes.append(
                        ArtifactChange(
                            event_type="ui.artifact.dismiss",
                            meta=row.model_copy(update={"status": "dismissed", "updated_at": now}),
                        )
                    )
                continue
            name = view_name_for(artifact_id)
            if row is None and await self._views.get(address, name) is not None:
                raise ArtifactConflict(f"artifact id {artifact_id!r} collides with a view")
            version = 1 if row is None else row.version + 1
            status: ArtifactStatus = (
                "pinned" if row is not None and row.status == "pinned" else "active"
            )
            spec = ViewSpec(name=name, root=op.root, version=version)
            await self._views.put(address, spec)
            meta = ArtifactMeta(
                artifact_id=artifact_id,
                address=address,
                view_name=name,
                intent=op.intent,
                title=op.title,
                version=version,
                source_refs=op.source_refs,
                allowed_actions=op.allowed_actions,
                approval_requirements=op.approval_requirements,
                a11y_label=op.a11y_label,
                freshness=op.freshness,
                expires_at=op.expires_at,
                status=status,
                search_text=f"{op.title} {op.intent}",
                created_at=row.created_at if row is not None else now,
                updated_at=now,
            )
            await self._upsert(meta)
            fresh = row is None or row.status in ("dismissed", "expired")
            changes.append(
                ArtifactChange(
                    event_type="ui.artifact.show" if fresh else "ui.artifact.update",
                    meta=meta,
                    spec=spec,
                )
            )
        return changes

    async def set_pinned(
        self, artifact_id: str, pinned: bool, now: datetime
    ) -> tuple[ArtifactMeta, bool]:
        """Pin or unpin; returns the artifact and whether it changed.

        Raises:
            UnknownArtifact: If there is no such artifact.
            ValueError: If it is dismissed or expired.
        """
        row = await self.get(artifact_id)
        if row is None:
            raise UnknownArtifact(artifact_id)
        if row.status in ("dismissed", "expired"):
            raise ValueError(f"artifact {artifact_id!r} is {row.status}; it can't be pinned")
        target: ArtifactStatus = "pinned" if pinned else "active"
        if row.status == target:
            return row, False
        await self._set_status(artifact_id, target, now)
        return row.model_copy(update={"status": target, "updated_at": now}), True

    async def expire_due(self, now: datetime) -> list[ArtifactMeta]:
        """Mark active artifacts whose time has come ``expired``; return them (once each)."""
        cur = await self._db.execute(
            f"SELECT {_COLUMNS} FROM artifacts"
            " WHERE status='active' AND expires_at IS NOT NULL AND expires_at<=?"
            " ORDER BY expires_at, artifact_id",
            (to_iso(now),),
        )
        rows = [_meta(r) for r in await cur.fetchall()]
        for row in rows:
            await self._set_status(row.artifact_id, "expired", now)
        return [r.model_copy(update={"status": "expired", "updated_at": now}) for r in rows]

    async def _set_status(self, artifact_id: str, status: ArtifactStatus, now: datetime) -> None:
        await self._db.execute(
            "UPDATE artifacts SET status=?, updated_at=? WHERE artifact_id=?",
            (status, to_iso(now), artifact_id),
        )

    async def _upsert(self, m: ArtifactMeta) -> None:
        await self._db.execute(
            f"INSERT INTO artifacts ({_COLUMNS}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(artifact_id) DO UPDATE SET"
            " intent=excluded.intent, title=excluded.title, version=excluded.version,"
            " source_refs_json=excluded.source_refs_json,"
            " allowed_actions_json=excluded.allowed_actions_json,"
            " approval_requirements_json=excluded.approval_requirements_json,"
            " a11y_label=excluded.a11y_label, freshness=excluded.freshness,"
            " expires_at=excluded.expires_at, status=excluded.status,"
            " search_text=excluded.search_text, updated_at=excluded.updated_at",
            (
                m.artifact_id,
                m.address,
                m.view_name,
                m.intent,
                m.title,
                m.version,
                json.dumps(m.source_refs),
                json.dumps(m.allowed_actions),
                json.dumps(m.approval_requirements),
                m.a11y_label,
                to_iso(m.freshness) if m.freshness else None,
                to_iso(m.expires_at) if m.expires_at else None,
                m.status,
                m.search_text,
                to_iso(m.created_at),
                to_iso(m.updated_at),
            ),
        )
