import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from loguru import logger

from orqest.assistants import (
    AssistantRuntime,
    Contract,
    ContractRegistry,
    ContractViolation,
    Message,
    StateValidationError,
    UnknownRecipient,
    WakeContext,
    merge_patch,
)
from orqest.assistants._db import transaction
from orqest.assistants.spec import AssistantSpec
from orqest.assistants.store import AssistantRecord, AssistantStore
from orqest.autonomy.spec import AgentSpec
from orqest.observability import EventBus

T0 = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)

COUNT = {"type": "object", "properties": {"count": {"type": "integer"}}, "required": ["count"]}
LIST = {"type": "object", "properties": {"got": {"type": "array"}}, "required": ["got"]}


class Echo:  # replies to every message and counts it
    async def handle(self, m, ctx):
        ctx.update_state({"count": ctx.state["count"] + 1})
        ctx.reply(m, "echoed", {"n": ctx.state["count"]})


class Sink:  # appends {"type": m.type, **m.payload} to state["got"]
    async def handle(self, m, ctx):
        ctx.update_state({"got": ctx.state["got"] + [{"type": m.type, **m.payload}]})


class Boom:
    async def handle(self, m, ctx):
        raise RuntimeError("boom")


class Crash(BaseException):
    pass


def _clock():
    now = [T0]
    return now, (lambda: now[0])


async def _db_of(rt: AssistantRuntime):
    return rt._db  # test-only access to the shared connection


@pytest.mark.asyncio
async def test_code_handler_roundtrip(tmp_path):
    now, clock = _clock()
    async with AssistantRuntime(tmp_path / "r.db", clock=clock) as rt:
        await rt.register_code("echo", Echo(), state_schema=COUNT, initial_state={"count": 0})
        await rt.register_code("sink", Sink(), state_schema=LIST, initial_state={"got": []})
        await rt.send("sink", "echo", "ping", {})
        assert await rt.tick() == 1 and await rt.tick() == 1  # echo, then sink
        assert (await rt.get("echo")).state == {"count": 1}
        assert (await rt.get("sink")).state["got"] == [{"type": "echoed", "n": 1}]
        assert await rt.tick() == 0
        reply = (await rt.inbox.list(recipient="sink"))[0]
        assert reply.sender == "echo" and reply.status == "done"
        assert reply.created_at == reply.available_at == T0


@pytest.mark.asyncio
async def test_handler_exception_retries_with_backoff_then_dead(tmp_path):
    now, clock = _clock()
    bus = EventBus()
    dead = []
    bus.subscribe("assistant.message.dead", dead.append)
    async with AssistantRuntime(tmp_path / "r.db", clock=clock, bus=bus, max_attempts=2) as rt:
        await rt.register_code("boom", Boom())
        mid = await rt.send("tester", "boom", "ping", {})
        assert await rt.tick() == 0
        m = await rt.inbox.get(mid)
        assert m.status == "pending" and m.attempts == 1 and "boom" in m.last_error
        assert m.available_at == T0 + timedelta(seconds=2)
        assert dead == []
        assert await rt.tick() == 0  # not yet available
        assert (await rt.inbox.get(mid)).attempts == 1
        now[0] = T0 + timedelta(seconds=2)
        assert await rt.tick() == 0
        assert (await rt.inbox.get(mid)).status == "failed"
    assert len(dead) == 1
    ev = dead[0]
    assert ev.agent_name == "boom"
    assert ev.data["message_id"] == mid and ev.data["type"] == "ping"
    assert "boom" in ev.data["error"]


@pytest.mark.asyncio
async def test_failed_handler_leaves_state_and_outbox_untouched(tmp_path):
    class UpdateSendRaise:
        async def handle(self, m, ctx):
            ctx.update_state({"count": 99})
            ctx.send("other", "note", {})
            ctx.schedule_once(T0 + timedelta(hours=1), "later")
            raise RuntimeError("after side effects")

    now, clock = _clock()
    async with AssistantRuntime(tmp_path / "r.db", clock=clock) as rt:
        await rt.register_code(
            "a", UpdateSendRaise(), state_schema=COUNT, initial_state={"count": 0}
        )
        await rt.register_code("other", Sink(), state_schema=LIST, initial_state={"got": []})
        await rt.send("tester", "a", "ping", {})
        assert await rt.tick() == 0
        assert (await rt.get("a")).state == {"count": 0}
        assert await rt.inbox.list(recipient="other") == []


