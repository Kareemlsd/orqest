"""Corrigible memory: provenance, supersession, history, true forgetting."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import BaseModel

from orqest.assistants.llm import remember_run
from orqest.assistants.messages import Message
from orqest.memory import (
    CorrigibleMemory,
    LocalMemoryStore,
    MemoryConfig,
    MemoryEntry,
    MemoryFilter,
    PerKindConfig,
)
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
    old = await store.store(entry("deploys twice a week"))
    new = await store.supersede(old, entry("deploys three times a week"))
    got = await store.recall("deploys")
    assert [e.id for e in got] == [new]


@pytest.mark.asyncio
async def test_include_superseded_returns_it(store: LocalMemoryStore) -> None:
    old = await store.store(entry("deploys twice a week"))
    new = await store.supersede(old, entry("deploys weekly"))
    got = await store.recall("deploys", filters=MemoryFilter(include_superseded=True))
    assert {e.id for e in got} == {old, new}
    assert next(e for e in got if e.id == old).superseded_by == new


@pytest.mark.asyncio
async def test_inference_cannot_supersede_stated(store: LocalMemoryStore) -> None:
    stated = await store.store(entry("deploys twice a week", provenance="user_stated"))
    with pytest.raises(ProvenanceConflict):
        await store.supersede(stated, entry("deploys weekly", provenance="inferred"))
    assert (await store.recall("deploys"))[0].id == stated


@pytest.mark.asyncio
async def test_stated_can_supersede_stated(store: LocalMemoryStore) -> None:
    old = await store.store(entry("deploys twice", provenance="user_stated"))
    new = await store.supersede(old, entry("deploys thrice", provenance="user_stated"))
    assert [e.id for e in await store.recall("deploys")] == [new]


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
        dead: set[str] = set()  # superseded or forgotten
        try:
            for op, n in ops:
                if op == "store":
                    ids.append(await s.store(entry(f"kiwi fact {len(ids)}")))
                    continue
                if not ids:
                    continue
                target = ids[n % len(ids)]
                if op == "supersede" and target not in dead:
                    # No ValueError/KeyError is expected: the target is live.
                    ids.append(await s.supersede(target, entry(f"kiwi fact {len(ids)}")))
                    dead.add(target)
                elif op == "forget":
                    try:
                        dead.update(e.id for e in await s.history(target))
                    except KeyError:
                        pass  # already forgotten
                    await s.forget_all_versions(target)
            got = await s.recall("kiwi", k=100)
            assert not ({e.id for e in got} & dead)
        finally:
            await s.close()

    asyncio.run(run())


async def _raw_ids(s: LocalMemoryStore) -> tuple[set[str], list[str]]:
    db = await s._ensure_db()
    rows = await (await db.execute("SELECT id FROM memories")).fetchall()
    fts = await (
        await db.execute("SELECT id FROM memories_fts WHERE memories_fts MATCH 'chain'")
    ).fetchall()
    return {r["id"] for r in rows}, [r["id"] for r in fts]


@pytest.mark.asyncio
async def test_supersede_cannot_replace_an_existing_entry(store: LocalMemoryStore) -> None:
    a = await store.store(entry("alpha chain"))
    b = await store.store(entry("beta chain", provenance="user_stated"))
    with pytest.raises(ValueError, match="already exists"):
        await store.supersede(a, entry("evil chain", id=b, provenance="inferred"))
    got = await store.recall("beta")
    assert got[0].content == "beta chain" and got[0].provenance == "user_stated"
    assert (await store.recall("alpha"))[0].superseded_by is None


@pytest.mark.asyncio
async def test_supersede_cannot_split_a_chain(store: LocalMemoryStore) -> None:
    a = await store.store(entry("v1 chain"))
    b = await store.supersede(a, entry("v2 chain"))
    c = await store.store(entry("other chain"))
    with pytest.raises(ValueError):
        await store.supersede(c, entry("v3 chain", id=a))
    assert [e.id for e in await store.history(b)] == [a, b]
    with pytest.raises(ValueError):
        await store.supersede(c, entry("v3 chain", superseded_by=a))
    with pytest.raises(ValueError, match="already superseded"):
        await store.supersede(a, entry("v4 chain"))


@pytest.mark.asyncio
async def test_concurrent_supersede_of_one_entry_leaves_one_head(store: LocalMemoryStore) -> None:
    a = await store.store(entry("start chain"))
    results = await asyncio.gather(
        *(store.supersede(a, entry(f"next chain {i}")) for i in range(8)),
        return_exceptions=True,
    )
    assert sum(isinstance(r, str) for r in results) == 1
    assert all(isinstance(r, str | ValueError) for r in results)
    heads = [e for e in await store.list_recent(include_superseded=True) if not e.superseded_by]
    assert len(heads) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("slow", ["stated", "guess"])
async def test_concurrent_store_cannot_overwrite_stated_with_inference(
    tmp_path: Path, slow: str
) -> None:
    async def embed(text: str) -> list[float]:
        await asyncio.sleep(0.02 if slow in text else 0)
        return [1.0, 0.0]

    s = LocalMemoryStore(tmp_path / "x.db", embedder=embed)
    try:
        stated = entry("stated fact", provenance="user_stated")
        await asyncio.gather(
            s.store(stated),
            s.store(entry("guess fact", id=stated.id, provenance="inferred")),
        )
        db = await s._ensure_db()
        rows = await (await db.execute("SELECT content, provenance FROM memories")).fetchall()
        assert [(r["content"], r["provenance"]) for r in rows] == [("stated fact", "user_stated")]
    finally:
        await s.close()


@pytest.mark.asyncio
async def test_concurrent_writes_do_not_share_a_transaction(store: LocalMemoryStore) -> None:
    a = await store.store(entry("shared chain"))
    ok = store.supersede(a, entry("ok chain"))
    bad = store.supersede("missing", entry("bad chain"))
    more = [store.store(entry(f"filler chain {i}")) for i in range(5)]
    res = await asyncio.gather(ok, bad, *more, return_exceptions=True)
    assert isinstance(res[1], KeyError)
    assert await store.count() == 7


@pytest.mark.asyncio
async def test_store_rewrite_keeps_superseded_by(store: LocalMemoryStore) -> None:
    a = await store.store(entry("old chain"))
    b = await store.supersede(a, entry("new chain"))
    await store.store(entry("rewritten chain", id=a))
    assert [e.id for e in await store.recall("chain")] == [b]
    got = await store.recall("rewritten", filters=MemoryFilter(include_superseded=True))
    assert got[0].superseded_by == b


@pytest.mark.asyncio
@pytest.mark.parametrize("weak", ["inferred", "observed"])
async def test_only_stated_or_verified_replaces_stated(store: LocalMemoryStore, weak: str) -> None:
    s1 = entry("stated chain", provenance="user_stated")
    await store.store(s1)
    await store.store(entry("weak chain", id=s1.id, provenance=weak))
    assert (await store.recall("stated"))[0].content == "stated chain"
    await store.store(entry("verified chain", id=s1.id, provenance="verified"))
    assert (await store.recall("verified"))[0].provenance == "verified"


@pytest.mark.asyncio
async def test_forget_all_versions_removes_branches(store: LocalMemoryStore) -> None:
    a = await store.store(entry("root chain"))
    c = await store.supersede(a, entry("head chain"))
    b = await store.store(entry("branch chain"))
    db = await store._ensure_db()
    await db.execute("UPDATE memories SET superseded_by = ? WHERE id = ?", (c, b))
    await db.commit()
    assert {e.id for e in await store.history(c)} == {a, b, c}
    assert await store.forget_all_versions(a) == 3
    assert await _raw_ids(store) == (set(), [])


def _expiring(tmp_path: Path) -> LocalMemoryStore:
    return LocalMemoryStore(
        tmp_path / "ttl.db", config=MemoryConfig(semantic=PerKindConfig(ttl_days=30))
    )


@pytest.mark.asyncio
async def test_pruned_middle_keeps_chain_sound(tmp_path: Path) -> None:
    s = _expiring(tmp_path)
    try:
        old = datetime.now() - timedelta(days=90)
        a = await s.store(entry("a chain"))
        b = await s.supersede(a, entry("b chain", created_at=old))
        c = await s.supersede(b, entry("c chain"))
        assert await s.prune_expired() == 1
        assert [e.id for e in await s.history(c)] == [a, c]
        assert await s.forget_all_versions(a) == 2
        assert await _raw_ids(s) == (set(), [])
    finally:
        await s.close()


@pytest.mark.asyncio
async def test_pruned_head_takes_older_versions_with_it(tmp_path: Path) -> None:
    s = _expiring(tmp_path)
    try:
        old = datetime.now() - timedelta(days=90)
        a = await s.store(entry("a chain"))
        await s.supersede(a, entry("b chain", created_at=old))
        assert await s.prune_expired() == 2
        assert await _raw_ids(s) == (set(), [])
    finally:
        await s.close()


@pytest.mark.asyncio
async def test_reliability_pruned_head_takes_chain(store: LocalMemoryStore) -> None:
    a = await store.store(entry("a chain"))
    b = await store.supersede(a, entry("b chain", reliability_score=0.11))
    await store.update_reliability(b, success=False)
    assert await _raw_ids(store) == (set(), [])


@pytest.mark.asyncio
async def test_forget_single_head_takes_chain(store: LocalMemoryStore) -> None:
    a = await store.store(entry("a chain"))
    b = await store.supersede(a, entry("b chain"))
    await store.forget(b)
    assert await _raw_ids(store) == (set(), [])


@pytest.mark.asyncio
async def test_embedder_recall_hides_superseded(tmp_path: Path) -> None:
    s = LocalMemoryStore(tmp_path / "e.db", embedder=lambda t: [1.0, 0.0])
    try:
        a = await s.store(entry("emb one"))
        b = await s.supersede(a, entry("emb two"))
        assert [e.id for e in await s.recall("emb")] == [b]
        both = await s.recall("emb", filters=MemoryFilter(include_superseded=True))
        assert {e.id for e in both} == {a, b}
    finally:
        await s.close()


def _skill(name: str, trigger: str) -> dict:
    return {"name": name, "description": "d", "trigger": trigger}


@pytest.mark.asyncio
async def test_procedural_and_fuzzy_honour_superseded(tmp_path: Path) -> None:
    async def judge(query: str, triggers: list[str]) -> list[int]:
        return list(range(len(triggers)))

    from orqest.memory.strategies import ProceduralStrategy, default_strategy_table

    table = default_strategy_table()
    table["procedural"] = ProceduralStrategy(fuzzy_judge=judge)
    s = LocalMemoryStore(tmp_path / "p.db", strategies=table)
    try:
        flt = MemoryFilter(memory_type="procedural")
        old = entry("deploy", memory_type="procedural", structured_content=_skill("d", "deploy"))
        a = await s.store(old)
        new = entry("deploy2", memory_type="procedural", structured_content=_skill("d", "deploy"))
        b = await s.supersede(a, new)
        assert [e.id for e in await s.recall("deploy", filters=flt)] == [b]
        # fuzzy path: no exact trigger match, judge picks everything it is shown
        assert [e.id for e in await s.recall("zzz", filters=flt)] == [b]
        both = MemoryFilter(memory_type="procedural", include_superseded=True)
        assert {e.id for e in await s.recall("zzz", filters=both)} == {a, b}
        stated = MemoryFilter(memory_type="procedural", provenance="user_stated")
        assert await s.recall("zzz", filters=stated) == []
    finally:
        await s.close()


@pytest.mark.asyncio
async def test_tool_strategy_hides_superseded(store: LocalMemoryStore) -> None:
    spec = {"name": "adder", "description": "adds", "parameters": {}, "implementation": "x"}
    a = await store.store(entry("adds", memory_type="tool", structured_content=spec))
    b = await store.supersede(a, entry("adds v2", memory_type="tool", structured_content=spec))
    got = await store.recall("adder", filters=MemoryFilter(memory_type="tool"))
    assert [e.id for e in got] == [b]


@pytest.mark.asyncio
async def test_like_path_hides_superseded(store: LocalMemoryStore) -> None:
    await store._ensure_db()
    store._fts_available = False
    a = await store.store(entry("like fact one"))
    b = await store.supersede(a, entry("like fact two"))
    assert [e.id for e in await store.recall("like fact")] == [b]


@pytest.mark.asyncio
async def test_reopening_migrated_database_keeps_working(tmp_path: Path) -> None:
    path = tmp_path / "reopen.db"
    first = LocalMemoryStore(path)
    a = await first.store(entry("persist chain"))
    b = await first.supersede(a, entry("persist chain two"))
    await first.close()
    second = LocalMemoryStore(path)
    try:
        assert [e.id for e in await second.recall("persist")] == [b]
        assert await second.forget_all_versions(a) == 2
        assert await _raw_ids(second) == (set(), [])
    finally:
        await second.close()


# The words really leave the file


def _file_bytes(tmp_path: Path) -> bytes:
    return b"".join(f.read_bytes() for f in tmp_path.glob("c.db*"))


@pytest.fixture
def sqlite_build_without_secure_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every new connection starts with the off setting python.org and Homebrew builds use."""
    import aiosqlite

    connect = aiosqlite.connect

    async def off(*args, **kwargs):
        db = await connect(*args, **kwargs)
        await db.execute("PRAGMA secure_delete=OFF")
        return db

    monkeypatch.setattr(aiosqlite, "connect", off)


