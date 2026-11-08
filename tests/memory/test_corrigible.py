"""Corrigible memory: provenance, supersession, history, true forgetting."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
import pytest_asyncio
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import BaseModel

from orqest.assistants.llm import remember_run
from orqest.assistants.messages import Message
from orqest.memory import CorrigibleMemory, LocalMemoryStore, MemoryEntry, MemoryFilter
from orqest.memory.store import ProvenanceConflict

_LEGACY_FTS = """
CREATE VIRTUAL TABLE memories_fts USING fts5(id, content, content=memories, content_rowid=rowid);
CREATE TRIGGER memories_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(id, content) VALUES (new.id, new.content);
END;
CREATE TRIGGER memories_ad AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, id, content) VALUES('delete', old.id, old.content);
END;
"""


def entry(content: str, **kw) -> MemoryEntry:
    return MemoryEntry(content=content, **kw)


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> AsyncIterator[LocalMemoryStore]:
    s = LocalMemoryStore(tmp_path / "c.db")
    yield s
    await s.close()


def test_local_store_is_corrigible(store: LocalMemoryStore) -> None:
    assert isinstance(store, CorrigibleMemory)


@pytest.mark.asyncio
async def test_default_provenance_is_inferred() -> None:
    assert entry("x").provenance == "inferred"


@pytest.mark.asyncio
async def test_recall_excludes_superseded(store: LocalMemoryStore) -> None:
    old = await store.store(entry("swims twice a week"))
    new = await store.supersede(old, entry("swims three times a week"))
    got = await store.recall("swims")
    assert [e.id for e in got] == [new]


@pytest.mark.asyncio
async def test_include_superseded_returns_it(store: LocalMemoryStore) -> None:
    old = await store.store(entry("swims twice a week"))
    new = await store.supersede(old, entry("swims weekly"))
    got = await store.recall("swims", filters=MemoryFilter(include_superseded=True))
    assert {e.id for e in got} == {old, new}
    assert next(e for e in got if e.id == old).superseded_by == new


@pytest.mark.asyncio
async def test_inference_cannot_supersede_stated(store: LocalMemoryStore) -> None:
    stated = await store.store(entry("swims twice a week", provenance="user_stated"))
    with pytest.raises(ProvenanceConflict):
        await store.supersede(stated, entry("swims weekly", provenance="inferred"))
    assert (await store.recall("swims"))[0].id == stated


@pytest.mark.asyncio
async def test_stated_can_supersede_stated(store: LocalMemoryStore) -> None:
    old = await store.store(entry("swims twice", provenance="user_stated"))
    new = await store.supersede(old, entry("swims thrice", provenance="user_stated"))
    assert [e.id for e in await store.recall("swims")] == [new]


@pytest.mark.asyncio
async def test_unknown_id_raises_keyerror(store: LocalMemoryStore) -> None:
    with pytest.raises(KeyError):
        await store.supersede("nope", entry("x"))


@pytest.mark.asyncio
async def test_store_same_id_cannot_overwrite_stated_with_inference(
    store: LocalMemoryStore,
) -> None:
    stated = entry("lives in Cairo", provenance="user_stated")
    await store.store(stated)
    await store.store(entry("lives in Giza", id=stated.id, provenance="inferred"))
    got = await store.recall("Cairo")
    assert got and got[0].content == "lives in Cairo"
    assert await store.recall("Giza") == []
    assert await store.count() == 1


@pytest.mark.asyncio
async def test_history_is_oldest_first(store: LocalMemoryStore) -> None:
    a = await store.store(entry("v1 fact"))
    b = await store.supersede(a, entry("v2 fact"))
    c = await store.supersede(b, entry("v3 fact"))
    for start in (a, b, c):
        assert [e.id for e in await store.history(start)] == [a, b, c]


@pytest.mark.asyncio
async def test_forget_all_versions_removes_every_version_from_fts(
    store: LocalMemoryStore,
) -> None:
    a = await store.store(entry("secret zebra one"))
    b = await store.supersede(a, entry("secret zebra two"))
    assert await store.forget_all_versions(b) == 2
    assert await store.recall("zebra") == []
    assert await store.recall("zebra", filters=MemoryFilter(include_superseded=True)) == []
    db = await store._ensure_db()
    cur = await db.execute("SELECT id FROM memories_fts WHERE memories_fts MATCH 'zebra'")
    assert await cur.fetchall() == []
    assert await store.count() == 0


@pytest.mark.asyncio
async def test_provenance_filter_and_list_recent(store: LocalMemoryStore) -> None:
    await store.store(entry("fact a", provenance="user_stated"))
    old = await store.store(entry("fact b"))
    await store.supersede(old, entry("fact c", provenance="observed"))
    got = await store.recall("fact", filters=MemoryFilter(provenance="user_stated"))
    assert [e.content for e in got] == ["fact a"]
    assert {e.content for e in await store.list_recent()} == {"fact a", "fact c"}
    assert len(await store.list_recent(include_superseded=True)) == 3
    assert [e.content for e in await store.list_recent(provenance="observed")] == ["fact c"]


@pytest.mark.asyncio
async def test_last_verified_at_round_trips(store: LocalMemoryStore) -> None:
    when = datetime(2026, 1, 2, 3, 4, 5)
    await store.store(entry("checked fact", last_verified_at=when))
    assert (await store.recall("checked"))[0].last_verified_at == when


@pytest.mark.asyncio
async def test_old_database_migrates_and_reads_as_inferred(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute(
        """CREATE TABLE memories (id TEXT PRIMARY KEY, content TEXT NOT NULL,
        memory_type TEXT NOT NULL DEFAULT 'semantic',
        source_agent TEXT NOT NULL DEFAULT 'unknown', confidence REAL NOT NULL DEFAULT 1.0,
        embedding TEXT, metadata TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL,
        last_accessed TEXT NOT NULL, access_count INTEGER NOT NULL DEFAULT 0,
        reliability_score REAL NOT NULL DEFAULT 1.0)"""
    )
    now = datetime.now().isoformat()
    con.execute(
        "INSERT INTO memories (id, content, created_at, last_accessed) VALUES (?,?,?,?)",
        ("old1", "legacy walrus fact", now, now),
    )
    # The legacy FTS table and (rowid-less) triggers, as shipped before.
    con.executescript(_LEGACY_FTS)
    con.execute(
        "INSERT INTO memories (id, content, created_at, last_accessed) VALUES (?,?,?,?)",
        ("old2", "legacy walrus note", now, now),
    )
    con.commit()
    con.close()
    s = LocalMemoryStore(path)
    try:
        got = await s.recall("walrus")
        assert got[0].provenance == "inferred"
        assert got[0].superseded_by is None
        new = await s.supersede("old1", entry("modern walrus fact"))
        assert {e.id for e in await s.recall("walrus")} == {new, "old2"}
        assert await s.forget_all_versions("old2") == 1
        assert [e.id for e in await s.recall("walrus")] == [new]
    finally:
        await s.close()


class _Out(BaseModel):
    answer: str


@pytest.mark.asyncio
async def test_remember_run_records_observed(tmp_path: Path) -> None:
    s = LocalMemoryStore(tmp_path / "r.db")
    try:
        now = datetime.now(UTC)
        msg = Message(sender="a", recipient="b", type="ping", available_at=now, created_at=now)
        await remember_run(s, "b", [msg], _Out(answer="pong"))
        got = await s.list_recent()
        assert len(got) == 1 and got[0].provenance == "observed"
    finally:
        await s.close()


def _operations():
    return st.lists(
        st.tuples(
            st.sampled_from(["store", "supersede", "forget"]),
            st.integers(0, 5),
        ),
        max_size=25,
    )


@settings(max_examples=40, deadline=None)
@given(ops=_operations())
def test_recall_never_returns_a_superseded_or_forgotten_entry(ops, tmp_path_factory) -> None:
    async def run() -> None:
        s = LocalMemoryStore(tmp_path_factory.mktemp("p") / "p.db")
        ids: list[str] = []
        dead: set[str] = set()
        try:
            for op, n in ops:
                if op == "store":
                    ids.append(await s.store(entry(f"kiwi fact {len(ids)}")))
                elif ids and op == "supersede":
                    target = ids[n % len(ids)]
                    if target in dead:
                        continue
                    try:
                        ids.append(await s.supersede(target, entry(f"kiwi fact {len(ids)}")))
                        dead.add(target)
                    except (KeyError, ValueError):
                        pass
                elif ids and op == "forget":
                    target = ids[n % len(ids)]
                    for e in await s.history(target) if await _exists(s, target) else []:
                        dead.add(e.id)
                    await s.forget_all_versions(target)
            got = await s.recall("kiwi", k=100)
            assert not ({e.id for e in got} & dead)
        finally:
            await s.close()

    async def _exists(s: LocalMemoryStore, i: str) -> bool:
        try:
            await s.history(i)
            return True
        except KeyError:
            return False

    asyncio.run(run())
