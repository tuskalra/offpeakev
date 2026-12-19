"""aWATTar: free day-ahead prices for Germany (DE) and Austria (AT), no key. Fair use: at most 100 requests a day
(https://www.awattar.at/services/api/). Prices come in EUR/MWh without tax."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from .. import http
from ..model import Slot
from .base import PriceError

HOSTS = {"DE": "https://api.awattar.de", "AT": "https://api.awattar.at"}


class Awattar:
    name = "awattar"
    attribution = "Market data by aWATTar (https://www.awattar.de)"

    def __init__(self, zone: str = "DE", tz: str = "Europe/Berlin", base: str | None = None):
        if zone not in HOSTS:
            raise ValueError(f"zone must be DE or AT for awattar, got {zone!r}")
        self.zone, self.tz, self.base = zone, ZoneInfo(tz), base or HOSTS[zone]

    @staticmethod
    def parse(data) -> list[Slot]:
        out = []
        try:
            for r in data["data"]:
                if str(r["unit"]).lower() != "eur/mwh":
                    raise ValueError(f"unexpected unit {r['unit']!r}")
                start, end = int(r["start_timestamp"]), int(r["end_timestamp"])
                if end <= start:
                    raise ValueError("empty slot")
                out.append(
                    Slot(
                        datetime.fromtimestamp(start / 1000, UTC), (end - start) / 60000, float(r["marketprice"]) / 1000
                    )
                )
        except (KeyError, ValueError, TypeError) as e:
            raise PriceError(f"unexpected price format from awattar: {e}") from None
        return sorted(out)

    async def fetch(self, now: datetime) -> list[Slot]:
        day = now.astimezone(self.tz).date()
        start = datetime(day.year, day.month, day.day, tzinfo=self.tz).astimezone(UTC)
        url = f"{self.base}/v1/marketdata?start={int(start.timestamp() * 1000)}&end={int((start + timedelta(hours=49)).timestamp() * 1000)}"
        try:
            slots = self.parse(await http.get_json(url))
        except http.HttpError as e:
            raise PriceError(str(e)) from None
        if not slots:
            raise PriceError("awattar returned no prices")
        return slots
