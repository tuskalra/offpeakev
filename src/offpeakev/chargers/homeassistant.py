"""Control a charger through Home Assistant's REST API. Any charger that Home Assistant already exposes as entities
works: one entity to allow/pause charging (a switch, or a number for the current limit) and one sensor for the state.
Docs: https://developers.home-assistant.io/docs/api/rest/ . The token is read from an environment variable, never
from the config file.

A paused charger must never depend on offpeakev staying alive. So before every pause this adapter starts a Home
Assistant timer, and keeps restarting it while the pause lasts. If offpeakev, its computer or the network dies, the timer
runs out and an automation inside Home Assistant switches charging back on (docs/CHARGERS.md has it ready to paste)."""

from __future__ import annotations

import asyncio
import logging
import math
import urllib.parse
from datetime import datetime, timedelta

from .. import http
from ..clock import Clock
from ..model import ChargerState, Status
from .base import FRESH, ChargerError

log = logging.getLogger("offpeakev")
DEFAULT_STATUS_MAP: dict[str, list[str]] = {
    # Values are compared lower-case. These are common words, NOT guaranteed for your integration:
    # run `offpeakev check` to see the raw value your sensor reports and add it to the right list.
    "unplugged": ["unplugged", "disconnected", "not_connected", "available"],
    "ready": ["ready", "connected", "awaiting_start", "preparing"],
    "charging": ["charging"],
    "suspended_by_car": ["suspended_by_ev", "suspendedev", "completed", "complete", "full", "finished", "ev_paused"],
    "suspended_by_charger": [
        "suspended_by_evse",
        "suspendedevse",
        "suspendedcharger",
        "paused",
        "waiting",
        "scheduled",
        "suspended",
    ],
    "fault": ["fault", "faulted", "error"],
}