@pytest.mark.asyncio
async def test_forget_all_versions_leaves_no_word_in_the_file(
    tmp_path: Path, sqlite_build_without_secure_delete: None
) -> None:
    store = LocalMemoryStore(tmp_path / "c.db")
    old = await store.store(entry("the code is ZEBRAQUARTZ9921 ok", provenance="user_stated"))
    new = await store.supersede(
        old, entry("the code is OTHERSECRET7741 now", provenance="user_stated")
    )
    for i in range(30):
        await store.store(entry(f"filler number {i}"))
    assert b"zebraquartz9921" in _file_bytes(tmp_path)  # the index holds the folded word

    assert await store.forget_all_versions(new) == 2
    held = _file_bytes(tmp_path)
    for word in (b"ZEBRAQUARTZ9921", b"zebraquartz9921", b"OTHERSECRET7741", b"othersecret7741"):
        assert word not in held
    assert await store.recall("filler") != []
    assert await store.recall("zebraquartz9921") == []
    await store.close()
    for word in (b"zebraquartz9921", b"ZEBRAQUARTZ9921"):
        assert word not in _file_bytes(tmp_path)


@pytest.mark.asyncio
async def test_forget_all_versions_leaves_no_word_in_a_wal_file(tmp_path: Path) -> None:
    path = tmp_path / "c.db"
    store = LocalMemoryStore(path)
    db = await store._ensure_db()
    await db.execute("PRAGMA journal_mode=WAL")
    old = await store.store(entry("the code is ZEBRAQUARTZ9921 ok"))
    assert await store.forget_all_versions(old) == 1
    assert b"zebraquartz9921" not in _file_bytes(tmp_path)
    assert b"ZEBRAQUARTZ9921" not in _file_bytes(tmp_path)
    await store.close()


@pytest.mark.asyncio
async def test_a_failed_index_rewrite_still_forgets(tmp_path: Path, monkeypatch) -> None:
    store = LocalMemoryStore(tmp_path / "c.db")
    old = await store.store(entry("the code is ZEBRAQUARTZ9921 ok"))
    db = await store._ensure_db()
    execute = db.execute

    def failing(sql: str, *args):
        if "optimize" in sql:
            raise sqlite3.OperationalError("database is locked")
        return execute(sql, *args)

    monkeypatch.setattr(db, "execute", failing)
    assert await store.forget_all_versions(old) == 1  # best-effort: the rows are gone
    monkeypatch.undo()
    assert await store.count() == 0
    await store.close()
