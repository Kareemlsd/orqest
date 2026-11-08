"""SQLite-backed local memory store.

Uses aiosqlite for async access. Creates the table lazily on first use.
Full-text search via FTS5 when available, with LIKE fallback.

Recall dispatches to a :class:`RetrievalStrategy` keyed by
``filters.memory_type`` — semantic / episodic / procedural — so each
cognitive memory kind has its own retrieval algorithm without giant
if/else branches in the store.

Memory operations are best-effort: errors are logged, never raised to the caller.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite
from loguru import logger

from orqest._sqlite import truncate_wal
from orqest.memory.config import MemoryConfig, PerKindConfig
from orqest.memory.store import MemoryEntry, MemoryFilter, ProvenanceConflict
from orqest.memory.strategies import (
    EmbedderT,
    RetrievalStrategy,
    default_strategy_table,
    embed_text,
)

_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    content TEXT NOT NULL,
    structured_content TEXT,
    memory_type TEXT NOT NULL DEFAULT 'semantic',
    source_agent TEXT NOT NULL DEFAULT 'unknown',
    confidence REAL NOT NULL DEFAULT 1.0,
    embedding TEXT,
    metadata TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    last_accessed TEXT NOT NULL,
    access_count INTEGER NOT NULL DEFAULT 0,
    reliability_score REAL NOT NULL DEFAULT 1.0,
    provenance TEXT NOT NULL DEFAULT 'inferred',
    superseded_by TEXT,
    last_verified_at TEXT
);
"""

# Bumped when the FTS triggers change; see _ensure_db.
_FTS_SCHEMA_VERSION = 1

_CREATE_FTS = """
CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts
USING fts5(id, content, content=memories, content_rowid=rowid);
"""

_FTS_TRIGGER_INSERT = """
CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(rowid, id, content)
    VALUES (new.rowid, new.id, new.content);
END;
"""

_FTS_TRIGGER_DELETE = """
CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, id, content)
    VALUES('delete', old.rowid, old.id, old.content);
END;
"""

_FTS_TRIGGER_UPDATE = """
CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE OF content ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, id, content)
    VALUES('delete', old.rowid, old.id, old.content);
    INSERT INTO memories_fts(rowid, id, content)
    VALUES (new.rowid, new.id, new.content);
END;
"""


