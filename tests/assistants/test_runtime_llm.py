import json
from datetime import UTC, datetime, timedelta

import pytest
from loguru import logger
from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from orqest.assistants import (
    AssistantRuntime,
    AssistantSpec,
    Contract,
    ContractRef,
    ContractRegistry,
    Message,
    UnknownRecipient,
    Wake,
)
from orqest.assistants._db import transaction
from orqest.assistants.llm import HOW_TO_ACT, REPLY_NOTE, SEND_NOTE, render_wake_prompt
from orqest.assistants.store import AssistantRecord, AssistantStore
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
RUNTIME_TOOLS = {
    "update_state",
    "reply_to_message",
    "schedule_wake",
    "publish_view",
    "show_artifact",
    "dismiss_artifact",
    "describe_blocks",
}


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


def _runtime(tmp_path, script: Script, *, clock=lambda: T0, contracts=None, **kw):
    return AssistantRuntime(
        tmp_path / "r.db",
        factory=AgentFactory(),
        contracts=_contracts() if contracts is None else contracts,
        model=FunctionModel(script.respond),
        clock=clock,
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
            f"queued: {req.id} {SEND_NOTE}"
        )
    entries = await memory.list_recent(memory_type="episodic")
    await memory.close()
    assert [(e.source_agent, e.content) for e in entries] == [
        ("swimming", '[nudge] {"summary":"ok"}')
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
            ("schedule_wake", {"at_iso": T0.isoformat(), "reason": "now is not the future"}),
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
        assert contents[0] == f"queued: {reply.id} {REPLY_NOTE}"
        assert contents[1] == "ERROR: unknown message id"
        assert not contents[2].startswith("ERROR")
        assert all(c.startswith("ERROR:") for c in contents[3:6])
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
async def test_reply_to_non_assistant_sender_is_a_tool_error(tmp_path):
    script = Script()
    async with _runtime(tmp_path, script, max_attempts=1) as rt:
        await rt.create("swimming", _spec(allowed_contracts=[]))
        mid = await rt.send("ghost", "swimming", "question", {})
        script.calls = [
            ("update_state", {"patch": {"sessions_done": 5}}),
            ("reply_to_message", {"message_id": mid, "message_type": "answer", "payload": {}}),
        ]
        assert await rt.tick() == 1
        assert script.returns[1].content == "ERROR: 'ghost' cannot receive messages — do not retry"
        assert '"reply_with": []' in script.prompts[0]
        assert (await rt.inbox.get(mid)).status == "done"
        assert (await rt.get("swimming")).state == {"sessions_done": 5}
        assert await rt.inbox.list(recipient="ghost") == []


@pytest.mark.asyncio
async def test_contract_to_retired_target_is_a_tool_error(tmp_path):
    script = Script([("planner__time_request", {"count": 3})])
    async with _runtime(tmp_path, script) as rt:
        await _with_planner(rt)
        await rt.create("swimming", _spec())
        async with transaction(rt._db) as db:
            await AssistantStore(db).set_status("planner", "retired")
        mid = await rt.send("tester", "swimming", "nudge", {})
        assert await rt.tick() == 1
        assert (
            script.returns[0].content == "ERROR: 'planner' cannot receive messages — do not retry"
        )
        assert (await rt.inbox.get(mid)).status == "done"
        assert await rt.inbox.list(recipient="planner") == []


@pytest.mark.asyncio
async def test_poison_message_is_isolated_from_batch_siblings(tmp_path):
    now = [T0]

    class PoisonScript(Script):
        def respond(self, messages, info):
            if any("poison" in p for p in self._user_prompts(messages)):
                self.invocations += 1
                raise RuntimeError("poisoned")
            return super().respond(messages, info)

        @staticmethod
        def _user_prompts(messages):
            return [
                p.content
                for m in messages
                if isinstance(m, ModelRequest)
                for p in m.parts
                if p.part_kind == "user-prompt"
            ]

    bus = EventBus()
    dead = []
    bus.subscribe("assistant.message.dead", dead.append)
    script = PoisonScript()
    async with _runtime(tmp_path, script, clock=lambda: now[0], max_attempts=2, bus=bus) as rt:
        await rt.create("swimming", _spec(allowed_contracts=[]))
        ids = [
            await rt.send("tester", "swimming", "nudge", {"kind": k})
            for k in ("fine", "poison", "fine")
        ]
        for _ in range(6):
            await rt.tick()
            now[0] += timedelta(hours=1)
        statuses = [(await rt.inbox.get(i)).status for i in ids]
    assert statuses == ["done", "failed", "done"]
    assert [e.data["message_id"] for e in dead] == [ids[1]]


@pytest.mark.asyncio
async def test_llm_record_with_unregistered_contract_is_not_claimed(tmp_path):
    logs: list[str] = []
    sink = logger.add(lambda m: logs.append(str(m)), level="WARNING")
    try:
        async with _runtime(tmp_path, Script()) as rt:
            await _with_planner(rt)
            await rt.create("swimming", _spec())
        script = Script()
        async with _runtime(tmp_path, script, contracts=ContractRegistry()) as rt:
            mid = await rt.send("tester", "swimming", "nudge", {})
            assert await rt.tick() == 0
            assert await rt.tick() == 0  # warned once per (address, reason), not per tick
            msg = await rt.inbox.get(mid)
            assert (msg.status, msg.attempts) == ("pending", 0)
            assert script.invocations == 0
    finally:
        logger.remove(sink)
    assert sum("planner/time_request" in line for line in logs) == 1


@pytest.mark.asyncio
async def test_llm_record_without_spec_is_not_claimed(tmp_path):
    async with _runtime(tmp_path, Script()) as rt:
        async with transaction(rt._db) as db:
            await AssistantStore(db).insert(
                AssistantRecord(address="broken", kind="llm", status="active", version=1, state={})
            )
        mid = await rt.send("tester", "broken", "nudge", {})
        assert await rt.tick() == 0
        msg = await rt.inbox.get(mid)
        assert (msg.status, msg.attempts) == ("pending", 0)


@pytest.mark.asyncio
async def test_memory_from_one_wake_is_recalled_on_the_next(tmp_path):
    memory = LocalMemoryStore(tmp_path / "mem.db")
    script = Script()
    try:
        async with _runtime(tmp_path, script, memory=memory) as rt:
            await rt.create("swimming", _spec(allowed_contracts=[]))
            await rt.send("tester", "swimming", "nudge", {"note": "first"})
            assert await rt.tick() == 1
            assert "## Relevant memories" not in script.prompts[0]
            await rt.send("tester", "swimming", "nudge", {"note": "second"})
            assert await rt.tick() == 1
        memories = script.prompts[0].split("## Relevant memories")[1].split("## How to act")[0]
        assert '- [nudge] {"summary":"ok"}' in memories
    finally:
        await memory.close()


@pytest.mark.asyncio
async def test_create_rejects_bad_contract_tools(tmp_path):
    long_type = "t" * 63
    bad = {
        "collision": [("b", "c.d", {"type": "object"}), ("b", "c_d", {"type": "object"})],
        "too long": [("b", long_type, {"type": "object"})],
        "not object": [("b", "s", {"type": "string"})],
    }
    for case, contracts in bad.items():
        reg = ContractRegistry()
        for address, mtype, schema in contracts:
            reg.register(
                Contract(address=address, message_type=mtype, payload_schema=schema, description="")
            )
        refs = [ContractRef(address=a, message_type=t) for a, t, _ in contracts]
        case_dir = tmp_path / case.replace(" ", "_")
        case_dir.mkdir()
        async with _runtime(case_dir, Script(), contracts=reg) as rt:
            with pytest.raises(ValueError):
                await rt.create("swimming", _spec(allowed_contracts=refs))
            with pytest.raises(UnknownRecipient):
                await rt.get("swimming")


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
    known = frozenset({"swimming"})
    prompt = render_wake_prompt(
        record, [msg], memories, T0, known_addresses=known, contracts=_contracts()
    )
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
            "reply_with": [],
        }
    ]
    assert prompt.rstrip().endswith(f"## How to act\n{HOW_TO_ACT}")
    assert "## Relevant memories" not in render_wake_prompt(
        record, [msg], [], T0, known_addresses=known, contracts=_contracts()
    )


