"""Delivery-date estimates shown at checkout."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Iterable
from zoneinfo import ZoneInfo

from .calendar import add_business_days, is_business_day


@dataclass(frozen=True)
class Warehouse:
    name: str
    timezone: str
    cutoff_hour: int  # orders placed before this local hour ship the same day
    holidays: tuple[date, ...] = ()


def ship_date(order_time: datetime, warehouse: Warehouse) -> date:
    """The day the parcel leaves the warehouse."""
    if order_time.tzinfo is None:
        raise ValueError("order_time must be timezone-aware")
    local = order_time.astimezone(ZoneInfo(warehouse.timezone))
    day = local.date()
    if local.hour >= warehouse.cutoff_hour or not is_business_day(day, warehouse.holidays):
        return add_business_days(day, 1, warehouse.holidays)
    return day


def ship_date_from_timestamp(timestamp: float, warehouse: Warehouse) -> date:
    """Ship date for an order time sent by the mobile app as a Unix timestamp."""
    order_time = datetime.fromtimestamp(timestamp).replace(tzinfo=timezone.utc)
    return ship_date(order_time, warehouse)


def estimate_delivery(order_time: datetime, warehouse: Warehouse, transit_days: int,
                      holidays: Iterable[date] = ()) -> date:
    """The day the customer should expect the parcel."""
    if transit_days < 0:
        raise ValueError("transit_days must be zero or more")
    shipped = ship_date(order_time, warehouse)
    return add_business_days(shipped, transit_days, tuple(warehouse.holidays) + tuple(holidays))


def delivery_window(order_time: datetime, warehouse: Warehouse, transit_days: int, spread: int = 1) -> tuple[date, date]:
    """Earliest and latest delivery day, for "arrives between ..." messages."""
    earliest = estimate_delivery(order_time, warehouse, transit_days)
    latest = add_business_days(earliest, spread, warehouse.holidays)
    return earliest, latest


def format_eta(day: date, today: date) -> str:
    """Short, friendly text for the checkout page."""
    delta = (day - today).days
    if delta == 0:
        return "today"
    if delta == 1:
        return "tomorrow"
    if 1 < delta < 7:
        return day.strftime("%A")
    return day.strftime("%a %d %b")


def hours_until_cutoff(now: datetime, warehouse: Warehouse) -> float | None:
    """Hours left to order for same-day shipping, or None if it's too late today."""
    local = now.astimezone(ZoneInfo(warehouse.timezone))
    if not is_business_day(local.date(), warehouse.holidays) or local.hour >= warehouse.cutoff_hour:
        return None
    cutoff = local.replace(hour=warehouse.cutoff_hour, minute=0, second=0, microsecond=0)
    return round((cutoff - local) / timedelta(hours=1), 2)
