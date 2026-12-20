from __future__ import annotations

from datetime import datetime, timedelta
from typing import Protocol

from ..model import Slot


class PriceError(Exception):
    """The feed could not deliver prices for the current period."""


class PriceFeed(Protocol):
    name: str
    attribution: str

    async def fetch(self, now) -> list[Slot]:
        """Known slots covering today and, if already published, tomorrow. Raise PriceError if today is unavailable."""
        ...


def tidy(slots: list[Slot]) -> list[Slot]:
    """In order, each period once. Two prices for the same time would make the plan count that time twice."""
    out: list[Slot] = []
    for s in sorted(slots):
        if out and s == out[-1]:
            continue
        if out and s.start < out[-1].end:
            raise PriceError(f"two different prices for {s.start:%Y-%m-%d %H:%M} UTC")
        out.append(s)
    return out


def adjust(slots: list[Slot], multiplier: float, add: float) -> list[Slot]:
    """price = raw * multiplier + add  (VAT, supplier markup, grid fee per kWh)."""
    if multiplier == 1.0 and add == 0.0:
        return slots
    return [Slot(s.start, s.minutes, s.price * multiplier + add, s.estimated) for s in slots]


def keep_known(fresh: list[Slot], held: list[Slot], now: datetime) -> list[Slot]:
    """A refresh that comes back shorter (tomorrow's file failed this time) must not lose prices we already had."""
    if not fresh:
        return fresh
    last = max(s.end for s in fresh)
    return sorted(fresh + [s for s in held if s.start >= last and s.end > now])


def extend(slots: list[Slot], until: datetime) -> list[Slot]:
    """Fill the hours after the last published price, up to `until`, with estimates: the price 24 h earlier.

    Day-ahead prices for tomorrow appear in the early afternoon. Without this, a morning plan for a deadline tomorrow
    would only see today's hours and buy them even when the night is likely cheaper. Estimates are replaced as soon as
    real prices arrive, and an hour without a real price is never treated as "prices available" (see controller)."""
    if not slots:
        return slots
    out = sorted(slots)
    until = min(until, out[-1].end + timedelta(days=14))
    by_start = {s.start: s.price for s in out}
    minutes = out[-1].minutes
    mean = sum(s.price * s.minutes for s in out) / sum(s.minutes for s in out)
    t = out[-1].end
    while t < until:
        price = by_start.get(t - timedelta(days=1), mean)
        by_start[t] = price
        out.append(Slot(t, minutes, price, estimated=True))
        t += timedelta(minutes=minutes)
    return out