def _reply_with(record: AssistantRecord, contracts: ContractRegistry, sender: str, known) -> object:
    msg = Message(
        id="m1",
        sender=sender,
        recipient="swimming",
        type="info",
        payload={},
        available_at=T0,
        created_at=T0,
    )
    prompt = render_wake_prompt(
        record, [msg], [], T0, known_addresses=frozenset(known), contracts=contracts
    )
    assert "can_reply" not in prompt
    new_messages = prompt.split("## New messages")[1].split("## How to act")[0]
    [shown] = json.loads(new_messages)
    return shown["reply_with"]


@pytest.mark.asyncio
async def test_wake_prompt_reply_with_per_sender():
    """reply_with: [] unreachable, allowed types for a contracted sender, "any" otherwise."""
    contracts = _contracts()
    contracts.register(CANCEL_ALL)  # registered for planner but not allowed
    contracts.register(
        Contract(
            address="places",
            message_type="search",
            payload_schema={"type": "object"},
            description="Search places.",
        )
    )
    refs = [
        ContractRef(address="planner", message_type="time_request"),
        ContractRef(address="planner", message_type="cancel_all_events"),
    ]
    record = AssistantRecord(
        address="swimming",
        kind="llm",
        status="active",
        version=1,
        spec=_spec(allowed_contracts=list(reversed(refs))),
        state={"sessions_done": 0},
        state_schema=SESSIONS,
    )
    known = {"swimming", "planner", "places", "nick"}
    assert _reply_with(record, contracts, "ghost", known) == []
    assert _reply_with(record, contracts, "planner", known) == [
        "cancel_all_events",
        "time_request",
    ]
    assert _reply_with(record, contracts, "places", known) == []  # contracted, none allowed
    assert _reply_with(record, contracts, "nick", known) == "any"
    assert _reply_with(record, contracts, "planner", {"swimming"}) == []  # unreachable wins


