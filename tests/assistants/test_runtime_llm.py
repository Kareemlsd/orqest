import json
from datetime import UTC, datetime

import pytest
from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from orqest.assistants import (
    AssistantRuntime,
    AssistantSpec,
    Contract,
    ContractRef,
    ContractRegistry,
    Message,
    Wake,
)
from orqest.assistants._db import transaction
from orqest.assistants.llm import render_wake_prompt
from orqest.assistants.store import AssistantRecord
from orqest.autonomy.factory import AgentFactory
from orqest.autonomy.spec import AgentSpec
from orqest.memory.local import LocalMemoryStore
from orqest.memory.store import MemoryEntry
from orqest.observability import EventBus

T0 = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)

TIME_REQ = Contract(
    address="planner",
    message_type="time_request",
    payload_schema={
        "type": "object",
        "properties": {"count": {"type": "integer", "minimum": 1}},
        "required": ["count"],
    },
    description="Ask the planner for free time slots.",
)
SESSIONS = {"type": "object", "properties": {"sessions_done": {"type": "integer"}}}
LIST = {"type": "object", "properties": {"got": {"type": "array"}}, "required": ["got"]}
RUNTIME_TOOLS = {"update_state", "reply_to_message", "schedule_wake"}


class Sink:  # appends {"type": m.type, **m.payload} to state["got"]
    async def handle(self, m, ctx):
        ctx.update_state({"got": ctx.state["got"] + [{"type": m.type, **m.payload}]})


def _spec(**overrides) -> AssistantSpec:
    fields = {
        "agent": AgentSpec(
            name="swimming",
            system_prompt="You coach swimming.",
            output_schema={
                "type": "object",
                "properties": {"summary": {"type": "string"}},
                "required": ["summary"],
            },
        ),
        "state_schema": SESSIONS,
        "initial_state": {"sessions_done": 0},
        "allowed_contracts": [ContractRef(address="planner", message_type="time_request")],
    }
    return AssistantSpec(**(fields | overrides))


class Script:
    """FunctionModel script: tool calls on the first model call, final output on the next."""

    def __init__(self, calls: list[tuple[str, dict]] | None = None, *, error: bool = False):
        self.calls = calls or []
        self.error = error
        self.invocations = 0
        self.function_tools: list[str] = []
        self.returns: list[ToolReturnPart] = []
        self.prompts: list[str] = []

    def respond(self, messages, info: AgentInfo) -> ModelResponse:
        self.invocations += 1
        if self.error:
            raise RuntimeError("model down")
        self.function_tools = sorted(t.name for t in info.function_tools)
        responses = sum(isinstance(m, ModelResponse) for m in messages)
        if responses == 0:
            self.prompts = [
                p.content
                for m in messages
                if isinstance(m, ModelRequest)
                for p in m.parts
                if p.part_kind == "user-prompt"
            ]
            if self.calls:
                return ModelResponse(
                    parts=[ToolCallPart(tool_name=n, args=a) for n, a in self.calls]
                )
        self.returns = [
            p
            for m in messages
            if isinstance(m, ModelRequest)
            for p in m.parts
            if isinstance(p, ToolReturnPart)
        ]
        output_tool = info.output_tools[0].name
        return ModelResponse(parts=[ToolCallPart(tool_name=output_tool, args={"summary": "ok"})])


def _contracts() -> ContractRegistry:
    reg = ContractRegistry()
    reg.register(TIME_REQ)
    return reg


def _runtime(tmp_path, script: Script, **kw) -> AssistantRuntime:
    return AssistantRuntime(
        tmp_path / "r.db",
        factory=AgentFactory(),
        contracts=_contracts(),
        model=FunctionModel(script.respond),
        clock=lambda: T0,
        **kw,
    )


async def _with_planner(rt: AssistantRuntime) -> None:
    await rt.register_code("planner", Sink(), state_schema=LIST, initial_state={"got": []})


@pytest.mark.asyncio
async def test_llm_assistant_updates_state_and_sends_contract_message(tmp_path):
    script = Script(
        [("update_state", {"patch": {"sessions_done": 1}}), ("planner__time_request", {"count": 3})]
    )
    memory = LocalMemoryStore(tmp_path / "mem.db")
    async with _runtime(tmp_path, script, memory=memory) as rt:
        await _with_planner(rt)
        await rt.create("swimming", _spec())
        mid = await rt.send("tester", "swimming", "nudge", {"note": "go"})
        assert await rt.tick() == 1
        assert (await rt.get("swimming")).state == {"sessions_done": 1}
        assert (await rt.inbox.get(mid)).status == "done"
        [req] = await rt.inbox.list(recipient="planner")
        assert (req.sender, req.type, req.payload) == ("swimming", "time_request", {"count": 3})
        assert {r.tool_name: r.content for r in script.returns}["planner__time_request"] == (
            f"queued: {req.id}"
        )
    entries = await memory.list_recent(memory_type="episodic")
    await memory.close()
    assert [(e.source_agent, json.loads(e.content)) for e in entries] == [
        ("swimming", {"summary": "ok"})
    ]


