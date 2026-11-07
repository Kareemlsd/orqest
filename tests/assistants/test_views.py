from datetime import UTC, datetime

import pytest
from loguru import logger

from orqest.assistants import AssistantRuntime, WakeContext
from orqest.assistants._db import open_db, transaction
from orqest.assistants.contracts import ContractRegistry
from orqest.assistants.views import ViewStore, ViewValidationError
from orqest.ui.view import ViewNode, ViewSpec

T0 = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)


def _tile_view(name: str = "today", *, bind: str | None = None, value: object = 1) -> ViewSpec:
    tile = ViewNode(
        id="tile",
        component_type="stat_tile",
        data={"label": "Count"} if bind else {"label": "Count", "value": value},
        bindings={"value": bind} if bind else {},
    )
    return ViewSpec(name=name, root=ViewNode(id="root", component_type="layout", children=[tile]))


def _bad_view(name: str = "today") -> ViewSpec:
    node = ViewNode(id="x", component_type="no_such_block", data={})
    return ViewSpec(name=name, root=ViewNode(id="root", component_type="layout", children=[node]))


class Publisher:  # bumps count, then publishes the view handed in the message payload
    def __init__(self, view_for):
        self.view_for = view_for

    async def handle(self, m, ctx):
        ctx.update_state({"count": ctx.state.get("count", 0) + 1})
        ctx.publish_view(self.view_for(m))


class PublishThenRaise:
    async def handle(self, m, ctx):
        ctx.publish_view(_tile_view())
        raise RuntimeError("after publish")


async def _stored(rt: AssistantRuntime, address: str, name: str) -> ViewSpec | None:
    async with transaction(rt._db) as db:  # test-only access to the shared connection
        return await ViewStore(db).get(address, name)


@pytest.mark.asyncio
async def test_code_handler_publishes_view_atomically(tmp_path):
    view = _tile_view(bind="state.count")
    async with AssistantRuntime(tmp_path / "r.db", clock=lambda: T0) as rt:
        await rt.register_code("a", Publisher(lambda m: view), initial_state={"count": 0})
        await rt.send("t", "a", "ping", {})
        assert await rt.tick() == 1
        assert (await rt.get("a")).state == {"count": 1}
        assert await _stored(rt, "a", "today") == view


@pytest.mark.asyncio
async def test_failed_handler_publishes_nothing(tmp_path):
    async with AssistantRuntime(tmp_path / "r.db", clock=lambda: T0) as rt:
        await rt.register_code("a", PublishThenRaise())
        mid = await rt.send("t", "a", "ping", {})
        assert await rt.tick() == 0
        assert (await rt.inbox.get(mid)).status == "pending"
        assert await _stored(rt, "a", "today") is None


@pytest.mark.asyncio
async def test_invalid_view_fails_message_through_retry(tmp_path):
    async with AssistantRuntime(tmp_path / "r.db", clock=lambda: T0) as rt:
        await rt.register_code("a", Publisher(lambda m: _bad_view()), initial_state={"count": 0})
        mid = await rt.send("t", "a", "ping", {})
        assert await rt.tick() == 0
        m = await rt.inbox.get(mid)
        assert m.status == "pending" and m.attempts == 1
        assert "ViewValidationError" in m.last_error and "no_such_block" in m.last_error
        assert (await rt.get("a")).state == {"count": 0}  # state rolled back with it
        assert await _stored(rt, "a", "today") is None


def test_view_validation_error_carries_problems():
    ctx = WakeContext(
        address="a", now=T0, state={}, state_schema=None, contracts=ContractRegistry()
    )
    with pytest.raises(ViewValidationError) as info:
        ctx.publish_view(_bad_view())
    assert isinstance(info.value, ValueError)
    assert info.value.problems and "no_such_block" in info.value.problems[0]
    assert ctx.views == []


@pytest.mark.asyncio
async def test_view_validated_against_working_state(tmp_path):
    # Persisted count is a list (an invalid stat_tile value once bound); the
    # handler sets it to an int first, so the view is valid against working state.
    view = _tile_view(bind="state.count")

    class SetThenPublish:
        async def handle(self, m, ctx):
            ctx.update_state({"count": 5})
            ctx.publish_view(view)

    async with AssistantRuntime(tmp_path / "r.db", clock=lambda: T0) as rt:
        await rt.register_code("a", SetThenPublish(), initial_state={"count": [1, 2]})
        await rt.send("t", "a", "ping", {})
        assert await rt.tick() == 1
        assert await _stored(rt, "a", "today") == view

    ctx = WakeContext(
        address="a",
        now=T0,
        state={"count": [1, 2]},
        state_schema=None,
        contracts=ContractRegistry(),
    )
    with pytest.raises(ViewValidationError):
        ctx.publish_view(view)  # the same view is invalid against the persisted state


