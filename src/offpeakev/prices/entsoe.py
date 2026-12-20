"""ENTSO-E Transparency Platform day-ahead prices (EUR/MWh), with YOUR OWN free token, for your own use.
EXPERIMENTAL: the parser is tested on documents built to the published format, not yet against the live service.
offpeakev never stores or redistributes this data."""

from __future__ import annotations

import urllib.parse
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from .. import http
from ..model import Slot
from .base import PriceError

BASE = "https://web-api.tp.entsoe.eu/api"
EIC = {
    "SE1": "10Y1001A1001A44P",
    "SE2": "10Y1001A1001A45N",
    "SE3": "10Y1001A1001A46L",
    "SE4": "10Y1001A1001A47J",
    "NO1": "10YNO-1--------2",
    "NO2": "10YNO-2--------T",
    "NO3": "10YNO-3--------J",
    "NO4": "10YNO-4--------9",
    "NO5": "10Y1001A1001A48H",
    "DK1": "10YDK-1--------W",
    "DK2": "10YDK-2--------M",
    "FI": "10YFI-1--------U",
    "EE": "10Y1001A1001A39I",
    "LV": "10YLV-1001A00074",
    "LT": "10YLT-1001A0008Q",
    "DE_LU": "10Y1001A1001A82H",
    "NL": "10YNL----------L",
    "BE": "10YBE----------2",
    "FR": "10YFR-RTE------C",
    "AT": "10YAT-APG------L",
    "CH": "10YCH-SWISSGRIDZ",
    "CZ": "10YCZ-CEPS-----N",
    "PL": "10YPL-AREA-----S",
    "ES": "10YES-REE------0",
    "PT": "10YPT-REN------W",
}
RESOLUTION = {"PT15M": 15, "PT30M": 30, "PT60M": 60, "PT1H": 60}


def _strip(root: ET.Element) -> ET.Element:
    for el in root.iter():
        el.tag = el.tag.rsplit("}", 1)[-1]
    return root


class Entsoe:
    name = "entsoe"
    attribution = "Source: ENTSO-E Transparency Platform (your own token)"

    def __init__(self, zone: str, token_env: str = "ENTSOE_TOKEN", tz: str = "Europe/Brussels", base: str = BASE):
        self.eic = EIC.get(zone, zone if len(zone) == 16 and zone.startswith("10Y") else None)
        if not self.eic:
            raise ValueError(f"zone {zone!r} unknown: use one of {', '.join(sorted(EIC))} or a 16-character EIC code")
        self.token_env, self.tz, self.base = token_env, ZoneInfo(tz), base

    @staticmethod
    def parse(xml: bytes) -> list[Slot]:
        if b"<!DOCTYPE" in xml or b"<!ENTITY" in xml:
            raise PriceError("entsoe: refusing XML with a DTD")
        try:
            root = _strip(ET.fromstring(xml))
        except ET.ParseError as e:
            raise PriceError(f"entsoe: unreadable XML: {e}") from None
        if root.tag.startswith("Acknowledgement"):
            raise PriceError("entsoe: " + (root.findtext(".//Reason/text") or "no data for this request"))
        found: dict[int, dict[datetime, Slot]] = {}
        periods: list[ET.Element] = []
        try:
            for series in root.iter("TimeSeries"):
                # day-ahead only: some zones also publish the prices of later auctions
                if series.findtext("contract_MarketAgreement.type", "A01") != "A01":
                    continue
                if series.findtext("classificationSequence_AttributeInstanceComponent.position", "1") != "1":
                    continue
                periods += series.iter("Period")
            for period in periods:
                res = RESOLUTION[period.findtext("resolution", "")]
                start = datetime.fromisoformat(period.findtext("timeInterval/start", "").replace("Z", "+00:00"))
                end = datetime.fromisoformat(period.findtext("timeInterval/end", "").replace("Z", "+00:00"))
                points = {
                    int(p.findtext("position", "")): float(p.findtext("price.amount", "")) for p in period.iter("Point")
                }
                n, last = int((end - start).total_seconds() / 60 / res), None
                for i in range(1, n + 1):
                    last = points.get(i, last)  # a missing position repeats the previous price (curve type A03)
                    if last is None:
                        raise ValueError("first position missing")
                    s = Slot(start + timedelta(minutes=res * (i - 1)), res, last / 1000)
                    found.setdefault(res, {}).setdefault(s.start, s)
        except (KeyError, ValueError, TypeError) as e:
            raise PriceError(f"entsoe: unexpected format: {e!r}") from None
        if not found:
            raise PriceError("entsoe: no prices in the answer")
        out: list[
            Slot
        ] = []  # several resolutions published: the finest for each hour, and the others only where it ends
        for res in sorted(found):
            finer = sorted(out)
            out += [s for t, s in found[res].items() if not any(f.start < s.end and t < f.end for f in finer)]
        return sorted(out)

    async def fetch(self, now: datetime) -> list[Slot]:
        try:
            token = http.read_token(self.token_env)
        except ValueError as e:
            raise PriceError(str(e)) from None
        if not token:
            raise PriceError(f"environment variable {self.token_env} (your ENTSO-E token) is not set")
        day = now.astimezone(self.tz).date()
        nxt = day + timedelta(days=2)
        q = urllib.parse.urlencode(
            {
                "securityToken": token,
                "documentType": "A44",
                "in_Domain": self.eic,
                "out_Domain": self.eic,
                "periodStart": datetime(day.year, day.month, day.day, tzinfo=self.tz)
                .astimezone(UTC)
                .strftime("%Y%m%d%H%M"),
                "periodEnd": datetime(nxt.year, nxt.month, nxt.day, tzinfo=self.tz)
                .astimezone(UTC)
                .strftime("%Y%m%d%H%M"),
            }
        )
        try:
            return self.parse(await http.get_bytes(f"{self.base}?{q}", timeout=30))
        except http.HttpError as e:
            raise PriceError(str(e)) from None
