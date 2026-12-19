from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from offpeakev.model import Slot

TZ = ZoneInfo("Europe/Stockholm")


def at(y, mo, d, h=0, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=TZ)


def hourly(start, prices, minutes=60):
    u = start.astimezone(UTC)
    return [Slot(u + timedelta(minutes=minutes * i), minutes, p) for i, p in enumerate(prices)]


@pytest.fixture
def tz():
    return TZ
