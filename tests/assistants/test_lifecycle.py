import asyncio
from datetime import UTC, datetime, time

import pytest
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.test import TestModel

from orqest.assistants import (
    AssistantRuntime,
    AssistantSpec,
    Contract,
    ContractRef,
    ContractRegistry,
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
async def test_failed_create_emits_no_lifecycle_event(tmp_path):
    bus = EventBus()
    seen = []
    bus.subscribe("assistant.lifecycle", seen.append)
    async with _rt(tmp_path, bus=bus) as rt:
        await rt.create("coach", _spec())
        with pytest.raises(ValueError):
            await rt.create("coach", _spec())  # address taken
    assert [e.data["action"] for e in seen] == ["create"]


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
        ("coach", "create", 1),
        ("coach", "pause", 1),
        ("coach", "resume", 1),
        ("coach", "redesign", 2),
        ("coach", "rollback", 3),
        ("coach", "retire", 3),
    ]


class Gate:
    """Handler/model that parks mid-run until released."""

    def __init__(self, *, fail=False):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.fail = fail

    async def handle(self, m, ctx):
        self.started.set()
        await self.release.wait()
        if self.fail:
            raise RuntimeError("late failure")
        ctx.update_state({"count": ctx.state["count"] + 1})

    async def respond(self, messages, info):
        self.started.set()
        await self.release.wait()
        return ModelResponse(
            parts=[ToolCallPart(tool_name=info.output_tools[0].name, args={"summary": "ok"})]
        )


@pytest.mark.asyncio
async def test_redesign_waits_for_in_flight_run(tmp_path):
    gate = Gate()
    async with AssistantRuntime(
        tmp_path / "r.db",
        factory=AgentFactory(),
        model=FunctionModel(gate.respond),
        clock=lambda: T0,
    ) as rt:
        await rt.create("coach", _spec())
        mid = await rt.send("t", "coach", "ping", {})
        tick = asyncio.create_task(rt.tick())
        await gate.started.wait()
        redesign = asyncio.create_task(
            rt.redesign(
                "coach",
                _spec(2, V2_SCHEMA, {"sessions_done": 0, "level": "x"}),
                migrate=lambda s: {**s, "level": "b"},
            )
        )
        await asyncio.sleep(0.05)
        assert not redesign.done()
        gate.release.set()
        assert await tick == 1
        await redesign
        rec = await rt.get("coach")
        assert (rec.version, rec.state) == (2, {"sessions_done": 2, "level": "b"})
        assert (await rt.inbox.get(mid)).status == "done"


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True])
async def test_retire_waits_for_in_flight_run(tmp_path, fail):
    gate = Gate(fail=fail)
    async with _rt(tmp_path) as rt:
        await rt.register_code("echo", gate, state_schema=COUNT, initial_state={"count": 0})
        mid = await rt.send("t", "echo", "ping", {})
        tick = asyncio.create_task(rt.tick())
        await gate.started.wait()
        retire = asyncio.create_task(rt.retire("echo"))
        await asyncio.sleep(0.05)
        assert not retire.done()
        gate.release.set()
        await tick
        await retire
        assert (await rt.get("echo")).status == "retired"
        assert await rt.inbox.list(status="pending") == []
        assert await rt.inbox.list(status="processing") == []
        m = await rt.inbox.get(mid)
        assert m.status == ("failed" if fail else "done")
        if fail:
            assert m.last_error == "recipient retired"


@pytest.mark.asyncio
async def test_startup_fails_pending_of_retired(tmp_path):
    async with _rt(tmp_path) as rt:
        await rt.register_code("echo", Echo(), state_schema=COUNT, initial_state={"count": 0})
        mid = await rt.send("t", "echo", "ping", {})
        await rt._db.execute("UPDATE assistants SET status='retired' WHERE address='echo'")
        await rt._db.commit()
    async with _rt(tmp_path) as rt:
        m = await rt.inbox.get(mid)
        assert (m.status, m.last_error) == ("failed", "recipient retired")


def _contract(message_type, schema=None, address="planner"):
    return Contract(
        address=address,
        message_type=message_type,
        payload_schema=schema or {"type": "object"},
        description="d",
    )


def _with_refs(version, *refs):
    return _spec(version).model_copy(
        update={"allowed_contracts": [ContractRef(address="planner", message_type=r) for r in refs]}
    )


@pytest.mark.asyncio
async def test_redesign_rejects_bad_contracts(tmp_path):
    reg = ContractRegistry()
    reg.register(_contract("a.b"))
    reg.register(_contract("a_b"))  # collides with a.b as a tool name
    reg.register(_contract("x" * 70))
    async with _rt(tmp_path, contracts=reg) as rt:
        await rt.create("coach", _spec())
        for refs in (("missing",), ("a.b", "a_b"), ("x" * 70,)):
            with pytest.raises(ValueError):
                await rt.redesign("coach", _with_refs(2, *refs))
        assert (await rt.get("coach")).version == 1


