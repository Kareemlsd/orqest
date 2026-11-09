"""A daily spend cap across all assistants: the spend ledger behind the cap check."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from loguru import logger
from pydantic import BaseModel
from pydantic_ai.usage import RunUsage

from orqest.assistants._db import transaction

if TYPE_CHECKING:
    import aiosqlite

SPEND_EXHAUSTED = "daily spend cap reached"
"""The blocker reason of an llm assistant held back by the daily spend cap."""


@dataclass(frozen=True)
class SpendCap:
    """A daily cap on what all assistants spend together.

    Orqest does not know a currency: ``price`` turns a model name and a run's
    usage into an amount, and ``daily`` is in the same unit.

    Args:
        daily: Amount per day across all assistants; must be positive.
        price: ``(model_name, usage) -> amount``; ``model_name`` is ``None``
            when no name is known. If it raises (or returns a negative or
            non-finite number) the rest of the day is charged, so a broken
            price cannot lift the cap.
        priority: Addresses that may spend the reserve.
        reserve: The last part of the day only ``priority`` addresses may use.
        run_reserve: The amount held for each llm run in flight (taken when the
            run is claimed, released when it is charged). An address is blocked
            when one more run would not fit: ``spent + held + run_reserve``
            above its limit. With ``0`` (the default) only ``spent`` counts, so
            runs that start together may each overshoot; with it set, a run
            overshoots only by its actual cost above the reservation.

    Raises:
        ValueError: Unless ``daily > 0``, ``0 <= reserve < daily`` and
            ``0 <= run_reserve <= daily``.
    """

    daily: float
    price: Callable[[str | None, RunUsage], float]
    priority: frozenset[str] = frozenset()
    reserve: float = 0.0
    run_reserve: float = 0.0

    def __post_init__(self) -> None:
        if not self.daily > 0:
            raise ValueError("daily must be > 0")
        if not 0 <= self.reserve < self.daily:
            raise ValueError("reserve must satisfy 0 <= reserve < daily")
        if not 0 <= self.run_reserve <= self.daily:
            raise ValueError("run_reserve must satisfy 0 <= run_reserve <= daily")


class SpendSummary(BaseModel):
    """What was spent on one budget day."""

    day: str
    spent: float
    daily: float
    by_address: dict[str, float]


class SpendLedger:
    """What each address spent per day, and the cap check.

    The ``spend`` table is the record; the ledger mirrors today's amounts in
    memory so the check stays synchronous. A day is the ISO date in ``tz``.
    A run starts only while the cap allows it and is charged when it ends, so
    without ``run_reserve`` the day can overshoot by up to one run per assistant
    running at once; with it, by a run's actual cost above its reservation.

    Raises:
        ValueError: If ``tz`` is unknown.
    """

    def __init__(self, cap: SpendCap, tz: str) -> None:
        try:
            self._tz = ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
            raise ValueError(f"unknown budget_tz {tz!r}") from exc
        self.cap = cap
        self._day = ""
        self._by: dict[str, float] = {}
        self._announced: set[tuple[str, str]] = set()  # (day, scope)
        self.reserved = 0.0  # held for runs in flight; memory only

    def day(self, now: datetime) -> str:
        """The budget day of ``now``: its ISO date in the ledger's zone."""
        return now.astimezone(self._tz).date().isoformat()

    def by_address(self, now: datetime) -> dict[str, float]:
        """Amounts spent on ``now``'s day, per address."""
        return dict(self._by) if self._day == self.day(now) else {}

    def spent(self, now: datetime) -> float:
        """Total spent on ``now``'s day."""
        return sum(self.by_address(now).values())

    def _limit(self, address: str) -> float:
        """What ``address`` may reach today: the cap, less the reserve outside ``priority``."""
        reserve = 0.0 if address in self.cap.priority else self.cap.reserve
        return self.cap.daily - reserve

    def _reached(self, limit: float, now: datetime) -> bool:
        """Whether the day cannot fit another run under ``limit``, runs in flight ignored.

        Without ``run_reserve``: ``spent`` reached ``limit``. With it: ``spent +
        run_reserve`` would pass it.
        """
        spent = self.spent(now)
        if self.cap.run_reserve > 0:
            return spent + self.cap.run_reserve > limit
        return spent >= limit

    def exhausted(self, address: str, now: datetime) -> bool:
        """Whether the day is used up for ``address``, ignoring what runs in flight hold."""
        return self._reached(self._limit(address), now)

    def blocker(self, address: str, now: datetime) -> str | None:
        """:data:`SPEND_EXHAUSTED` if ``address`` may not start a run now, else ``None``.

        Without ``run_reserve``: ``spent`` reached its limit. With it: one more
        run (``spent + held + run_reserve``) would not fit.
        """
        if self.cap.run_reserve > 0:
            fits = self.spent(now) + self.reserved + self.cap.run_reserve <= self._limit(address)
        else:
            fits = not self.exhausted(address, now)
        return None if fits else SPEND_EXHAUSTED

    def reserve(self) -> float:
        """Hold ``run_reserve`` for a run being claimed; returns what was held.

        Call right after a passing :meth:`blocker` with no ``await`` between.
        """
        self.reserved += self.cap.run_reserve
        return self.cap.run_reserve

    def release(self, held: float) -> None:
        """Give back what :meth:`reserve` held, once the run was charged."""
        self.reserved = max(self.reserved - held, 0.0)

    def summary(self, now: datetime) -> SpendSummary:
        """Today's spend."""
        by = self.by_address(now)
        return SpendSummary(
            day=self.day(now), spent=sum(by.values()), daily=self.cap.daily, by_address=by
        )

    def exhausted_event(self, now: datetime) -> dict[str, Any] | None:
        """Data for ``assistant.spend.exhausted``, once per scope per day in this process.

        ``scope`` is ``"all"`` at the full cap, else ``"background"`` (only
        addresses outside ``priority`` are blocked). ``None`` when nothing is
        blocked or the scope was announced already.
        """
        spent, day = self.spent(now), self.day(now)
        if self._reached(self.cap.daily, now):
            scope = "all"
        elif self.cap.reserve > 0 and self._reached(self.cap.daily - self.cap.reserve, now):
            scope = "background"
        else:
            return None
        if (day, scope) in self._announced:
            return None
        self._announced.add((day, scope))
        return {"day": day, "spent": spent, "daily": self.cap.daily, "scope": scope}

    def amount(self, model_name: str | None, usage: RunUsage, now: datetime) -> float:
        """The price of ``usage``; the rest of the day if the price is broken."""
        try:
            value = float(self.cap.price(model_name, usage))
            if math.isnan(value) or math.isinf(value) or value < 0:
                raise ValueError(f"price returned {value!r}")
        except Exception as exc:
            logger.error(
                "spend price failed for model {m!r}: {e!r}; charging the rest of the day",
                m=model_name,
                e=exc,
            )
            return max(self.cap.daily - self.spent(now), 0.0)
        return value

    def _add(self, address: str, day: str, amount: float) -> None:
        if self._day != day:
            self._day, self._by = day, {}
        self._by[address] = self._by.get(address, 0.0) + amount

    async def load(self, db: aiosqlite.Connection, now: datetime) -> None:
        """Mirror today's stored spend (call inside a transaction)."""
        day = self.day(now)
        rows = await db.execute_fetchall("SELECT address, amount FROM spend WHERE day = ?", (day,))
        self._day, self._by = day, {row["address"]: row["amount"] for row in rows}

    async def record(
        self,
        db: aiosqlite.Connection,
        address: str,
        now: datetime,
        usage: RunUsage,
        model_name: str | None,
    ) -> float:
        """Price ``usage`` and add it to ``address``'s day, in its own transaction.

        Returns the amount charged. If the write fails the amount is still
        added to the in-memory mirror (so the cap holds in this process) and
        the error propagates.
        """
        amount = self.amount(model_name, usage, now)
        if amount <= 0:
            return 0.0
        day = self.day(now)
        try:
            async with transaction(db):
                rows = await db.execute_fetchall(
                    "INSERT INTO spend(day, address, amount) VALUES (?, ?, ?)"
                    " ON CONFLICT(day, address) DO UPDATE SET amount = amount + excluded.amount"
                    " RETURNING amount",
                    (day, address, amount),
                )
        except Exception:
            self._add(address, day, amount)
            raise
        if self._day != day:
            self._day, self._by = day, {}
        # keep amounts an earlier failed write left only in memory
        self._by[address] = max(rows[0]["amount"], self._by.get(address, 0.0) + amount)
        return amount
