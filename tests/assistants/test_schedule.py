from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from orqest.assistants.schedule import Wake, next_fire


def test_daily_next_fire_same_day():
    w = Wake(kind="daily", at_time=time(7, 0), tz="Europe/Amsterdam")
    after = datetime(2026, 11, 9, 5, 0, tzinfo=UTC)  # 06:00 local
    assert next_fire(w, after) == datetime(2026, 11, 9, 6, 0, tzinfo=UTC)


def test_weekly_sunday_18():
    w = Wake(kind="weekly", at_time=time(18, 0), weekday=6, tz="Europe/Amsterdam")
    after = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)  # Monday
    assert next_fire(w, after) == datetime(2026, 11, 15, 17, 0, tzinfo=UTC)


def test_once_in_past_returns_none():
    w = Wake(kind="once", at=datetime(2026, 1, 1, tzinfo=UTC))
    assert next_fire(w, datetime(2026, 2, 1, tzinfo=UTC)) is None


def test_once_in_future_returns_utc():
    w = Wake(kind="once", at=datetime(2026, 3, 1, 12, tzinfo=ZoneInfo("Europe/Amsterdam")))
    nxt = next_fire(w, datetime(2026, 2, 1, tzinfo=UTC))
    assert nxt == datetime(2026, 3, 1, 11, tzinfo=UTC)
    assert nxt.utcoffset() == timedelta(0)


def test_daily_wake_across_dst():
    # One fire per local day across the 2026-03-29 EU DST switch
    w = Wake(kind="daily", at_time=time(7, 0), tz="Europe/Amsterdam")
    t, fires = datetime(2026, 3, 27, 0, 0, tzinfo=UTC), []
    for _ in range(4):
        t = next_fire(w, t)
        fires.append(t.astimezone(ZoneInfo("Europe/Amsterdam")))
    assert [f.date().day for f in fires] == [27, 28, 29, 30]
    assert all(f.hour == 7 for f in fires)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"kind": "daily"},
        {"kind": "weekly", "at_time": time(7)},
        {"kind": "weekly", "at_time": time(7), "weekday": 7},
        {"kind": "once", "at": datetime(2026, 1, 1)},  # naive
        {"kind": "daily", "at_time": time(7), "tz": "Mars/Base"},
        {"kind": "daily", "at_time": time(7), "weekday": 1},
        {"kind": "once", "at": datetime(2026, 1, 1, tzinfo=UTC), "at_time": time(7)},
    ],
)
def test_invalid_wakes_rejected(kwargs):
    with pytest.raises(ValidationError):
        Wake(**kwargs)


@given(
    kind=st.sampled_from(["daily", "weekly"]),
    hour=st.integers(0, 23),
    weekday=st.integers(0, 6),
    tz=st.sampled_from(["UTC", "Europe/Amsterdam", "America/New_York"]),
    after=st.datetimes(
        min_value=datetime(2026, 1, 1), max_value=datetime(2030, 1, 1), timezones=st.just(UTC)
    ),
)
def test_next_fire_is_strictly_after_and_within_8_days(kind, hour, weekday, tz, after):
    w = Wake(kind=kind, at_time=time(hour), weekday=weekday if kind == "weekly" else None, tz=tz)
    nxt = next_fire(w, after)
    assert after < nxt <= after + timedelta(days=8)
