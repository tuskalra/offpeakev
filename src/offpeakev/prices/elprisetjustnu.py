"""elprisetjustnu.se: free day-ahead spot prices for Swedish zones SE1-SE4, no key.
Attribution requested by the service: "Elpriser tillhandahålls av Elpriset just nu.se". Tomorrow's prices appear
in the early afternoon; before that the file for tomorrow returns 404, which is normal."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .. import http
from ..model import Slot
from .base import PriceError

BASE = "https://www.elprisetjustnu.se/api/v1/prices"
ZONES = ("SE1", "SE2", "SE3", "SE4")


class ElprisetJustNu:
    name = "elprisetjustnu"
    attribution = "Elpriser tillhandahålls av Elpriset just nu.se (https://www.elprisetjustnu.se)"

    def __init__(self, zone: str = "SE3", currency: str = "SEK", base: str = BASE):
        if zone not in ZONES:
            raise ValueError(f"zone must be one of {ZONES}, got {zone!r}")
        if currency not in ("SEK", "EUR"):
            raise ValueError("currency must be SEK or EUR for this feed")
        self.zone, self.currency, self.tz, self.base = (
            zone,
            currency,
            ZoneInfo("Europe/Stockholm"),
            base,
        )  # the files are per Swedish day, wherever you are

    def url_for(self, day) -> str:
        return f"{self.base}/{day:%Y}/{day:%m-%d}_{self.zone}.json"

    @staticmethod
    def parse(rows, currency: str) -> list[Slot]:
        key = f"{currency}_per_kWh"
        out: list[Slot] = []
        try:
            for r in rows:
                start = datetime.fromisoformat(r["time_start"])
                end = datetime.fromisoformat(r["time_end"])
                if start.tzinfo is None or end.tzinfo is None:
                    raise ValueError("naive timestamp")
                minutes = (end - start).total_seconds() / 60
                if minutes <= 0:
                    raise ValueError("empty slot")
                out.append(Slot(start, minutes, float(r[key])))
        except (KeyError, ValueError, TypeError) as e:
            raise PriceError(f"unexpected price format from elprisetjustnu: {e}") from None
        return out

    async def fetch(self, now: datetime) -> list[Slot]:
        today = now.astimezone(self.tz).date()
        slots: list[Slot] = []
        for offset, required in ((0, True), (1, False)):
            day = today + timedelta(days=offset)
            try:
                slots += self.parse(await http.get_json(self.url_for(day)), self.currency)
            except PriceError:
                if required:
                    raise
            except http.HttpError as e:
                if e.status == 404 and not required:
                    continue
                if required:
                    raise PriceError(f"prices for {day} unavailable: {e}") from None
                continue  # tomorrow failing for any other reason must not hide today's prices
        if not slots:
            raise PriceError("no prices returned")
        return sorted(slots)
