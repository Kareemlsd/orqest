from datetime import UTC, datetime, time

import pytest
from pydantic_ai.models.test import TestModel

from orqest.assistants import (
    AssistantRuntime,
    AssistantSpec,
    UnknownRecipient,
    Wake,
)
from orqest.assistants.context import StateValidationError
from orqest.autonomy.factory import AgentFactory
from orqest.autonomy.spec import AgentSpec
from orqest.observability import EventBus

T0 = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
V1_SCHEMA = {"type": "object", "properties": {"sessions_done": {"type": "integer"}}}
V2_SCHEMA = {
    "type": "object",
    "properties": {"sessions_done": {"type": "integer"}, "level": {"type": "string"}},
    "required": ["sessions_done", "level"],
}
COUNT = {"type": "object", "properties": {"count": {"type": "integer"}}, "required": ["count"]}


class Echo:
    async def handle(self, m, ctx):
        ctx.update_state({"count": ctx.state["count"] + 1})


def _spec(version=1, schema=V1_SCHEMA, state=None, prompt="You coach swimming.", schedule=None):
    return AssistantSpec(
        agent=AgentSpec(
            name="swimming",
            system_prompt=prompt,
            output_schema={
                "type": "object",
                "properties": {"summary": {"type": "string"}},
                "required": ["summary"],
            },
        ),
        state_schema=schema,
        initial_state={"sessions_done": 2} if state is None else state,
        schedule=schedule or [],
        version=version,
    )


def _rt(tmp_path, **kw):
    return AssistantRuntime(
        tmp_path / "r.db",
        factory=AgentFactory(),
        model=TestModel(),
        clock=lambda: T0,
        **kw,
    )


@pytest.mark.asyncio
async def test_pause_holds_messages_until_resume(tmp_path):
    async with _rt(tmp_path) as rt:
        await rt.register_code("echo", Echo(), state_schema=COUNT, initial_state={"count": 0})
        mid = await rt.send("t", "echo", "ping", {})
        await rt.pause("echo")
        assert (await rt.get("echo")).status == "paused"
        assert await rt.tick() == 0
        assert (await rt.inbox.get(mid)).status == "pending"
        await rt.resume("echo")
        assert await rt.tick() == 1
        assert (await rt.inbox.get(mid)).status == "done"


@pytest.mark.asyncio
async def test_retire_fails_pending_and_rejects_send(tmp_path):
    async with _rt(tmp_path) as rt:
        await rt.create(
            "coach",
            _spec(schedule=[Wake(kind="daily", at_time=time(9), reason="r")]),
        )
        mid = await rt.send("t", "coach", "ping", {})
        done = await rt.send("t", "coach", "ping", {})
        await rt.inbox.complete(done)
        await rt.retire("coach")
        assert (await rt.get("coach")).status == "retired"
        m = await rt.inbox.get(mid)
        assert (m.status, m.last_error) == ("failed", "recipient retired")
        assert (await rt.inbox.get(done)).status == "done"
        with pytest.raises(UnknownRecipient):
            await rt.send("t", "coach", "ping", {})
        for op in (rt.pause, rt.resume, rt.retire):
            with pytest.raises(UnknownRecipient):
                await op("coach")
        cur = await rt._db.execute("SELECT COUNT(*) FROM wakes WHERE active=1")
        assert (await cur.fetchone())[0] == 0


@pytest.mark.asyncio
async def test_unknown_address_raises(tmp_path):
    async with _rt(tmp_path) as rt:
        for call in (rt.pause("x"), rt.resume("x"), rt.retire("x"), rt.rollback("x", 1)):
            with pytest.raises(UnknownRecipient):
                await call
        with pytest.raises(UnknownRecipient):
            await rt.redesign("x", _spec(2))


