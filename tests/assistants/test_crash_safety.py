"""Crash-injection property test: no loss, no duplicates across simulated kills."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

from orqest.assistants import AssistantRuntime

T0 = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)


def clock() -> datetime:
    return T0


class Crash(BaseException):
    """Simulated process kill: not an Exception, so the runtime cannot catch it."""


class Counter:
    """Counts, records the message id, forwards one message to ``sink``.

    Raises ``Crash`` on the first attempt of any message whose payload index is
    in ``crash_on``, after buffering its effects (which must be rolled back).
    """

    def __init__(self, crash_on: set[int]) -> None:
        self.crash_on = crash_on

    async def handle(self, m, ctx) -> None:
        ctx.update_state({"count": ctx.state["count"] + 1, "seen": ctx.state["seen"] + [m.id]})
        ctx.send("sink", "forwarded", {"i": m.payload["i"]})
        if m.payload["i"] in self.crash_on and m.attempts == 1:
            raise Crash


class Sink:
    async def handle(self, m, ctx) -> None:
        ctx.update_state({"got": ctx.state["got"] + [{"i": m.payload["i"]}]})


async def _register(rt: AssistantRuntime, crash_on: set[int]) -> None:
    await rt.register_code("counter", Counter(crash_on), initial_state={"count": 0, "seen": []})
    await rt.register_code("sink", Sink(), initial_state={"got": []})


async def _seed(db: Path, n: int) -> list[str]:
    async with AssistantRuntime(db, clock=clock) as rt:
        await _register(rt, set())
        return [await rt.send("user", "counter", "work", {"i": i}) for i in range(n)]


async def _scenario(db: Path, n: int, crash_on: set[int]) -> None:
    ids = await _seed(db, n)
    restarts = 0
    for _ in range(len(crash_on) + 2):  # each iteration is one process lifetime
        try:
            async with AssistantRuntime(db, clock=clock) as rt:
                await _register(rt, crash_on)
                while await rt.tick():
                    pass
                break
        except Crash:
            restarts += 1  # simulated kill -> restart on the same DB
    else:
        raise AssertionError(f"no convergence after {len(crash_on) + 2} process lifetimes")
    assert restarts == len(crash_on)  # each crash-marked message kills exactly one lifetime
    async with AssistantRuntime(db, clock=clock) as rt:
        await _register(rt, crash_on)
        counter, sink = await rt.get("counter"), await rt.get("sink")
        assert counter.state["count"] == n
        assert sorted(counter.state["seen"]) == sorted(ids)  # every message exactly once
        assert sorted(x["i"] for x in sink.state["got"]) == list(range(n))  # outbox exactly once
        assert all(m.status == "done" for m in await rt.inbox.list())


@settings(max_examples=30, deadline=None)
@given(n=st.integers(1, 15), data=st.data())
def test_no_loss_no_duplicates_across_crashes(tmp_path_factory, n, data):
    crash_on = data.draw(st.sets(st.integers(0, n - 1)))
    db = tmp_path_factory.mktemp("crash") / "r.db"
    asyncio.run(_scenario(db, n, crash_on))
