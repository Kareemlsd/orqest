import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from orqest.assistants._db import open_db, to_iso, transaction
from orqest.assistants.inbox import Inbox
from orqest.assistants.messages import Message

NOW = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)


def _msg(recipient: str, available_at: datetime = NOW) -> Message:
    return Message(
        sender="tester",
        recipient=recipient,
        type="test.ping",
        payload={"k": [1, 2]},
        available_at=available_at,
        created_at=NOW,
    )


@pytest.mark.asyncio
async def test_enqueue_claim_complete(tmp_path):
    db = await open_db(tmp_path / "a.db")
    inbox = Inbox(db)
    async with transaction(db):
        mid = await inbox.enqueue(_msg("planner"))
    async with transaction(db):
        claimed = await inbox.claim("planner", NOW)
    assert [m.id for m in claimed] == [mid]
    assert claimed[0].status == "processing" and claimed[0].attempts == 1
    assert claimed[0].payload == {"k": [1, 2]}
    async with transaction(db):
        await inbox.complete(mid)
    got = await inbox.get(mid)
    assert got is not None and got.status == "done"
    await db.close()


@pytest.mark.asyncio
async def test_not_yet_available_is_not_claimed(tmp_path):
    db = await open_db(tmp_path / "a.db")
    inbox = Inbox(db)
    async with transaction(db):
        await inbox.enqueue(_msg("p", NOW + timedelta(hours=1)))
    async with transaction(db):
        assert await inbox.claim("p", NOW) == []
        assert await inbox.pending_recipients(NOW) == []
    async with transaction(db):
        assert await inbox.pending_recipients(NOW + timedelta(hours=2)) == ["p"]
    await db.close()


@pytest.mark.asyncio
async def test_fail_backs_off_then_dead(tmp_path):
    db = await open_db(tmp_path / "a.db")
    inbox = Inbox(db)
    async with transaction(db):
        mid = await inbox.enqueue(_msg("p"))
    async with transaction(db):
        await inbox.claim("p", NOW)
    async with transaction(db):
        r = await inbox.fail(mid, "boom", NOW, backoff_base_s=2, max_attempts=2)
    assert r == "retry"
    m = await inbox.get(mid)
    assert m.status == "pending" and m.available_at == NOW + timedelta(seconds=2)
    async with transaction(db):
        assert await inbox.claim("p", NOW) == []
        assert len(await inbox.claim("p", NOW + timedelta(seconds=2))) == 1
    async with transaction(db):
        r = await inbox.fail(mid, "bang", NOW, backoff_base_s=2, max_attempts=2)
    assert r == "dead"
    m = await inbox.get(mid)
    assert m.status == "failed" and m.last_error == "bang"
    await db.close()


@pytest.mark.asyncio
async def test_rollback_on_base_exception(tmp_path):
    class Boom(BaseException): ...

    db = await open_db(tmp_path / "a.db")
    inbox = Inbox(db)
    with pytest.raises(Boom):
        async with transaction(db):
            await inbox.enqueue(_msg("x"))
            raise Boom
    assert await inbox.list() == []
    async with transaction(db):
        await inbox.enqueue(_msg("x"))
    assert len(await inbox.list()) == 1
    await db.close()


@pytest.mark.asyncio
async def test_recover_returns_processing_to_pending(tmp_path):
    path = tmp_path / "a.db"
    db = await open_db(path)
    inbox = Inbox(db)
    async with transaction(db):
        mid = await inbox.enqueue(_msg("p"))
    async with transaction(db):
        await inbox.claim("p", NOW)
    await db.close()
    db = await open_db(path)
    inbox = Inbox(db)
    async with transaction(db):
        assert await inbox.recover() == 1
    assert (await inbox.get(mid)).status == "pending"
    assert [m.id for m in await inbox.list(status="pending", recipient="p")] == [mid]
    await db.close()


@pytest.mark.asyncio
async def test_commit_failure_propagates_and_connection_usable(tmp_path):
    db = await open_db(tmp_path / "a.db")
    inbox = Inbox(db)
    real = db.execute
    state = {"fail": True}

    async def flaky(sql, *a, **k):
        if sql == "COMMIT" and state["fail"]:
            state["fail"] = False
            raise sqlite3.OperationalError("disk I/O error")
        return await real(sql, *a, **k)

    db.execute = flaky
    with pytest.raises(sqlite3.OperationalError, match="disk I/O"):
        async with transaction(db):
            await inbox.enqueue(_msg("x"))
    assert await inbox.list() == []
    async with transaction(db):
        await inbox.enqueue(_msg("y"))
    assert len(await inbox.list()) == 1
    await db.close()


