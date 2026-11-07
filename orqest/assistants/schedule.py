"""Wake scheduling math: when should an assistant next wake itself?"""

from __future__ import annotations

import datetime as dt
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, model_validator

_MAX_LOOKAHEAD_DAYS = 8


class Wake(BaseModel):
    """A declarative wake-up schedule (daily, weekly, or a single instant).

    Attributes:
        kind: Recurrence kind.
        at_time: Local wall-clock time (``daily`` / ``weekly``).
        weekday: 0=Monday ... 6=Sunday (``weekly`` only).
        at: Timezone-aware instant (``once`` only).
        tz: IANA timezone name used to interpret ``at_time``.
        reason: Free-form note on why the wake exists.
    """

    kind: Literal["daily", "weekly", "once"]
    at_time: dt.time | None = None
    weekday: int | None = None
    at: dt.datetime | None = None
    tz: str = "UTC"
    reason: str = ""

    @model_validator(mode="after")
    def _check_shape(self) -> Wake:
        try:
            ZoneInfo(self.tz)
        except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
            raise ValueError(f"unknown timezone {self.tz!r}") from exc

        if self.kind == "once":
            if self.at is None or self.at.tzinfo is None or self.at.utcoffset() is None:
                raise ValueError("'once' wake requires a timezone-aware 'at'")
            if self.at_time is not None or self.weekday is not None:
                raise ValueError("'once' wake forbids 'at_time' and 'weekday'")
            return self

        if self.at_time is None:
            raise ValueError(f"{self.kind!r} wake requires 'at_time'")
        if self.at is not None:
            raise ValueError(f"{self.kind!r} wake forbids 'at'")
        if self.kind == "daily":
            if self.weekday is not None:
                raise ValueError("'daily' wake forbids 'weekday'")
        else:
            if self.weekday is None or not 0 <= self.weekday <= 6:
                raise ValueError("'weekly' wake requires 'weekday' in 0..6")
        return self


def next_fire(wake: Wake, after: dt.datetime) -> dt.datetime | None:
    """Return the next fire time strictly after ``after`` as a UTC datetime.

    Args:
        wake: The schedule.
        after: Timezone-aware reference instant.

    Returns:
        A UTC-aware datetime ``> after``, or ``None`` for a ``once`` wake
        that is not in the future.
    """
    if wake.kind == "once":
        assert wake.at is not None
        at = wake.at.astimezone(dt.UTC)
        return at if at > after else None

    assert wake.at_time is not None
    zone = ZoneInfo(wake.tz)
    start = after.astimezone(zone).date()
    for offset in range(_MAX_LOOKAHEAD_DAYS + 1):
        day = start + dt.timedelta(days=offset)
        if wake.kind == "weekly" and day.weekday() != wake.weekday:
            continue
        candidate = dt.datetime.combine(day, wake.at_time, tzinfo=zone).astimezone(dt.UTC)
        if candidate > after:
            return candidate
    raise AssertionError("unreachable: no fire time within lookahead window")
