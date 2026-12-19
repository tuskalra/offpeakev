"""Optional car adapter. OFF by default: offpeakev never needs a car login. If you already have the battery % as a
Home Assistant sensor, `ha_sensor` lets goals be written as a target % instead of kWh."""

from __future__ import annotations

from typing import Protocol


class Car(Protocol):
    # Optional, read with getattr: `read_at`, when the car reported that value. Without it every value counts as new.

    async def battery_percent(self) -> float | None:
        """Current battery %, or None if unknown. Must never raise."""
        ...
