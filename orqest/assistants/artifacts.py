"""Artifact lifecycle over views: show, update, pin, dismiss and expire generated screens.

An artifact is an ordinary view named ``art-<artifact_id>`` plus a row of
lifecycle metadata in the assistants database, keyed by ``(address, artifact_id)``
like views. The row is written in the same transaction as the wake that showed it,
so a failed wake shows nothing.

An artifact is live (its view is stored and emitted like any other) or frozen: when it
is dismissed or expires, or its assistant retires, its tree is resolved once and kept
as a snapshot and its view is removed. A frozen artifact costs a live assistant
nothing, and renders from its snapshot.
"""

from __future__ import annotations

import json
import unicodedata
from datetime import datetime, timedelta
from typing import Any, Literal

import aiosqlite
from loguru import logger
from pydantic import BaseModel, Field, ValidationError

from orqest.assistants._db import from_iso, to_iso
from orqest.assistants.views import ARTIFACT_VIEW_PREFIX, ViewStore
from orqest.sandbox._identifiers import check_identifier
from orqest.ui.registry import ComponentRegistry
from orqest.ui.view import ResolvedView, ViewNode, ViewSpec, resolve_view

MAX_ARTIFACT_ID_CHARS = 64 - len(ARTIFACT_VIEW_PREFIX)
"""Longest id: the view name ``art-<id>`` must itself be a valid identifier."""

MAX_PROMPT_ARTIFACTS = 20
MAX_TEXT_CHARS = 500
MAX_LIST_ITEMS = 20
MAX_ITEM_CHARS = 200
MAX_EXPIRY_S = 10 * 365 * 24 * 3600

type ArtifactStatus = Literal["active", "pinned", "dismissed", "expired"]


class UnknownArtifact(LookupError):
    """No artifact has this id."""


class ArtifactViewCollision(ValueError):
    """An artifact id names a view of the assistant that is not an artifact's."""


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
    frozen: bool = False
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
    expires_in_s: float | None = None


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


def _encodes(value: str) -> bool:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _text(value: Any, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{what} must be a non-empty string")
    if not _encodes(value):
        raise ValueError(f"{what} is not valid text")
    if len(value) > MAX_TEXT_CHARS:
        raise ValueError(f"{what} is longer than {MAX_TEXT_CHARS} characters")
    return value


def _strings(values: Any, what: str) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, list | tuple) or len(values) > MAX_LIST_ITEMS:
        raise ValueError(f"{what} must be a list of at most {MAX_LIST_ITEMS} strings")
    for item in values:
        if (
            not isinstance(item, str)
            or not item
            or len(item) > MAX_ITEM_CHARS
            or not _encodes(item)
        ):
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


def leak_text(shown: dict[str, Any]) -> list[Any]:
    """The words a ``show_artifact`` puts on the owner's screen besides its tree."""
    return [
        shown["title"],
        shown["intent"],
        shown["a11y_label"],
        shown["source_refs"],
        shown["allowed_actions"],
    ]


MAX_SEARCH_TERMS = 20
MAX_SEARCH_CHARS = 1000
MAX_SEARCH_LIMIT = 100

_COLUMNS = (
    "artifact_id, address, view_name, intent, title, version, source_refs_json,"
    " allowed_actions_json, approval_requirements_json, a11y_label, freshness,"
    " expires_at, status, search_text, created_at, updated_at"
)
_SELECT = f"SELECT {_COLUMNS}, snapshot IS NOT NULL AS frozen FROM artifacts"


def normalized(text: str) -> str:
    """``text`` as stored and searched: NFKC then case-folded (SQLite ``LIKE`` folds only ASCII)."""
    return unicodedata.normalize("NFKC", text).casefold()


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
        frozen=bool(row["frozen"]),
        search_text=row["search_text"],
        created_at=from_iso(row["created_at"]),
        updated_at=from_iso(row["updated_at"]),
    )


def _like(term: str) -> str:
    return "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