@pytest.mark.asyncio
async def test_invalid_patch_returns_error_to_model(tmp_path):
    script = Script([("update_state", {"patch": {"sessions_done": "many"}})])
    async with _runtime(tmp_path, script) as rt:
        await _with_planner(rt)
        await rt.create("swimming", _spec())
        mid = await rt.send("tester", "swimming", "nudge", {})
        assert await rt.tick() == 1
        [ret] = script.returns
        assert ret.tool_name == "update_state" and ret.content.startswith("ERROR:")
        assert (await rt.get("swimming")).state == {"sessions_done": 0}
        assert (await rt.inbox.get(mid)).status == "done"


@pytest.mark.asyncio
async def test_contract_violation_returned_as_error_string(tmp_path):
    script = Script([("planner__time_request", {"count": 0})])
    async with _runtime(tmp_path, script) as rt:
        await _with_planner(rt)
        await rt.create("swimming", _spec())
        await rt.send("tester", "swimming", "nudge", {})
        assert await rt.tick() == 1
        [ret] = script.returns
        assert ret.content.startswith("ERROR:")
        assert await rt.inbox.list(recipient="planner") == []


@pytest.mark.asyncio
async def test_spawned_assistant_only_gets_runtime_and_allowed_contract_tools(tmp_path):
    other = Contract(
        address="planner",
        message_type="cancel",
        payload_schema={"type": "object"},
        description="Not allowed for swimming.",
    )
    script = Script()
    async with _runtime(tmp_path, script) as rt:
        rt._contracts.register(other)  # registered, but not in allowed_contracts
        await _with_planner(rt)
        await rt.create("swimming", _spec())
        await rt.send("tester", "swimming", "nudge", {})
        assert await rt.tick() == 1
    assert script.function_tools == sorted(RUNTIME_TOOLS | {"planner__time_request"})


@pytest.mark.asyncio
async def test_reply_and_schedule_wake_tools(tmp_path):
    script = Script()
    async with _runtime(tmp_path, script) as rt:
        await rt.register_code("asker", Sink(), state_schema=LIST, initial_state={"got": []})
        await rt.create("swimming", _spec(allowed_contracts=[]))
        mid = await rt.send("asker", "swimming", "question", {"q": "when?"})
        script.calls = [
            (
                "reply_to_message",
                {"message_id": mid, "message_type": "answer", "payload": {"a": 1}},
            ),
            ("reply_to_message", {"message_id": "nope", "message_type": "answer", "payload": {}}),
            ("schedule_wake", {"at_iso": "2026-11-10T08:00:00+00:00", "reason": "check in"}),
            ("schedule_wake", {"at_iso": "tomorrow", "reason": "x"}),
            ("schedule_wake", {"at_iso": "2026-11-10T08:00:00", "reason": "naive"}),
        ]
        assert await rt.tick() == 1
        contents = [r.content for r in script.returns]
        [reply] = await rt.inbox.list(recipient="asker")
        assert (reply.sender, reply.type, reply.payload, reply.reply_to) == (
            "swimming",
            "answer",
            {"a": 1},
            mid,
        )
        assert contents[0] == f"queued: {reply.id}"
        assert contents[1] == "ERROR: unknown message id"
        assert not contents[2].startswith("ERROR")
        assert contents[3].startswith("ERROR:") and contents[4].startswith("ERROR:")
        async with transaction(rt._db) as db:
            cur = await db.execute("SELECT wake_json, source FROM wakes")
            rows = await cur.fetchall()
        assert [(Wake.model_validate_json(r[0]).reason, r[1]) for r in rows] == [
            ("check in", "once")
        ]


@pytest.mark.asyncio
async def test_batch_is_one_run_completing_every_message(tmp_path):
    script = Script([("update_state", {"patch": {"sessions_done": 2}})])
    async with _runtime(tmp_path, script) as rt:
        await rt.create("swimming", _spec(allowed_contracts=[]))
        ids = [await rt.send("tester", "swimming", "nudge", {"i": i}) for i in range(3)]
        assert await rt.tick() == 3
        assert script.invocations == 2  # one tool round + final output, for all three
        for i in ids:
            assert (await rt.inbox.get(i)).status == "done"
            assert i in script.prompts[0]


