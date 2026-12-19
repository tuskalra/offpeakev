"""Plain data types shared by every module. No I/O here."""

from __future__ import annotations

import enum
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta


@dataclass(frozen=True, order=True)
class Slot:
    """One price period. `price` is in the feed's currency per kWh."""

    start: datetime
    minutes: float
    price: float
    estimated: bool = False  # not published yet: guessed from the same hour a day earlier

    def __post_init__(self):
        # Always UTC inside: adding a timedelta to a zoneinfo datetime is wall-clock arithmetic and breaks on DST days.
        if self.start.tzinfo is None:
            raise ValueError("Slot.start must be timezone aware")
        if not math.isfinite(self.price) or not self.minutes > 0:
            raise ValueError(f"unusable price slot: {self.price} for {self.minutes} min")
        object.__setattr__(self, "start", self.start.astimezone(UTC))

    @property
    def end(self) -> datetime:
        return self.start + timedelta(minutes=self.minutes)


class Status(enum.Enum):
    UNPLUGGED = "unplugged"  # no car connected
    READY = "ready"  # car connected, charger not delivering (waiting for a command)
    CHARGING = "charging"  # delivering energy
    SUSPENDED_BY_CAR = "suspended_by_car"  # connected, the car is not drawing (usually: full, or its own limit)
    SUSPENDED_BY_CHARGER = "suspended_by_charger"  # connected, the charger holds it (we, or a schedule, paused it)
    FAULT = "fault"
    UNKNOWN = "unknown"  # could not read the charger: never act on this


@dataclass(frozen=True)
class ChargerState:
    status: Status
    at: datetime
    power_kw: float | None = None
    session_kwh: float | None = None  # energy delivered in the current plug-in session, if the charger reports it
    detail: str = ""
    stale: bool = False  # `power_kw` is an old reading: the charger sent nothing new for minutes


@dataclass(frozen=True)
class Goal:
    """Deliver at least `energy_kwh` (counted from the goal's baseline) before `deadline`."""

    id: str
    deadline: datetime
    energy_kwh: float
    label: str = ""
    source: str = "config"  # schedule | trip | calendar
    hard: bool = True  # hard: a missed deadline is a warning and may exceed the price cap
    live: bool = False  # energy was derived from the car's battery %: re-measured every round


@dataclass(frozen=True)
class Warn:
    code: str
    message: str
    severity: str = "warning"  # info | warning | critical
    goal_id: str = ""

    def as_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "severity": self.severity}


@dataclass(frozen=True)
class Alloc:
    start: datetime
    end: datetime
    kwh: float
    price: float
    goal_id: str
    estimated: bool = False


@dataclass
class Plan:
    allocations: list[Alloc] = field(default_factory=list)
    shortfall: dict[str, float] = field(default_factory=dict)  # goal id -> kWh that cannot be delivered in time
    skipped: dict[str, float] = field(default_factory=dict)  # soft goal id -> kWh left because of the price cap
    warnings: list[Warn] = field(default_factory=list)

    def windows(self) -> list[tuple[datetime, datetime]]:
        """Contiguous on-intervals, merged."""
        out: list[list[datetime]] = []
        for a in sorted(self.allocations, key=lambda x: x.start):
            if out and a.start <= out[-1][1]:
                out[-1][1] = max(out[-1][1], a.end)
            else:
                out.append([a.start, a.end])
        return [(s, e) for s, e in out]

    def lines(self, tz, unit: str = "") -> list[str]:
        """The plan for people: one line per unbroken stretch of charging."""
        out = []
        for s, e in self.windows():
            parts = [a for a in self.allocations if s <= a.start < e]
            kwh = sum(a.kwh for a in parts)
            out.append(
                f"{s.astimezone(tz):%a %H:%M}-{e.astimezone(tz):%H:%M}  {kwh:5.1f} kWh"
                f"  at {sum(a.kwh * a.price for a in parts) / kwh:.2f}{unit}"
                + ("  (partly estimated: not all prices are published yet)" if any(a.estimated for a in parts) else "")
            )
        return out

    def is_on(self, t: datetime) -> bool:
        return any(s <= t < e for s, e in self.windows())

    @property
    def total_kwh(self) -> float:
        return sum(a.kwh for a in self.allocations)

    @property
    def cost(self) -> float:
        return sum(a.kwh * a.price for a in self.allocations)
