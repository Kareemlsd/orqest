"""run_forever supervises one worker per recipient: slow runs never block others."""

import asyncio
from datetime import UTC, datetime

import pytest
from loguru import logger

from orqest.assistants import AssistantRuntime
from orqest.assistants.workers import supervise
from orqest.observability import EventBus

POLL = 0.1
T0 = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)


class Crash(BaseException):
    """Simulated process kill: not an Exception, so the runtime cannot catch it."""


class Counter:
    async def handle(self, m, ctx):
        ctx.update_state({"count": ctx.state["count"] + 1})


class Noop:
    async def handle(self, m, ctx):
        pass


class Parked:
    """Blocks forever on its first message; records that it entered and was cancelled."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.cancelled = False
        self.task: asyncio.Task | None = None

    async def handle(self, m, ctx):
        self.task = asyncio.current_task()
        self.entered.set()
        try:
            await asyncio.Event().wait()  # never fires
        except asyncio.CancelledError:
            self.cancelled = True
            raise


async def _until(predicate, timeout: float = 2.0) -> None:
    async def poll() -> None:
        while not await predicate():
            await asyncio.sleep(0.005)

    await asyncio.wait_for(poll(), timeout)


async def _stop(runner: asyncio.Task) -> None:
    runner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(runner, 2)


@pytest.mark.asyncio
async def test_slow_recipient_does_not_block_others(tmp_path):
    slow = Parked()
    async with AssistantRuntime(tmp_path / "r.db") as rt:
        await rt.register_code("slow", slow)
        await rt.register_code("fast", Counter(), initial_state={"count": 0})
        await rt.send("t", "slow", "ping", {})
        runner = asyncio.create_task(rt.run_forever(poll_interval_s=POLL))
        try:
            await asyncio.wait_for(slow.entered.wait(), 2)
            await rt.send("t", "fast", "ping", {})

            async def fast_done() -> bool:
                return (await rt.get("fast")).state["count"] == 1

            await _until(fast_done, timeout=2 * POLL)
            assert not runner.done()
        finally:
            await _stop(runner)
        assert slow.cancelled


@pytest.mark.asyncio
async def test_worker_crash_stops_loop_and_cancels_siblings(tmp_path):
    parked = Parked()

    class Crasher:
        async def handle(self, m, ctx):
            await asyncio.wait_for(parked.entered.wait(), 2)  # crash while a sibling is parked
            raise Crash

    db = tmp_path / "r.db"
    async with AssistantRuntime(db) as rt:
        await rt.register_code("parked", parked)
        await rt.register_code("crasher", Crasher())
        parked_id = await rt.send("t", "parked", "ping", {})
        crash_id = await rt.send("t", "crasher", "ping", {})
        with pytest.raises(Crash):
            await asyncio.wait_for(rt.run_forever(poll_interval_s=POLL), 5)
        assert parked.cancelled and parked.task is not None and parked.task.done()
        assert (await rt.inbox.get(parked_id)).status == "processing"
        assert (await rt.inbox.get(crash_id)).status == "processing"
    async with AssistantRuntime(db) as rt:  # the next start recovers both
        await rt.register_code("parked", Noop())
        await rt.register_code("crasher", Noop())
        assert (await rt.inbox.get(parked_id)).status == "pending"
        assert await asyncio.wait_for(rt.tick(), 2) == 2
        assert (await rt.inbox.get(parked_id)).status == "done"


@pytest.mark.asyncio
async def test_one_worker_per_recipient(tmp_path):
    first_running = asyncio.Event()
    release = asyncio.Event()

    class Ordered:
        async def handle(self, m, ctx):
            if m.payload["i"] == 0:
                first_running.set()
                await asyncio.wait_for(release.wait(), 2)
            ctx.update_state({"seen": ctx.state["seen"] + [m.payload["i"]]})

    async with AssistantRuntime(tmp_path / "r.db") as rt:
        await rt.register_code("c", Ordered(), initial_state={"seen": []})
        live, peak = 0, 0
        run_recipient = rt._run_recipient

        async def counting(address, now):
            nonlocal live, peak
            live += 1
            peak = max(peak, live)
            try:
                return await run_recipient(address, now)
            finally:
                live -= 1

        rt._run_recipient = counting  # type: ignore[method-assign]
        await rt.send("t", "c", "ping", {"i": 0})
        runner = asyncio.create_task(rt.run_forever(poll_interval_s=0.01))
        try:
            await asyncio.wait_for(first_running.wait(), 2)
            await rt.send("t", "c", "ping", {"i": 1})
            await asyncio.sleep(0.1)  # ~10 polls while message 0 is still running
            release.set()

            async def both_done() -> bool:
                return (await rt.get("c")).state["seen"] == [0, 1]

            await _until(both_done)
        finally:
            await _stop(runner)
        assert peak == 1


@pytest.mark.asyncio
async def test_run_forever_cancel_cancels_workers(tmp_path):
    parked = Parked()
    async with AssistantRuntime(tmp_path / "r.db") as rt:
        await rt.register_code("parked", parked)
        mid = await rt.send("t", "parked", "ping", {})
        runner = asyncio.create_task(rt.run_forever(poll_interval_s=POLL))
        await asyncio.wait_for(parked.entered.wait(), 2)
        await _stop(runner)
        assert runner.cancelled()
        assert parked.cancelled and parked.task is not None and parked.task.done()
        assert (await rt.inbox.get(mid)).status == "processing"  # recovered on next start


@pytest.mark.asyncio
async def test_finished_worker_wakes_supervisor_promptly(tmp_path):
    """A backlog over the per-run cap drains without waiting for the poll interval."""
    async with AssistantRuntime(tmp_path / "r.db") as rt:
        await rt.register_code("c", Counter(), initial_state={"count": 0})
        for _ in range(45):  # three runs of at most 20
            await rt.send("t", "c", "ping", {})
        runner = asyncio.create_task(rt.run_forever(poll_interval_s=30))
        try:

            async def drained() -> bool:
                return (await rt.get("c")).state["count"] == 45

            await _until(drained)
        finally:
            await _stop(runner)


@pytest.mark.asyncio
async def test_idle_supervisor_sleeps_between_polls(tmp_path):
    async with AssistantRuntime(tmp_path / "r.db") as rt:
        polls = 0
        find = rt._due_runnable

        async def counting(now):
            nonlocal polls
            polls += 1
            return await find(now)

        rt._due_runnable = counting  # type: ignore[method-assign]
        runner = asyncio.create_task(rt.run_forever(poll_interval_s=0.05))
        await asyncio.sleep(0.3)
        await _stop(runner)
        assert 1 <= polls <= 10  # ~6 expected; a busy loop would poll thousands of times


@pytest.mark.asyncio
async def test_tick_contract_unchanged(tmp_path):
    """tick() still blocks for its slowest recipient, returns the count, and crashes early."""
    gate = asyncio.Event()

    class Slow:
        async def handle(self, m, ctx):
            await asyncio.wait_for(gate.wait(), 2)
            ctx.update_state({"count": ctx.state["count"] + 1})

    async with AssistantRuntime(tmp_path / "r.db", clock=lambda: T0) as rt:
        await rt.register_code("slow", Slow(), initial_state={"count": 0})
        await rt.register_code("fast", Counter(), initial_state={"count": 0})
        await rt.send("t", "slow", "ping", {})
        for _ in range(3):
            await rt.send("t", "fast", "ping", {})
        tick = asyncio.create_task(rt.tick())
        await asyncio.sleep(0.05)
        assert not tick.done()  # blocked on the slowest recipient
        gate.set()
        assert await asyncio.wait_for(tick, 2) == 4

    parked = Parked()

    class Crasher:
        async def handle(self, m, ctx):
            await asyncio.wait_for(parked.entered.wait(), 2)
            raise Crash

    async with AssistantRuntime(tmp_path / "c.db", clock=lambda: T0) as rt:
        await rt.register_code("parked", parked)
        await rt.register_code("crasher", Crasher())
        mid = await rt.send("t", "parked", "ping", {})
        await rt.send("t", "crasher", "ping", {})
        with pytest.raises(Crash):
            await asyncio.wait_for(rt.tick(), 2)
        assert parked.cancelled
        assert (await rt.inbox.get(mid)).status == "processing"


@pytest.mark.asyncio
async def test_second_cancel_still_waits_for_workers(tmp_path):
    entered, cleanup_started, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    task: list[asyncio.Task] = []

    class SlowCleanup:
        async def handle(self, m, ctx):
            task.append(asyncio.current_task())
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cleanup_started.set()
                await asyncio.wait_for(release.wait(), 2)  # slow cleanup after the cancel
                raise

    async with AssistantRuntime(tmp_path / "r.db") as rt:
        await rt.register_code("c", SlowCleanup())
        await rt.send("t", "c", "ping", {})
        runner = asyncio.create_task(rt.run_forever(poll_interval_s=POLL))
        await asyncio.wait_for(entered.wait(), 2)
        runner.cancel()
        await asyncio.wait_for(cleanup_started.wait(), 2)
        runner.cancel()  # a second cancel while the supervisor waits for its worker
        await asyncio.sleep(0.05)
        assert not runner.done()  # still waiting: the worker must not outlive it
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(runner, 2)
        assert task[0].done()


@pytest.mark.asyncio
async def test_worker_exception_propagates_and_cancels_siblings(tmp_path):
    """A commit failure (the runtime's own Exception) is fatal: siblings are cancelled."""
    parked = Parked()

    class AfterParked:
        async def handle(self, m, ctx):
            await asyncio.wait_for(parked.entered.wait(), 2)  # commit while a sibling is parked

    db = tmp_path / "r.db"
    async with AssistantRuntime(db) as rt:
        await rt.register_code("parked", parked)
        await rt.register_code("failing", AfterParked())
        parked_id = await rt.send("t", "parked", "ping", {})
        failing_id = await rt.send("t", "failing", "ping", {})
        complete = rt.inbox.complete

        async def broken_complete(message_id):
            if message_id == failing_id:
                raise RuntimeError("disk full")
            return await complete(message_id)

        rt.inbox.complete = broken_complete  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="disk full"):
            await asyncio.wait_for(rt.run_forever(poll_interval_s=POLL), 5)
        assert parked.cancelled and parked.task is not None and parked.task.done()
        assert (await rt.inbox.get(parked_id)).status == "processing"
        assert (await rt.inbox.get(failing_id)).status == "processing"  # commit rolled back


