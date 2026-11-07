from datetime import UTC, datetime, time, timedelta

import pytest
from loguru import logger

from orqest.assistants import AssistantRuntime, UnknownRecipient
from orqest.assistants._db import from_iso, transaction
from orqest.assistants.schedule import Wake
from orqest.assistants.store import AssistantStore

T0 = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)  # a Monday
SCHEMA = {"type": "object", "properties": {"got": {"type": "array"}}, "required": ["got"]}


class Sink:
    async def handle(self, m, ctx):
        ctx.update_state({"got": ctx.state["got"] + [{"type": m.type, **m.payload}]})


class Planner:
    async def handle(self, m, ctx):
        if m.type == "plan":
            ctx.schedule_once(ctx.now + timedelta(hours=1), "pre-swim")


def _clock():
    now = [T0]
    return now, (lambda: now[0])


async def _open(tmp_path, clock, handler=None):
    rt = AssistantRuntime(tmp_path / "a.db", clock=clock)
    await rt.__aenter__()
    await rt.register_code("bot", handler or Sink(), state_schema=SCHEMA, initial_state={"got": []})
    return rt


async def _sync(rt, wakes, now):
    async with transaction(rt._db):
        await rt._sched().sync_spec_wakes("bot", wakes, now)


async def _wakes(rt):
    cur = await rt._db.execute("SELECT * FROM wakes ORDER BY id")
    return await cur.fetchall()


