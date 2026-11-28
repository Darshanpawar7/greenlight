from datetime import date

import pytest

from shiptime.calendar import add_business_days, business_days_between, is_business_day, next_business_day

FRI = date(2026, 11, 27)
SAT = date(2026, 11, 28)
MON = date(2026, 11, 30)


def test_weekdays_are_business_days():
    assert is_business_day(MON)
    assert is_business_day(FRI)


def test_weekend_is_not_a_business_day():
    assert not is_business_day(SAT)
    assert not is_business_day(date(2026, 11, 29))


def test_holiday_is_not_a_business_day():
    assert not is_business_day(MON, holidays=[MON])


def test_add_business_days_skips_the_weekend():
    assert add_business_days(FRI, 1) == MON


def test_add_business_days_skips_holidays():
    assert add_business_days(FRI, 1, holidays=[MON]) == date(2026, 12, 1)


def test_add_zero_business_days_is_the_same_day():
    assert add_business_days(SAT, 0) == SAT


def test_negative_days_are_rejected():
    with pytest.raises(ValueError):
        add_business_days(FRI, -1)


def test_business_days_between_counts_weekdays_only():
    assert business_days_between(FRI, date(2026, 12, 4)) == 5
    assert business_days_between(date(2026, 12, 4), FRI) == -5


def test_next_business_day_keeps_a_business_day():
    assert next_business_day(FRI) == FRI


def test_next_business_day_moves_a_saturday_to_monday():
    assert next_business_day(SAT) == MON


def test_next_business_day_skips_a_monday_holiday():
    assert next_business_day(SAT, holidays=[MON]) == date(2026, 12, 1)
