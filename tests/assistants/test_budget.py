"""Per-assistant daily token budget: exhausted budgets hold messages until the next day."""

import asyncio
from datetime import UTC, datetime

import pytest
from loguru import logger
from pydantic import ValidationError
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage, RunUsage, UsageLimits

from orqest.assistants import AssistantRuntime
from orqest.assistants.budget import BUDGET_EXHAUSTED, UsageLedger, run_limits
from orqest.assistants.store import AssistantRecord
from orqest.autonomy.factory import AgentFactory
from orqest.observability import EventBus
from tests.assistants.test_runtime_llm import _contracts, _spec

T0 = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
NEXT_DAY = datetime(2026, 11, 10, 0, 0, 1, tzinfo=UTC)


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class Spender:
    """One model request per run, charged ``input_tokens`` + ``output_tokens``."""

    def __init__(self, input_tokens: int = 100, output_tokens: int = 50) -> None:
        self.usage = RequestUsage(input_tokens=input_tokens, output_tokens=output_tokens)
        self.runs = 0

    def respond(self, messages, info: AgentInfo) -> ModelResponse:
        self.runs += 1
        out = ToolCallPart(tool_name=info.output_tools[0].name, args={"summary": "ok"})
        return ModelResponse(parts=[out], usage=self.usage)


def _rt(tmp_path, spender: Spender, clock: Clock, **kw) -> AssistantRuntime:
    return AssistantRuntime(
        tmp_path / "r.db",
        factory=AgentFactory(),
        contracts=_contracts(),
        model=FunctionModel(spender.respond),
        clock=clock,
        **kw,
    )


@pytest.mark.asyncio
async def test_budget_holds_messages_until_next_day(tmp_path):
    spender, clock = Spender(), Clock(T0)
    async with _rt(tmp_path, spender, clock, daily_token_budget=150) as rt:
        await rt.create("swimming", _spec())
        await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 1  # under budget when it starts; uses 150 tokens
        held = await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 0
        msg = await rt.inbox.get(held)
        assert (msg.status, msg.attempts) == ("pending", 0)  # waits, never claimed
        assert spender.runs == 1
        clock.now = NEXT_DAY
        assert await rt.tick() == 1
        assert (await rt.inbox.get(held)).status == "done"
        assert (await rt.get("swimming")).status == "active"  # nothing was paused


@pytest.mark.asyncio
async def test_budget_event_once_per_day(tmp_path):
    bus, seen = EventBus(), []
    bus.subscribe("assistant.budget.exhausted", lambda e: seen.append(e) or None)
    spender, clock = Spender(), Clock(T0)
    async with _rt(tmp_path, spender, clock, daily_token_budget=150, bus=bus) as rt:
        await rt.create("swimming", _spec())
        await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 1
        await rt.send("t", "swimming", "nudge", {})
        for _ in range(3):
            assert await rt.tick() == 0
        assert [e.data for e in seen] == [
            {"address": "swimming", "day": "2026-11-09", "used": 150, "budget": 150}
        ]
        assert seen[0].agent_name == "swimming"
        clock.now = NEXT_DAY
        assert await rt.tick() == 1  # the held message runs and exhausts the new day
        await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 0
        assert await rt.tick() == 0
    assert [e.data["day"] for e in seen] == ["2026-11-09", "2026-11-10"]


@pytest.mark.asyncio
async def test_spec_budget_overrides_runtime_default(tmp_path):
    spender, clock = Spender(), Clock(T0)
    async with _rt(tmp_path, spender, clock, daily_token_budget=150) as rt:
        await rt.create("roomy", _spec(daily_token_budget=10_000))
        await rt.create("tight", _spec(daily_token_budget=150))
        await rt.create("default", _spec())
        for address in ("roomy", "tight", "default"):
            await rt.send("t", address, "nudge", {})
        assert await rt.tick() == 3
        for address in ("roomy", "tight", "default"):
            await rt.send("t", address, "nudge", {})
        assert await rt.tick() == 1  # only "roomy" is still under its own budget