@pytest.mark.asyncio
async def test_weekly_wake_delivers_message(tmp_path):
    now, clock = _clock()
    rt = await _open(tmp_path, clock)
    try:
        wake = Wake(kind="weekly", weekday=6, at_time=time(18, 0), reason="weekly-plan")
        await _sync(rt, [wake], now[0])
        assert await rt.tick() == 0
        now[0] = datetime(2026, 11, 15, 18, 30, tzinfo=UTC)  # Sunday
        assert await rt.tick() == 1
        got = (await rt.get("bot")).state["got"]
        assert got[0]["type"] == "wake" and got[0]["reason"] == "weekly-plan"
    finally:
        await rt.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_missed_wakes_fire_once(tmp_path):
    now, clock = _clock()
    rt = await _open(tmp_path, clock)
    try:
        await _sync(rt, [Wake(kind="daily", at_time=time(7, 0), reason="d")], now[0])
        now[0] = T0 + timedelta(days=5)  # Saturday 12:00
        assert await rt.tick() == 1
        assert len((await rt.get("bot")).state["got"]) == 1
        (row,) = await _wakes(rt)
        assert from_iso(row["next_run"]) == datetime(2026, 11, 15, 7, 0, tzinfo=UTC)
        assert await rt.tick() == 0
    finally:
        await rt.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_once_wake_fires_once_then_inactive(tmp_path):
    now, clock = _clock()
    rt = await _open(tmp_path, clock)
    try:
        await rt.schedule_once("bot", T0 + timedelta(hours=1), "ping")
        assert await rt.tick() == 0
        now[0] = T0 + timedelta(hours=2)
        assert await rt.tick() == 1
        assert await rt.tick() == 0
        (row,) = await _wakes(rt)
        assert row["active"] == 0
        assert len((await rt.get("bot")).state["got"]) == 1
    finally:
        await rt.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_paused_assistant_wakes_are_skipped_not_queued(tmp_path):
    now, clock = _clock()
    rt = await _open(tmp_path, clock)
    try:
        await _sync(rt, [Wake(kind="daily", at_time=time(7, 0))], now[0])
        async with transaction(rt._db):
            await AssistantStore(rt._db).set_status("bot", "paused")
        now[0] = T0 + timedelta(days=2)
        assert await rt.tick() == 0
        cur = await rt._db.execute("SELECT COUNT(*) FROM messages")
        assert (await cur.fetchone())[0] == 0
        (row,) = await _wakes(rt)
        assert from_iso(row["next_run"]) > now[0] and row["active"] == 1
    finally:
        await rt.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_retired_assistant_wakes_go_inactive(tmp_path):
    now, clock = _clock()
    rt = await _open(tmp_path, clock)
    try:
        await _sync(rt, [Wake(kind="daily", at_time=time(7, 0))], now[0])
        async with transaction(rt._db):
            await AssistantStore(rt._db).set_status("bot", "retired")
        now[0] = T0 + timedelta(days=2)
        await rt.tick()
        (row,) = await _wakes(rt)
        assert row["active"] == 0
    finally:
        await rt.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_sync_spec_wakes_replaces_spec_rows_only(tmp_path):
    now, clock = _clock()
    rt = await _open(tmp_path, clock)
    try:
        await rt.schedule_once("bot", T0 + timedelta(hours=1), "keep")
        await _sync(rt, [Wake(kind="daily", at_time=time(7, 0))], now[0])
        await _sync(
            rt,
            [Wake(kind="daily", at_time=time(8, 0)), Wake(kind="daily", at_time=time(9, 0))],
            now[0],
        )
        rows = await _wakes(rt)
        assert sorted(r["source"] for r in rows) == ["once", "spec", "spec"]
    finally:
        await rt.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_handler_scheduled_wake_survives_restart(tmp_path):
    now, clock = _clock()
    rt = await _open(tmp_path, clock, Planner())
    try:
        await rt.send("user", "bot", "plan", {})
        assert await rt.tick() == 1
    finally:
        await rt.__aexit__(None, None, None)
    rt = AssistantRuntime(tmp_path / "a.db", clock=clock)
    await rt.__aenter__()
    try:
        await rt.register_code("bot", Sink())
        now[0] = T0 + timedelta(hours=1, minutes=1)
        assert await rt.tick() == 1
        got = (await rt.get("bot")).state["got"]
        assert got == [
            {
                "type": "wake",
                "reason": "pre-swim",
                "wake_id": got[0]["wake_id"],
                "scheduled_for": got[0]["scheduled_for"],
            }
        ]
    finally:
        await rt.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_failed_handler_schedules_nothing(tmp_path):
    class Bad:
        async def handle(self, m, ctx):
            ctx.schedule_once(ctx.now + timedelta(hours=1), "x")
            raise RuntimeError("boom")

    now, clock = _clock()
    rt = await _open(tmp_path, clock, Bad())
    try:
        await rt.send("user", "bot", "plan", {})
        await rt.tick()
        assert await _wakes(rt) == []
    finally:
        await rt.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_runtime_schedule_once_validation(tmp_path):
    now, clock = _clock()
    rt = await _open(tmp_path, clock)
    try:
        with pytest.raises(UnknownRecipient):
            await rt.schedule_once("ghost", T0 + timedelta(hours=1), "x")
        with pytest.raises(ValueError):
            await rt.schedule_once("bot", datetime(2026, 11, 10), "x")
        async with transaction(rt._db):
            await AssistantStore(rt._db).set_status("bot", "retired")
        with pytest.raises(UnknownRecipient):
            await rt.schedule_once("bot", T0 + timedelta(hours=1), "x")
    finally:
        await rt.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_paused_once_wake_waits_in_the_inbox_until_resume(tmp_path):
    now, clock = _clock()
    rt = await _open(tmp_path, clock)
    try:
        wake_id = await rt.schedule_once("bot", T0 + timedelta(minutes=5), "remind")
        await rt.pause("bot")
        now[0] = T0 + timedelta(minutes=10)
        assert await rt.tick() == 0
        [msg] = await rt.inbox.list(recipient="bot")
        assert (msg.type, msg.status) == ("wake", "pending")
        (row,) = await _wakes(rt)
        assert row["active"] == 0  # a once wake fires a single time
        await rt.resume("bot")
        now[0] = T0 + timedelta(minutes=20)
        assert await rt.tick() == 1
        [got] = (await rt.get("bot")).state["got"]
        assert (got["type"], got["reason"], got["wake_id"]) == ("wake", "remind", wake_id)
    finally:
        await rt.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_undecodable_wake_row_is_deactivated_not_raised(tmp_path):
    logs: list[str] = []
    sink = logger.add(lambda m: logs.append(str(m)), level="WARNING")
    now, clock = _clock()
    rt = await _open(tmp_path, clock)
    try:
        await rt.schedule_once("bot", T0 + timedelta(minutes=1), "bad")
        good = await rt.schedule_once("bot", T0 + timedelta(minutes=2), "good")
        async with transaction(rt._db):
            await rt._db.execute("UPDATE wakes SET wake_json='{oops' WHERE id<>?", (good,))
        now[0] = T0 + timedelta(minutes=5)
        assert await rt.tick() == 1
        assert [g["reason"] for g in (await rt.get("bot")).state["got"]] == ["good"]
        assert [r["active"] for r in await _wakes(rt)] == [0, 0]
        assert await rt.tick() == 0
    finally:
        await rt.__aexit__(None, None, None)
        logger.remove(sink)
    assert sum("could not be decoded" in line for line in logs) == 1