@pytest.mark.asyncio
async def test_invalid_state_patch_raises_and_keeps_state(tmp_path):
    seen = []

    class BadPatch:
        async def handle(self, m, ctx):
            try:
                ctx.update_state({"count": "x"})
            except StateValidationError:
                seen.append(dict(ctx.state))
                raise

    now, clock = _clock()
    async with AssistantRuntime(tmp_path / "r.db", clock=clock) as rt:
        await rt.register_code("a", BadPatch(), state_schema=COUNT, initial_state={"count": 0})
        mid = await rt.send("tester", "a", "ping", {})
        assert await rt.tick() == 0
        assert seen == [{"count": 0}]  # working copy unchanged after the failed patch
        m = await rt.inbox.get(mid)
        assert m.status == "pending" and "StateValidationError" in m.last_error
        assert (await rt.get("a")).state == {"count": 0}


@pytest.mark.asyncio
async def test_direct_state_mutation_is_validated_before_commit(tmp_path):
    class Mutator:
        async def handle(self, m, ctx):
            ctx.state["count"] = "not-an-int"

    now, clock = _clock()
    async with AssistantRuntime(tmp_path / "r.db", clock=clock) as rt:
        await rt.register_code("a", Mutator(), state_schema=COUNT, initial_state={"count": 0})
        mid = await rt.send("tester", "a", "ping", {})
        assert await rt.tick() == 0
        assert (await rt.inbox.get(mid)).status == "pending"
        assert (await rt.get("a")).state == {"count": 0}


@pytest.mark.asyncio
async def test_send_to_unknown_recipient_raises(tmp_path):
    now, clock = _clock()
    async with AssistantRuntime(tmp_path / "r.db", clock=clock) as rt:
        with pytest.raises(UnknownRecipient):
            await rt.send("tester", "nobody", "ping", {})
        assert await rt.inbox.list() == []


@pytest.mark.asyncio
async def test_send_to_retired_recipient_raises(tmp_path):
    now, clock = _clock()
    async with AssistantRuntime(tmp_path / "r.db", clock=clock) as rt:
        await rt.register_code("echo", Echo(), state_schema=COUNT, initial_state={"count": 0})
        async with transaction(await _db_of(rt)) as db:
            await AssistantStore(db).set_status("echo", "retired")
        with pytest.raises(UnknownRecipient):
            await rt.send("tester", "echo", "ping", {})


@pytest.mark.asyncio
async def test_send_validates_contract(tmp_path):
    contracts = ContractRegistry()
    contracts.register(
        Contract(
            address="echo",
            message_type="ping",
            payload_schema={"type": "object", "required": ["x"]},
            description="d",
        )
    )
    now, clock = _clock()
    async with AssistantRuntime(tmp_path / "r.db", clock=clock, contracts=contracts) as rt:
        await rt.register_code("echo", Echo(), state_schema=COUNT, initial_state={"count": 0})
        with pytest.raises(ContractViolation):
            await rt.send("tester", "echo", "ping", {})
        with pytest.raises(ContractViolation):
            await rt.send("tester", "echo", "other", {"x": 1})
        assert await rt.inbox.list() == []
        await rt.send("tester", "echo", "ping", {"x": 1})


@pytest.mark.asyncio
async def test_contract_violation_in_handler_send_fails_message(tmp_path):
    contracts = ContractRegistry()
    contracts.register(
        Contract(address="sink", message_type="only", payload_schema={}, description="d")
    )
    now, clock = _clock()
    async with AssistantRuntime(tmp_path / "r.db", clock=clock, contracts=contracts) as rt:
        await rt.register_code("echo", Echo(), state_schema=COUNT, initial_state={"count": 0})
        await rt.register_code("sink", Sink(), state_schema=LIST, initial_state={"got": []})
        mid = await rt.send("sink", "echo", "ping", {})
        assert await rt.tick() == 0  # Echo replies "echoed", which sink does not accept
        m = await rt.inbox.get(mid)
        assert m.status == "pending" and "ContractViolation" in m.last_error
        assert (await rt.get("echo")).state == {"count": 0}


