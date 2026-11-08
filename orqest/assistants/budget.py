"""Per-assistant daily token budget: the usage ledger behind the budget check."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic_ai.usage import UsageLimits

from orqest.assistants._db import transaction

if TYPE_CHECKING:
    import aiosqlite
    from pydantic_ai.usage import RunUsage

    from orqest.assistants.store import AssistantRecord

BUDGET_EXHAUSTED = "daily token budget exhausted"
"""The blocker reason of an llm assistant that used up today's budget."""


class BudgetExceeded(Exception):
    """A run hit the token limit set by its assistant's remaining daily budget.

    The runtime returns the run's messages to ``pending`` without counting
    the attempt; they wait for the next budget day.
    """


def run_limits(
    base: UsageLimits | None, remaining: int | None
) -> tuple[UsageLimits | None, int | None]:
    """A run's usage limits: ``base`` with its token limit capped by the remaining budget.

    Args:
        base: The runtime's configured limits (request / tool-call limits are kept).
        remaining: Tokens left in today's budget; ``None`` means no budget.

    Returns:
        ``(limits, binding)``: the limits to run with, and the budget token
        limit when it is the one in force (``None`` when there is no budget
        or the configured ``total_tokens_limit`` is smaller).
    """
    if remaining is None:
        return base, None
    limits = base if base is not None else UsageLimits()
    configured = limits.total_tokens_limit
    if configured is not None and configured < remaining:
        return base, None
    return replace(limits, total_tokens_limit=remaining), remaining


class UsageLedger:
    """Tokens (input + output) each llm assistant used per day, and the budget check.

    The ``usage`` table is the record; the ledger mirrors each address's
    latest day in memory so the check stays synchronous and agrees between
    finding runnable recipients and claiming their messages. A day is the
    ISO date in ``tz``, so a budget clears by itself at that zone's midnight:
    an exhausted assistant's messages wait (unclaimed) until then, and
    nothing is paused. The runtime emits ``assistant.budget.exhausted``
    (``{"address", "day", "used", "budget"}``) the first time it finds an
    exhausted assistant with due messages on a given day. A run starts only
    while tokens remain, and runs with ``total_tokens_limit`` set to what
    remains (see :func:`run_limits`); a limit is checked after each model
    response, so the response that crosses it still counts and the day may
    overshoot by that much.

    Args:
        default_budget: Daily tokens for assistants whose spec sets no
            ``daily_token_budget``; ``None`` means no limit.
        tz: IANA time zone whose midnight starts a new budget day.

    Raises:
        ValueError: If ``default_budget`` is below 1 or ``tz`` is unknown.
    """

    def __init__(self, default_budget: int | None, tz: str) -> None:
        if default_budget is not None and default_budget < 1:
            raise ValueError("daily_token_budget must be >= 1 or None")
        try:
            self._tz = ZoneInfo(tz)
        except (
            ZoneInfoNotFoundError,
            ValueError,
            OSError,
        ) as exc:  # OSError: e.g. a tzdata directory
            raise ValueError(f"unknown budget_tz {tz!r}") from exc
        self._default = default_budget
        self._used: dict[str, tuple[str, int]] = {}  # address -> (day, tokens)
        self._announced: dict[str, str] = {}  # address -> day its exhaustion was announced

    def day(self, now: datetime) -> str:
        """The budget day of ``now``: its ISO date in the ledger's zone."""
        return now.astimezone(self._tz).date().isoformat()

    def used(self, address: str, now: datetime) -> int:
        """Tokens ``address`` used on ``now``'s budget day."""
        day, tokens = self._used.get(address, ("", 0))
        return tokens if day == self.day(now) else 0

    def budget_for(self, record: AssistantRecord) -> int | None:
        """The record's daily budget: its spec's own, else the default."""
        own = record.spec.daily_token_budget if record.spec is not None else None
        return own if own is not None else self._default

    def remaining(self, record: AssistantRecord, now: datetime) -> int | None:
        """Tokens left in the record's budget on ``now``'s day; ``None`` without a budget."""
        budget = self.budget_for(record)
        return None if budget is None else budget - self.used(record.address, now)

    def blocker(self, record: AssistantRecord, now: datetime) -> str | None:
        """:data:`BUDGET_EXHAUSTED` if today's tokens reached the budget, else ``None``."""
        budget = self.budget_for(record)
        if budget is not None and self.used(record.address, now) >= budget:
            return BUDGET_EXHAUSTED
        return None

    def warn_key(self, address: str, reason: str | None, now: datetime) -> tuple[str, ...]:
        """Key under which a blocked recipient is logged once: per day for the budget reason."""
        day = self.day(now) if reason == BUDGET_EXHAUSTED else ""
        return (address, reason or "", day)

    def exhausted_event(self, record: AssistantRecord, now: datetime) -> dict[str, Any] | None:
        """Data for ``assistant.budget.exhausted``, the first time per address per day.

        ``None`` when the budget is not exhausted or this day was announced
        already (in this process: a restart may announce a day once more).
        """
        day = self.day(now)
        if self.blocker(record, now) is None or self._announced.get(record.address) == day:
            return None
        self._announced[record.address] = day
        used = self.used(record.address, now)
        return {
            "address": record.address,
            "day": day,
            "used": used,
            "budget": self.budget_for(record),
        }

    async def load(self, db: aiosqlite.Connection, now: datetime) -> None:
        """Mirror the stored usage of recent days (call inside a transaction)."""
        since = (now.astimezone(self._tz).date() - timedelta(days=1)).isoformat()
        rows = await db.execute_fetchall(
            "SELECT address, day, tokens FROM usage WHERE day >= ? ORDER BY day", (since,)
        )
        self._used = {row["address"]: (row["day"], row["tokens"]) for row in rows}

    async def record(
        self, db: aiosqlite.Connection, address: str, now: datetime, usage: RunUsage
    ) -> None:
        """Add ``usage``'s input + output tokens to ``address``'s day, in its own transaction.

        If the write fails the tokens are still added to the in-memory mirror
        (so the budget holds in this process) and the error propagates.
        """
        tokens = usage.input_tokens + usage.output_tokens
        if not tokens:
            return
        day = self.day(now)
        try:
            async with transaction(db):
                rows = await db.execute_fetchall(
                    "INSERT INTO usage(address, day, tokens) VALUES (?, ?, ?)"
                    " ON CONFLICT(address, day) DO UPDATE SET tokens = tokens + excluded.tokens"
                    " RETURNING tokens",
                    (address, day, tokens),
                )
        except Exception:
            self._used[address] = (day, self.used(address, now) + tokens)
            raise
        self._used[address] = (day, rows[0]["tokens"])
