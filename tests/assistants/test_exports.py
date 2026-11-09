import asyncio

import pytest

import orqest.assistants as assistants
from orqest.assistants import AssistantRuntime

EXPECTED = [
    "AssistantRuntime",
    "AssistantSpec",
    "AssistantRecord",
    "Wake",
    "next_fire",
    "Message",
    "Contract",
    "ContractRef",
    "ContractRegistry",
    "ContractViolation",
    "WakeContext",
    "CodeHandler",
    "StateValidationError",
    "UnknownRecipient",
    "ViewSnapshot",
    "ViewValidationError",
    "merge_patch",
    "ArtifactMeta",
    "UnknownArtifact",
    "SpendCap",
    "SpendSummary",
    "SPEND_EXHAUSTED",
]


def test_public_exports():
    assert sorted(assistants.__all__) == sorted(EXPECTED)
    for name in EXPECTED:
        assert getattr(assistants, name) is not None


class Counter:
    async def handle(self, m, ctx):
        ctx.update_state({"count": ctx.state["count"] + 1})


@pytest.mark.asyncio
async def test_run_forever_processes_then_cancels(tmp_path):
    async with AssistantRuntime(tmp_path / "r.db") as rt:
        await rt.register_code("c", Counter(), initial_state={"count": 0})
        runner = asyncio.create_task(rt.run_forever(poll_interval_s=0.01))
        await rt.send("tester", "c", "ping", {})
        for _ in range(200):
            if (await rt.get("c")).state["count"] == 1:
                break
            await asyncio.sleep(0.01)
        assert (await rt.get("c")).state["count"] == 1
        runner.cancel()
        with pytest.raises(asyncio.CancelledError):  # cancellation propagates
            await runner
        assert runner.cancelled()


@pytest.mark.asyncio
async def test_run_forever_survives_a_stray_cancelled_error_from_a_handler(tmp_path):
    class StrayCancel:
        async def handle(self, message, ctx):
            f = asyncio.get_running_loop().create_future()
            f.cancel()
            await f  # a library-internal cancelled future, not a cancel of the loop

    async with AssistantRuntime(tmp_path / "r.db", max_attempts=1) as rt:
        await rt.register_code("bad", StrayCancel())
        await rt.register_code("c", Counter(), initial_state={"count": 0})
        runner = asyncio.create_task(rt.run_forever(poll_interval_s=0.01))
        mid = await rt.send("tester", "bad", "ping", {})
        for _ in range(200):
            if (await rt.inbox.get(mid)).status == "failed":
                break
            await asyncio.sleep(0.01)
        await rt.send("tester", "c", "ping", {})
        for _ in range(200):
            if (await rt.get("c")).state["count"] == 1:
                break
            await asyncio.sleep(0.01)
        assert not runner.done()  # the loop is still running
        assert (await rt.inbox.get(mid)).status == "failed"
        assert (await rt.get("c")).state["count"] == 1
        runner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await runner


@pytest.mark.asyncio
async def test_run_forever_propagates_fatal_errors(tmp_path):
    async with AssistantRuntime(tmp_path / "r.db") as rt:

        async def boom(now) -> list[str]:
            raise RuntimeError("db gone")

        rt._due_runnable = boom  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="db gone"):
            await rt.run_forever(poll_interval_s=0.01)


@pytest.mark.asyncio
async def test_concept_doc_snippet(tmp_path):
    """Mirrors the runnable snippet in docs/concepts/assistants.md."""

    class Echo:
        async def handle(self, message, ctx):
            ctx.update_state({"count": ctx.state["count"] + 1})
            ctx.reply(message, "echoed", {"n": ctx.state["count"]})

    class Sink:
        async def handle(self, message, ctx):
            ctx.update_state(
                {"got": ctx.state["got"] + [{"type": message.type, **message.payload}]}
            )

    async with AssistantRuntime(tmp_path / "assistants.db") as rt:
        await rt.register_code("echo", Echo(), initial_state={"count": 0})
        await rt.register_code("sink", Sink(), initial_state={"got": []})
        await rt.send("sink", "echo", "ping", {})
        await rt.tick()
        await rt.tick()
        assert (await rt.get("sink")).state == {"got": [{"type": "echoed", "n": 1}]}
