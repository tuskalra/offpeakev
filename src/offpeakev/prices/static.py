"""Prices from a file or a built-in synthetic day. For tests, the demo and offline use."""

from __future__ import annotations

import json
import math
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from ..model import Slot
from .base import PriceError


def synthetic_day(day_start: datetime, minutes: int = 60, seed: int = 7) -> list[Slot]:
    """A made-up but realistic price day (night low, morning and evening peaks). SYNTHETIC: not real prices.
    `day_start` is local midnight (aware); the day ends at the next local midnight (23 or 25 h on DST days)."""
    rnd = random.Random(f"{seed}-{day_start.date()}")
    nxt = datetime(*(day_start.date() + timedelta(days=1)).timetuple()[:3], tzinfo=day_start.tzinfo)
    n = int(round((nxt.astimezone(UTC) - day_start.astimezone(UTC)).total_seconds() / 60 / minutes))
    day_start = day_start.astimezone(UTC)
    out = []
    for i in range(n):
        h = i * minutes / 60
        base = (
            0.75
            + 0.2 * math.sin((h - 9) / 24 * 2 * math.pi)
            + 0.55 * math.exp(-((h - 18.5) ** 2) / 3.0)
            + 0.35 * math.exp(-((h - 8) ** 2) / 2.0)
            - 0.15 * math.exp(-((h - 3) ** 2) / 8.0)
        )
        out.append(
            Slot(
                day_start + timedelta(minutes=i * minutes),
                minutes,
                round(max(0.05, 1.4 * (base + rnd.uniform(-0.05, 0.05)) + 0.1), 4),
            )
        )
    return out


class StaticPrices:
    name = "static"
    attribution = ""

    def __init__(
        self, file: str | None = None, synthetic: bool = False, tz: str = "Europe/Stockholm", minutes: int = 60
    ):
        if not file and not synthetic:
            raise ValueError("static prices need `file` or `synthetic = true`")
        self.file, self.synthetic, self.tz, self.minutes = file, synthetic, ZoneInfo(tz), minutes

    async def fetch(self, now: datetime) -> list[Slot]:
        if self.synthetic:
            today = now.astimezone(self.tz).date()
            out: list[Slot] = []
            for k in range(-1, 3):  # yesterday .. day after tomorrow: the demo never runs out of prices
                d = today + timedelta(days=k)
                out += synthetic_day(datetime(d.year, d.month, d.day, tzinfo=self.tz), self.minutes)
            return out
        try:
            rows = json.loads(Path(self.file).expanduser().read_text(encoding="utf-8"))  # type: ignore[arg-type]
            slots = [
                Slot(datetime.fromisoformat(r["start"]), float(r.get("minutes", 60)), float(r["price"])) for r in rows
            ]
        except (OSError, ValueError, KeyError, TypeError) as e:
            raise PriceError(f"cannot read static price file {self.file}: {e}") from None
        if any(s.start.tzinfo is None for s in slots):
            raise PriceError("static price file needs timestamps with a UTC offset")
        if not slots or any(not 0 < s.minutes <= 1440 or not math.isfinite(s.price) for s in slots):
            raise PriceError("static price file: every price must be a number and last between 1 minute and a day")
        return sorted(slots)