@pytest.mark.asyncio
async def test_no_runtime_budget_means_no_limit(tmp_path):
    spender, clock = Spender(input_tokens=10**6), Clock(T0)
    async with _rt(tmp_path, spender, clock) as rt:
        await rt.create("swimming", _spec())
        for _ in range(2):
            await rt.send("t", "swimming", "nudge", {})
            assert await rt.tick() == 1


@pytest.mark.asyncio
async def test_budget_day_uses_budget_tz(tmp_path):
    late = datetime(2026, 11, 9, 23, 30, tzinfo=UTC)  # 00:30 on Nov 10 in Amsterdam (CET)
    ledger = UsageLedger(None, "Europe/Amsterdam")
    assert ledger.day(late) == "2026-11-10"
    assert UsageLedger(None, "UTC").day(late) == "2026-11-09"

    spender, clock = Spender(), Clock(datetime(2026, 11, 9, 22, 0, tzinfo=UTC))  # 23:00 there
    rt = _rt(tmp_path, spender, clock, daily_token_budget=150, budget_tz="Europe/Amsterdam")
    async with rt:
        await rt.create("swimming", _spec())
        await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 1
        await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 0
        clock.now = late  # still Nov 9 in UTC, already the next budget day
        assert await rt.tick() == 1


@pytest.mark.asyncio
async def test_record_usage_failure_does_not_fail_commit(tmp_path):
    warnings: list[str] = []
    sink = logger.add(lambda m: warnings.append(str(m)), level="WARNING")
    spender, clock = Spender(), Clock(T0)
    try:
        async with _rt(tmp_path, spender, clock, daily_token_budget=150) as rt:
            await rt.create("swimming", _spec())
            await rt._db.execute("DROP TABLE usage")  # the ledger write now fails
            mid = await rt.send("t", "swimming", "nudge", {})
            assert await rt.tick() == 1
            assert (await rt.inbox.get(mid)).status == "done"
            # not stored, but mirrored in memory so the budget still holds in-process
            assert rt._budget.used("swimming", T0) == 150
    finally:
        logger.remove(sink)
    assert any("usage recording for swimming failed" in w for w in warnings)


@pytest.mark.asyncio
async def test_usage_survives_restart(tmp_path):
    spender, clock = Spender(), Clock(T0)
    async with _rt(tmp_path, spender, clock, daily_token_budget=150) as rt:
        await rt.create("swimming", _spec())
        await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 1
        held = await rt.send("t", "swimming", "nudge", {})
    async with _rt(tmp_path, spender, clock, daily_token_budget=150) as rt:
        assert await rt.tick() == 0
        assert (await rt.inbox.get(held)).attempts == 0
        clock.now = NEXT_DAY
        assert await rt.tick() == 1


@pytest.mark.asyncio
async def test_usage_accumulates_within_a_day(tmp_path):
    spender, clock = Spender(input_tokens=30, output_tokens=10), Clock(T0)
    async with _rt(tmp_path, spender, clock, daily_token_budget=120) as rt:
        await rt.create("swimming", _spec())
        for expected in (40, 80, 120):
            await rt.send("t", "swimming", "nudge", {})
            assert await rt.tick() == 1
            assert rt._budget.used("swimming", T0) == expected
        await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 0


@pytest.mark.asyncio
async def test_code_assistants_are_unaffected(tmp_path):
    class Counter:
        async def handle(self, m, ctx):
            ctx.update_state({"n": ctx.state["n"] + 1})

    async with AssistantRuntime(tmp_path / "r.db", daily_token_budget=1) as rt:
        await rt.register_code("c", Counter(), initial_state={"n": 0})
        for _ in range(3):
            await rt.send("t", "c", "ping", {})
            assert await rt.tick() == 1