@pytest.mark.asyncio
async def test_runs_that_complete_nothing_do_not_hot_loop():
    """A recipient reported runnable whose runs complete 0 is retried once per poll."""
    finds, runs = 0, 0

    async def find(now):
        nonlocal finds
        finds += 1
        return ["ghost"]

    async def run(address, now):
        nonlocal runs
        runs += 1
        return 0

    runner = asyncio.create_task(supervise(find, run, lambda: T0, 0.05))
    await asyncio.sleep(0.3)
    await _stop(runner)
    assert 1 <= runs <= 10  # ~6 expected; without the guard it runs thousands of times
    assert finds <= 2 * runs + 2


@pytest.mark.asyncio
async def test_duplicate_find_results_start_one_worker():
    live, peak, release = 0, 0, asyncio.Event()

    async def find(now):
        return ["a", "a", "b", "a"]

    async def run(address, now):
        nonlocal live, peak
        live += 1
        peak = max(peak, live)
        try:
            await release.wait()
            return 1
        finally:
            live -= 1

    runner = asyncio.create_task(supervise(find, run, lambda: T0, 0.01))
    await asyncio.sleep(0.05)
    try:
        assert live == 2  # one worker for "a", one for "b"
    finally:
        release.set()
        await _stop(runner)
    assert peak == 2


