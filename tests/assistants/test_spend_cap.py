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
    cap = _cap(per_run=0.7, daily=1.0, reserve=0.4, priority=frozenset({"owner"}))
    async with _rt(tmp_path, Clock(T0), cap) as rt:
        await rt.create("swimming", _spec())
        await rt.create("owner", _spec())
        await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 1  # 0.7 spent: past 0.6, below 1.0
        assert rt.spend_blocker("swimming") == SPEND_EXHAUSTED
        assert rt.spend_blocker("owner") is None
        bg = await rt.send("t", "swimming", "nudge", {})
        owner = await rt.send("t", "owner", "nudge", {})
        assert await rt.tick() == 1
        assert (await rt.inbox.get(bg)).status == "pending"
        assert (await rt.inbox.get(owner)).status == "done"
        assert rt.spend_blocker("owner") == SPEND_EXHAUSTED  # 1.4 >= 1.0: full cap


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
    cap = _cap(daily=1.0, reserve=0.4, priority=frozenset({"owner"}))
    async with _rt(tmp_path, Clock(T0), cap) as rt:
        await rt.charge("x", TOKENS, "m")  # exactly 1.0
        assert rt.spend_blocker("owner") == SPEND_EXHAUSTED


class SlowModel:
    """A model that takes ``delay`` seconds per run, so runs overlap."""

    def __init__(self, delay: float = 0.2, bad: bool = False) -> None:
        self.delay, self.bad, self.runs = delay, bad, 0

    async def respond(self, messages, info: AgentInfo) -> ModelResponse:
        self.runs += 1
        await asyncio.sleep(self.delay)
        args = {} if self.bad else {"summary": "ok"}
        out = ToolCallPart(tool_name=info.output_tools[0].name, args=args)
        return ModelResponse(parts=[out], usage=RequestUsage(input_tokens=100, output_tokens=50))


@asynccontextmanager
async def _slow_rt(tmp_path, cap, model, n=5, **kw):
    async with AssistantRuntime(
        tmp_path / "r.db",
        factory=AgentFactory(),
        contracts=_contracts(),
        model=FunctionModel(model.respond),
        clock=Clock(T0),
        spend_cap=cap,
        **kw,
    ) as rt:
        for i in range(n):
            await rt.create(f"a{i}", _spec())
            await rt.send("t", f"a{i}", "nudge", {})
        yield rt


def test_run_reserve_rejects_bad_values():
    price = lambda n, u: 0.0  # noqa: E731
    for bad in (-0.1, 1.5):
        with pytest.raises(ValueError):
            SpendCap(daily=1.0, price=price, run_reserve=bad)
    SpendCap(daily=1.0, price=price, run_reserve=1.0)


@pytest.mark.asyncio
async def test_without_a_run_reserve_concurrent_runs_overshoot(tmp_path):
    model = SlowModel()
    async with _slow_rt(tmp_path, _cap(), model) as rt:
        assert await rt.tick() == 5  # the documented behaviour without run_reserve
        assert (await rt.spend_today()).spent == pytest.approx(5.0)


@pytest.mark.asyncio
async def test_run_reserve_limits_concurrent_runs_in_tick(tmp_path):
    model = SlowModel()
    async with _slow_rt(tmp_path, _cap(run_reserve=1.0), model) as rt:
        assert await rt.tick() == 1
        assert model.runs == 1
        assert (await rt.spend_today()).spent == pytest.approx(1.0)
        assert rt._spend.reserved == 0
        # the others wait, untouched
        pending = await rt.inbox.list(status="pending")
        assert len(pending) == 4 and all(m.attempts == 0 for m in pending)