@pytest.mark.asyncio
async def test_model_exception_fails_whole_batch(tmp_path):
    bus = EventBus()
    dead = []
    bus.subscribe("assistant.message.dead", dead.append)
    script = Script(error=True)
    async with _runtime(tmp_path, script, bus=bus, max_attempts=1) as rt:
        await rt.create("swimming", _spec(allowed_contracts=[]))
        ids = [await rt.send("tester", "swimming", "nudge", {"i": i}) for i in range(2)]
        assert await rt.tick() == 0
        assert script.invocations == 1
        for i in ids:
            msg = await rt.inbox.get(i)
            assert msg.status == "failed" and "model down" in msg.last_error
        assert (await rt.get("swimming")).state == {"sessions_done": 0}
    assert sorted(e.data["message_id"] for e in dead) == sorted(ids)


@pytest.mark.asyncio
async def test_model_exception_retries_batch(tmp_path):
    script = Script(error=True)
    async with _runtime(tmp_path, script) as rt:
        await rt.create("swimming", _spec(allowed_contracts=[]))
        ids = [await rt.send("tester", "swimming", "nudge", {"i": i}) for i in range(2)]
        assert await rt.tick() == 0
        for i in ids:
            msg = await rt.inbox.get(i)
            assert (msg.status, msg.attempts) == ("pending", 1)


@pytest.mark.asyncio
async def test_reply_to_unknown_recipient_fails_batch_at_commit(tmp_path):
    script = Script()
    async with _runtime(tmp_path, script, max_attempts=1) as rt:
        await rt.create("swimming", _spec(allowed_contracts=[]))
        mid = await rt.send("ghost", "swimming", "question", {})
        script.calls = [
            ("update_state", {"patch": {"sessions_done": 5}}),
            ("reply_to_message", {"message_id": mid, "message_type": "answer", "payload": {}}),
        ]
        assert await rt.tick() == 0
        msg = await rt.inbox.get(mid)
        assert msg.status == "failed" and "UnknownRecipient" in msg.last_error
        assert (await rt.get("swimming")).state == {"sessions_done": 0}


@pytest.mark.asyncio
async def test_create_rejects_unknown_contract_and_duplicate_address(tmp_path):
    async with AssistantRuntime(tmp_path / "a.db", contracts=_contracts()) as rt:
        with pytest.raises(RuntimeError):
            await rt.create("swimming", _spec())
    daily = Wake(kind="daily", at_time="07:00", reason="morning")
    async with _runtime(tmp_path, Script()) as rt:
        with pytest.raises(ValueError):
            await rt.create("../bad", _spec())
        with pytest.raises(ValueError):
            await rt.create(
                "swimming",
                _spec(allowed_contracts=[ContractRef(address="planner", message_type="nope")]),
            )
        record = await rt.create("swimming", _spec(schedule=[daily]))
        assert (record.kind, record.status, record.state) == ("llm", "active", {"sessions_done": 0})
        assert await rt.get("swimming") == record
        with pytest.raises(ValueError):
            await rt.create("swimming", _spec())
        async with transaction(rt._db) as db:
            cur = await db.execute("SELECT source FROM wakes WHERE address='swimming'")
            assert [r[0] for r in await cur.fetchall()] == ["spec"]
            cur = await db.execute("SELECT version FROM assistant_versions")
            assert [r[0] for r in await cur.fetchall()] == [1]


@pytest.mark.asyncio
async def test_render_wake_prompt_sections_in_order():
    record = AssistantRecord(
        address="swimming",
        kind="llm",
        status="active",
        version=1,
        spec=_spec(),
        state={"sessions_done": 2},
        state_schema=SESSIONS,
    )
    msg = Message(
        id="m1",
        sender="planner",
        recipient="swimming",
        type="time_reply",
        payload={"slots": ["mon"]},
        reply_to="r0",
        available_at=T0,
        created_at=T0,
    )
    memories = [MemoryEntry(content="swam 2km last week", memory_type="episodic")]
    prompt = render_wake_prompt(record, [msg], memories, T0)
    heads = ["## Now", "## Your state", "## New messages", "## Relevant memories", "## How to act"]
    positions = [prompt.index(h) for h in heads]
    assert positions == sorted(positions)
    assert T0.isoformat() in prompt and '"sessions_done": 2' in prompt
    assert "- swam 2km last week" in prompt
    new_messages = prompt.split("## New messages")[1].split("## Relevant memories")[0]
    assert json.loads(new_messages) == [
        {
            "id": "m1",
            "sender": "planner",
            "type": "time_reply",
            "payload": {"slots": ["mon"]},
            "reply_to": "r0",
        }
    ]
    assert prompt.rstrip().endswith(
        "Use update_state to change your state, the contract tools to send requests, "
        "reply_to_message to answer a message, schedule_wake for reminders. "
        "Then return your output."
    )
    assert "## Relevant memories" not in render_wake_prompt(record, [msg], [], T0)
