"""A daily spend cap across assistants: messages wait at the cap, like a token-budget hold."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest
from loguru import logger
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage, RunUsage

from orqest.assistants import AssistantRuntime, SpendCap, SpendSummary
from orqest.assistants.spend import SPEND_EXHAUSTED
from orqest.autonomy.factory import AgentFactory
from orqest.observability import EventBus
from tests.assistants.test_runtime_llm import LIST, Sink, _contracts, _spec

T0 = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
NEXT_DAY = datetime(2026, 11, 10, 0, 0, 1, tzinfo=UTC)
TOKENS = RunUsage(input_tokens=100, output_tokens=50)  # 150 tokens


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class Model:
    """One request per run costing 150 tokens; ``bad`` answers with invalid output."""

    def __init__(self, bad: bool = False) -> None:
        self.bad, self.runs = bad, 0

    def respond(self, messages, info: AgentInfo) -> ModelResponse:
        self.runs += 1
        args = {} if self.bad else {"summary": "ok"}
        out = ToolCallPart(tool_name=info.output_tools[0].name, args=args)
        return ModelResponse(parts=[out], usage=RequestUsage(input_tokens=100, output_tokens=50))


def _cap(per_run: float = 1.0, daily: float = 1.0, seen: list | None = None, **kw) -> SpendCap:
    def price(name, usage: RunUsage) -> float:
        if seen is not None:
            seen.append(name)
        return usage.total_tokens / 150 * per_run

    return SpendCap(daily=daily, price=price, **kw)


@asynccontextmanager
async def _rt(tmp_path, clock, cap, model=None, **kw):
    model = model or Model()
    async with AssistantRuntime(
        tmp_path / "r.db",
        factory=AgentFactory(),
        contracts=_contracts(),
        model=FunctionModel(model.respond),
        clock=clock,
        spend_cap=cap,
        **kw,
    ) as rt:
        rt.test_model = model
        yield rt


@pytest.mark.asyncio
async def test_runtime_without_a_cap_is_unchanged(tmp_path):
    async with _rt(tmp_path, Clock(T0), None) as rt:
        await rt.create("swimming", _spec())
        assert rt.spend_blocker("swimming") is None
        assert await rt.spend_today() is None
        await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 1
        assert await rt.charge("swimming", TOKENS, "m") == 0.0
        assert rt._budget.used("swimming", T0) == 300  # run + charge


def test_cap_rejects_bad_values():
    price = lambda n, u: 0.0  # noqa: E731
    for daily, reserve in [(0, 0), (-1, 0), (1, 1), (1, 2), (1, -0.1)]:
        with pytest.raises(ValueError):
            SpendCap(daily=daily, price=price, reserve=reserve)
    SpendCap(daily=1, price=price, reserve=0.99)


@pytest.mark.asyncio
async def test_runs_are_charged_with_the_answering_model_name(tmp_path):
    seen: list = []
    async with _rt(tmp_path, Clock(T0), _cap(0.5, 5.0, seen)) as rt:
        await rt.create("swimming", _spec())
        await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 1
        assert len(seen) == 1 and isinstance(seen[0], str) and "function" in seen[0]
        summary = await rt.spend_today()
        assert isinstance(summary, SpendSummary)
        assert summary.day == "2026-11-09" and summary.daily == 5.0
        assert summary.spent == pytest.approx(0.5)
        assert summary.by_address == {"swimming": pytest.approx(0.5)}


@pytest.mark.asyncio
async def test_failed_run_is_charged(tmp_path):
    seen: list = []
    async with _rt(tmp_path, Clock(T0), _cap(0.5, 5.0, seen), Model(bad=True)) as rt:
        await rt.create("swimming", _spec())
        mid = await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 0
        assert (await rt.inbox.get(mid)).attempts == 1
        assert (await rt.spend_today()).spent > 0
        # no result: the model's own name, never None here
        assert seen and all(isinstance(n, str) and n for n in seen)


@pytest.mark.asyncio
async def test_at_the_cap_messages_wait_without_an_attempt(tmp_path):
    async with _rt(tmp_path, Clock(T0), _cap()) as rt:
        await rt.create("swimming", _spec())
        await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 1  # costs the whole day
        assert rt.spend_blocker("swimming") == SPEND_EXHAUSTED
        held = await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 0
        msg = await rt.inbox.get(held)
        assert (msg.status, msg.attempts) == ("pending", 0)
        assert rt.test_model.runs == 1
        assert (await rt.get("swimming")).status == "active"


@pytest.mark.asyncio
async def test_blocker_order_contracts_then_tokens_then_spend(tmp_path):
    async with _rt(tmp_path, Clock(T0), _cap(), daily_token_budget=100) as rt:
        await rt.create("swimming", _spec())
        await rt.send("t", "swimming", "nudge", {})
        await rt.tick()  # token budget and spend both exhausted
        record = await rt.get("swimming")
        assert rt._llm_blocker(record, T0) == "daily token budget exhausted"


@pytest.mark.asyncio
async def test_messages_run_the_next_day(tmp_path):
    clock = Clock(T0)
    async with _rt(tmp_path, clock, _cap()) as rt:
        await rt.create("swimming", _spec())
        await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 1
        held = await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 0
        clock.now = NEXT_DAY
        assert rt.spend_blocker("swimming") is None
        assert (await rt.spend_today()).spent == 0
        assert await rt.tick() == 1
        assert (await rt.inbox.get(held)).status == "done"


@pytest.mark.asyncio
async def test_reserve_blocks_background_but_not_priority(tmp_path):
    cap = _cap(per_run=0.7, daily=1.0, reserve=0.4, priority=frozenset({"nick"}))
    async with _rt(tmp_path, Clock(T0), cap) as rt:
        await rt.create("swimming", _spec())
        await rt.create("nick", _spec())
        await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 1  # 0.7 spent: past 0.6, below 1.0
        assert rt.spend_blocker("swimming") == SPEND_EXHAUSTED
        assert rt.spend_blocker("nick") is None
        bg = await rt.send("t", "swimming", "nudge", {})
        owner = await rt.send("t", "nick", "nudge", {})
        assert await rt.tick() == 1
        assert (await rt.inbox.get(bg)).status == "pending"
        assert (await rt.inbox.get(owner)).status == "done"
        assert rt.spend_blocker("nick") == SPEND_EXHAUSTED  # 1.4 >= 1.0: full cap


@pytest.mark.asyncio
async def test_code_assistants_run_at_the_cap(tmp_path):
    async with _rt(tmp_path, Clock(T0), _cap()) as rt:
        await rt.register_code("sink", Sink(), state_schema=LIST, initial_state={"got": []})
        await rt.charge("x", TOKENS, "m")  # the whole day
        await rt.send("t", "sink", "ping", {})
        assert await rt.tick() == 1
        assert (await rt.get("sink")).state["got"] == [{"type": "ping"}]


@pytest.mark.asyncio
async def test_charge_adds_to_tokens_and_spend(tmp_path):
    seen: list = []
    async with _rt(tmp_path, Clock(T0), _cap(0.25, 5.0, seen)) as rt:
        amount = await rt.charge("places", TOKENS, "some-model")
        assert amount == pytest.approx(0.25) and seen == ["some-model"]
        assert rt._budget.used("places", T0) == 150
        assert (await rt.spend_today()).by_address == {"places": pytest.approx(0.25)}


@pytest.mark.asyncio
async def test_charge_from_a_code_handler_does_not_deadlock(tmp_path):
    class Spends:
        def __init__(self):
            self.rt = None

        async def handle(self, m, ctx):
            await self.rt.charge("sink", TOKENS, "m")

    handler = Spends()
    async with _rt(tmp_path, Clock(T0), _cap(0.25, 5.0)) as rt:
        handler.rt = rt
        await rt.register_code("sink", handler, state_schema=LIST, initial_state={"got": []})
        await rt.send("t", "sink", "ping", {})
        assert await asyncio.wait_for(rt.tick(), 5) == 1
        assert (await rt.spend_today()).spent == pytest.approx(0.25)


@pytest.mark.asyncio
async def test_spend_survives_a_restart(tmp_path):
    async with _rt(tmp_path, Clock(T0), _cap(0.25, 5.0)) as rt:
        await rt.charge("places", TOKENS, "m")
    async with _rt(tmp_path, Clock(T0), _cap(0.25, 5.0)) as rt:
        summary = await rt.spend_today()
        assert summary.spent == pytest.approx(0.25)
        assert summary.by_address == {"places": pytest.approx(0.25)}


@pytest.mark.asyncio
async def test_a_failed_write_still_counts_in_memory(tmp_path):
    async with _rt(tmp_path, Clock(T0), _cap(0.25, 5.0)) as rt:
        await rt._db.execute("DROP TABLE spend")
        with pytest.raises(Exception):  # noqa: B017
            await rt.charge("places", TOKENS, "m")
        assert (await rt.spend_today()).spent == pytest.approx(0.25)


@pytest.mark.asyncio
async def test_exhausted_event_once_per_scope_per_day(tmp_path):
    bus, seen = EventBus(), []
    bus.subscribe("assistant.spend.exhausted", lambda e: seen.append(e.data) or None)
    clock = Clock(T0)
    cap = _cap(per_run=0.7, daily=1.0, reserve=0.4)
    async with _rt(tmp_path, clock, cap, bus=bus) as rt:
        await rt.create("swimming", _spec())
        await rt.send("t", "swimming", "nudge", {})
        await rt.tick()  # 0.7: background blocked
        for _ in range(3):
            await rt.send("t", "swimming", "nudge", {})
            await rt.tick()
        assert [e["scope"] for e in seen] == ["background"]
        await rt.charge("x", TOKENS, "m")  # 1.4: full
        for _ in range(3):
            await rt.tick()
        assert [e["scope"] for e in seen] == ["background", "all"]
        assert seen[1] == {
            "day": "2026-11-09",
            "spent": pytest.approx(1.4),
            "daily": 1.0,
            "scope": "all",
        }
        clock.now = NEXT_DAY
        await rt.charge("x", RunUsage(input_tokens=200, output_tokens=100), "m")  # 1.4 again
        await rt.tick()
        assert [e["scope"] for e in seen] == ["background", "all", "all"]


@pytest.mark.asyncio
async def test_price_failure_closes_the_day(tmp_path):
    errors: list[str] = []
    sink = logger.add(lambda m: errors.append(str(m)), level="ERROR")

    def broken(name, usage):
        raise RuntimeError("no price")

    try:
        async with _rt(tmp_path, Clock(T0), SpendCap(daily=5.0, price=broken)) as rt:
            await rt.create("swimming", _spec())
            await rt.send("t", "swimming", "nudge", {})
            assert await rt.tick() == 1
            assert any("no price" in e for e in errors)
            assert rt.spend_blocker("swimming") == SPEND_EXHAUSTED
            held = await rt.send("t", "swimming", "nudge", {})
            assert await rt.tick() == 0
            assert (await rt.inbox.get(held)).status == "pending"
    finally:
        logger.remove(sink)


@pytest.mark.asyncio
async def test_priority_is_blocked_at_exactly_the_cap(tmp_path):
    cap = _cap(daily=1.0, reserve=0.4, priority=frozenset({"nick"}))
    async with _rt(tmp_path, Clock(T0), cap) as rt:
        await rt.charge("x", TOKENS, "m")  # exactly 1.0
        assert rt.spend_blocker("nick") == SPEND_EXHAUSTED
