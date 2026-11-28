"""Business-day arithmetic for the warehouse calendar."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Iterable


def is_business_day(day: date, holidays: Iterable[date] = ()) -> bool:
    """Monday to Friday, and not a public holiday."""
    return day.weekday() < 5 and day not in set(holidays)


def add_business_days(start: date, days: int, holidays: Iterable[date] = ()) -> date:
    """The date `days` business days after `start` (start itself is not counted)."""
    if days < 0:
        raise ValueError("days must be zero or more")
    hols = set(holidays)
    current = start
    added = 0
    while added < days:
        current += timedelta(days=1)
        if is_business_day(current, hols):
            added += 1
    return current


def next_business_day(day: date, holidays: Iterable[date] = ()) -> date:
    """The first business day on or after `day`."""
    hols = set(holidays)
    while day.weekday() > 5 or day in hols:
        day += timedelta(days=1)
    return day


def business_days_between(start: date, end: date, holidays: Iterable[date] = ()) -> int:
    """How many business days fall after `start`, up to and including `end`."""
    if end < start:
        return -business_days_between(end, start, holidays)
    hols = set(holidays)
    count, current = 0, start
    while current < end:
        current += timedelta(days=1)
        if is_business_day(current, hols):
            count += 1
    return count
