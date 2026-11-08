"""The ``run_forever`` supervisor: one worker task per recipient."""

from __future__ import annotations

import asyncio
import sqlite3
import traceback
from collections.abc import Awaitable, Callable
from datetime import datetime

from loguru import logger

FindRunnable = Callable[[datetime], Awaitable[list[str]]]
RunRecipient = Callable[[str, datetime], Awaitable[int]]


def log_crash(what: str, exc: BaseException) -> None:
    """Log ``exc`` at ERROR for a runtime with a keeper: no values, only where it happened.

    Only frames and exception types for the whole chain, with a message only for
    ``sqlite3.Error`` and ``OSError``, whose text holds no stored values. Not
    ``logger.opt(exception=exc)``: a sink with loguru's default ``diagnose=True`` prints the
    values of the variables on every traceback line, and a run's frames hold tool arguments
    and state. And not the exception's text, which can carry a value: pydantic's
    ``input_value=...``, a provider's echo.

    Args:
        what: What went wrong, in the caller's words.
        exc: The exception.
    """
    logger.error("{}:\n{}", what, _redacted(exc))


def _log_worker(address: str, what: str, exc: BaseException, *, redact: bool) -> None:
    """Log a worker's crash: with ``redact`` (a keeper) by :func:`log_crash`."""
    if redact:
        log_crash(f"worker {address!r} {what}", exc)
    else:
        logger.opt(exception=exc).error(f"worker {{a!r}} {what}: {{e!r}}", a=address, e=exc)


def _redacted(exc: BaseException) -> str:
    lines: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:  # a chain can loop
        seen.add(id(current))
        safe_text = isinstance(current, sqlite3.Error | OSError)
        lines.append(
            f"{type(current).__qualname__}: {current}" if safe_text else type(current).__qualname__
        )
        lines.extend(
            f'  File "{frame.filename}", line {frame.lineno}, in {frame.name}'
            for frame in traceback.extract_tb(current.__traceback__)
        )
        current = current.__cause__ or current.__context__
    return "\n".join(lines)


async def supervise(
    find: FindRunnable,
    run: RunRecipient,
    clock: Callable[[], datetime],
    poll_interval_s: float,
    *,
    redact: bool = False,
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

    A worker that ends cancelled while the supervisor itself is not being
    cancelled (e.g. a ``CancelledError`` escaping a bus subscriber) is a
    crash, not a stop. Every crash beyond the one raised, and any exception
    a worker raises while being cancelled, is logged at ERROR: by :func:`log_crash` with
    ``redact``, else with the exception attached.

    Raises:
        RuntimeError: A worker was cancelled unexpectedly (fatal).
        BaseException: The first exception a worker raised, or one from
            ``find`` (both fatal), or the ``CancelledError`` of a cancelled
            supervisor. Every worker is cancelled and awaited first, so none
            touches the database after this returns.
    """
    workers: dict[str, asyncio.Task[int]] = {}
    try:
        while True:
            finished = [(a, workers.pop(a)) for a, t in list(workers.items()) if t.done()]
            completed = _reap(finished, redact=redact)  # raises the first crash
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
        await _cancel_and_wait(workers, redact=redact)


def _reap(finished: list[tuple[str, asyncio.Task[int]]], *, redact: bool = False) -> int:
    """Sum the finished workers' completed counts, or raise the first one's crash."""
    crashes = [(a, e) for a, t in finished if (e := _crash(a, t)) is not None]
    if not crashes:
        return sum(t.result() for _, t in finished)
    for address, exc in crashes[1:]:
        _log_worker(address, "also crashed", exc, redact=redact)
    raise crashes[0][1]


def _crash(address: str, task: asyncio.Task[int]) -> BaseException | None:
    """The exception a finished worker ended with, or ``None`` if it returned."""
    if not task.cancelled():
        return task.exception()
    supervisor = asyncio.current_task()
    if supervisor is not None and supervisor.cancelling():
        return asyncio.CancelledError()  # the supervisor is being stopped
    error = RuntimeError(f"worker {address!r} cancelled unexpectedly")
    try:
        task.result()
    except asyncio.CancelledError as cancelled:
        error.__cause__ = cancelled  # keeps where the cancellation came from
    return error


async def _cancel_and_wait(workers: dict[str, asyncio.Task[int]], *, redact: bool = False) -> None:
    """Cancel ``workers`` and wait until all are done, even if cancelled again meanwhile.

    A worker that ends with an exception other than ``CancelledError`` is
    logged at ERROR (the supervisor's own exception is the one that propagates).
    """
    tasks = list(workers.values())
    for t in tasks:
        t.cancel()
    recancelled = False
    while pending := [t for t in tasks if not t.done()]:
        try:
            await asyncio.wait(pending)
        except asyncio.CancelledError:
            recancelled = True  # keep waiting: no worker may outlive the supervisor
    for address, t in workers.items():
        if not t.cancelled() and (exc := t.exception()) is not None:
            _log_worker(address, "failed while stopping", exc, redact=redact)
    if recancelled:
        raise asyncio.CancelledError