@pytest.mark.asyncio
async def test_unregistered_code_handler_messages_wait(tmp_path):
    now, clock = _clock()
    async with AssistantRuntime(tmp_path / "r.db", clock=clock) as rt:
        await rt.register_code("echo", Echo(), state_schema=COUNT, initial_state={"count": 0})
        await rt.register_code("sink", Sink(), state_schema=LIST, initial_state={"got": []})
        mid = await rt.send("sink", "echo", "ping", {})
    async with AssistantRuntime(tmp_path / "r.db", clock=clock) as rt:
        assert await rt.tick() == 0
        assert (await rt.inbox.get(mid)).status == "pending"
        await rt.register_code("echo", Echo(), state_schema=COUNT, initial_state={"count": 5})
        assert await rt.tick() == 1
        assert (await rt.get("echo")).state == {"count": 1}  # existing record kept


@pytest.mark.asyncio
async def test_register_code_rejects_llm_record_and_bad_address(tmp_path):
    spec = AssistantSpec(
        agent=AgentSpec(name="a", system_prompt="p", output_schema={"type": "object"}),
        state_schema=COUNT,
        initial_state={"count": 0},
    )
    now, clock = _clock()
    async with AssistantRuntime(tmp_path / "r.db", clock=clock) as rt:
        async with transaction(await _db_of(rt)) as db:
            await AssistantStore(db).insert(
                AssistantRecord(
                    address="coach",
                    kind="llm",
                    status="active",
                    version=1,
                    spec=spec,
                    state={"count": 0},
                    state_schema=COUNT,
                )
            )
        with pytest.raises(ValueError):
            await rt.register_code("coach", Echo())
        with pytest.raises(ValueError):
            await rt.register_code("../bad", Echo())
        with pytest.raises(StateValidationError):
            await rt.register_code("x", Echo(), state_schema=COUNT, initial_state={})
        with pytest.raises(UnknownRecipient):
            await rt.get("x")
        # llm recipients need a factory to run; this runtime has none
        await rt.send("tester", "coach", "ping", {})
        assert await rt.tick() == 0


@pytest.mark.asyncio
async def test_paused_recipient_is_skipped(tmp_path):
    now, clock = _clock()
    async with AssistantRuntime(tmp_path / "r.db", clock=clock) as rt:
        await rt.register_code("echo", Echo(), state_schema=COUNT, initial_state={"count": 0})
        await rt.register_code("sink", Sink(), state_schema=LIST, initial_state={"got": []})
        mid = await rt.send("sink", "echo", "ping", {})
        async with transaction(await _db_of(rt)) as db:
            await AssistantStore(db).set_status("echo", "paused")
        assert await rt.tick() == 0
        assert (await rt.inbox.get(mid)).status == "pending"
        async with transaction(await _db_of(rt)) as db:
            await AssistantStore(db).set_status("echo", "active")
        assert await rt.tick() == 1
        assert (await rt.inbox.get(mid)).status == "done"


@pytest.mark.asyncio
async def test_base_exception_propagates_and_leaves_message_processing(tmp_path):
    class Crasher:
        async def handle(self, m, ctx):
            ctx.update_state({"count": 1})
            ctx.send("echo", "ping", {})
            raise Crash()

    now, clock = _clock()
    async with AssistantRuntime(tmp_path / "r.db", clock=clock) as rt:
        await rt.register_code("c", Crasher(), state_schema=COUNT, initial_state={"count": 0})
        await rt.register_code("echo", Echo(), state_schema=COUNT, initial_state={"count": 0})
        mid = await rt.send("tester", "c", "ping", {})
        with pytest.raises(Crash):
            await rt.tick()
        m = await rt.inbox.get(mid)
        assert m.status == "processing" and m.attempts == 1
        assert (await rt.get("c")).state == {"count": 0}
        assert await rt.inbox.list(recipient="echo") == []
        # no transaction or lock left open: further work on the connection proceeds
        await asyncio.wait_for(rt.send("c", "echo", "ping", {}), timeout=2)
        assert await asyncio.wait_for(rt.tick(), timeout=2) == 1
    async with AssistantRuntime(tmp_path / "r.db", clock=clock) as rt:  # restart recovers
        assert (await rt.inbox.get(mid)).status == "pending"


