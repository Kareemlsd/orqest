"""The ``run_forever`` supervisor: one worker task per recipient."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime

FindRunnable = Callable[[datetime], Awaitable[list[str]]]
RunRecipient = Callable[[str, datetime], Awaitable[int]]


async def supervise(
    find: FindRunnable,
    run: RunRecipient,
    clock: Callable[[], datetime],
    poll_interval_s: float,
) -> None:
    """Run ``run(address, now)`` per runnable recipient, never two for one address.

    Each iteration reaps finished workers, then calls ``find(now)`` (fire due
    wakes, list runnable recipients) and starts a worker for every recipient
    without a live one. When the iteration neither finished nor started a
    worker it waits ``poll_interval_s``, waking early when a worker finishes.
    When the workers it reaped completed no message between them (failed
    runs, or a recipient ``find`` reports but ``run`` cannot claim), it
    sleeps ``poll_interval_s`` before calling ``find`` again, so such a
    recipient is retried once per poll instead of in a hot loop.

    Raises:
        BaseException: The first exception a worker raised, or one from
            ``find`` (both fatal), or the ``CancelledError`` of a cancelled
            supervisor. Every worker is cancelled and awaited first, so none
            touches the database after this returns.
    """
    workers: dict[str, asyncio.Task[int]] = {}
    try:
        while True:
            finished = [a for a, t in workers.items() if t.done()]
            completed = sum(workers.pop(a).result() for a in finished)  # re-raises a crash
            if finished and not completed:
                await asyncio.sleep(poll_interval_s)  # no progress: never re-find at once
            now = clock()
            started = [a for a in dict.fromkeys(await find(now)) if a not in workers]
            for address in started:
                workers[address] = asyncio.create_task(run(address, now))
            if finished or started:
                continue
            if workers:
                await asyncio.wait(
                    workers.values(), timeout=poll_interval_s, return_when=asyncio.FIRST_COMPLETED
                )
            else:
                await asyncio.sleep(poll_interval_s)
    finally:
        await _cancel_and_wait(list(workers.values()))


async def _cancel_and_wait(tasks: Iterable[asyncio.Task[int]]) -> None:
    """Cancel ``tasks`` and wait until all are done, even if cancelled again meanwhile."""
    tasks = list(tasks)
    for t in tasks:
        t.cancel()
    recancelled = False
    while pending := [t for t in tasks if not t.done()]:
        try:
            await asyncio.wait(pending)
        except asyncio.CancelledError:
            recancelled = True  # keep waiting: no worker may outlive the supervisor
    for t in tasks:
        if not t.cancelled():
            t.exception()  # mark retrieved; the supervisor's own exception wins
    if recancelled:
        raise asyncio.CancelledError