@pytest.mark.asyncio
async def test_exhausted_recipient_is_not_found_by_supervisor(tmp_path):
    """find and claim agree, so run_forever does not spin on an exhausted recipient."""
    spender, clock = Spender(), Clock(T0)
    async with _rt(tmp_path, spender, clock, daily_token_budget=150) as rt:
        await rt.create("swimming", _spec())
        await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 1
        await rt.send("t", "swimming", "nudge", {})
        assert await rt._due_runnable(T0) == []
        clock.now = NEXT_DAY
        assert await rt._due_runnable(NEXT_DAY) == ["swimming"]


def test_budget_validation():
    with pytest.raises(ValidationError):
        _spec(daily_token_budget=0)
    with pytest.raises(ValueError, match="daily_token_budget"):
        AssistantRuntime("unused.db", daily_token_budget=0)
    with pytest.raises(ValueError, match="budget_tz"):
        AssistantRuntime("unused.db", budget_tz="Mars/Olympus")
    assert BUDGET_EXHAUSTED == "daily token budget exhausted"


def test_budget_tz_directory_name_is_a_value_error():
    """A tzdata directory ("Europe") raises IsADirectoryError inside ZoneInfo: still ValueError."""
    with pytest.raises(ValueError, match="budget_tz"):
        UsageLedger(None, "Europe")


@pytest.mark.asyncio
async def test_budget_block_warns_once_per_day(tmp_path):
    warnings: list[str] = []
    sink = logger.add(lambda m: warnings.append(str(m)), level="WARNING")
    spender, clock = Spender(), Clock(T0)
    try:
        async with _rt(tmp_path, spender, clock, daily_token_budget=150) as rt:
            await rt.create("swimming", _spec())
            await rt.send("t", "swimming", "nudge", {})
            assert await rt.tick() == 1
            await rt.send("t", "swimming", "nudge", {})
            for _ in range(3):
                assert await rt._due_runnable(T0) == []
            held = [w for w in warnings if "not run" in w]
            assert len(held) == 1
            clock.now = NEXT_DAY
            assert await rt.tick() == 1  # runs, spends the new day's budget
            await rt.send("t", "swimming", "nudge", {})
            for _ in range(3):
                assert await rt._due_runnable(NEXT_DAY) == []
            assert len([w for w in warnings if "not run" in w]) == 2
    finally:
        logger.remove(sink)


@pytest.mark.asyncio
async def test_cancelled_run_is_still_charged(tmp_path):
    """A real cancellation charges what the run used, and the CancelledError propagates."""
    in_second_request = asyncio.Event()

    async def respond(messages, info: AgentInfo) -> ModelResponse:
        if not any(isinstance(m, ModelResponse) for m in messages):
            call = ToolCallPart(tool_name="update_state", args={"patch": {"sessions_done": 1}})
            return ModelResponse(parts=[call], usage=RequestUsage(input_tokens=70, output_tokens=5))
        in_second_request.set()
        await asyncio.Event().wait()  # parked until cancelled
        raise AssertionError("unreachable")

    rt = AssistantRuntime(
        tmp_path / "r.db",
        factory=AgentFactory(),
        contracts=_contracts(),
        model=FunctionModel(respond),
        clock=Clock(T0),
    )
    async with rt:
        await rt.create("swimming", _spec())
        mid = await rt.send("t", "swimming", "nudge", {})
        worker = asyncio.create_task(rt._run_recipient("swimming", T0))
        await asyncio.wait_for(in_second_request.wait(), 2)
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):  # a swallowed cancel would return instead
            await asyncio.wait_for(worker, 2)
        assert worker.cancelled()
        assert rt._budget.used("swimming", T0) == 75
        assert (await rt.inbox.get(mid)).status == "processing"  # recovered on next start