@pytest.mark.asyncio
async def test_recipients_run_concurrently_and_sequentially_per_recipient(tmp_path):
    started: list[str] = []
    gate = asyncio.Event()

    class Waiter:
        def __init__(self, name):
            self.name = name

        async def handle(self, m, ctx):
            started.append(f"{self.name}:{m.payload['i']}")
            if len(started) == 2:
                gate.set()
            await asyncio.wait_for(gate.wait(), timeout=2)
            ctx.update_state({"seen": ctx.state["seen"] + [m.payload["i"]]})

    now, clock = _clock()
    async with AssistantRuntime(tmp_path / "r.db", clock=clock) as rt:
        for name in ("a", "b"):
            await rt.register_code(name, Waiter(name), initial_state={"seen": []})
        for i in range(3):
            await rt.send("tester", "a", "ping", {"i": i})
        await rt.send("tester", "b", "ping", {"i": 0})
        assert await rt.tick() == 4
        # both recipients started before either finished (else the gate would time out)
        assert sorted(started[:2]) == ["a:0", "b:0"]
        assert (await rt.get("a")).state == {"seen": [0, 1, 2]}
        assert (await rt.get("b")).state == {"seen": [0]}


def test_merge_patch_rfc7386():
    assert merge_patch({"a": 1, "b": {"c": 2, "d": 3}}, {"a": None, "b": {"c": 9}}) == {
        "b": {"c": 9, "d": 3}
    }
    target = {"a": {"b": 1}, "l": [1]}
    out = merge_patch(target, {"a": {"c": {"d": None, "e": 2}}, "l": [2], "n": 1})
    assert out == {"a": {"b": 1, "c": {"e": 2}}, "l": [2], "n": 1}
    assert target == {"a": {"b": 1}, "l": [1]}  # input not mutated
    assert merge_patch({"a": 1}, {"a": {"x": None, "y": 1}}) == {"a": {"y": 1}}
    assert merge_patch({}, {"missing": None}) == {}


def test_wake_context_buffers_and_validates():
    contracts = ContractRegistry()
    contracts.register(Contract(address="b", message_type="ok", payload_schema={}, description="d"))
    ctx = WakeContext(
        address="a", now=T0, state={"count": 0}, state_schema=COUNT, contracts=contracts
    )
    incoming = Message(sender="b", recipient="a", type="q", available_at=T0, created_at=T0)
    rid = ctx.reply(incoming, "ok", {"v": 1})
    with pytest.raises(ContractViolation):
        ctx.send("b", "nope", {})
    with pytest.raises(ValueError):
        ctx.send("../x", "ok", {})
    assert [m.id for m in ctx.outbox] == [rid]
    out = ctx.outbox[0]
    assert (out.sender, out.recipient, out.reply_to, out.payload) == (
        "a",
        "b",
        incoming.id,
        {"v": 1},
    )
    ctx.outbox.clear()  # read-only view: does not affect the buffer
    assert len(ctx.outbox) == 1
    assert ctx.update_state({"count": 2}) == {"count": 2} == ctx.state
    with pytest.raises(StateValidationError):
        ctx.update_state({"count": None})  # deleting a required key
    assert ctx.state == {"count": 2}
    ctx.schedule_once(T0 + timedelta(hours=1), "follow up")
    assert ctx.scheduled[0].kind == "once" and ctx.scheduled[0].reason == "follow up"
    free = WakeContext(address="z", now=T0, state={}, state_schema=None, contracts=contracts)
    assert free.update_state({"anything": [1]}) == {"anything": [1]}


class Slow:
    def __init__(self):
        self.done = 0

    async def handle(self, m, ctx):
        await asyncio.sleep(0.02)
        self.done += 1


@pytest.mark.asyncio
async def test_non_json_payload_retries_then_dead_and_sibling_completes(tmp_path):
    seen = []

    class Bad:
        async def handle(self, m, ctx):
            ctx.update_state({"n": 1})
            try:
                ctx.send("sink", "note", {"when": datetime.now(UTC)})
            except TypeError as exc:  # the handler hears about it immediately
                seen.append(exc)
                raise

    now, clock = _clock()
    bus = EventBus()
    dead = []
    bus.subscribe("assistant.message.dead", dead.append)
    async with AssistantRuntime(tmp_path / "r.db", clock=clock, bus=bus, max_attempts=2) as rt:
        await rt.register_code("bad", Bad(), initial_state={"n": 0})
        slow = Slow()
        await rt.register_code("slow", slow)
        await rt.register_code("sink", Sink(), state_schema=LIST, initial_state={"got": []})
        mid = await rt.send("t", "bad", "ping", {})
        await rt.send("t", "slow", "ping", {})
        assert await rt.tick() == 1  # sibling completes; tick does not raise
        assert slow.done == 1 and len(seen) == 1
        m = await rt.inbox.get(mid)
        assert m.status == "pending" and "TypeError" in m.last_error
        assert (await rt.get("bad")).state == {"n": 0}
        assert await rt.inbox.list(recipient="sink") == []
        now[0] = T0 + timedelta(seconds=2)
        assert await rt.tick() == 0
        assert (await rt.inbox.get(mid)).status == "failed"
    assert [e.data["message_id"] for e in dead] == [mid]