def test_how_to_act_says_informational_messages_need_no_reply():
    assert "need no reply" in HOW_TO_ACT
    assert "reply_with" in HOW_TO_ACT


CANCEL_ALL = Contract(
    address="planner",
    message_type="cancel_all_events",
    payload_schema={"type": "object"},
    description="Cancel every event.",
)


@pytest.mark.asyncio
async def test_reply_cannot_bypass_allowed_contracts(tmp_path):
    """Replies to a contracted sender are limited to the assistant's allowed_contracts."""
    contracts = _contracts()
    contracts.register(CANCEL_ALL)
    script = Script()
    async with _runtime(tmp_path, script, contracts=contracts) as rt:
        await _with_planner(rt)
        await rt.create("swimming", _spec())
        mid = await rt.send("planner", "swimming", "time_booked", {})
        script.calls = [
            (
                "reply_to_message",
                {"message_id": mid, "message_type": "cancel_all_events", "payload": {}},
            ),
            (
                "reply_to_message",
                {"message_id": mid, "message_type": "time_request", "payload": {"count": 1}},
            ),
        ]
        assert await rt.tick() == 1
        blocked, allowed = (r.content for r in script.returns)
        assert blocked == (
            "ERROR: replying 'cancel_all_events' to 'planner' is not in your allowed_contracts"
            " — this message needs no reply; do not retry"
        )
        [reply] = await rt.inbox.list(recipient="planner")
        assert allowed == f"queued: {reply.id} {REPLY_NOTE}"
        assert (reply.type, reply.payload, reply.reply_to) == ("time_request", {"count": 1}, mid)


@pytest.mark.asyncio
async def test_schedule_wake_is_capped_per_run(tmp_path):
    at = (T0 + timedelta(hours=1)).isoformat()
    script = Script([("schedule_wake", {"at_iso": at, "reason": f"r{i}"}) for i in range(12)])
    async with _runtime(tmp_path, script) as rt:
        await rt.create("swimming", _spec(allowed_contracts=[]))
        await rt.send("tester", "swimming", "nudge", {})
        assert await rt.tick() == 1
        contents = [r.content for r in script.returns]
        assert all(c.startswith("scheduled:") for c in contents[:10])
        assert all(c.startswith("ERROR:") and "10" in c for c in contents[10:])
        async with transaction(rt._db) as db:
            cur = await db.execute("SELECT COUNT(*) FROM wakes WHERE source='once'")
            assert (await cur.fetchone())[0] == 10


@pytest.mark.asyncio
async def test_corrupt_record_does_not_stop_the_tick(tmp_path):
    logs: list[str] = []
    sink = logger.add(lambda m: logs.append(str(m)), level="WARNING")
    script = Script()
    try:
        async with _runtime(tmp_path, script) as rt:
            await _with_planner(rt)
            await rt.register_code("broken", Sink(), initial_state={"got": []})
            await rt.register_code("other", Sink(), initial_state={"got": []})
            await rt.create("swimming", _spec())
            broken_id = await rt.send("tester", "broken", "nudge", {})
            ids = [
                await rt.send("tester", "swimming", "nudge", {}),
                await rt.send("tester", "other", "nudge", {}),
            ]
            async with transaction(rt._db) as db:
                await db.execute("UPDATE assistants SET state_json='{oops' WHERE address='broken'")
            assert await rt.tick() == 2
            assert await rt.tick() == 0
            for i in ids:
                assert (await rt.inbox.get(i)).status == "done"
            assert (await rt.inbox.get(broken_id)).status == "pending"
    finally:
        logger.remove(sink)
    assert sum("'broken'" in line and "decode" in line for line in logs) == 1
