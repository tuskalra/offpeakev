"""A simulated charger with a simulated car, so everyone can try offpeakev with no hardware, and so tests can
play whole days. It behaves like a typical charger: charging begins at plug-in, the car stops drawing when full."""

from __future__ import annotations

from datetime import datetime

from ..clock import Clock
from ..model import ChargerState, Status
from .base import ChargerError


class SimulatedCharger:
    name = "simulated"
    session_meter = True

    def __init__(
        self,
        clock: Clock,
        battery_kwh: float = 60.0,
        soc: float = 0.30,
        max_kw: float = 7.4,
        limit_soc: float = 1.0,
        plugged: bool = True,
        auto_start: bool = True,
        report_session_kwh: bool = True,
        report_power: bool = True,
    ):
        self.clock = clock
        self.battery_kwh, self.soc, self.max_kw, self.limit_soc = battery_kwh, soc, max_kw, limit_soc
        self.plugged = plugged
        self.paused = False  # set by stop(), cleared by start()
        self.report_session_kwh, self.report_power = report_session_kwh, report_power
        self.session_kwh = 0.0
        self.total_kwh = 0.0
        self.commands: list[tuple[datetime, str]] = []
        self._last = clock.now()
        self._fail = 0  # next N calls raise ChargerError
        self._fail_commands = 0
        self._delivering = False
        self._power = 0.0
        self.auto_start = auto_start
        self.paused = False
        self.idle = plugged and not auto_start  # plugged, waiting for the first command (status READY)

    # -- scenario helpers (tests, demo) -------------------------------------------------------------------------------
    def fail_next(self, n: int) -> None:
        self._fail = n

    def fail_commands(self, n: int) -> None:
        self._fail_commands = n

    def plug_in(self) -> None:
        self._advance()
        self.plugged = True
        self.session_kwh = 0.0
        self.paused = False
        self.idle = not self.auto_start

    def unplug(self) -> None:
        self._advance()
        self.plugged = False
        self.paused = self.idle = False
        self.session_kwh = 0.0

    def drive(self, kwh: float) -> None:
        self._advance()
        self.soc = max(0.0, self.soc - kwh / self.battery_kwh)

    def manual_start(self) -> None:
        """Someone starts a charge in the charger's own app."""
        self._advance()
        self.paused = self.idle = False

    # -- charger interface ---------------------------------------------------------------------------------------------
    def _advance(self) -> None:
        now = self.clock.now()
        dt_h = max(0.0, (now - self._last).total_seconds() / 3600)
        self._last = now
        self._delivering, self._power = False, 0.0
        if not self.plugged:
            return
        room = max(0.0, (self.limit_soc - self.soc) * self.battery_kwh)
        if self.paused or self.idle or room <= 1e-9:
            return
        kwh = min(self.max_kw * dt_h, room)
        self.soc += kwh / self.battery_kwh
        self.session_kwh += kwh
        self.total_kwh += kwh
        self._delivering = True
        self._power = self.max_kw
        if self.limit_soc - self.soc <= 1e-9:  # became full inside this step: stop drawing power now
            self._power = 0.0
            self._delivering = False

    async def state(self) -> ChargerState:
        if self._fail > 0:
            self._fail -= 1
            raise ChargerError("simulated charger unreachable")
        self._advance()
        now = self.clock.now()
        if not self.plugged:
            st = Status.UNPLUGGED
        elif self.idle:
            st = Status.READY
        elif self.paused:
            st = Status.SUSPENDED_BY_CHARGER if self.soc < self.limit_soc - 1e-9 else Status.SUSPENDED_BY_CAR
        elif self.soc >= self.limit_soc - 1e-9:
            st = Status.SUSPENDED_BY_CAR
        else:
            st = Status.CHARGING
        return ChargerState(
            st,
            now,
            power_kw=self._power if self.report_power else None,
            session_kwh=round(self.session_kwh, 4) if self.report_session_kwh else None,
            detail=f"soc={self.soc:.0%}",
        )

    async def start(self) -> None:
        if self._fail_commands > 0:
            self._fail_commands -= 1
            raise ChargerError("simulated command failure")
        self._advance()
        self.paused = self.idle = False
        self.commands.append((self.clock.now(), "start"))

    async def release(self) -> None:
        self._advance()
        self.paused = False
        self.commands.append((self.clock.now(), "release"))

    async def stop(self) -> None:
        if self._fail_commands > 0:
            self._fail_commands -= 1
            raise ChargerError("simulated command failure")
        self._advance()
        self.paused, self.idle = True, False
        self.commands.append((self.clock.now(), "stop"))

    async def close(self) -> None:
        return None