@pytest.mark.asyncio
async def test_concurrent_transactions_serialised(tmp_path):
    db = await open_db(tmp_path / "a.db")
    inbox = Inbox(db)

    async def work(r):
        async with transaction(db):
            await inbox.enqueue(_msg(r))
            await asyncio.sleep(0)

    await asyncio.gather(work("a"), work("b"))
    assert sorted(m.recipient for m in await inbox.list()) == ["a", "b"]
    await db.close()


@pytest.mark.asyncio
async def test_backoff_grows_exponentially(tmp_path):
    db = await open_db(tmp_path / "a.db")
    inbox = Inbox(db)
    async with transaction(db):
        mid = await inbox.enqueue(_msg("p"))
    for expected in (2, 4, 8):
        async with transaction(db):
            assert len(await inbox.claim("p", NOW + timedelta(days=1))) == 1
        async with transaction(db):
            r = await inbox.fail(mid, "e", NOW, backoff_base_s=2, max_attempts=4)
        assert r == "retry"
        assert (await inbox.get(mid)).available_at == NOW + timedelta(seconds=expected)
    await db.close()


def test_to_iso_normalises_and_rejects_naive():
    from datetime import timezone

    d = datetime(2026, 11, 9, 17, 0, tzinfo=timezone(timedelta(hours=5)))
    assert to_iso(d) == "2026-11-09T12:00:00.000000Z"
    with pytest.raises(ValueError):
        to_iso(datetime(2026, 11, 9, 12, 0))


@pytest.mark.asyncio
async def test_claim_is_fifo_on_equal_created_at(tmp_path):
    db = await open_db(tmp_path / "a.db")
    inbox = Inbox(db)
    ids = ["zz", "aa", "mm", "bb"]  # id order deliberately differs from enqueue order
    async with transaction(db):
        for mid in ids:
            await inbox.enqueue(_msg("p").model_copy(update={"id": mid}))
    async with transaction(db):
        first = await inbox.claim("p", NOW, limit=1)
        rest = await inbox.claim("p", NOW)
    assert [m.id for m in first + rest] == ids
    assert [m.id for m in await inbox.list(recipient="p")] == ids
    await db.close()


@pytest.mark.asyncio
async def test_cancel_at_begin_leaves_no_dangling_transaction(tmp_path):
    db = await open_db(tmp_path / "a.db")

    async def txn():
        async with transaction(db):
            await db.execute("SELECT 1")

    try:
        for spins in range(4):  # cancel at BEGIN and at a few later await points
            task = asyncio.create_task(txn())
            for _ in range(spins + 1):
                await asyncio.sleep(0)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            await asyncio.wait_for(txn(), timeout=2)  # a dangling BEGIN would fail here
            assert not db.in_transaction
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_has_due_retry_only_for_due_attempted_pending(tmp_path):
    db = await open_db(tmp_path / "a.db")
    inbox = Inbox(db)
    async with transaction(db):
        mid = await inbox.enqueue(_msg("p"))
        await inbox.enqueue(_msg("q"))
        assert not await inbox.has_due_retry("p", NOW)  # never attempted
        await inbox.claim("p", NOW, limit=1)
        assert not await inbox.has_due_retry("p", NOW)  # processing, not pending
        await inbox.fail(mid, "boom", NOW, backoff_base_s=60, max_attempts=5)
        assert not await inbox.has_due_retry("p", NOW)  # backing off, not yet due
        assert await inbox.has_due_retry("p", NOW + timedelta(minutes=2))
        assert not await inbox.has_due_retry("q", NOW + timedelta(minutes=2))
    await db.close()


@pytest.mark.asyncio
async def test_release_returns_claim_without_counting_the_attempt(tmp_path):
    db = await open_db(tmp_path / "a.db")
    try:
        inbox = Inbox(db)
        async with transaction(db):
            mid = await inbox.enqueue(_msg("p"))
        for _ in range(3):  # releasing never accumulates attempts
            async with transaction(db):
                [claimed] = await inbox.claim("p", NOW)
                assert claimed.attempts == 1
                await inbox.release(mid)
            m = await inbox.get(mid)
            assert (m.status, m.attempts, m.available_at) == ("pending", 0, NOW)
        assert m.last_error is None
        async with transaction(db):
            await inbox.claim("p", NOW)
            await inbox.release(mid, note="held: budget")
        m = await inbox.get(mid)
        assert (m.status, m.attempts, m.last_error) == ("pending", 0, "held: budget")
        async with transaction(db):
            with pytest.raises(KeyError):
                await inbox.release(mid)  # not processing
            with pytest.raises(KeyError):
                await inbox.release("missing")
    finally:
        await db.close()