@pytest.mark.asyncio
async def test_run_reserve_limits_concurrent_runs_in_run_forever(tmp_path):
    model = SlowModel(0.1)
    async with _slow_rt(tmp_path, _cap(run_reserve=1.0), model) as rt:
        task = asyncio.create_task(rt.run_forever(0.02))
        await asyncio.sleep(1.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert model.runs == 1
        assert (await rt.spend_today()).spent == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_reservation_released_after_success(tmp_path):
    async with _slow_rt(tmp_path, _cap(run_reserve=1.0), SlowModel(0.01), n=1) as rt:
        assert await rt.tick() == 1
        assert rt._spend.reserved == 0


@pytest.mark.asyncio
async def test_reservation_released_after_failure(tmp_path):
    async with _slow_rt(
        tmp_path, _cap(0.2, 5.0, run_reserve=1.0), SlowModel(0.01, bad=True), n=1
    ) as rt:
        assert await rt.tick() == 0
        assert rt._spend.reserved == 0


@pytest.mark.asyncio
async def test_reservation_released_after_cancellation(tmp_path):
    async with _slow_rt(tmp_path, _cap(0.2, 5.0, run_reserve=1.0), SlowModel(5.0), n=1) as rt:
        task = asyncio.create_task(rt.tick())
        await asyncio.sleep(0.2)
        assert rt._spend.reserved == 1.0
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert rt._spend.reserved == 0


@pytest.mark.asyncio
async def test_reservation_released_when_the_claim_finds_nothing(tmp_path):
    async with _slow_rt(tmp_path, _cap(run_reserve=1.0), SlowModel(0.01), n=1) as rt:
        await rt.inbox.fail_pending("a0", "gone")  # nothing due when the claim runs
        assert await rt._run_recipient("a0", T0) == 0
        assert rt._spend.reserved == 0


@pytest.mark.asyncio
async def test_a_second_assistant_runs_when_money_remains(tmp_path):
    model = SlowModel(0.05)
    async with _slow_rt(tmp_path, _cap(0.2, 1.0, run_reserve=0.5), model, n=3) as rt:
        assert await rt.tick() == 2  # 0.5 + 0.5 fits, a third would not
        assert await rt.tick() == 1  # spent 0.4 + 0.5 fits
        assert (await rt.spend_today()).spent == pytest.approx(0.6)


@pytest.mark.asyncio
async def test_run_reserve_keeps_the_priority_reserve(tmp_path):
    cap = _cap(0.1, 1.0, run_reserve=0.3, reserve=0.4, priority=frozenset({"a3"}))
    model = SlowModel(0.05)
    async with _slow_rt(tmp_path, cap, model, n=4) as rt:
        # others may hold 0.6: a0 and a1 fit, a2 would not; priority a3 still fits
        assert await rt.tick() == 3
        pending = await rt.inbox.list(status="pending")
        assert [m.recipient for m in pending] == ["a2"]


@pytest.mark.asyncio
async def test_waiting_for_an_in_flight_run_is_not_announced(tmp_path):
    bus, seen, warnings = EventBus(), [], []
    bus.subscribe("assistant.spend.exhausted", lambda e: seen.append(e.data) or None)
    sink = logger.add(lambda m: warnings.append(str(m)), level="WARNING")
    model = SlowModel(0.2)
    try:
        async with _slow_rt(tmp_path, _cap(0.1, 1.0, run_reserve=0.6), model, n=2, bus=bus) as rt:
            task = asyncio.create_task(rt.run_forever(0.02))
            await asyncio.sleep(1.0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert model.runs == 2  # the second ran once the first finished
    finally:
        logger.remove(sink)
    assert seen == [] and not [w for w in warnings if "not run" in w]


@pytest.mark.asyncio
async def test_a_stored_amount_is_not_erased_after_a_failed_write(tmp_path):
    async with _rt(tmp_path, Clock(T0), _cap(0.25, 5.0)) as rt:
        await rt._db.execute("ALTER TABLE spend RENAME TO spend_x")
        with pytest.raises(Exception):  # noqa: B017
            await rt.charge("p", TOKENS, "m")
        await rt._db.execute("ALTER TABLE spend_x RENAME TO spend")
        await rt.charge("p", TOKENS, "m")
        assert (await rt.spend_today()).spent == pytest.approx(0.5)


@pytest.mark.asyncio
async def test_a_day_that_cannot_fit_another_run_is_announced(tmp_path):
    bus, seen, warnings = EventBus(), [], []
    bus.subscribe("assistant.spend.exhausted", lambda e: seen.append(e.data) or None)
    sink = logger.add(lambda m: warnings.append(str(m)), level="WARNING")
    try:
        # one run costs 0.7; 0.7 + 0.5 passes 1.0, so the day is used up though spent < daily
        async with _rt(tmp_path, Clock(T0), _cap(0.7, 1.0, run_reserve=0.5), bus=bus) as rt:
            await rt.create("swimming", _spec())
            await rt.send("t", "swimming", "nudge", {})
            assert await rt.tick() == 1
            await rt.send("t", "swimming", "nudge", {})
            assert await rt.tick() == 0
            assert (await rt.spend_today()).spent < 1.0
            assert [e["scope"] for e in seen] == ["all"]
            assert any("not run" in w for w in warnings)
    finally:
        logger.remove(sink)


@pytest.mark.asyncio
async def test_spend_blocker_ignores_holds_but_a_second_run_waits(tmp_path):
    model = SlowModel(0.5)
    async with _slow_rt(tmp_path, _cap(0.1, 1.0, run_reserve=1.0), model, n=2) as rt:
        task = asyncio.create_task(rt.tick())
        await asyncio.sleep(0.2)
        assert rt._spend.reserved == 1.0  # a run holds the last of the money
        assert rt.spend_blocker("a0") is None and rt.spend_blocker("a1") is None
        assert await task == 1  # the second assistant waited
        assert model.runs == 1
        assert rt.spend_blocker("a1") == SPEND_EXHAUSTED  # spent 0.1 + 1.0 passes 1.0