class ArtifactStore:
    """Artifact rows over the ``artifacts`` table.

    No method commits; callers wrap calls in :func:`orqest.assistants._db.transaction`.
    A row that fails to decode is skipped and logged once.

    Args:
        db: Connection from :func:`orqest.assistants._db.open_db`.
        views: Where live artifacts' trees live.
        registry: Components a frozen tree is resolved against.
    """

    def __init__(
        self, db: aiosqlite.Connection, views: ViewStore, registry: ComponentRegistry
    ) -> None:
        self._db = db
        self._views = views
        self._registry = registry
        self._reported_corrupt: set[tuple[str, str]] = set()

    def _decode(self, row: aiosqlite.Row) -> ArtifactMeta | None:
        try:
            return _meta(row)
        except (ValueError, TypeError, KeyError, ValidationError) as exc:
            key = (row["address"], row["artifact_id"])
            if key not in self._reported_corrupt:
                self._reported_corrupt.add(key)
                logger.error(
                    "artifact {i!r} of {a!r} could not be decoded; skipped: {e}",
                    i=key[1],
                    a=key[0],
                    e=type(exc).__name__,
                )
            return None

    async def _fetch(self, sql: str, args: Any = ()) -> list[ArtifactMeta]:
        cur = await self._db.execute(sql, args)
        metas = [self._decode(r) for r in await cur.fetchall()]
        return [m for m in metas if m is not None]

    async def get(self, address: str, artifact_id: str) -> ArtifactMeta | None:
        """One artifact, or ``None``."""
        found = await self._fetch(
            _SELECT + " WHERE address=? AND artifact_id=?", (address, artifact_id)
        )
        return found[0] if found else None

    async def snapshot(self, address: str, artifact_id: str) -> ResolvedView | None:
        """A frozen artifact's resolved tree, or ``None`` (live, unknown or undecodable)."""
        cur = await self._db.execute(
            "SELECT snapshot FROM artifacts WHERE address=? AND artifact_id=?",
            (address, artifact_id),
        )
        row = await cur.fetchone()
        if row is None or row["snapshot"] is None:
            return None
        try:
            return ResolvedView.model_validate_json(row["snapshot"])
        except ValueError:
            logger.error(
                "snapshot of artifact {i!r} of {a!r} is undecodable", i=artifact_id, a=address
            )
            return None

    async def list(
        self,
        *,
        status: set[str] | None = None,
        address: str | None = None,
        limit: int | None = None,
    ) -> list[ArtifactMeta]:
        """Artifacts newest-updated first, optionally filtered by status set and address."""
        where, args = [], []
        if status is not None:
            if not status:
                return []
            where.append(f"status IN ({','.join('?' * len(status))})")
            args += sorted(status)
        if address is not None:
            where.append("address=?")
            args.append(address)
        sql = _SELECT + (" WHERE " + " AND ".join(where) if where else "")
        sql += " ORDER BY updated_at DESC, address, artifact_id"
        if limit is not None:
            sql += " LIMIT ?"
            args.append(limit)
        return await self._fetch(sql, args)

    async def search(self, query: str, *, limit: int = 20) -> list[ArtifactMeta]:
        """Artifacts whose title and intent contain every word of ``query`` (any status).

        Words are matched after NFKC and case folding; only the first
        :data:`MAX_SEARCH_TERMS` words of the first :data:`MAX_SEARCH_CHARS` characters
        count, and ``limit`` is clamped to 1..:data:`MAX_SEARCH_LIMIT`.
        """
        if not _encodes(query):
            return []
        terms = normalized(query[:MAX_SEARCH_CHARS]).split()[:MAX_SEARCH_TERMS]
        if not terms:
            return []
        limit = max(1, min(limit, MAX_SEARCH_LIMIT))
        where = " AND ".join("search_text LIKE ? ESCAPE '\\'" for _ in terms)
        return await self._fetch(
            _SELECT + f" WHERE {where} ORDER BY updated_at DESC, address, artifact_id LIMIT ?",
            [*(_like(t) for t in terms), limit],
        )

    async def apply(
        self,
        address: str,
        ops: dict[str, ArtifactShow | None],
        now: datetime,
        context: dict[str, Any],
    ) -> list[ArtifactChange]:
        """Commit a wake's buffered shows (``ArtifactShow``) and dismissals (``None``).

        A dismissal freezes the artifact against ``context`` and does nothing to a
        pinned or already frozen one. A show of a pinned frozen one is ignored, because
        the owner kept what they saw. Any other show makes the artifact live and active
        again (a pinned one stays pinned); its deadline is ``expires_in_s`` from ``now``,
        or the one it has if it is live and the show gives none.

        Raises:
            ArtifactViewCollision: If an id with no row names a view of ``address``.
        """
        changes: list[ArtifactChange] = []
        for artifact_id, op in ops.items():
            row = await self.get(address, artifact_id)
            if op is None:
                if row is not None and row.status == "active":
                    await self.freeze(row, "dismissed", now, context)
                    changes.append(
                        ArtifactChange(
                            event_type="ui.artifact.dismiss",
                            meta=row.model_copy(
                                update={"status": "dismissed", "frozen": True, "updated_at": now}
                            ),
                        )
                    )
                continue
            if row is not None and row.status == "pinned" and row.frozen:
                logger.info(
                    "show of kept artifact {i!r} of {a!r} ignored: the owner pinned what they saw",
                    i=artifact_id,
                    a=address,
                )
                continue
            name = view_name_for(artifact_id)
            if row is None and await self._views.get(address, name) is not None:
                raise ArtifactViewCollision(f"artifact id {artifact_id!r} names an existing view")
            version = 1 if row is None else row.version + 1
            status: ArtifactStatus = (
                "pinned" if row is not None and row.status == "pinned" else "active"
            )
            if op.expires_in_s is not None:
                expires_at = now + timedelta(seconds=op.expires_in_s)
            else:
                live = row is not None and not row.frozen and row.status in ("active", "pinned")
                expires_at = row.expires_at if live and row is not None else None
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
                expires_at=expires_at,
                status=status,
                search_text=normalized(f"{op.title} {op.intent}"),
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

    async def freeze(
        self, row: ArtifactMeta, status: ArtifactStatus, now: datetime, context: dict[str, Any]
    ) -> None:
        """Resolve ``row``'s tree against ``context``, keep it as the snapshot and remove the view.

        Sets ``status``. Does nothing to the snapshot of an already frozen artifact. A view
        that is missing or can't be decoded freezes as an empty layout: never a fallback
        view, which would copy the raw state into the snapshot.
        """
        if not row.frozen:
            spec = await self._views.get(row.address, row.view_name)
            if spec is None:
                empty = ViewNode(id="root", component_type="layout")
                spec = ViewSpec(name=row.view_name, root=empty)
            resolved = resolve_view(spec, self._registry, context)
            await self._db.execute(
                "UPDATE artifacts SET snapshot=? WHERE address=? AND artifact_id=?",
                (resolved.model_dump_json(), row.address, row.artifact_id),
            )
            await self._views.delete(row.address, row.view_name)
        await self._set_status(row.address, row.artifact_id, status, now)

    async def freeze_all(
        self, address: str, now: datetime, context: dict[str, Any]
    ) -> list[ArtifactChange]:
        """Freeze every live artifact of ``address`` (a retiring assistant's).

        An active one is dismissed; a pinned one stays pinned. Returns the dismissals.
        """
        changes = []
        for row in await self.list(address=address, status={"active", "pinned"}):
            if row.frozen:
                continue
            target: ArtifactStatus = "pinned" if row.status == "pinned" else "dismissed"
            await self.freeze(row, target, now, context)
            if target == "dismissed":
                meta = row.model_copy(
                    update={"status": "dismissed", "frozen": True, "updated_at": now}
                )
                changes.append(ArtifactChange(event_type="ui.artifact.dismiss", meta=meta))
        return changes

    async def set_pinned(
        self, address: str, artifact_id: str, pinned: bool, now: datetime
    ) -> tuple[ArtifactMeta, bool]:
        """Pin or unpin; returns the artifact and whether it changed.

        Any artifact can be pinned, a frozen one keeping its snapshot. Unpinning one that
        isn't pinned does nothing. Unpinning a pinned one returns a frozen one to
        ``dismissed`` and a live one to ``active``, where its old deadline applies again.

        Raises:
            UnknownArtifact: If there is no such artifact.
        """
        row = await self.get(address, artifact_id)
        if row is None:
            raise UnknownArtifact(artifact_id)
        if pinned:
            target: ArtifactStatus = "pinned"
        elif row.status == "pinned":
            target = "dismissed" if row.frozen else "active"
        else:
            return row, False
        if row.status == target:
            return row, False
        await self._set_status(address, artifact_id, target, now)
        return row.model_copy(update={"status": target, "updated_at": now}), True

    async def due(self, now: datetime) -> list[ArtifactMeta]:
        """Active artifacts whose deadline has come, oldest deadline first."""
        return await self._fetch(
            _SELECT + " WHERE status='active' AND expires_at IS NOT NULL AND expires_at<=?"
            " ORDER BY expires_at, address, artifact_id",
            (to_iso(now),),
        )

    async def expire(
        self, address: str, artifact_id: str, now: datetime, context: dict[str, Any]
    ) -> ArtifactMeta | None:
        """Freeze and expire one artifact if it is still due; ``None`` if not (so once only)."""
        row = await self.get(address, artifact_id)
        if row is None or row.status != "active" or row.expires_at is None or row.expires_at > now:
            return None
        await self.freeze(row, "expired", now, context)
        return row.model_copy(update={"status": "expired", "frozen": True, "updated_at": now})

    async def delete(self, address: str, artifact_id: str) -> None:
        """Remove the row, its snapshot and its view."""
        await self._db.execute(
            "DELETE FROM artifacts WHERE address=? AND artifact_id=?", (address, artifact_id)
        )
        await self._views.delete(address, view_name_for(artifact_id))

    async def _set_status(
        self, address: str, artifact_id: str, status: ArtifactStatus, now: datetime
    ) -> None:
        await self._db.execute(
            "UPDATE artifacts SET status=?, updated_at=? WHERE address=? AND artifact_id=?",
            (status, to_iso(now), address, artifact_id),
        )

    async def _upsert(self, m: ArtifactMeta) -> None:
        await self._db.execute(
            f"INSERT INTO artifacts ({_COLUMNS}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(address, artifact_id) DO UPDATE SET"
            " intent=excluded.intent, title=excluded.title, version=excluded.version,"
            " source_refs_json=excluded.source_refs_json,"
            " allowed_actions_json=excluded.allowed_actions_json,"
            " approval_requirements_json=excluded.approval_requirements_json,"
            " a11y_label=excluded.a11y_label, freshness=excluded.freshness,"
            " expires_at=excluded.expires_at, status=excluded.status,"
            " search_text=excluded.search_text, updated_at=excluded.updated_at,"
            " snapshot=NULL",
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