class LocalMemoryStore:
    """SQLite-backed memory store with optional FTS5 full-text search.

    Per-kind retrieval strategies are configurable via the ``strategies``
    constructor argument; the default table provides Semantic / Episodic
    / Procedural strategies. Override individual entries to inject
    custom behavior (e.g. a fuzzy judge for procedural recall).
    """

    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        config: MemoryConfig | None = None,
        embedder: EmbedderT | None = None,
        strategies: dict[str, RetrievalStrategy] | None = None,
    ) -> None:
        """Initialize the store.

        Args:
            db_path: SQLite file path (created lazily). When omitted,
                ``config.local_db_path`` is used.
            config: Memory subsystem configuration. Supplies the per-kind
                policy read by :meth:`update_reliability`, :meth:`store`,
                and :meth:`prune_expired`. Defaults to :class:`MemoryConfig`
                defaults.
            embedder: Optional ``Callable[[str], list[float]]`` (sync or
                async). When supplied, :meth:`store` embeds entry content
                and semantic recall ranks by cosine similarity instead of
                FTS5 keyword match. Orqest stays embedding-model-neutral —
                the consumer wires the embedder.
            strategies: Optional override of the per-kind retrieval table.
                Defaults to ``default_strategy_table(embedder=...)`` (Semantic
                / Episodic / Procedural). Unknown ``memory_type`` values fall
                back to the ``"semantic"`` strategy at recall time. When you
                pass an explicit table, wiring the embedder into it is yours.
        """
        self._config = config or MemoryConfig()
        self._embedder = embedder
        resolved_path = db_path if db_path is not None else self._config.local_db_path
        self._db_path = Path(resolved_path).expanduser()
        self._db: aiosqlite.Connection | None = None
        self._fts_available: bool = False
        # One connection is shared by all coroutines: every write path (check,
        # write, commit) runs under this lock so transactions never interleave.
        self._write_lock = asyncio.Lock()
        self._strategies = strategies or default_strategy_table(embedder=embedder)

    async def _embed(self, text: str) -> list[float] | None:
        """Compute an embedding via the configured embedder.

        Returns ``None`` when no embedder is configured or it raises —
        best-effort, like the rest of the store.
        """
        if self._embedder is None:
            return None
        try:
            return await embed_text(self._embedder, text)
        except Exception:
            logger.warning("embedder failed for stored content")
            return None

    def _policy_for(self, memory_type: str) -> PerKindConfig:
        """Per-kind reliability policy; unknown kinds fall back to semantic."""
        return getattr(self._config, memory_type, self._config.semantic)

    async def _ensure_db(self) -> aiosqlite.Connection:
        """Lazily open the database and create tables on first access.

        Performs a best-effort ``ALTER TABLE`` to add the
        ``structured_content`` column to pre-existing databases that
        were created before procedural memory shipped.
        """
        if self._db is not None:
            return self._db

        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(str(self._db_path))
        self._db.row_factory = aiosqlite.Row
        # A deleted row's bytes are zeroed whatever the SQLite build's default.
        await self._db.execute("PRAGMA secure_delete = ON")
        # INSERT OR REPLACE must fire the delete trigger or the replaced row
        # stays searchable in the FTS index.
        await self._db.execute("PRAGMA recursive_triggers = ON")
        await self._db.execute(_CREATE_TABLE)
        # Best-effort migration for older DBs missing structured_content.
        for column_ddl in (
            "structured_content TEXT",
            "provenance TEXT NOT NULL DEFAULT 'inferred'",
            "superseded_by TEXT",
            "last_verified_at TEXT",
        ):
            try:
                await self._db.execute(f"ALTER TABLE memories ADD COLUMN {column_ddl}")
            except Exception:
                # Column already exists or table was just created with it.
                pass
        await self._db.commit()

        # Attempt FTS5 setup — gracefully degrade if unavailable
        try:
            cursor = await self._db.execute("PRAGMA user_version")
            version = (await cursor.fetchone())[0]
            fts_sql = ""
            if version < _FTS_SCHEMA_VERSION:
                # Older triggers omitted the rowid, so deletes never reached the
                # index. Replace them and rebuild the index from the table.
                for trigger in ("memories_ai", "memories_ad", "memories_au"):
                    fts_sql += f"DROP TRIGGER IF EXISTS {trigger};"
            fts_sql += _CREATE_FTS + _FTS_TRIGGER_INSERT
            fts_sql += _FTS_TRIGGER_DELETE + _FTS_TRIGGER_UPDATE
            if version < _FTS_SCHEMA_VERSION:
                fts_sql += "INSERT INTO memories_fts(memories_fts) VALUES('rebuild');"
                fts_sql += f"PRAGMA user_version = {_FTS_SCHEMA_VERSION};"
            await self._db.executescript(fts_sql)
            await self._db.commit()
            self._fts_available = True
        except Exception:
            logger.debug("FTS5 not available, falling back to LIKE queries")
            self._fts_available = False

        return self._db

    async def store(self, entry: MemoryEntry) -> str:
        """Persist a memory entry. Returns the entry id.

        When the procedural per-kind policy has ``version_on_edit=True`` and
        a procedural entry's ``structured_content.name`` matches an existing
        stored skill, the new entry's ``version`` is bumped to one past the
        highest stored version — the prior rows are kept (entries are keyed
        by id, so this is always an INSERT, never an overwrite-by-name).
        """
        try:
            db = await self._ensure_db()
            # Embed before taking the lock: the embedder may be slow.
            embedding = entry.embedding or await self._embed(entry.content)
            async with self._write_lock:
                cursor = await db.execute(
                    "SELECT provenance, superseded_by FROM memories WHERE id = ?",
                    (entry.id,),
                )
                existing = await cursor.fetchone()
                superseded_by = entry.superseded_by
                if existing is not None:
                    if existing["provenance"] == "user_stated" and entry.provenance not in (
                        "user_stated",
                        "verified",
                    ):
                        logger.warning(
                            "Refusing to overwrite user-stated memory {id} with {p} content",
                            id=entry.id,
                            p=entry.provenance,
                        )
                        return entry.id
                    # A rewrite must not resurrect a hidden version.
                    superseded_by = existing["superseded_by"]
                await self._insert(db, entry, embedding, superseded_by, replace=True)
                await db.commit()
        except Exception:
            logger.warning("Failed to store memory entry {id}", id=entry.id)
        return entry.id

    async def _insert(
        self,
        db: aiosqlite.Connection,
        entry: MemoryEntry,
        embedding: list[float] | None,
        superseded_by: str | None,
        *,
        replace: bool,
    ) -> None:
        """Write one row (no commit; hold the write lock). Raises on failure."""
        structured = await self._maybe_version(db, entry)
        verb = "INSERT OR REPLACE" if replace else "INSERT"
        await db.execute(
            f"""{verb} INTO memories
               (id, content, structured_content, memory_type, source_agent,
                confidence, embedding, metadata, created_at, last_accessed,
                access_count, reliability_score, provenance, superseded_by,
                last_verified_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",  # noqa: S608
            (
                entry.id,
                entry.content,
                json.dumps(structured) if structured is not None else None,
                entry.memory_type,
                entry.source_agent,
                entry.confidence,
                json.dumps(embedding) if embedding else None,
                json.dumps(entry.metadata),
                entry.created_at.isoformat(),
                entry.last_accessed.isoformat(),
                entry.access_count,
                entry.reliability_score,
                entry.provenance,
                superseded_by,
                entry.last_verified_at.isoformat() if entry.last_verified_at else None,
            ),
        )

    async def supersede(self, old_id: str, new: MemoryEntry) -> str:
        """Store ``new`` and mark ``old_id`` as superseded by it.

        Unlike the rest of the store this raises on failure: a correction
        that silently failed would break its promise.

        Raises:
            KeyError: ``old_id`` is unknown.
            ProvenanceConflict: ``old`` is user-stated and ``new`` is inferred.
            ValueError: ``new.id`` equals ``old_id`` or already exists,
                ``new.superseded_by`` is set, or ``old`` is already superseded.
        """
        if new.id == old_id:
            raise ValueError("a correction needs its own id")
        if new.superseded_by is not None:
            raise ValueError("a correction cannot arrive already superseded")
        db = await self._ensure_db()
        embedding = new.embedding or await self._embed(new.content)
        async with self._write_lock:
            cursor = await db.execute(
                "SELECT provenance, superseded_by FROM memories WHERE id = ?", (old_id,)
            )
            old = await cursor.fetchone()
            if old is None:
                raise KeyError(old_id)
            if old["provenance"] == "user_stated" and new.provenance == "inferred":
                raise ProvenanceConflict(
                    f"an inference cannot supersede user-stated memory {old_id}"
                )
            if old["superseded_by"] is not None:
                raise ValueError(f"memory {old_id} is already superseded")
            cursor = await db.execute("SELECT 1 FROM memories WHERE id = ?", (new.id,))
            if await cursor.fetchone() is not None:
                raise ValueError(f"memory {new.id} already exists; a correction needs a new id")
            try:
                await self._insert(db, new, embedding, None, replace=False)
                await db.execute(
                    "UPDATE memories SET superseded_by = ? WHERE id = ?", (new.id, old_id)
                )
                await db.commit()
            except BaseException:
                await db.rollback()
                raise
        return new.id

    @staticmethod
    async def _component(db: aiosqlite.Connection, entry_id: str) -> list[str]:
        """Ids of every stored version connected to ``entry_id``, in either direction.

        Follows ``superseded_by`` forwards and backwards, including branches
        and siblings that point at a missing row. Raises ``KeyError`` when
        ``entry_id`` is not stored.
        """
        cursor = await db.execute("SELECT 1 FROM memories WHERE id = ?", (entry_id,))
        if await cursor.fetchone() is None:
            raise KeyError(entry_id)
        seen = {entry_id}
        todo = [entry_id]
        while todo:
            node = todo.pop()
            neighbours: list[str] = []
            cursor = await db.execute("SELECT superseded_by FROM memories WHERE id = ?", (node,))
            row = await cursor.fetchone()
            if row is not None and row["superseded_by"] is not None:
                neighbours.append(row["superseded_by"])
            cursor = await db.execute("SELECT id FROM memories WHERE superseded_by = ?", (node,))
            neighbours.extend(r["id"] for r in await cursor.fetchall())
            for n in neighbours:
                if n not in seen:
                    seen.add(n)
                    todo.append(n)
        marks = ",".join("?" * len(seen))
        cursor = await db.execute(
            f"SELECT id FROM memories WHERE id IN ({marks})",  # noqa: S608
            list(seen),
        )
        return [r["id"] for r in await cursor.fetchall()]

    async def history(self, entry_id: str) -> list[MemoryEntry]:
        """The whole correction chain containing ``entry_id``, oldest first.

        Raises:
            KeyError: ``entry_id`` is unknown.
        """
        db = await self._ensure_db()
        ids = await self._component(db, entry_id)
        marks = ",".join("?" * len(ids))
        cursor = await db.execute(
            f"SELECT * FROM memories WHERE id IN ({marks})",  # noqa: S608
            ids,
        )
        entries = [_row_to_entry(r) for r in await cursor.fetchall()]
        preds: dict[str, list[str]] = {e.id: [] for e in entries}
        for e in entries:
            if e.superseded_by in preds:
                preds[e.superseded_by].append(e.id)
        depth: dict[str, int] = {}

        def depth_of(i: str, trail: frozenset[str] = frozenset()) -> int:
            if i not in depth:
                depth[i] = 1 + max(
                    (depth_of(p, trail | {i}) for p in preds[i] if p not in trail), default=-1
                )
            return depth[i]

        return sorted(entries, key=lambda e: (depth_of(e.id), e.created_at))

    async def forget_all_versions(self, entry_id: str) -> int:
        """Delete every version connected to ``entry_id``, and its words from the file.

        The deleted rows' bytes are zeroed, the search index is rewritten (until then it
        keeps the deleted words in its segments) and any write-ahead log truncated. The
        rewrite costs time in proportion to the index. If it or the truncation fails, the
        rows stay deleted: a warning says the words may remain in the file.

        Returns the number deleted; ``0`` for an unknown id. Raises if the delete fails.
        """
        db = await self._ensure_db()
        async with self._write_lock:
            try:
                ids = await self._component(db, entry_id)
            except KeyError:
                return 0
            try:
                deleted = await self._delete_rows(db, ids)
                await db.commit()
            except BaseException:
                await db.rollback()
                raise
            await self._purge_words(db)
        return deleted

    async def _purge_words(self, db: aiosqlite.Connection) -> None:
        """Take deleted words out of the search index and the log (hold the lock)."""
        purged = True
        if self._fts_available:
            try:
                await db.execute("INSERT INTO memories_fts(memories_fts) VALUES('optimize')")
                await db.commit()
            except Exception:
                purged = False
                with contextlib.suppress(Exception):
                    await db.rollback()
        if not await truncate_wal(db) or not purged:
            logger.warning("Forgotten memory words may remain in {p}", p=self._db_path)

    @staticmethod
    async def _delete_rows(db: aiosqlite.Connection, ids: list[str]) -> int:
        """Delete rows without leaving a version unreachable (no commit; hold the lock).

        A live head takes its whole chain with it (an old version must not
        outlive the entry it led to). A superseded row is removed and its
        predecessors repointed at its successor, so the chain stays sound.
        """
        deleted = 0
        for entry_id in ids:
            cursor = await db.execute(
                "SELECT superseded_by FROM memories WHERE id = ?", (entry_id,)
            )
            row = await cursor.fetchone()
            if row is None:
                continue  # already removed with an earlier chain
            if row["superseded_by"] is None:
                chain = await LocalMemoryStore._component(db, entry_id)
                marks = ",".join("?" * len(chain))
                cursor = await db.execute(
                    f"DELETE FROM memories WHERE id IN ({marks})",  # noqa: S608
                    chain,
                )
            else:
                await db.execute(
                    "UPDATE memories SET superseded_by = ? WHERE superseded_by = ?",
                    (row["superseded_by"], entry_id),
                )
                cursor = await db.execute("DELETE FROM memories WHERE id = ?", (entry_id,))
            deleted += max(0, cursor.rowcount)
        return deleted

    async def _maybe_version(
        self, db: aiosqlite.Connection, entry: MemoryEntry
    ) -> dict[str, Any] | None:
        """Version-bump procedural structured content when the policy applies.

        When ``version_on_edit`` is enabled and the entry is a procedural
        skill whose ``name`` matches an already-stored skill, returns a
        *copy* with ``version`` set one past the highest stored version.
        Otherwise returns ``entry.structured_content`` unchanged.
        """
        structured = entry.structured_content
        if (
            entry.memory_type != "procedural"
            or not structured
            or not structured.get("name")
            or not self._policy_for("procedural").version_on_edit
        ):
            return structured
        cursor = await db.execute(
            "SELECT MAX(CAST(json_extract(structured_content, '$.version') "
            "AS INTEGER)) FROM memories WHERE memory_type = 'procedural' "
            "AND json_extract(structured_content, '$.name') = ?",
            (structured["name"],),
        )
        row = await cursor.fetchone()
        max_version = row[0] if row and row[0] is not None else 0
        return {**structured, "version": max_version + 1}

    async def recall(
        self,
        query: str,
        *,
        k: int = 5,
        filters: MemoryFilter | None = None,
    ) -> list[MemoryEntry]:
        """Retrieve entries matching the query, applying optional filters.

        Dispatches to the strategy keyed by ``filters.memory_type``.
        Unknown / missing memory_type → ``"semantic"`` strategy
        (preserves v0.0.1 behavior).
        """
        try:
            db = await self._ensure_db()
            kind = (filters.memory_type if filters else None) or "semantic"
            strategy = self._strategies.get(kind, self._strategies.get("semantic"))
            if strategy is None:
                return []

            rows = await strategy.recall(
                db,
                query,
                k=k,
                filters=filters,
                fts_available=self._fts_available,
            )

            entries: list[MemoryEntry] = []
            now = datetime.now()
            async with self._write_lock:
                for row in rows:
                    entry = _row_to_entry(row)
                    entries.append(entry)
                    # Update access metadata
                    await db.execute(
                        """UPDATE memories
                           SET last_accessed = ?, access_count = access_count + 1
                           WHERE id = ?""",
                        (now.isoformat(), entry.id),
                    )
                await db.commit()
        except Exception as exc:
            logger.warning(
                "Failed to recall memories for query {q!r}: {e}",
                q=query,
                e=exc,
            )
            return []
        else:
            return entries

    async def forget(self, entry_id: str) -> None:
        """Remove a memory entry by id. No error if not found."""
        try:
            db = await self._ensure_db()
            async with self._write_lock:
                await self._delete_rows(db, [entry_id])
                await db.commit()
        except Exception:
            logger.warning("Failed to forget memory {id}", id=entry_id)

    async def update_reliability(self, entry_id: str, *, success: bool) -> None:
        """Decay an entry's reliability on a failed-recall report.

        ``success`` is a no-op — reliability only decays. On failure the
        entry's reliability is multiplied by the per-kind
        ``decay_on_failure`` factor, and the entry is pruned if it drops
        below the per-kind ``prune_below`` floor (see :class:`PerKindConfig`).
        """
        if success:
            return

        try:
            db = await self._ensure_db()
            async with self._write_lock:
                cursor = await db.execute(
                    "SELECT memory_type FROM memories WHERE id = ?", (entry_id,)
                )
                row = await cursor.fetchone()
                if row is None:
                    return
                policy = self._policy_for(row["memory_type"])
                await db.execute(
                    "UPDATE memories SET reliability_score = reliability_score * ? WHERE id = ?",
                    (policy.decay_on_failure, entry_id),
                )
                # Prune entries that have decayed below the reliability floor.
                cursor = await db.execute(
                    "SELECT id FROM memories WHERE id = ? AND reliability_score < ?",
                    (entry_id, policy.prune_below),
                )
                await self._delete_rows(db, [r["id"] for r in await cursor.fetchall()])
                await db.commit()
        except Exception:
            logger.warning("Failed to update reliability for {id}", id=entry_id)

    async def prune_expired(self) -> int:
        """Delete entries older than their per-kind ``ttl_days``.

        Best-effort maintenance: a kind whose :class:`PerKindConfig.ttl_days`
        is ``None`` is never pruned. Errors are logged, never raised — the
        method returns the number of rows deleted (``0`` on failure).
        """
        pruned = 0
        try:
            db = await self._ensure_db()
            now = datetime.now()
            async with self._write_lock:
                for kind in ("semantic", "episodic", "procedural"):
                    ttl_days = getattr(self._config, kind).ttl_days
                    if ttl_days is None:
                        continue
                    cutoff = (now - timedelta(days=ttl_days)).isoformat()
                    cursor = await db.execute(
                        "SELECT id FROM memories WHERE memory_type = ? AND created_at < ?",
                        (kind, cutoff),
                    )
                    ids = [r["id"] for r in await cursor.fetchall()]
                    pruned += await self._delete_rows(db, ids)
                await db.commit()
        except Exception:
            logger.warning("prune_expired failed")
        return pruned

    async def count(self) -> int:
        """Return the total number of stored entries."""
        try:
            db = await self._ensure_db()
            cursor = await db.execute("SELECT COUNT(*) FROM memories")
            row = await cursor.fetchone()
            return row[0] if row else 0
        except Exception:
            logger.warning("Failed to count memories")
            return 0

    async def list_recent(
        self,
        *,
        memory_type: str | None = None,
        limit: int = 50,
        provenance: str | None = None,
        include_superseded: bool = False,
    ) -> list[MemoryEntry]:
        """Return the most recently stored entries, newest first.

        Browse-style enumeration that complements :meth:`recall` (which
        is query-driven). Used by consumer surfaces that want to render
        a "memory inspector" view without issuing a search. Filters
        by ``memory_type`` when supplied; ``None`` returns every kind.

        Best-effort like the other read paths — returns ``[]`` on any
        SQLite failure rather than raising.
        """
        try:
            db = await self._ensure_db()
            conditions: list[str] = []
            params: tuple[Any, ...] = ()
            if memory_type:
                conditions.append("memory_type = ?")
                params = (*params, memory_type)
            if provenance:
                conditions.append("provenance = ?")
                params = (*params, provenance)
            if not include_superseded:
                conditions.append("superseded_by IS NULL")
            sql = "SELECT * FROM memories"
            if conditions:
                sql += " WHERE " + " AND ".join(conditions)
            sql += " ORDER BY created_at DESC LIMIT ?"
            params = (*params, max(1, min(int(limit), 500)))
            cursor = await db.execute(sql, params)
            rows = await cursor.fetchall()
            return [_row_to_entry(row) for row in rows]
        except Exception:
            logger.warning("list_recent failed (memory_type={mt!r})", mt=memory_type)
            return []

    async def close(self) -> None:
        """Close the underlying aiosqlite connection."""
        if self._db is not None:
            await self._db.close()
            self._db = None


def _row_to_entry(row: aiosqlite.Row) -> MemoryEntry:
    """Convert a database row to a MemoryEntry."""
    embedding_raw = row["embedding"]
    structured_raw: Any = None
    # New column may not be present in some legacy rows / mocks; tolerate.
    try:
        structured_raw = row["structured_content"]
    except (IndexError, KeyError):
        structured_raw = None
    verified_raw = _column(row, "last_verified_at")
    return MemoryEntry(
        provenance=_column(row, "provenance") or "inferred",
        superseded_by=_column(row, "superseded_by"),
        last_verified_at=datetime.fromisoformat(verified_raw) if verified_raw else None,
        id=row["id"],
        content=row["content"],
        structured_content=json.loads(structured_raw) if structured_raw else None,
        memory_type=row["memory_type"],
        source_agent=row["source_agent"],
        confidence=row["confidence"],
        embedding=json.loads(embedding_raw) if embedding_raw else None,
        metadata=json.loads(row["metadata"]),
        created_at=datetime.fromisoformat(row["created_at"]),
        last_accessed=datetime.fromisoformat(row["last_accessed"]),
        access_count=row["access_count"],
        reliability_score=row["reliability_score"],
    )


def _column(row: aiosqlite.Row, name: str) -> Any:
    """A column value, or ``None`` when the row does not carry it (legacy rows / mocks)."""
    try:
        return row[name]
    except (IndexError, KeyError):
        return None
