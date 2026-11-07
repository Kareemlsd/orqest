import pytest

from orqest.assistants._db import open_db, transaction
from orqest.assistants.spec import AssistantSpec
from orqest.assistants.store import AssistantRecord, AssistantStore
from orqest.autonomy.spec import AgentSpec

STATE = {
    "type": "object",
    "properties": {"sessions_done": {"type": "integer"}},
    "required": ["sessions_done"],
}


def _spec(version: int = 1) -> AssistantSpec:
    return AssistantSpec(
        agent=AgentSpec(
            name="a", system_prompt="p", output_schema={"type": "object", "properties": {}}
        ),
        state_schema=STATE,
        initial_state={"sessions_done": 0},
        version=version,
    )


def _llm(address: str = "coach") -> AssistantRecord:
    spec = _spec()
    return AssistantRecord(
        address=address,
        kind="llm",
        status="active",
        version=1,
        spec=spec,
        state={"sessions_done": 0},
        state_schema=spec.state_schema,
    )


def _code(address: str = "clock") -> AssistantRecord:
    return AssistantRecord(
        address=address,
        kind="code",
        status="active",
        version=1,
        spec=None,
        state={"n": 1},
        state_schema={"type": "object"},
    )


@pytest.mark.asyncio
async def test_insert_get_roundtrip(tmp_path):
    db = await open_db(tmp_path / "a.db")
    store = AssistantStore(db)
    async with transaction(db):
        await store.insert(_llm())
        await store.insert(_code())
    assert await store.get("coach") == _llm()
    assert await store.get("clock") == _code()
    assert await store.get("nope") is None
    await db.close()


@pytest.mark.asyncio
async def test_code_record_without_schema_roundtrips(tmp_path):
    db = await open_db(tmp_path / "a.db")
    store = AssistantStore(db)
    rec = _code().model_copy(update={"state_schema": None})
    async with transaction(db):
        await store.insert(rec)
    assert await store.get("clock") == rec
    await db.close()


@pytest.mark.asyncio
async def test_duplicate_insert_raises(tmp_path):
    db = await open_db(tmp_path / "a.db")
    store = AssistantStore(db)
    async with transaction(db):
        await store.insert(_llm())
    with pytest.raises(ValueError):
        async with transaction(db):
            await store.insert(_llm())
    await db.close()


@pytest.mark.asyncio
async def test_set_state_and_status(tmp_path):
    db = await open_db(tmp_path / "a.db")
    store = AssistantStore(db)
    async with transaction(db):
        await store.insert(_llm())
        await store.set_state("coach", {"sessions_done": 3})
        await store.set_status("coach", "paused")
    rec = await store.get("coach")
    assert rec is not None
    assert rec.state == {"sessions_done": 3}
    assert rec.status == "paused"
    for call in (store.set_state("x", {}), store.set_status("x", "retired")):
        with pytest.raises(KeyError):
            async with transaction(db):
                await call
    await db.close()


@pytest.mark.asyncio
async def test_replace_spec(tmp_path):
    db = await open_db(tmp_path / "a.db")
    store = AssistantStore(db)
    async with transaction(db):
        await store.insert(_llm())
        await store.replace_spec("coach", _spec(2), {"sessions_done": 5})
    rec = await store.get("coach")
    assert rec is not None
    assert rec.version == 2
    assert rec.spec == _spec(2)
    assert rec.state == {"sessions_done": 5}
    with pytest.raises(KeyError):
        async with transaction(db):
            await store.replace_spec("nope", _spec(2), {})
    await db.close()


@pytest.mark.asyncio
async def test_versions_roundtrip(tmp_path):
    db = await open_db(tmp_path / "a.db")
    store = AssistantStore(db)
    async with transaction(db):
        await store.save_version("coach", 1, _spec(), {"sessions_done": 0})
        await store.save_version("clock", 1, None, {"n": 1})
    assert await store.get_version("coach", 1) == (_spec(), {"sessions_done": 0})
    assert await store.get_version("clock", 1) == (None, {"n": 1})
    assert await store.get_version("coach", 9) is None
    await db.close()


@pytest.mark.asyncio
async def test_list_filters_by_status(tmp_path):
    db = await open_db(tmp_path / "a.db")
    store = AssistantStore(db)
    async with transaction(db):
        await store.insert(_llm("b"))
        await store.insert(_code("a"))
        await store.set_status("b", "paused")
    assert [r.address for r in await store.list()] == ["a", "b"]
    assert [r.address for r in await store.list(status="paused")] == ["b"]
    assert await store.list(status="retired") == []
    await db.close()


@pytest.mark.asyncio
async def test_duplicate_save_version_raises(tmp_path):
    db = await open_db(tmp_path / "a.db")
    store = AssistantStore(db)
    async with transaction(db):
        await store.save_version("coach", 1, _spec(), {"sessions_done": 0})
    with pytest.raises(ValueError, match="already saved"):
        async with transaction(db):
            await store.save_version("coach", 1, _spec(), {"sessions_done": 1})
    assert (await store.get_version("coach", 1))[1] == {"sessions_done": 0}
    await db.close()


@pytest.mark.asyncio
async def test_open_db_stamps_schema_version(tmp_path):
    db = await open_db(tmp_path / "a.db")
    cur = await db.execute("PRAGMA user_version")
    assert (await cur.fetchone())[0] == 1
    await db.close()


@pytest.mark.asyncio
async def test_list_skips_undecodable_records_and_get_status_needs_no_decode(tmp_path):
    db = await open_db(tmp_path / "a.db")
    store = AssistantStore(db)
    async with transaction(db):
        await store.insert(_llm("coach"))
        await store.insert(_llm("zed"))
        await db.execute("UPDATE assistants SET state_json='{oops' WHERE address='coach'")
    async with transaction(db):
        assert [r.address for r in await store.list()] == ["zed"]
        assert await store.get_status("coach") == "active"
        assert await store.get_status("missing") is None
        assert await store.get_decodable("coach") is None
        with pytest.raises(ValueError):
            await store.get("coach")
    await db.close()
