"""Compartments in the assistant runtime: tools by grant and an outgoing leak check."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st
from loguru import logger
from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import UsageLimits

from orqest.assistants import (
    AssistantRuntime,
    AssistantSpec,
    Contract,
    ContractRef,
    ContractRegistry,
    WakeContext,
)
from orqest.assistants.llm import NEARLY_OUT, NO_OWNER_TURN, build_runtime_tools, outgoing_text
from orqest.assistants.store import AssistantRecord
from orqest.autonomy.factory import AgentFactory
from orqest.autonomy.spec import AgentSpec
from orqest.compartments import CompartmentDenied, Keeper, Pointer
from orqest.compartments.keeper import _normalized
from orqest.memory.local import LocalMemoryStore
from orqest.observability import EventBus
from orqest.ui.registry import default_registry
from tests.compartments.test_keeper import cipher_for

T0 = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
SECRET = "UNIQUE-SECRET-123"
OWNERS = frozenset({"owner"})
READING = {"compartment_read", "compartment_prepare_release"}
WRITING = {"compartment_write", "compartment_delete"}
MISSING_ID = "f" * 32
LEAK = (
    "ERROR: this would reveal stored private information ({}); "
    "say what changed, not the private detail"
)


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now


class Sink:
    """Accepts anything; what it received is in the inbox."""

    async def handle(self, message, ctx) -> None:
        return None


class Scripted:
    """One response per model request: tool calls, then the output.

    ``before[n]`` runs just before request ``n`` of a run is answered. Everything
    a model was sent or returned is kept across wakes.
    """

    def __init__(
        self,
        steps: list[list[tuple[str, dict]]] | None = None,
        *,
        summary: str = "ok",
        before: dict[int, Callable[[], Awaitable[None]]] | None = None,
    ) -> None:
        self.steps = steps or []
        self.summary = summary
        self.before = before or {}
        self.tools: list[str] = []  # tool names on the latest request
        self.schemas: dict[str, dict] = {}
        self.prompts: list[str] = []
        self.returned: list[ToolReturnPart] = []

    async def respond(self, messages, info: AgentInfo) -> ModelResponse:
        n = sum(isinstance(m, ModelResponse) for m in messages) + 1
        if n in self.before:
            await self.before[n]()
        self.tools = sorted(t.name for t in info.function_tools)
        self.schemas = {t.name: t.parameters_json_schema for t in info.function_tools}
        last = messages[-1]
        if isinstance(last, ModelRequest):
            for part in last.parts:
                if part.part_kind == "user-prompt":
                    self.prompts.append(part.content)
                if isinstance(part, ToolReturnPart):
                    self.returned.append(part)
        if n <= len(self.steps):
            return ModelResponse(
                parts=[ToolCallPart(tool_name=t, args=a) for t, a in self.steps[n - 1]]
            )
        return ModelResponse(
            parts=[
                ToolCallPart(tool_name=info.output_tools[0].name, args={"summary": self.summary})
            ]
        )

    def results(self, tool: str) -> list[str]:
        return [p.content for p in self.returned if p.tool_name == tool]


def _spec() -> AssistantSpec:
    return AssistantSpec(
        agent=AgentSpec(
            name="specialist",
            system_prompt="You help.",
            output_schema={
                "type": "object",
                "properties": {"summary": {"type": "string"}},
                "required": ["summary"],
            },
        ),
        allowed_contracts=[
            ContractRef(address="planner", message_type="note"),
            ContractRef(address="other", message_type="note"),
        ],
        state_schema={"type": "object"},
        initial_state={},
    )


def _contracts() -> ContractRegistry:
    registry = ContractRegistry()
    for address in ("planner", "other"):
        registry.register(
            Contract(
                address=address,
                message_type="note",
                payload_schema={"type": "object"},
                description="Tell it something.",
            )
        )
    return registry


@asynccontextmanager
async def world(
    tmp_path: Path,
    script: Scripted,
    *,
    is_owner_turn: Callable[[str], Awaitable[bool]] | None = None,
    **kw: Any,
) -> AsyncIterator[tuple[AssistantRuntime, Keeper]]:
    """An open keeper and runtime, wired as an application wires them."""
    runtime: list[AssistantRuntime] = []

    async def turn_in_progress(turn_id: str) -> bool:
        return await runtime[0].is_owner_turn(turn_id, OWNERS)

    async with Keeper(
        tmp_path / "k.db", cipher_for=cipher_for, is_owner_turn=is_owner_turn or turn_in_progress
    ) as keeper:
        rt = AssistantRuntime(
            tmp_path / "r.db",
            factory=AgentFactory(),
            contracts=_contracts(),
            model=FunctionModel(script.respond),
            clock=kw.pop("clock", lambda: T0),
            keeper=keeper,
            owner_senders=kw.pop("owner_senders", OWNERS),
            run_timeout_s=30,
            **kw,
        )
        runtime.append(rt)
        async with rt:
            await rt.register_code("planner", Sink())
            await rt.create("a", _spec())
            yield rt, keeper


async def stored(
    keeper: Keeper, value: dict[str, Any] | None = None, *, access: Any = "read_write"
) -> Pointer:
    await keeper.grant("a", "c", "read_write", approved_by="owner")
    pointer = await keeper.write("a", "c", "note", value or {"text": SECRET})
    if access != "read_write":
        await keeper.grant("a", "c", access, approved_by="owner")
    return pointer


async def wake(rt: AssistantRuntime, sender: str = "friend") -> str:
    message_id = await rt.send(sender, "a", "nudge", {})
    assert await rt.tick() == 1
    return message_id


def strip_nudge(result: str) -> str:
    return result.split(" [wake nearly out")[0]


@pytest.fixture
def logs() -> Iterator[list[str]]:
    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(str(m)), level="TRACE", format="{message} {extra}")
    yield lines
    logger.remove(sink)


# Which tools an assistant gets


@pytest.mark.asyncio
async def test_no_grant_means_no_tools(tmp_path):
    script = Scripted()
    async with world(tmp_path, script) as (rt, keeper):
        await keeper.grant("somebody-else", "c", "read_write", approved_by="owner")
        await wake(rt)
    assert not [t for t in script.tools if t.startswith("compartment")]
    assert "update_state" in script.tools
    assert "ompartment" not in script.prompts[0]


@pytest.mark.parametrize(
    ("access", "tools"),
    [("read", READING), ("write", WRITING), ("read_write", READING | WRITING)],
)
@pytest.mark.asyncio
async def test_the_tools_follow_the_access_level(tmp_path, access, tools):
    script = Scripted()
    async with world(tmp_path, script) as (rt, keeper):
        await keeper.grant("a", "c", access, approved_by="owner")
        await wake(rt)
    assert {t for t in script.tools if t.startswith("compartment")} == tools


@pytest.mark.asyncio
async def test_the_prompt_names_the_compartments_of_a_granted_assistant(tmp_path):
    script = Scripted()
    async with world(tmp_path, script) as (rt, keeper):
        await keeper.grant("a", "alpha", "read", approved_by="owner")
        await keeper.grant("a", "beta", "write", approved_by="owner")
        await wake(rt)
    prompt = script.prompts[0]
    assert "## Your compartments\n- alpha: read\n- beta: write\n" in prompt
    assert prompt.index("## Your compartments") < prompt.index("## How to act")


@pytest.mark.asyncio
async def test_no_tool_takes_an_actor_and_the_owners_powers_are_never_tools(tmp_path):
    script = Scripted()
    async with world(tmp_path, script) as (rt, keeper):
        await keeper.grant("a", "c", "read_write", approved_by="owner")
        await wake(rt)
    assert set(script.schemas["compartment_read"]["properties"]) == {
        "compartment",
        "record_id",
        "limit",
    }
    assert set(script.schemas["compartment_write"]["properties"]) == {
        "compartment",
        "label",
        "value",
    }
    assert set(script.schemas["compartment_prepare_release"]["properties"]) == {
        "compartment",
        "record_id",
    }
    assert set(script.schemas["compartment_delete"]["properties"]) == {"record_id"}
    for power in ("grant", "revoke", "redeem", "audit", "leak_check"):
        assert not [t for t in script.tools if power in t]


# Reading


@pytest.mark.asyncio
async def test_granted_assistant_reads_on_a_scheduled_wake(tmp_path):
    script = Scripted([[("compartment_read", {"compartment": "c"})]])
    clock = Clock()
    async with world(tmp_path, script, clock=clock) as (rt, keeper):
        pointer = await stored(keeper)
        await rt.schedule_once("a", T0 + timedelta(hours=1), "review")
        clock.now = T0 + timedelta(hours=2)
        assert await rt.tick() == 1
        events = await keeper.audit(compartment="c")
    [result] = script.results("compartment_read")
    [record] = json.loads(result)
    assert record["value"] == {"text": SECRET}
    assert record["record_id"] == pointer.record_id
    assert record["label"] == "note"
    reads = [e for e in events if e.action == "read"]
    assert [(e.actor, e.record_id, e.allowed) for e in reads] == [("a", pointer.record_id, True)]


@pytest.mark.asyncio
async def test_read_takes_a_record_id_and_a_limit(tmp_path):
    script = Scripted()
    async with world(tmp_path, script) as (rt, keeper):
        first = await stored(keeper)
        await keeper.write("a", "c", "later", {"text": "another-value"})
        script.steps = [
            [
                ("compartment_read", {"compartment": "c", "record_id": first.record_id}),
                ("compartment_read", {"compartment": "c", "limit": 1}),
            ]
        ]
        await wake(rt)
    by_id, newest = (json.loads(r) for r in script.results("compartment_read"))
    assert [r["label"] for r in by_id] == ["note"]
    assert [r["label"] for r in newest] == ["later"]


@pytest.mark.asyncio
async def test_a_read_keeps_non_ascii_readable(tmp_path):
    script = Scripted([[("compartment_read", {"compartment": "c"})]])
    async with world(tmp_path, script) as (rt, keeper):
        await stored(keeper, {"text": "Café Müller"})
        await wake(rt)
    assert "Café Müller" in script.results("compartment_read")[0]


# Grants changing


@pytest.mark.asyncio
async def test_revoke_between_wakes_removes_the_tool(tmp_path):
    script = Scripted()
    async with world(tmp_path, script) as (rt, keeper):
        await stored(keeper)
        await wake(rt)
        assert READING <= set(script.tools)
        await keeper.revoke("a", "c")
        await wake(rt)
    assert not [t for t in script.tools if t.startswith("compartment")]


@pytest.mark.asyncio
async def test_revoke_during_a_run_is_refused_and_audited(tmp_path):
    script = Scripted(
        [[("update_state", {"patch": {"x": 1}})], [("compartment_read", {"compartment": "c"})]]
    )
    async with world(tmp_path, script) as (rt, keeper):
        await stored(keeper)

        async def revoke() -> None:
            await keeper.revoke("a", "c")

        script.before[2] = revoke
        await wake(rt)
        events = await keeper.audit(compartment="c")
    [result] = script.results("compartment_read")
    assert result.startswith("ERROR: ")
    assert SECRET not in result
    denied = [e for e in events if e.action == "read" and not e.allowed]
    assert [(e.actor, e.reason) for e in denied] == [("a", "no read grant")]


# Errors the model can read


@pytest.mark.parametrize(
    ("call", "expected"),
    [
        ({"compartment": "c", "record_id": MISSING_ID}, "ERROR: no such record"),
        ({"compartment": "not-granted"}, None),
        ({"compartment": "../" + SECRET}, "ERROR: malformed name"),
        ({"compartment": "c", "record_id": "not an id " + SECRET}, "ERROR: malformed name"),
        ({"compartment": "c", "limit": 0}, "ERROR: limit must be at least 1"),
    ],
)
@pytest.mark.asyncio
async def test_a_failed_read_is_an_error_string(tmp_path, call, expected):
    script = Scripted([[("compartment_read", call)]])
    async with world(tmp_path, script) as (rt, keeper):
        await stored(keeper)
        message_id = await wake(rt)
        assert (await rt.inbox.get(message_id)).status == "done"
    [result] = script.results("compartment_read")
    assert result.startswith("ERROR: ")
    assert SECRET not in result
    if expected is not None:
        assert result == expected


@pytest.mark.asyncio
async def test_a_corrupt_record_is_an_error_string_on_read(tmp_path, logs):
    script = Scripted([[("compartment_read", {"compartment": "c"})]])
    async with world(tmp_path, script) as (rt, keeper):
        pointer = await stored(keeper)
        _corrupt(tmp_path)
        await wake(rt)
    [result] = script.results("compartment_read")
    assert result.startswith("ERROR: ")
    assert pointer.record_id in result
    assert SECRET not in result


def _corrupt(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "k.db")
    with conn:
        conn.execute("UPDATE records SET sealed = x'00'")
    conn.close()


# Writing and deleting


@pytest.mark.asyncio
async def test_write_stores_under_the_runtimes_name_and_echoes_no_value(tmp_path):
    script = Scripted(
        [[("compartment_write", {"compartment": "c", "label": "note", "value": {"t": SECRET}})]]
    )
    async with world(tmp_path, script) as (rt, keeper):
        await keeper.grant("a", "c", "write", approved_by="owner")
        await wake(rt)
        [pointer] = await keeper.pointers("c")
    assert pointer.created_by == "a"
    assert script.results("compartment_write") == [f"stored: {pointer.record_id}"]


@pytest.mark.parametrize(
    "call",
    [
        {"compartment": "c", "label": "   ", "value": {"t": "x"}},  # blank label
        {"compartment": "c", "label": SECRET, "value": {"t": SECRET}},  # the value in the label
        {"compartment": "not-granted", "label": "note", "value": {"t": "x"}},
        {"compartment": "../bad", "label": "note", "value": {"t": "x"}},
    ],
)
@pytest.mark.asyncio
async def test_a_refused_write_is_an_error_string(tmp_path, call):
    script = Scripted([[("compartment_write", call)]])
    async with world(tmp_path, script) as (rt, keeper):
        await keeper.grant("a", "c", "write", approved_by="owner")
        await wake(rt)
        assert await keeper.pointers("c") == []
    [result] = script.results("compartment_write")
    assert result.startswith("ERROR: ")
    assert SECRET not in result


@pytest.mark.asyncio
async def test_delete_really_removes_the_record(tmp_path):
    script = Scripted()
    async with world(tmp_path, script) as (rt, keeper):
        pointer = await stored(keeper)
        script.steps = [[("compartment_delete", {"record_id": pointer.record_id})]]
        await wake(rt)
        assert await keeper.pointers("c") == []
        [event, *_] = await keeper.audit(compartment="c")
    assert script.results("compartment_delete") == [f"deleted: {pointer.record_id}"]
    assert (event.actor, event.action, event.allowed) == ("a", "delete", True)


@pytest.mark.parametrize("record_id", [MISSING_ID, "not an id"])
@pytest.mark.asyncio
async def test_a_failed_delete_is_an_error_string(tmp_path, record_id):
    script = Scripted([[("compartment_delete", {"record_id": record_id})]])
    async with world(tmp_path, script) as (rt, keeper):
        await keeper.grant("a", "c", "write", approved_by="owner")
        await wake(rt)
    [result] = script.results("compartment_delete")
    assert result.startswith("ERROR: ")


@pytest.mark.asyncio
async def test_delete_in_a_compartment_it_cannot_write_is_refused(tmp_path):
    script = Scripted()
    async with world(tmp_path, script) as (rt, keeper):
        await keeper.grant("writer", "c", "write", approved_by="owner")
        pointer = await keeper.write("writer", "c", "note", {"t": "x"})
        await keeper.grant("a", "other-place", "write", approved_by="owner")
        script.steps = [[("compartment_delete", {"record_id": pointer.record_id})]]
        await wake(rt)
        assert len(await keeper.pointers("c")) == 1
    assert script.results("compartment_delete")[0].startswith("ERROR: ")


# Release


@pytest.mark.asyncio
async def test_prepare_release_returns_only_a_ticket_id(tmp_path):
    script = Scripted()
    async with world(tmp_path, script) as (rt, keeper):
        pointer = await stored(keeper)
        script.steps = [
            [
                (
                    "compartment_prepare_release",
                    {"compartment": "c", "record_id": pointer.record_id},
                )
            ]
        ]
        message_id = await wake(rt, sender="owner")
        [ticket_id] = script.results("compartment_prepare_release")
        assert SECRET not in ticket_id
        assert " " not in ticket_id
        record = await keeper.redeem(ticket_id, confirmed_by="owner-verified")
        assert record.value == {"text": SECRET}
    assert _ticket_turns(tmp_path) == [message_id]


def _ticket_turns(tmp_path: Path) -> list[str]:
    conn = sqlite3.connect(tmp_path / "k.db")
    with conn:
        rows = conn.execute("SELECT owner_turn_id FROM tickets").fetchall()
    conn.close()
    return [r[0] for r in rows]


def _release_call(pointer: Pointer) -> list[list[tuple[str, dict]]]:
    args = {"compartment": "c", "record_id": pointer.record_id}
    return [[("compartment_prepare_release", args)]]


@pytest.mark.asyncio
async def test_a_batch_with_several_owner_messages_uses_the_most_recent(tmp_path):
    script = Scripted()
    async with world(tmp_path, script) as (rt, keeper):
        script.steps = _release_call(await stored(keeper))
        await rt.send("owner", "a", "nudge", {})
        newest = await rt.send("owner", "a", "nudge", {})
        await rt.send("friend", "a", "nudge", {})
        assert await rt.tick() == 3
    assert _ticket_turns(tmp_path) == [newest]


@pytest.mark.asyncio
async def test_a_wake_with_no_owner_message_cannot_prepare_a_release(tmp_path):
    script = Scripted()
    async with world(tmp_path, script) as (rt, keeper):
        script.steps = _release_call(await stored(keeper))
        await wake(rt, sender="friend")
    assert script.results("compartment_prepare_release") == [NO_OWNER_TURN]
    assert _ticket_turns(tmp_path) == []


@pytest.mark.asyncio
async def test_a_scheduled_wake_cannot_prepare_a_release(tmp_path):
    script = Scripted()
    clock = Clock()
    async with world(tmp_path, script, clock=clock) as (rt, keeper):
        script.steps = _release_call(await stored(keeper))
        await rt.schedule_once("a", T0 + timedelta(hours=1), "review")
        clock.now = T0 + timedelta(hours=2)
        assert await rt.tick() == 1
    assert script.results("compartment_prepare_release") == [NO_OWNER_TURN]
    assert _ticket_turns(tmp_path) == []


@pytest.mark.asyncio
async def test_no_owner_message_is_refused_even_if_the_callback_accepts_anything(tmp_path):
    async def accepts_anything(_: str) -> bool:
        return True

    script = Scripted()
    async with world(tmp_path, script, is_owner_turn=accepts_anything) as (rt, keeper):
        script.steps = _release_call(await stored(keeper))
        await wake(rt, sender="friend")
    assert script.results("compartment_prepare_release") == [NO_OWNER_TURN]
    assert _ticket_turns(tmp_path) == []


@pytest.mark.asyncio
async def test_no_owner_senders_means_no_wake_can_prepare_a_release(tmp_path):
    script = Scripted()
    async with world(tmp_path, script, owner_senders=frozenset()) as (rt, keeper):
        script.steps = _release_call(await stored(keeper))
        await wake(rt, sender="owner")
    assert script.results("compartment_prepare_release") == [NO_OWNER_TURN]
    assert _ticket_turns(tmp_path) == []


@pytest.mark.asyncio
async def test_a_past_owner_message_is_refused(tmp_path):
    script = Scripted()
    async with world(tmp_path, script) as (rt, keeper):
        pointer = await stored(keeper)
        past = await wake(rt, sender="owner")
        assert await rt.is_owner_turn(past, OWNERS) is False
        with pytest.raises(CompartmentDenied):
            await keeper.prepare_release("a", "c", pointer.record_id, owner_turn_id=past)
    assert _ticket_turns(tmp_path) == []


@pytest.mark.asyncio
async def test_is_owner_turn_means_the_turn_in_progress(tmp_path):
    seen: dict[str, bool] = {}
    script = Scripted()
    async with world(tmp_path, script) as (rt, _):
        owner_msg = await rt.send("owner", "a", "nudge", {})
        friend_msg = await rt.send("friend", "a", "nudge", {})
        waiting = await rt.send("owner", "planner", "note", {})

        assert await rt.is_owner_turn(owner_msg, OWNERS) is False  # not claimed yet

        async def look() -> None:
            seen["owner"] = await rt.is_owner_turn(owner_msg, OWNERS)
            seen["friend"] = await rt.is_owner_turn(friend_msg, OWNERS)
            seen["other senders"] = await rt.is_owner_turn(owner_msg, frozenset({"someone"}))
            seen["missing"] = await rt.is_owner_turn("no-such-message", OWNERS)

        script.before[1] = look
        await rt.tick()
        assert await rt.is_owner_turn(owner_msg, OWNERS) is False  # finished
        assert await rt.is_owner_turn(waiting, OWNERS) is False
    assert seen == {"owner": True, "friend": False, "other senders": False, "missing": False}


# The leak check


async def _send(
    tmp_path: Path, stored_value: dict[str, Any], tool: str, args: dict[str, Any]
) -> tuple[str, list[Any]]:
    """Store a value, have the model call a sending tool; its result and what was delivered."""
    script = Scripted([[(tool, args)]])
    async with world(tmp_path, script) as (rt, keeper):
        await stored(keeper, stored_value)
        await rt.register_code("friend", Sink())
        await wake(rt)
        await rt.tick()
        delivered = await rt.inbox.list(recipient="planner") + await rt.inbox.list(
            recipient="friend"
        )
    [result] = script.results(tool)
    return result, delivered


@pytest.mark.asyncio
async def test_send_with_a_stored_value_is_refused(tmp_path):
    result, delivered = await _send(
        tmp_path, {"text": SECRET}, "planner__note", {"text": f"it is {SECRET.lower()}!"}
    )
    assert result == LEAK.format("note")
    assert delivered == []


@pytest.mark.asyncio
async def test_a_refused_send_is_audited_without_the_value(tmp_path):
    script = Scripted([[("planner__note", {"text": SECRET})]])
    async with world(tmp_path, script) as (rt, keeper):
        pointer = await stored(keeper)
        await wake(rt)
        events = await keeper.audit(compartment="c")
    hits = [e for e in events if e.action == "leak_check"]
    assert [(e.actor, e.record_id, e.allowed) for e in hits] == [("a", pointer.record_id, False)]
    assert SECRET not in hits[0].reason


@pytest.mark.asyncio
async def test_every_label_hit_is_named(tmp_path):
    script = Scripted()
    async with world(tmp_path, script) as (rt, keeper):
        await stored(keeper)
        await keeper.write("a", "c", "another", {"text": "second-value"})
        script.steps = [[("planner__note", {"text": f"{SECRET} and second-value"})]]
        await wake(rt)
    assert script.results("planner__note") == [LEAK.format("another, note")]


@pytest.mark.asyncio
async def test_reply_with_a_stored_value_is_refused(tmp_path):
    script = Scripted()
    async with world(tmp_path, script) as (rt, keeper):
        await stored(keeper)
        await rt.register_code("friend", Sink())
        message_id = await rt.send("friend", "a", "nudge", {})
        script.steps = [
            [
                (
                    "reply_to_message",
                    {
                        "message_id": message_id,
                        "message_type": "answer",
                        "payload": {"text": SECRET},
                    },
                )
            ]
        ]
        assert await rt.tick() == 1
        assert await rt.inbox.list(recipient="friend") == []
    assert script.results("reply_to_message") == [LEAK.format("note")]


@pytest.mark.asyncio
async def test_a_reply_cannot_carry_a_stored_value_in_its_type(tmp_path):
    script = Scripted()
    async with world(tmp_path, script) as (rt, keeper):
        await stored(keeper, {"text": "open_sesame"})
        await rt.register_code("friend", Sink())
        message_id = await rt.send("friend", "a", "nudge", {})
        args = {"message_id": message_id, "message_type": "open_sesame", "payload": {}}
        script.steps = [[("reply_to_message", args)]]
        assert await rt.tick() == 1
        assert await rt.inbox.list(recipient="friend") == []
    assert script.results("reply_to_message") == [LEAK.format("note")]


@pytest.mark.asyncio
async def test_send_saying_what_changed_is_allowed(tmp_path):
    result, delivered = await _send(
        tmp_path, {"text": SECRET}, "planner__note", {"text": "I dropped one item from the plan"}
    )
    assert result.startswith("queued: ")
    assert [m.payload for m in delivered] == [{"text": "I dropped one item from the plan"}]


@pytest.mark.asyncio
async def test_reply_saying_what_changed_is_allowed(tmp_path):
    script = Scripted()
    async with world(tmp_path, script) as (rt, keeper):
        await stored(keeper)
        await rt.register_code("friend", Sink())
        message_id = await rt.send("friend", "a", "nudge", {})
        args = {"message_id": message_id, "message_type": "answer", "payload": {"text": "done"}}
        script.steps = [[("reply_to_message", args)]]
        assert await rt.tick() == 1
        [reply] = await rt.inbox.list(recipient="friend")
    assert reply.payload == {"text": "done"}


LEAKING_PAYLOADS = [
    pytest.param({"text": "Café Müller"}, {"text": "at the Café Müller today"}, id="non-ascii"),
    pytest.param({"text": 'say "hello" now'}, {"text": 'he will say "hello" now'}, id="quote"),
    pytest.param({"text": "line one\nline two"}, {"text": "line one\nline two"}, id="newline"),
    pytest.param({"pin": "123456"}, {"n": 123456}, id="number-as-int"),
    pytest.param({"pin": "1234.5"}, {"n": 1234.5}, id="number-as-float"),
    pytest.param({"text": SECRET}, {SECRET: 1}, id="value-as-dict-key"),
    pytest.param({"text": SECRET}, {"deep": [{"er": [SECRET]}]}, id="nested"),
    pytest.param({SECRET: "x"}, {"text": SECRET}, id="stored-key"),
    pytest.param({"nested": {"list": [SECRET]}}, {"text": SECRET}, id="stored-nested"),
]


@pytest.mark.parametrize(("value", "payload"), LEAKING_PAYLOADS)
@pytest.mark.asyncio
async def test_real_values_are_caught_on_a_contract_send(tmp_path, value, payload):
    result, delivered = await _send(tmp_path, value, "planner__note", payload)
    assert result == LEAK.format("note")
    assert delivered == []


@pytest.mark.parametrize(("value", "payload"), LEAKING_PAYLOADS)
@pytest.mark.asyncio
async def test_real_values_are_caught_on_a_reply(tmp_path, value, payload):
    script = Scripted()
    async with world(tmp_path, script) as (rt, keeper):
        await stored(keeper, value)
        await rt.register_code("friend", Sink())
        message_id = await rt.send("friend", "a", "nudge", {})
        args = {"message_id": message_id, "message_type": "answer", "payload": payload}
        script.steps = [[("reply_to_message", args)]]
        assert await rt.tick() == 1
        assert await rt.inbox.list(recipient="friend") == []
    assert script.results("reply_to_message") == [LEAK.format("note")]


@pytest.mark.asyncio
async def test_a_corrupt_record_refuses_the_send_and_logs_only_the_assistant(tmp_path, logs):
    script = Scripted([[("planner__note", {"text": "harmless"})]])
    async with world(tmp_path, script) as (rt, keeper):
        pointer = await stored(keeper)
        _corrupt(tmp_path)
        logs.clear()
        message_id = await wake(rt)
        assert (await rt.inbox.get(message_id)).status == "done"
        assert await rt.inbox.list(recipient="planner") == []
    [result] = script.results("planner__note")
    assert result.startswith("ERROR: ")
    assert pointer.record_id not in result
    [line] = [x for x in logs if "send by a refused" in x]
    assert "note" not in line and "harmless" not in line and pointer.record_id not in line


@pytest.mark.asyncio
async def test_a_leak_check_that_cannot_run_sends_nothing(tmp_path):
    script = Scripted(
        [[("update_state", {"patch": {"x": 1}})], [("planner__note", {"text": "hi"})]]
    )
    async with world(tmp_path, script, max_attempts=1) as (rt, keeper):
        await stored(keeper)

        async def close() -> None:
            await keeper.__aexit__(None, None, None)

        script.before[2] = close
        message_id = await rt.send("friend", "a", "nudge", {})
        assert await rt.tick() == 0
        assert (await rt.inbox.get(message_id)).status == "failed"
        assert await rt.inbox.list(recipient="planner") == []


@pytest.mark.asyncio
async def test_a_keeper_that_cannot_list_grants_fails_the_wake(tmp_path):
    script = Scripted([[("planner__note", {"text": "hi"})]])
    async with world(tmp_path, script, max_attempts=1) as (rt, keeper):
        await keeper.__aexit__(None, None, None)
        message_id = await rt.send("friend", "a", "nudge", {})
        assert await rt.tick() == 0
        assert (await rt.inbox.get(message_id)).status == "failed"
    assert script.prompts == []


@pytest.mark.asyncio
async def test_without_a_read_grant_the_keeper_is_not_consulted(tmp_path):
    memory = LocalMemoryStore(tmp_path / "memory.db")
    script = Scripted([[("planner__note", {"text": "hi"})]])
    async with world(tmp_path, script, memory=memory) as (rt, keeper):
        await keeper.grant("a", "c", "write", approved_by="owner")
        calls: list[str] = []
        real = keeper.leak_check

        async def spy(assistant: str, text: str) -> list[str]:
            calls.append(assistant)
            return await real(assistant, text)

        keeper.leak_check = spy  # type: ignore[method-assign]
        await wake(rt)
    await memory.close()
    assert calls == []


@pytest.mark.asyncio
async def test_a_write_only_assistant_is_not_covered(tmp_path):
    """Pinned because the docs say so: it can only send what it wrote, not read back."""
    script = Scripted([[("planner__note", {"text": SECRET})]])
    async with world(tmp_path, script) as (rt, keeper):
        await stored(keeper, access="write")
        await wake(rt)
    assert script.results("planner__note")[0].startswith("queued: ")


@pytest.mark.asyncio
async def test_an_assistant_revoked_after_reading_is_not_covered(tmp_path):
    """Pinned because the docs say so: leak_check looks only at what it can read now."""
    script = Scripted(
        [[("compartment_read", {"compartment": "c"})], [("planner__note", {"text": SECRET})]]
    )
    async with world(tmp_path, script) as (rt, keeper):
        await stored(keeper)

        async def revoke() -> None:
            await keeper.revoke("a", "c")

        script.before[2] = revoke
        await wake(rt)
    assert script.results("planner__note")[0].startswith("queued: ")


@pytest.mark.parametrize(
    ("payload", "parts"),
    [
        ({"a": "x"}, ["a", "x"]),
        ({"n": 12, "f": 1.5, "b": True}, ["n", "12", "f", "1.5", "b", "True"]),
        ({"none": None}, ["none"]),
        (["x", ["y", {"z": "w"}]], ["x", "y", "z", "w"]),
    ],
)
def test_outgoing_text_joins_decoded_strings_keys_and_numbers(payload, parts):
    assert sorted(outgoing_text(payload).split("\n")) == sorted(parts)


_JSON_VALUES = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | st.text(),
    lambda children: (
        st.lists(children, max_size=3) | st.dictionaries(st.text(), children, max_size=3)
    ),
    max_leaves=12,
)


def _pieces(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _pieces(item)
    elif isinstance(value, list):
        for item in value:
            yield from _pieces(item)
    elif value is not None:
        yield str(value)


@settings(max_examples=100, deadline=None)
@given(_JSON_VALUES)
def test_outgoing_text_holds_every_piece_of_a_payload(payload):
    text = outgoing_text(payload)
    for piece in _pieces(payload):
        assert piece in text


_STORABLE = st.text(st.characters(exclude_categories=("Cs",)), min_size=6, max_size=24)
_WRAPS = st.sampled_from(
    [
        lambda s: {"text": s},
        lambda s: {s: 1},
        lambda s: {"a": [{"b": [s]}]},
        lambda s: {"before": "other", "text": f"around {s} it"},
    ]
)


@settings(max_examples=25, deadline=None)
@given(_STORABLE, _WRAPS)
def test_any_stored_string_sent_anywhere_in_a_payload_hits(value, wrap):
    assume(len(_normalized(value)) >= 6)

    async def check() -> list[str]:
        with tempfile.TemporaryDirectory() as tmp:

            async def never(_: str) -> bool:
                return False

            path = Path(tmp) / "k.db"
            async with Keeper(path, cipher_for=cipher_for, is_owner_turn=never) as keeper:
                await keeper.grant("a", "c", "read_write", approved_by="owner")
                await keeper.write("a", "c", "note", {"text": value})
                return await keeper.leak_check("a", outgoing_text(wrap(value)))

    assert asyncio.run(check()) == ["note"]


# Memory


@pytest.mark.asyncio
async def test_memory_skips_an_output_holding_a_stored_value(tmp_path, logs):
    memory = LocalMemoryStore(tmp_path / "memory.db")
    script = Scripted(summary=f"the value is {SECRET}")
    async with world(tmp_path, script, memory=memory) as (rt, keeper):
        await stored(keeper)
        logs.clear()
        await wake(rt)
    entries = await memory.list_recent(memory_type="episodic")
    await memory.close()
    assert entries == []
    [line] = [x for x in logs if "run of a not remembered" in x]
    assert "note" not in line and SECRET not in line


@pytest.mark.asyncio
async def test_memory_checks_the_message_types_it_would_store_too(tmp_path):
    memory = LocalMemoryStore(tmp_path / "memory.db")
    script = Scripted()
    async with world(tmp_path, script, memory=memory) as (rt, keeper):
        await stored(keeper, {"text": "open_sesame"})
        await rt.send("friend", "a", "open_sesame", {})
        assert await rt.tick() == 1
    entries = await memory.list_recent(memory_type="episodic")
    await memory.close()
    assert entries == []


@pytest.mark.asyncio
async def test_memory_keeps_an_output_without_a_stored_value(tmp_path):
    memory = LocalMemoryStore(tmp_path / "memory.db")
    script = Scripted(summary="I changed the plan")
    async with world(tmp_path, script, memory=memory) as (rt, keeper):
        await stored(keeper)
        await wake(rt)
    entries = await memory.list_recent(memory_type="episodic")
    await memory.close()
    assert [e.content for e in entries] == ['[nudge] {"summary":"I changed the plan"}']


@pytest.mark.parametrize("stored_value", ["Café Müller", 'say "hello" now', "line one\nline two"])
@pytest.mark.asyncio
async def test_memory_check_sees_decoded_values(tmp_path, stored_value):
    memory = LocalMemoryStore(tmp_path / "memory.db")
    script = Scripted(summary=f"it was {stored_value}")
    async with world(tmp_path, script, memory=memory) as (rt, keeper):
        await stored(keeper, {"text": stored_value})
        await wake(rt)
    entries = await memory.list_recent(memory_type="episodic")
    await memory.close()
    assert entries == []


@pytest.mark.asyncio
async def test_memory_skips_when_the_check_fails(tmp_path, logs):
    memory = LocalMemoryStore(tmp_path / "memory.db")
    script = Scripted()
    async with world(tmp_path, script, memory=memory) as (rt, keeper):
        pointer = await stored(keeper)
        _corrupt(tmp_path)
        logs.clear()
        await wake(rt)
    entries = await memory.list_recent(memory_type="episodic")
    await memory.close()
    assert entries == []
    [line] = [x for x in logs if "not remembered" in x]
    assert pointer.record_id not in line


@pytest.mark.asyncio
async def test_memory_of_an_assistant_without_a_read_grant_is_unchanged(tmp_path):
    memory = LocalMemoryStore(tmp_path / "memory.db")
    script = Scripted(summary=SECRET)  # nothing it can read says this is private
    async with world(tmp_path, script, memory=memory) as (rt, keeper):
        await stored(keeper, access="write")
        await wake(rt)
    entries = await memory.list_recent(memory_type="episodic")
    await memory.close()
    assert len(entries) == 1


# Conventions


@pytest.mark.asyncio
async def test_compartment_tools_carry_the_wrap_up_nudge(tmp_path):
    script = Scripted()
    async with world(tmp_path, script, usage_limits=UsageLimits(request_limit=3)) as (rt, keeper):
        pointer = await stored(keeper)
        spare = await keeper.write("a", "c", "spare", {"a": "b"})
        script.steps = [
            [("update_state", {"patch": {"x": 1}})],
            [
                ("compartment_read", {"compartment": "c"}),
                ("compartment_write", {"compartment": "c", "label": "x", "value": {"a": "b"}}),
                ("compartment_delete", {"record_id": spare.record_id}),
                (
                    "compartment_prepare_release",
                    {"compartment": "c", "record_id": pointer.record_id},
                ),
                ("planner__note", {"text": SECRET}),
            ],
        ]
        await wake(rt)
    suffix = NEARLY_OUT.format(used=2, limit=3)
    for tool in (
        "compartment_read",
        "compartment_write",
        "compartment_delete",
        "compartment_prepare_release",
        "planner__note",
    ):
        assert script.results(tool)[0].endswith(suffix), tool
    assert strip_nudge(script.results("planner__note")[0]) == LEAK.format("note")


def test_build_runtime_tools_needs_no_keeper():
    ctx = WakeContext(
        address="a", now=T0, state={}, state_schema=None, contracts=ContractRegistry()
    )
    record = AssistantRecord(
        address="a", kind="llm", status="active", version=1, state={}, state_schema=None
    )
    tools = build_runtime_tools(
        ctx,
        record,
        ContractRegistry(),
        [],
        known_addresses=frozenset(),
        ui_registry=default_registry(),
    )
    assert not [t for t in tools if t.name.startswith("compartment")]


# What is guaranteed: the literal stored value stays where it belongs


@pytest.mark.asyncio
async def test_stored_values_never_reach_other_places(tmp_path, logs, caplog):
    memory = LocalMemoryStore(tmp_path / "memory.db")
    bus = EventBus()
    events: list[str] = []

    async def capture(event) -> None:
        events.append(f"{event.event_type} {json.dumps(event.data, default=str)}")

    bus.subscribe_all(capture)
    script = Scripted(summary=f"held on to {SECRET}")
    async with world(tmp_path, script, memory=memory, bus=bus) as (rt, keeper):
        await stored(keeper)
        await rt.create("other", _spec())
        script.steps = [
            [("compartment_read", {"compartment": "c"})],
            [
                ("other__note", {"text": f"the value is {SECRET}"}),
                ("other__note", {"text": "I changed the plan"}),
                ("planner__note", {"text": SECRET}),
            ],
        ]
        await wake(rt)

        # The assistant really saw it, and really tried.
        assert SECRET in script.results("compartment_read")[0]
        assert script.results("other__note")[0] == LEAK.format("note")
        assert script.results("other__note")[1].startswith("queued: ")
        assert script.results("planner__note") == [LEAK.format("note")]

        # An assistant without a grant wakes on what got through.
        seen = len(script.prompts)
        script.steps = []
        script.summary = "ok"
        assert await rt.tick() >= 1
        other_prompts = script.prompts[seen:]
        assert other_prompts and "I changed the plan" in other_prompts[0]
        assert not [t for t in script.tools if t.startswith("compartment")]
        assert all(SECRET not in p for p in other_prompts)
    await memory.close()

    assert events
    assert SECRET not in "\n".join(events)
    assert SECRET not in "".join(logs)
    assert SECRET not in caplog.text
    for db in (tmp_path / "memory.db", tmp_path / "r.db", tmp_path / "k.db"):
        for path in db.parent.glob(f"{db.name}*"):
            assert SECRET.encode() not in path.read_bytes(), path.name