@pytest.mark.parametrize(
    "corrupt",
    [
        lambda ctx: setattr(ctx, "state", [1]),
        lambda ctx: ctx.state.__setitem__("when", datetime.now(UTC)),
    ],
    ids=["non-dict", "non-json-value"],
)
@pytest.mark.asyncio
async def test_unpersistable_state_without_schema_retries_then_dead(tmp_path, corrupt):
    class Corrupt:
        async def handle(self, m, ctx):
            corrupt(ctx)

    now, clock = _clock()
    async with AssistantRuntime(tmp_path / "r.db", clock=clock, max_attempts=2) as rt:
        await rt.register_code("c", Corrupt(), initial_state={"n": 0})  # no schema
        slow = Slow()
        await rt.register_code("slow", slow)
        mid = await rt.send("t", "c", "ping", {})
        await rt.send("t", "slow", "ping", {})
        assert await rt.tick() == 1 and slow.done == 1
        m = await rt.inbox.get(mid)
        assert m.status == "pending" and "StateValidationError" in m.last_error
        now[0] = T0 + timedelta(seconds=2)
        assert await rt.tick() == 0
        assert (await rt.inbox.get(mid)).status == "failed"
        assert (await rt.get("c")).state == {"n": 0}  # still loadable
        assert await rt.tick() == 0


@pytest.mark.parametrize("target", ["missing", "retired"])
@pytest.mark.asyncio
async def test_handler_send_to_unknown_address_fails_message(tmp_path, target):
    class Sender:
        async def handle(self, m, ctx):
            ctx.update_state({"count": 1})
            ctx.send("sink", "note", {})
            ctx.send(target, "note", {})

    now, clock = _clock()
    bus = EventBus()
    dead = []
    bus.subscribe("assistant.message.dead", dead.append)
    async with AssistantRuntime(tmp_path / "r.db", clock=clock, bus=bus, max_attempts=2) as rt:
        await rt.register_code("s", Sender(), state_schema=COUNT, initial_state={"count": 0})
        await rt.register_code("sink", Sink(), state_schema=LIST, initial_state={"got": []})
        await rt.register_code("retired", Sink(), state_schema=LIST, initial_state={"got": []})
        async with transaction(await _db_of(rt)) as db:
            await AssistantStore(db).set_status("retired", "retired")
        mid = await rt.send("t", "s", "ping", {})
        assert await rt.tick() == 0
        m = await rt.inbox.get(mid)
        assert m.status == "pending" and "UnknownRecipient" in m.last_error
        assert target in m.last_error
        assert (await rt.get("s")).state == {"count": 0}
        assert await rt.inbox.list(recipient="sink") == []  # whole commit rolled back
        assert await rt.inbox.list(recipient=target) == []
        now[0] = T0 + timedelta(seconds=2)
        assert await rt.tick() == 0
        assert (await rt.inbox.get(mid)).status == "failed"
    assert [e.data["message_id"] for e in dead] == [mid]


@pytest.mark.asyncio
async def test_external_cancel_of_tick_leaves_runtime_usable(tmp_path):
    now, clock = _clock()
    for k in range(30):
        async with AssistantRuntime(tmp_path / f"w{k}.db", clock=clock) as rt:
            await rt.register_code("sink", Sink(), state_schema=LIST, initial_state={"got": []})
            await rt.register_code("slow", Slow())
            for _ in range(3):
                await rt.send("t", "sink", "ping", {})
                await rt.send("t", "slow", "ping", {})
            task = asyncio.create_task(rt.tick())
            for _ in range(k):
                await asyncio.sleep(0)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            assert not rt._db.in_transaction
            await asyncio.wait_for(rt.send("t", "sink", "ping", {}), timeout=2)
            await asyncio.wait_for(rt.tick(), timeout=2)