@pytest.mark.asyncio
async def test_record_usage_calling_lifecycle_on_own_address_fails_fast(tmp_path):
    """The charge runs as the address's own run: a self-targeted lifecycle call raises."""
    errors: list[BaseException] = []
    spender, clock = Spender(), Clock(T0)
    rt = _rt(tmp_path, spender, clock)

    async def pausing_ledger(address, usage):
        try:
            await rt.pause(address)  # would wait on the lock its own run holds
        except RuntimeError as exc:
            errors.append(exc)
            raise

    rt._record_usage = pausing_ledger  # type: ignore[method-assign]
    async with rt:
        await rt.create("swimming", _spec())
        await rt.send("t", "swimming", "nudge", {})
        assert await asyncio.wait_for(rt.tick(), 2) == 1
        assert (await rt.get("swimming")).status == "active"
    assert len(errors) == 1 and "own run" in str(errors[0])


def test_run_limits_bind_the_remaining_budget():
    base = UsageLimits(request_limit=20, tool_calls_limit=40)
    limits, binding = run_limits(base, 200)
    assert (limits.request_limit, limits.tool_calls_limit, limits.total_tokens_limit) == (
        20,
        40,
        200,
    )
    assert binding == 200
    assert run_limits(base, None) == (base, None)  # no budget: the configured limits
    tighter = UsageLimits(total_tokens_limit=100)
    assert run_limits(tighter, 200) == (tighter, None)  # the configured limit is smaller
    limits, binding = run_limits(None, 50)
    assert (limits.total_tokens_limit, binding) == (50, 50)


def test_ledger_remaining():
    ledger = UsageLedger(None, "UTC")
    ledger._used["a"] = ("2026-11-09", 800)
    record = AssistantRecord(
        address="a",
        kind="llm",
        status="active",
        version=1,
        spec=_spec(daily_token_budget=1000),
        state={},
    )
    assert ledger.remaining(record, T0) == 200
    assert ledger.remaining(record, NEXT_DAY) == 1000
    no_budget = record.model_copy(update={"spec": _spec()})
    assert ledger.remaining(no_budget, T0) is None


class TwoStep:
    """Two model requests per run (a tool round, then output), each charged ``per_request``."""

    def __init__(self, per_request: int) -> None:
        self.per_request = per_request
        self.runs = 0

    def respond(self, messages, info: AgentInfo) -> ModelResponse:
        usage = RequestUsage(input_tokens=self.per_request, output_tokens=0)
        if not any(isinstance(m, ModelResponse) for m in messages):
            self.runs += 1
            call = ToolCallPart(tool_name="update_state", args={"patch": {"sessions_done": 1}})
            return ModelResponse(parts=[call], usage=usage)
        out = ToolCallPart(tool_name=info.output_tools[0].name, args={"summary": "ok"})
        return ModelResponse(parts=[out], usage=usage)


@pytest.mark.asyncio
async def test_budget_binds_inside_a_run_and_holds_without_burning_attempts(tmp_path, monkeypatch):
    limits_used: list[UsageLimits | None] = []

    def spy(base, remaining):
        limits = run_limits(base, remaining)
        limits_used.append(limits[0])
        return limits

    monkeypatch.setattr("orqest.assistants.runtime.run_limits", spy)
    bus, seen = EventBus(), []
    bus.subscribe("assistant.budget.exhausted", lambda e: seen.append(e) or None)
    model, clock = TwoStep(per_request=400), Clock(T0)
    rt = AssistantRuntime(
        tmp_path / "r.db",
        factory=AgentFactory(),
        contracts=_contracts(),
        model=FunctionModel(model.respond),
        clock=clock,
        bus=bus,
        max_attempts=2,
    )
    async with rt:
        await rt.create("swimming", _spec(daily_token_budget=1000))
        await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 1  # 800 of 1000 used
        model.per_request = 150  # 300 per run: over the 200 left after the second request
        mid = await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 0
        assert model.runs == 2
        assert [lim.total_tokens_limit for lim in limits_used] == [1000, 200]
        assert (limits_used[1].request_limit, limits_used[1].tool_calls_limit) == (20, 40)
        msg = await rt.inbox.get(mid)
        assert (msg.status, msg.attempts) == ("pending", 0)  # the attempt is not counted
        assert msg.last_error == "held: daily token budget exhausted"
        assert rt._budget.used("swimming", T0) == 1100  # the failed run is charged
        for _ in range(4):  # more ticks than max_attempts: held, never dead-lettered
            assert await rt.tick() == 0
        assert model.runs == 2
        msg = await rt.inbox.get(mid)
        assert (msg.status, msg.attempts) == ("pending", 0)
        assert [e.data for e in seen] == [
            {"address": "swimming", "day": "2026-11-09", "used": 1100, "budget": 1000}
        ]
        clock.now = NEXT_DAY
        assert await rt.tick() == 1
        assert (await rt.inbox.get(mid)).status == "done"
        assert rt._budget.used("swimming", NEXT_DAY) == 300