@pytest.mark.asyncio
async def test_republish_replaces_by_name(tmp_path):
    async with AssistantRuntime(tmp_path / "r.db", clock=lambda: T0) as rt:
        handler = Publisher(lambda m: _tile_view(m.payload["name"], value=m.payload["v"]))
        await rt.register_code("a", handler, initial_state={"count": 0})
        await rt.send("t", "a", "ping", {"name": "today", "v": 1})
        await rt.send("t", "a", "ping", {"name": "week", "v": 2})
        await rt.send("t", "a", "ping", {"name": "today", "v": 3})
        assert await rt.tick() == 3
        async with transaction(rt._db) as db:
            views = await ViewStore(db).list("a")
        assert [v.name for v in views] == ["today", "week"]
        assert views[0] == _tile_view("today", value=3)


def test_publish_buffers_a_copy_and_last_publish_wins():
    ctx = WakeContext(
        address="a", now=T0, state={}, state_schema=None, contracts=ContractRegistry()
    )
    view = _tile_view(value=1)
    ctx.publish_view(view)
    view.root.children[0].data["value"] = 99  # later mutation does not reach the buffer
    assert ctx.views == [_tile_view(value=1)]
    ctx.publish_view(_tile_view(value=2))
    assert ctx.views == [_tile_view(value=2)]


def test_publish_rejects_unserialisable_view():
    ctx = WakeContext(
        address="a", now=T0, state={}, state_schema=None, contracts=ContractRegistry()
    )
    with pytest.raises(TypeError, match="not JSON-serialisable"):
        ctx.publish_view(_tile_view(value=object()))
    assert ctx.views == []


@pytest.mark.asyncio
async def test_view_context_builder_feeds_publish(tmp_path):
    seen = []

    async def builder(record):
        seen.append(record.address)
        return {"state": {"count": "stale"}, "queries": {"total": 42}}

    async with AssistantRuntime(tmp_path / "r.db", clock=lambda: T0, view_context=builder) as rt:
        await rt.register_code(
            "a", Publisher(lambda m: _tile_view(bind="queries.total")), initial_state={}
        )
        await rt.send("t", "a", "ping", {})
        assert await rt.tick() == 1
        assert seen == ["a"]  # awaited once per run
        assert await _stored(rt, "a", "today") is not None


@pytest.mark.asyncio
async def test_view_context_builder_failure_falls_back(tmp_path):
    # Ruling P2-R5: a failing builder never fails the run; views are validated
    # against the default context {"state": ...} instead.
    async def builder(record):
        raise RuntimeError("query failed")

    view = _tile_view(bind="state.count")
    async with AssistantRuntime(tmp_path / "r.db", clock=lambda: T0, view_context=builder) as rt:
        await rt.register_code("a", Publisher(lambda m: view), initial_state={"count": 0})
        mid = await rt.send("t", "a", "ping", {})
        assert await rt.tick() == 1
        assert (await rt.inbox.get(mid)).status == "done"
        assert (await rt.get("a")).state == {"count": 1}
        assert await _stored(rt, "a", "today") == view


@pytest.mark.asyncio
async def test_views_survive_retire(tmp_path):
    async with AssistantRuntime(tmp_path / "r.db", clock=lambda: T0) as rt:
        await rt.register_code("a", Publisher(lambda m: _tile_view()), initial_state={})
        await rt.send("t", "a", "ping", {})
        assert await rt.tick() == 1
        await rt.retire("a")
        assert await _stored(rt, "a", "today") == _tile_view()


@pytest.mark.asyncio
async def test_viewstore_skips_corrupt_row(tmp_path):
    logs: list[str] = []
    sink = logger.add(lambda m: logs.append(str(m)), level="WARNING")
    db = await open_db(tmp_path / "r.db")
    try:
        store = ViewStore(db)
        async with transaction(db):
            await store.put("a", _tile_view("today"))
            await store.put("a", _tile_view("week"))
            await db.execute("UPDATE views SET spec_json='nope' WHERE name='today'")
        async with transaction(db):
            assert [v.name for v in await store.list("a")] == ["week"]
            assert await store.get("a", "today") is None
            assert await store.get("a", "week") == _tile_view("week")
            assert await store.list("b") == []
    finally:
        logger.remove(sink)
        await db.close()
    assert len(logs) == 1 and "'today'" in logs[0]


@pytest.mark.asyncio
async def test_views_table_added_to_existing_db(tmp_path):
    db = await open_db(tmp_path / "r.db")
    await db.execute("DROP TABLE views")  # simulate a Plan-1 database file
    await db.close()
    db = await open_db(tmp_path / "r.db")
    try:
        cur = await db.execute("PRAGMA user_version")
        assert (await cur.fetchone())[0] == 1
        async with transaction(db):
            await ViewStore(db).put("a", _tile_view())
    finally:
        await db.close()