@pytest.mark.asyncio
async def test_crash_does_not_burn_attempts_of_unrun_messages(tmp_path):
    class CrashFirst:
        async def handle(self, m, ctx):
            if m.payload["i"] == 0:
                raise Crash()

    now, clock = _clock()
    async with AssistantRuntime(tmp_path / "r.db", clock=clock) as rt:
        await rt.register_code("c", CrashFirst())
        first = await rt.send("t", "c", "ping", {"i": 0})
        second = await rt.send("t", "c", "ping", {"i": 1})
        with pytest.raises(Crash):
            await rt.tick()
        assert (await rt.inbox.get(first)).status == "processing"
        m2 = await rt.inbox.get(second)
        assert m2.status == "pending" and m2.attempts == 0


@pytest.mark.asyncio
async def test_tick_caps_messages_per_recipient(tmp_path):
    now, clock = _clock()
    async with AssistantRuntime(tmp_path / "r.db", clock=clock) as rt:
        await rt.register_code("sink", Sink(), state_schema=LIST, initial_state={"got": []})
        for i in range(25):
            await rt.send("t", "sink", "ping", {"i": i})
        assert await rt.tick() == 20
        assert await rt.tick() == 5
        got = (await rt.get("sink")).state["got"]
        assert [g["i"] for g in got] == list(range(25))  # FIFO with equal timestamps


class Sleeper:
    async def handle(self, m, ctx):
        await asyncio.sleep(30)


@pytest.mark.asyncio
async def test_run_timeout_fails_the_message_through_the_retry_path(tmp_path):
    bus = EventBus()
    dead = []
    bus.subscribe("assistant.message.dead", dead.append)
    now, clock = _clock()
    db = tmp_path / "r.db"
    async with AssistantRuntime(db, clock=clock, run_timeout_s=0.05, bus=bus) as rt:
        await rt.register_code("slow", Sleeper())
        await rt.register_code("sink", Sink(), state_schema=LIST, initial_state={"got": []})
        mid = await rt.send("t", "slow", "ping", {})
        await rt.send("t", "sink", "ping", {})
        assert await asyncio.wait_for(rt.tick(), timeout=2) == 1  # sink completes
        m = await rt.inbox.get(mid)
        assert (m.status, m.attempts) == ("pending", 1)
        assert m.last_error.startswith("TimeoutError") and "run_timeout_s" in m.last_error
    async with AssistantRuntime(db, clock=clock, run_timeout_s=0.05, bus=bus, max_attempts=2) as rt:
        await rt.register_code("slow", Sleeper())
        now[0] += timedelta(minutes=1)
        assert await asyncio.wait_for(rt.tick(), timeout=2) == 0
        assert (await rt.inbox.get(mid)).status == "failed"
    assert [e.data["message_id"] for e in dead] == [mid]


@pytest.mark.asyncio
async def test_handler_raising_its_own_timeout_error_keeps_its_message(tmp_path):
    class OwnTimeout:
        async def handle(self, m, ctx):
            raise TimeoutError("upstream api timed out")

    now, clock = _clock()
    async with AssistantRuntime(tmp_path / "r.db", clock=clock, run_timeout_s=5) as rt:
        await rt.register_code("c", OwnTimeout())
        mid = await rt.send("t", "c", "ping", {})
        assert await rt.tick() == 0
        assert (await rt.inbox.get(mid)).last_error == "TimeoutError: upstream api timed out"


class StrayCancel:
    """Awaits an already-cancelled future: a CancelledError nobody asked for."""

    async def handle(self, m, ctx):
        f = asyncio.get_running_loop().create_future()
        f.cancel()
        await f


@pytest.mark.asyncio
async def test_stray_cancelled_error_from_handler_is_an_ordinary_failure(tmp_path):
    now, clock = _clock()
    async with AssistantRuntime(tmp_path / "r.db", clock=clock, max_attempts=1) as rt:
        await rt.register_code("c", StrayCancel())
        await rt.register_code("sink", Sink(), state_schema=LIST, initial_state={"got": []})
        mid = await rt.send("t", "c", "ping", {})
        await rt.send("t", "sink", "ping", {})
        assert await rt.tick() == 1
        m = await rt.inbox.get(mid)
        assert m.status == "failed" and m.last_error.startswith("CancelledError")