@pytest.mark.asyncio
async def test_worker_cancelled_unexpectedly_is_fatal(tmp_path):
    """A worker that ends cancelled while run_forever is not cancelled is a crash, not a stop."""

    class Boom:
        async def handle(self, m, ctx):
            raise ValueError("boom")

    def cancelling_subscriber(event):
        raise asyncio.CancelledError  # e.g. a subscriber awaiting a cancelled future

    bus = EventBus()
    bus.subscribe("assistant.message.dead", cancelling_subscriber)
    async with AssistantRuntime(tmp_path / "r.db", bus=bus, max_attempts=1) as rt:
        await rt.register_code("svc", Boom())
        await rt.send("t", "svc", "ping", {})
        with pytest.raises(RuntimeError, match="worker 'svc' cancelled unexpectedly"):
            await asyncio.wait_for(rt.run_forever(poll_interval_s=POLL), 2)


@pytest.mark.asyncio
async def test_restarted_run_forever_recovers_in_flight_messages(tmp_path):
    parked = Parked()
    async with AssistantRuntime(tmp_path / "r.db") as rt:
        await rt.register_code("c", parked)
        mid = await rt.send("t", "c", "ping", {})
        runner = asyncio.create_task(rt.run_forever(poll_interval_s=POLL))
        await asyncio.wait_for(parked.entered.wait(), 2)
        await _stop(runner)
        assert (await rt.inbox.get(mid)).status == "processing"
        await rt.register_code("c", Noop())
        runner = asyncio.create_task(rt.run_forever(poll_interval_s=POLL))
        try:

            async def done() -> bool:
                return (await rt.inbox.get(mid)).status == "done"

            await _until(done)
        finally:
            await _stop(runner)


def _error_logs() -> tuple[list[str], int]:
    logs: list[str] = []
    return logs, logger.add(lambda m: logs.append(str(m)), level="ERROR")


@pytest.mark.asyncio
async def test_additional_crashed_workers_are_logged():
    async def find(now):
        return ["a", "b"]

    async def run(address, now):
        raise ValueError(f"crash in {address}")

    logs, sink = _error_logs()
    try:
        with pytest.raises(ValueError, match="crash in a"):
            await asyncio.wait_for(supervise(find, run, lambda: T0, POLL), 2)
    finally:
        logger.remove(sink)
    assert any("'b'" in line and "crash in b" in line for line in logs)
    assert not any("crash in a" in line for line in logs)  # the re-raised one is not logged


@pytest.mark.asyncio
async def test_sibling_failing_while_cancelled_is_logged():
    parked = asyncio.Event()

    async def find(now):
        return ["crasher", "parked"]

    async def run(address, now):
        if address == "parked":
            parked.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                raise ValueError("cleanup failed") from None
        await asyncio.wait_for(parked.wait(), 2)
        raise Crash

    logs, sink = _error_logs()
    try:
        with pytest.raises(Crash):
            await asyncio.wait_for(supervise(find, run, lambda: T0, POLL), 2)
    finally:
        logger.remove(sink)
    assert any("'parked'" in line and "cleanup failed" in line for line in logs)