@pytest.mark.asyncio
async def test_rollback_rechecks_contracts(tmp_path):
    reg = ContractRegistry()
    reg.register(_contract("ok"))
    async with _rt(tmp_path, contracts=reg) as rt:
        await rt.create("coach", _with_refs(1, "ok"))
        await rt.redesign("coach", _spec(2))
    async with _rt(tmp_path) as rt:  # restarted without the contract
        with pytest.raises(ValueError, match="not registered"):
            await rt.rollback("coach", 1)
        assert (await rt.get("coach")).version == 2


@pytest.mark.asyncio
async def test_noop_status_changes_emit_nothing(tmp_path):
    bus = EventBus()
    seen = []
    bus.subscribe("assistant.lifecycle", seen.append)
    async with _rt(tmp_path, bus=bus) as rt:
        await rt.register_code("echo", Echo(), state_schema=COUNT, initial_state={"count": 0})
        await rt.resume("echo")
        assert seen == []
        await rt.pause("echo")
        await rt.pause("echo")
        assert [e.data["action"] for e in seen] == ["pause"]


SELF_OPS = {
    "pause": lambda rt, a: rt.pause(a),
    "resume": lambda rt, a: rt.resume(a),
    "retire": lambda rt, a: rt.retire(a),
    "redesign": lambda rt, a: rt.redesign(a, _spec(2)),
    "rollback": lambda rt, a: rt.rollback(a, 1),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("op", sorted(SELF_OPS))
async def test_lifecycle_call_on_own_address_from_its_run_raises(tmp_path, op):
    errors: list[str] = []

    class SelfTarget:
        def __init__(self, rt):
            self.rt = rt

        async def handle(self, m, ctx):
            try:
                await SELF_OPS[op](self.rt, "me")
            except RuntimeError as exc:
                errors.append(str(exc))
            ctx.update_state({"count": ctx.state["count"] + 1})

    async with _rt(tmp_path) as rt:
        await rt.register_code("me", SelfTarget(rt), state_schema=COUNT, initial_state={"count": 0})
        mid = await rt.send("t", "me", "ping", {})
        assert await asyncio.wait_for(rt.tick(), timeout=2) == 1  # no deadlock
        assert (await rt.inbox.get(mid)).status == "done"
        assert (await rt.get("me")).status == "active"
    assert len(errors) == 1 and "'me'" in errors[0] and "own run" in errors[0]


@pytest.mark.asyncio
async def test_cross_address_lifecycle_call_from_a_handler_waits_for_the_target(tmp_path):
    gate = Gate()

    class Pauser:
        def __init__(self, rt):
            self.rt = rt

        async def handle(self, m, ctx):
            await gate.started.wait()  # the target's run is in flight
            pause = asyncio.create_task(self.rt.pause("target"))
            await asyncio.sleep(0.05)
            assert not pause.done()  # waits for the target's run to commit
            gate.release.set()
            await pause

    async with _rt(tmp_path) as rt:
        await rt.register_code("pauser", Pauser(rt))
        await rt.register_code("target", gate, state_schema=COUNT, initial_state={"count": 0})
        await rt.send("t", "pauser", "go", {})
        await rt.send("t", "target", "ping", {})
        assert await asyncio.wait_for(rt.tick(), timeout=2) == 2
        target = await rt.get("target")
        assert (target.status, target.state) == ("paused", {"count": 1})


@pytest.mark.asyncio
async def test_redesign_accepts_an_async_migration(tmp_path):
    async def migrate(state):
        await asyncio.sleep(0)
        return {**state, "level": "advanced"}

    async with _rt(tmp_path) as rt:
        await rt.create("coach", _spec())
        rec = await rt.redesign(
            "coach", _spec(2, V2_SCHEMA, {"sessions_done": 0, "level": "x"}), migrate=migrate
        )
        assert rec.state == {"sessions_done": 2, "level": "advanced"}
        stored = await rt.get("coach")
        assert (stored.version, stored.state) == (2, {"sessions_done": 2, "level": "advanced"})


@pytest.mark.asyncio
async def test_failing_async_migration_changes_nothing(tmp_path):
    async def migrate(state):
        raise RuntimeError("migration broke")

    async with _rt(tmp_path) as rt:
        await rt.create("coach", _spec())
        with pytest.raises(RuntimeError, match="migration broke"):
            await rt.redesign("coach", _spec(2), migrate=migrate)
        stored = await rt.get("coach")
        assert (stored.version, stored.state) == (1, {"sessions_done": 2})
        async with rt._lock_for("coach"):
            pass  # the address lock was released