@pytest.mark.asyncio
async def test_configured_request_limit_still_counts_an_attempt(tmp_path):
    """With today's budget partly spent (so a budget stop would be released), a
    configured request limit is still an ordinary, counted failure."""
    model, clock = TwoStep(per_request=10), Clock(T0)
    rt = AssistantRuntime(
        tmp_path / "r.db",
        factory=AgentFactory(),
        contracts=_contracts(),
        model=FunctionModel(model.respond),
        clock=clock,
        usage_limits=UsageLimits(request_limit=1),
        daily_token_budget=1000,
    )
    async with rt:
        await rt.create("swimming", _spec())
        await rt._record_usage("swimming", RunUsage(input_tokens=500))
        mid = await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 0
        msg = await rt.inbox.get(mid)
        assert (msg.status, msg.attempts) == ("pending", 1)
        assert "UsageLimitExceeded" in msg.last_error and "request_limit" in msg.last_error
        assert msg.available_at > T0  # retried with backoff


@pytest.mark.asyncio
async def test_run_bigger_than_a_whole_days_budget_fails_like_any_run(tmp_path):
    """Waiting a day cannot help a run that outgrows the full budget: the attempt counts."""
    model, clock = TwoStep(per_request=100), Clock(T0)
    rt = AssistantRuntime(
        tmp_path / "r.db",
        factory=AgentFactory(),
        contracts=_contracts(),
        model=FunctionModel(model.respond),
        clock=clock,
        max_attempts=1,
    )
    async with rt:
        await rt.create("swimming", _spec(daily_token_budget=150))
        mid = await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 0
        msg = await rt.inbox.get(mid)
        assert (msg.status, msg.attempts) == ("failed", 1)
        assert "total_tokens_limit of 150" in msg.last_error
        assert rt._budget.used("swimming", T0) == 200


@pytest.mark.asyncio
async def test_budget_stop_counts_the_attempt_when_usage_cannot_be_recorded(tmp_path):
    """Release relies on the charge to hold the message; unrecorded, the attempt counts."""
    model, clock = TwoStep(per_request=400), Clock(T0)
    rt = AssistantRuntime(
        tmp_path / "r.db",
        factory=AgentFactory(),
        contracts=_contracts(),
        model=FunctionModel(model.respond),
        clock=clock,
        max_attempts=5,
        backoff_base_s=0.0,
    )
    async with rt:
        await rt.create("swimming", _spec(daily_token_budget=1000))
        await rt.send("t", "swimming", "nudge", {})
        assert await rt.tick() == 1  # 800 of 1000 used
        await rt._db.execute("DROP TABLE usage")  # the ledger write now fails
        model.per_request = 150
        mid = await rt.send("t", "swimming", "nudge", {})
        for _ in range(6):
            assert await rt.tick() == 0
        assert model.runs == 2  # one paid run, then held by the in-memory mirror
        msg = await rt.inbox.get(mid)
        assert (msg.status, msg.attempts) == ("pending", 1)
        assert "total_tokens_limit of 200" in msg.last_error
        assert rt._budget.used("swimming", T0) == 1100
