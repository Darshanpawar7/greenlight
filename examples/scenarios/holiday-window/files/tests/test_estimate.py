from datetime import date, datetime, timezone

import pytest

from shiptime.estimate import Warehouse, delivery_window, estimate_delivery, format_eta, hours_until_cutoff, ship_date

BLR = Warehouse("Bengaluru", "Asia/Kolkata", cutoff_hour=14)


def utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


def test_order_before_cutoff_ships_same_day():
    # 10:00 IST on Wednesday 25 Nov
    assert ship_date(utc(2026, 11, 25, 4, 30), BLR) == date(2026, 11, 25)


def test_order_after_cutoff_ships_next_business_day():
    # 15:00 IST on Friday 27 Nov -> Monday 30 Nov
    assert ship_date(utc(2026, 11, 27, 9, 30), BLR) == date(2026, 11, 30)


def test_cutoff_uses_the_warehouse_time_zone():
    # 23:00 UTC Tuesday is 04:30 IST Wednesday: before the cutoff, ships Wednesday
    assert ship_date(utc(2026, 11, 24, 23, 0), BLR) == date(2026, 11, 25)


def test_naive_datetimes_are_rejected():
    with pytest.raises(ValueError):
        ship_date(datetime(2026, 11, 25, 10), BLR)


def test_estimate_adds_transit_business_days():
    assert estimate_delivery(utc(2026, 11, 25, 4, 30), BLR, transit_days=2) == date(2026, 11, 27)


def test_estimate_respects_holidays():
    wh = Warehouse("Bengaluru", "Asia/Kolkata", 14, holidays=(date(2026, 11, 26),))
    assert estimate_delivery(utc(2026, 11, 25, 4, 30), wh, transit_days=1) == date(2026, 11, 27)


def test_delivery_window():
    assert delivery_window(utc(2026, 11, 25, 4, 30), BLR, 2) == (date(2026, 11, 27), date(2026, 11, 30))


def test_delivery_window_counts_marketplace_holidays():
    # Friday 27 Nov is a courier holiday, so the earliest delivery moves to Monday.
    earliest, _ = delivery_window(utc(2026, 11, 25, 4, 30), BLR, 2, holidays=[date(2026, 11, 27)])
    assert earliest == date(2026, 11, 30)


@pytest.mark.parametrize("delta,expected", [(0, "today"), (1, "tomorrow"), (3, "Saturday"), (10, "Sat 05 Dec")])
def test_format_eta(delta, expected):
    today = date(2026, 11, 25)
    assert format_eta(date.fromordinal(today.toordinal() + delta), today) == expected


def test_hours_until_cutoff():
    assert hours_until_cutoff(utc(2026, 11, 25, 4, 30), BLR) == 4.0
    assert hours_until_cutoff(utc(2026, 11, 25, 9, 0), BLR) is None