class HomeAssistantCharger:
    name = "homeassistant"

    def __init__(
        self,
        clock: Clock,
        url: str,
        token_env: str = "HA_TOKEN",
        status_entity: str = "",
        control_entity: str = "",
        control: str = "switch",
        current_on: float = 16.0,
        current_off: float = 0.0,
        power_entity: str = "",
        power_unit: str = "W",
        energy_entity: str = "",
        energy_unit: str = "kWh",
        status_map: dict[str, list[str]] | None = None,
        allow_http: bool = True,
        watchdog_timer: str = "",
        watchdog_minutes: int = 30,
        no_watchdog: bool = False,
        watchdog_automation: str = "",
    ):
        self.clock = clock
        self.url = url.rstrip("/")
        http.check_url(self.url, allow_http=allow_http)
        self.allow_http = allow_http
        self.token_env = token_env
        self.status_entity, self.control_entity, self.control = status_entity, control_entity, control
        self.current_on, self.current_off = current_on, current_off
        self.power_entity, self.energy_entity = power_entity, energy_entity
        smap = {k: [v.lower() for v in vs] for k, vs in (status_map or DEFAULT_STATUS_MAP).items()}
        self._lookup: dict[str, Status] = {}
        for key, vals in smap.items():
            for v in vals:
                self._lookup[v] = Status(key)
        if control not in ("switch", "current"):
            raise ValueError("control must be 'switch' or 'current'")
        if not status_entity or not control_entity:
            raise ValueError("homeassistant charger needs status_entity and control_entity")
        if not watchdog_timer and not no_watchdog:
            raise ValueError(
                "watchdog_timer is missing. Without it a crash could leave your car paused and uncharged. "
                "docs/CHARGERS.md shows how to make the timer and its automation in Home Assistant"
            )
        if watchdog_timer and not watchdog_timer.startswith("timer."):
            raise ValueError('watchdog_timer must be a Home Assistant timer, e.g. "timer.offpeakev"')
        self._kilo = {}
        for name, unit, small in (("power_unit", power_unit, "w"), ("energy_unit", energy_unit, "wh")):
            if unit.lower() not in (small, "k" + small):
                raise ValueError(f"{name} must be {small.upper()} or k{small.upper()}, got {unit!r}".replace("H", "h"))
            self._kilo[name] = 1000 if unit.lower() == small else 1
        if not 10 <= watchdog_minutes <= 240:
            raise ValueError("watchdog_minutes must be between 10 and 240")
        self.watchdog_timer, self.watchdog_automation = watchdog_timer, watchdog_automation
        self.pause_lapse = timedelta(minutes=watchdog_minutes) if watchdog_timer else None
        self._renewed: datetime | None = None

    def _headers(self) -> dict[str, str]:
        try:
            tok = http.read_token(self.token_env)
        except ValueError as e:
            raise ChargerError(str(e)) from None
        if not tok:
            raise ChargerError(f"environment variable {self.token_env} (Home Assistant long-lived token) is not set")
        return {"Authorization": f"Bearer {tok}"}

    async def _entity(self, entity: str) -> str:
        return str((await self._read(entity)).get("state", "unknown"))

    async def _read(self, entity: str) -> dict:
        try:
            data = await http.get_json(
                f"{self.url}/api/states/{urllib.parse.quote(entity, safe='._')}",
                self._headers(),
                allow_http=self.allow_http,
            )
        except http.HttpError as e:
            raise ChargerError(f"Home Assistant: cannot read {entity}: {e}") from None
        return data if isinstance(data, dict) else {}

    async def _call(self, domain: str, service: str, payload: dict) -> None:
        try:
            await http.post_json(
                f"{self.url}/api/services/{domain}/{service}", payload, self._headers(), allow_http=self.allow_http
            )
        except http.HttpError as e:
            raise ChargerError(f"Home Assistant: {domain}.{service} failed: {e}") from None

    @staticmethod
    def _num(raw: str) -> float | None:
        try:
            v = float(raw)
        except ValueError:
            return None
        return v if math.isfinite(v) else None

    def map_status(self, raw: str) -> Status:
        return self._lookup.get(raw.strip().lower(), Status.UNKNOWN)

    async def state(self) -> ChargerState:
        raw = await self._entity(self.status_entity)
        status = self.map_status(raw)
        power = session = None
        stale = False
        if status == Status.UNPLUGGED:  # must get through, even if one of the other sensors fails
            return ChargerState(status, self.clock.now(), detail=f"status entity says {raw!r}")
        if self.power_entity:
            data = await self._read(self.power_entity)
            v, stale = self._num(str(data.get("state"))), self._old(data)
            if v is not None:
                power = v / self._kilo["power_unit"]
        if self.energy_entity:
            v = self._num(await self._entity(self.energy_entity))
            if v is not None:
                session = v / self._kilo["energy_unit"]
        detail = f"status entity says {raw!r}" + ("" if status != Status.UNKNOWN else " (not in status_map)")
        return ChargerState(status, self.clock.now(), power, session, detail, stale)

    def _old(self, data: dict) -> bool:
        """Home Assistant keeps showing the last value of a sensor that has gone quiet."""
        try:
            last = datetime.fromisoformat(data.get("last_reported") or data["last_updated"])
            return self.clock.now() - last > FRESH
        except (KeyError, TypeError, ValueError):
            return False

    async def check(self) -> list[str]:
        """Problems that state() does not show while no car is plugged in. Used by `offpeakev check`."""
        problems = []
        for what, entity in (("control_entity", self.control_entity), ("watchdog_timer", self.watchdog_timer)):
            if not entity:
                continue
            try:
                raw = await self._entity(entity)
                if raw in ("unavailable", "unknown"):
                    problems.append(f"{what} {entity} is {raw} in Home Assistant")
            except ChargerError as e:
                problems.append(f"{what}: {e}")
        for what, entity in (("power_entity", self.power_entity), ("energy_entity", self.energy_entity)):
            try:  # without a car they may be unavailable, but they must exist
                if entity:
                    await self._entity(entity)
            except ChargerError as e:
                problems.append(f"{what}: {e}")
        if self.watchdog_automation:
            try:
                if (raw := await self._entity(self.watchdog_automation)) != "on":
                    problems.append(f"watchdog_automation {self.watchdog_automation} is {raw}, it must be on")
            except ChargerError as e:
                problems.append(f"watchdog_automation: {e}")
        return problems

    async def _renew(self) -> None:
        if self.pause_lapse is None:
            return
        if self.watchdog_automation and await self._entity(self.watchdog_automation) != "on":
            raise ChargerError(f"{self.watchdog_automation} is not on in Home Assistant, so a pause would not be safe")
        minutes = int(self.pause_lapse.total_seconds() // 60)
        before = await self._ends()
        await self._call(
            "timer", "start", {"entity_id": self.watchdog_timer, "duration": f"{minutes // 60:02}:{minutes % 60:02}:00"}
        )
        for wait in (0.5, 1.5, 0):  # an accepted call is only a promise: see that the timer really started again
            if await self._ends() not in (None, before):
                self._renewed = self.clock.now()
                return
            await asyncio.sleep(wait)
        raise ChargerError(f"Home Assistant accepted the start of {self.watchdog_timer}, but it did not start")

    async def _ends(self) -> str | None:
        """When the timer runs out, or None if it is not running."""
        t = await self._read(self.watchdog_timer)
        return str((t.get("attributes") or {}).get("finishes_at")) if t.get("state") == "active" else None

    async def keep_paused(self) -> None:
        """Called every round while we want the car paused: restart the timer well before it runs out."""
        if self.pause_lapse and (self._renewed is None or self.clock.now() - self._renewed >= self.pause_lapse / 3):
            await self._renew()

    async def start(self) -> None:
        """The timer is never cancelled. If this is ignored, or a slow pause arrives after it, the automation switches
        the charger on when the timer runs out. If all is well, that changes nothing."""
        await self._allow()

    async def _allow(self) -> None:
        if self.control == "switch":
            await self._call(self.control_entity.split(".")[0], "turn_on", {"entity_id": self.control_entity})
        else:
            await self._call("number", "set_value", {"entity_id": self.control_entity, "value": self.current_on})

    async def stop(self) -> None:
        await self._renew()  # first the safety net, then the pause: if this fails, nothing is paused
        if self.control == "switch":
            await self._call(self.control_entity.split(".")[0], "turn_off", {"entity_id": self.control_entity})
        else:
            await self._call("number", "set_value", {"entity_id": self.control_entity, "value": self.current_off})

    async def close(self) -> None:
        return None