@pytest.mark.asyncio
async def test_redesign_with_migration(tmp_path):
    async with _rt(tmp_path) as rt:
        await rt.create("coach", _spec(state={"sessions_done": 2}))
        rec = await rt.redesign(
            "coach",
            _spec(2, V2_SCHEMA, {"sessions_done": 0, "level": "x"}),
            migrate=lambda s: {**s, "level": "beginner"},
        )
        assert rec.version == 2
        assert rec.state == {"sessions_done": 2, "level": "beginner"}
        assert rec.state_schema == V2_SCHEMA
        assert await rt.get("coach") == rec
        old_spec, old_state = await rt._store.get_version("coach", 1)
        assert old_spec.version == 1 and old_state == {"sessions_done": 2}
        _, new_state = await rt._store.get_version("coach", 2)
        assert new_state == rec.state


@pytest.mark.asyncio
async def test_redesign_syncs_wakes(tmp_path):
    async with _rt(tmp_path) as rt:
        await rt.create("coach", _spec(schedule=[Wake(kind="daily", at_time=time(9), reason="a")]))
        await rt.redesign("coach", _spec(2, schedule=[]))
        cur = await rt._db.execute("SELECT COUNT(*) FROM wakes WHERE address='coach'")
        assert (await cur.fetchone())[0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "migrate",
    [lambda s: s, lambda s: {"x": object()}, lambda s: [1]],
    ids=["schema", "json", "type"],
)
async def test_redesign_invalid_migration_changes_nothing(tmp_path, migrate):
    async with _rt(tmp_path) as rt:
        await rt.create("coach", _spec())
        before = await rt.get("coach")
        with pytest.raises(StateValidationError):
            await rt.redesign(
                "coach", _spec(2, V2_SCHEMA, {"sessions_done": 0, "level": "x"}), migrate=migrate
            )
        assert await rt.get("coach") == before
        assert await rt._store.get_version("coach", 2) is None


@pytest.mark.asyncio
async def test_redesign_requires_next_version(tmp_path):
    async with _rt(tmp_path) as rt:
        await rt.create("coach", _spec())
        for v in (1, 3):
            with pytest.raises(ValueError, match="version"):
                await rt.redesign("coach", _spec(v))
        assert (await rt.get("coach")).version == 1


@pytest.mark.asyncio
async def test_code_assistant_has_no_spec(tmp_path):
    async with _rt(tmp_path) as rt:
        await rt.register_code("echo", Echo(), state_schema=COUNT, initial_state={"count": 0})
        with pytest.raises(TypeError):
            await rt.redesign("echo", _spec(2))
        with pytest.raises(TypeError):
            await rt.rollback("echo", 1)


@pytest.mark.asyncio
async def test_rollback_creates_new_version_with_old_content(tmp_path):
    async with _rt(tmp_path) as rt:
        await rt.create("coach", _spec(prompt="old prompt"))
        await rt.redesign(
            "coach",
            _spec(2, V2_SCHEMA, {"sessions_done": 0, "level": "x"}, prompt="new prompt"),
            migrate=lambda s: {**s, "level": "pro"},
        )
        rec = await rt.rollback("coach", 1)
        assert rec.version == 3
        assert rec.spec.version == 3
        assert rec.spec.agent.system_prompt == "old prompt"
        assert rec.state == {"sessions_done": 2}
        assert rec.state_schema == V1_SCHEMA
        assert await rt.get("coach") == rec
        stored, state = await rt._store.get_version("coach", 3)
        assert stored.version == 3 and state == {"sessions_done": 2}
        assert (await rt._store.get_version("coach", 2))[0].agent.system_prompt == "new prompt"
        assert (await rt._store.get_version("coach", 1))[0].version == 1
        with pytest.raises(ValueError):
            await rt.rollback("coach", 9)


@pytest.mark.asyncio
async def test_lifecycle_events_emitted(tmp_path):
    bus = EventBus()
    seen = []
    bus.subscribe("assistant.lifecycle", lambda e: seen.append(e))
    async with _rt(tmp_path, bus=bus) as rt:
        await rt.create("coach", _spec())
        await rt.pause("coach")
        await rt.resume("coach")
        await rt.redesign("coach", _spec(2))
        await rt.rollback("coach", 1)
        await rt.retire("coach")
    assert [(e.agent_name, e.data["action"], e.data["version"]) for e in seen] == [
        ("coach", "pause", 1),
        ("coach", "resume", 1),
        ("coach", "redesign", 2),
        ("coach", "rollback", 3),
        ("coach", "retire", 3),
    ]
