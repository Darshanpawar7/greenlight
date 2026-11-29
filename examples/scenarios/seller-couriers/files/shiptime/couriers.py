"""Couriers a seller can ship with, and how many business days each one takes."""

from __future__ import annotations

_DEFAULTS = {"standard": 5, "express": 2, "overnight": 1}

# Module-level registry: shared by everything that imports this module.
_couriers: dict[str, int] = dict(_DEFAULTS)


def register(name: str, transit_days: int) -> None:
    """Add a courier (or change the transit time of an existing one)."""
    name = name.strip().lower()
    if not name:
        raise ValueError("courier name must not be empty")
    if transit_days < 0:
        raise ValueError("transit_days must be zero or more")
    _couriers[name] = transit_days


def transit_days(name: str) -> int:
    """Business days a parcel takes with this courier."""
    try:
        return _couriers[name.strip().lower()]
    except KeyError:
        raise KeyError(f"unknown courier: {name!r}") from None


def known_couriers() -> list[str]:
    """Every courier a customer can pick at checkout, sorted by name."""
    return sorted(_couriers)
