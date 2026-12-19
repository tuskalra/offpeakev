"""Control a charger through Home Assistant's REST API. Any charger that Home Assistant already exposes as entities
works: one entity to allow/pause charging (a switch, or a number for the current limit) and one sensor for the state.
Docs: https://developers.home-assistant.io/docs/api/rest/ . The token is read from an environment variable, never
from the config file."""

from __future__ import annotations

import math
import os
import urllib.parse

from .. import http
from ..clock import Clock
from ..model import ChargerState, Status
from .base import ChargerError

DEFAULT_STATUS_MAP: dict[str, list[str]] = {
    # Values are compared lower-case. These are common words, NOT guaranteed for your integration:
    # run `offpeakev check` to see the raw value your sensor reports and add it to the right list.
    "unplugged": ["unplugged", "disconnected", "not_connected", "available"],
    "ready": ["ready", "connected", "awaiting_start", "preparing"],
    "charging": ["charging"],
    "suspended_by_car": ["suspended_by_ev", "suspendedev", "completed", "complete", "full", "finished", "ev_paused"],
    "suspended_by_charger": ["suspended_by_evse", "suspendedevse", "paused", "waiting", "scheduled", "suspended"],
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
    ):
        self.clock = clock
        self.url = url.rstrip("/")
        http.check_url(self.url, allow_http=allow_http)
        self.allow_http = allow_http
        self.token_env = token_env
        self.status_entity, self.control_entity, self.control = status_entity, control_entity, control
        self.current_on, self.current_off = current_on, current_off
        self.power_entity, self.power_unit = power_entity, power_unit
        self.energy_entity, self.energy_unit = energy_entity, energy_unit
        smap = {k: [v.lower() for v in vs] for k, vs in (status_map or DEFAULT_STATUS_MAP).items()}
        self._lookup: dict[str, Status] = {}
        for key, vals in smap.items():
            for v in vals:
                self._lookup[v] = Status(key)
        if control not in ("switch", "current"):
            raise ValueError("control must be 'switch' or 'current'")
        if not status_entity or not control_entity:
            raise ValueError("homeassistant charger needs status_entity and control_entity")

    def _headers(self) -> dict[str, str]:
        tok = os.environ.get(self.token_env)
        if not tok:
            raise ChargerError(f"environment variable {self.token_env} (Home Assistant long-lived token) is not set")
        return {"Authorization": f"Bearer {tok}"}

    async def _entity(self, entity: str) -> str:
        try:
            data = await http.get_json(
                f"{self.url}/api/states/{urllib.parse.quote(entity, safe='._')}",
                self._headers(),
                allow_http=self.allow_http,
            )
        except http.HttpError as e:
            raise ChargerError(f"Home Assistant: cannot read {entity}: {e}") from None
        return str(data.get("state", "unknown"))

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
        if self.power_entity:
            v = self._num(await self._entity(self.power_entity))
            if v is not None:
                power = v / 1000 if self.power_unit.lower() == "w" else v
        if self.energy_entity:
            v = self._num(await self._entity(self.energy_entity))
            if v is not None:
                session = v / 1000 if self.energy_unit.lower() == "wh" else v
        detail = f"status entity says {raw!r}" + ("" if status != Status.UNKNOWN else " (not in status_map)")
        return ChargerState(status, self.clock.now(), power, session, detail)

    async def start(self) -> None:
        if self.control == "switch":
            await self._call(self.control_entity.split(".")[0], "turn_on", {"entity_id": self.control_entity})
        else:
            await self._call("number", "set_value", {"entity_id": self.control_entity, "value": self.current_on})

    async def stop(self) -> None:
        if self.control == "switch":
            await self._call(self.control_entity.split(".")[0], "turn_off", {"entity_id": self.control_entity})
        else:
            await self._call("number", "set_value", {"entity_id": self.control_entity, "value": self.current_off})

    async def close(self) -> None:
        return None