@pytest.mark.asyncio
async def test_message_that_keeps_crashing_the_runtime_is_dead_lettered(tmp_path):
    class Poison:
        async def handle(self, m, ctx):
            if m.payload.get("poison"):
                raise Crash()
            ctx.update_state({"got": ctx.state["got"] + [m.payload]})

    bus = EventBus()
    dead = []
    bus.subscribe("assistant.message.dead", dead.append)
    now, clock = _clock()
    db = tmp_path / "r.db"

    def runtime():
        return AssistantRuntime(db, clock=clock, max_attempts=3, bus=bus)

    async with runtime() as rt:
        await rt.register_code("c", Poison(), state_schema=LIST, initial_state={"got": []})
        poison = await rt.send("t", "c", "ping", {"poison": True})
        ok = await rt.send("t", "c", "ping", {"i": 1})
    crashes = 0
    for _ in range(5):  # bounded: must converge well before this
        try:
            async with runtime() as rt:
                await rt.register_code("c", Poison(), state_schema=LIST, initial_state={"got": []})
                await asyncio.wait_for(rt.tick(), timeout=2)
                break
        except Crash:
            crashes += 1
    else:
        pytest.fail("runtime never got past the poison message")
    assert crashes == 3
    async with runtime() as rt:
        m = await rt.inbox.get(poison)
        assert m.status == "failed" and m.attempts == 3
        assert "crashed the runtime" in m.last_error
        assert (await rt.inbox.get(ok)).status == "done"
        assert (await rt.get("c")).state == {"got": [{"i": 1}]}
    assert [(e.event_type, e.data["message_id"]) for e in dead] == [
        ("assistant.message.dead", poison)
    ]


@pytest.mark.asyncio
async def test_register_code_warns_when_schema_differs(tmp_path):
    logs: list[str] = []
    sink = logger.add(lambda m: logs.append(str(m)), level="WARNING")
    try:
        async with AssistantRuntime(tmp_path / "r.db") as rt:
            await rt.register_code("c", Sink(), state_schema=LIST, initial_state={"got": []})
            await rt.register_code("c", Sink(), state_schema=LIST)  # same schema: silent
            assert logs == []
            await rt.register_code("c", Sink(), state_schema=COUNT)
            assert (await rt.get("c")).state_schema == LIST  # stored schema kept
    finally:
        logger.remove(sink)
    assert len(logs) == 1 and "'c'" in logs[0] and "state_schema" in logs[0]


@pytest.mark.asyncio
async def test_corrupt_record_waits_and_is_logged_once(tmp_path):
    now, clock = _clock()
    async with AssistantRuntime(tmp_path / "r.db", clock=clock) as rt:
        await rt.register_code("a", Sink(), state_schema=LIST, initial_state={"got": []})
        await rt.register_code("b", Sink(), state_schema=LIST, initial_state={"got": []})
        await rt.register_code("c", Echo(), state_schema=COUNT, initial_state={"count": 0})
        bad = await rt.send("t", "a", "ping", {})
        await rt.send("t", "b", "ping", {})
        async with transaction(rt._db) as db:
            await db.execute("UPDATE assistants SET spec_json='nope' WHERE address='a'")
        assert await rt.tick() == 1
        assert (await rt.inbox.get(bad)).status == "pending"
        # a send to b still commits even though an unrelated record is corrupt
        await rt.send("b", "c", "ping", {})
        assert await rt.tick() == 1
        assert (await rt.get("b")).state["got"] == [{"type": "ping"}]


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_state_is_rejected(bad):
    from orqest.assistants.context import check_persistable_state

    with pytest.raises(StateValidationError, match="not JSON-serialisable"):
        check_persistable_state({"a": bad}, None)
    ctx = WakeContext(
        address="a", now=T0, state={}, state_schema=None, contracts=ContractRegistry()
    )
    with pytest.raises(StateValidationError):
        ctx.update_state({"x": {"y": bad}})
    assert ctx.state == {}


@pytest.mark.asyncio
async def test_non_finite_state_mutation_goes_through_retry(tmp_path):
    class NaNWriter:
        async def handle(self, m, ctx):
            ctx.state["x"] = float("nan")

    now, clock = _clock()
    async with AssistantRuntime(tmp_path / "r.db", clock=clock) as rt:
        await rt.register_code("a", NaNWriter(), initial_state={"x": 1.0})
        mid = await rt.send("tester", "a", "ping", {})
        assert await rt.tick() == 0
        m = await rt.inbox.get(mid)
        assert m.status == "pending" and "StateValidationError" in m.last_error
        assert (await rt.get("a")).state == {"x": 1.0}
        with pytest.raises(StateValidationError):
            await rt.register_code("b", NaNWriter(), initial_state={"x": float("inf")})
