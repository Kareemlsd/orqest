"""``wake_context`` supplies fresh data to an llm wake's prompt, never stored."""

import re
import sqlite3

import pytest
from pydantic_ai.messages import ModelRequest, UserPromptPart

from orqest.assistants import runtime as runtime_mod
from tests.assistants.test_runtime_llm import Script, _runtime, _spec, _with_planner


class Spy(Script):
    def __init__(self):
        super().__init__()
        self.prompts: list[str] = []

    def respond(self, messages, info):
        for m in messages:
            if isinstance(m, ModelRequest):
                for p in m.parts:
                    if isinstance(p, UserPromptPart) and isinstance(p.content, str):
                        self.prompts.append(p.content)
        return super().respond(messages, info)


async def _wake(tmp_path, wake_context=None):
    spy = Spy()
    async with _runtime(tmp_path, spy, wake_context=wake_context) as rt:
        await _with_planner(rt)
        await rt.create("swimming", _spec())
        mid = await rt.send("tester", "swimming", "nudge", {"note": "go"})
        assert await rt.tick() == 1
        assert (await rt.inbox.get(mid)).status == "done"
    return spy.prompts[0]


@pytest.mark.asyncio
async def test_no_callback_keeps_the_prompt_identical(tmp_path):
    async def none(record, batch):
        return None

    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    a = await _wake(tmp_path / "a")
    b = await _wake(tmp_path / "b", none)
    assert "## Context" not in a
    strip = lambda t: re.sub(r'"id": "[0-9a-f-]+"', '"id": X', t)  # noqa: E731
    assert strip(a) == strip(b)


@pytest.mark.asyncio
async def test_context_appears_after_new_messages(tmp_path):
    async def ctx(record, batch):
        return {"calendar": ["10:00 dentist"], "n": len(batch), "who": record.address}

    prompt = await _wake(tmp_path, ctx)
    msgs, context, rest = prompt.partition("## Context\n")
    assert msgs.rstrip().rsplit("## ", 1)[-1].startswith("New messages")
    assert '"calendar"' in rest and '"who": "swimming"' in rest and '"n": 1' in rest
    assert rest.index("## How to act") > 0


@pytest.mark.asyncio
async def test_none_leaves_the_section_out(tmp_path):
    async def none(record, batch):
        return None

    assert "## Context" not in await _wake(tmp_path, none)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["raise", "object", "list"])
async def test_a_failing_callback_still_runs_the_wake(tmp_path, bad, caplog):
    async def ctx(record, batch):
        if bad == "raise":
            raise RuntimeError("secret-detail")
        return {"x": object()} if bad == "object" else ["not", "a", "dict"]

    from loguru import logger

    seen: list[str] = []
    sink = logger.add(lambda m: seen.append(str(m)), level="WARNING")
    try:
        prompt = await _wake(tmp_path, ctx)
    finally:
        logger.remove(sink)
    assert "## Context" not in prompt
    assert any("wake_context" in s for s in seen)
    assert not any("secret-detail" in s for s in seen)


@pytest.mark.asyncio
async def test_a_slow_callback_is_cut_off(tmp_path, monkeypatch):
    import asyncio

    monkeypatch.setattr(runtime_mod, "WAKE_CONTEXT_TIMEOUT_S", 0.05)

    async def slow(record, batch):
        await asyncio.sleep(5)
        return {"late": True}

    assert "## Context" not in await _wake(tmp_path, slow)


@pytest.mark.asyncio
async def test_context_is_not_stored(tmp_path):
    async def ctx(record, batch):
        return {"marker": "zq-fresh-7781"}

    prompt = await _wake(tmp_path, ctx)
    assert "zq-fresh-7781" in prompt
    con = sqlite3.connect(tmp_path / "r.db")
    try:
        dump = "\n".join(con.iterdump())
    finally:
        con.close()
    assert "zq-fresh-7781" not in dump
