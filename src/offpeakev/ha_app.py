"""The Home Assistant app: settings from its Configuration page, the same controller, and the safety net made for you.

Runs as `python -m offpeakev.ha_app` in the container that Home Assistant starts (homeassistant-app/). The Supervisor
gives it the settings in /data/options.json and a token for Home Assistant. Nobody has to make a token, a timer or an
automation by hand. Docs: https://developers.home-assistant.io/docs/apps/communication"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from pathlib import Path

from . import __version__, config, http
from .build import build_charger
from .chargers.homeassistant import DEFAULT_STATUS_MAP
from .cli import run
from .clock import RealClock
from .config import Config, ConfigError
from .model import Warn
from .notify import Notifier
from .prices.entsoe import EIC

log = logging.getLogger("offpeakev")
DATA = Path("/data")
URL = "http://supervisor/core"
TOKEN = "SUPERVISOR_TOKEN"
PROXY = "172.30.32.2"  # Home Assistant shows the page through this address, and has checked who is looking
NOBODY = 65534
TIMER = "offpeakev"
AUTOMATION = "offpeakev_watchdog"
WATCH_HOURS = 6  # how long after our last pause the automation keeps an eye on the charger
BIG = 64 * 1024 * 1024  # the list of all entities of a large home
OWN_FEED = {**{z: "elprisetjustnu" for z in ("SE1", "SE2", "SE3", "SE4")}, "DE": "awattar", "AT": "awattar"}
AREAS = [*OWN_FEED, *(z for z in EIC if z not in OWN_FEED and z != "DE_LU")]
MEANS = {  # what the settings page calls it: what the program calls it
    "unplugged": "unplugged",
    "ready": "ready",
    "charging": "charging",
    "full": "suspended_by_car",
    "paused": "suspended_by_charger",
    "fault": "fault",
}
HINTS = ("charger", "charging", "wallbox", "evse", "zaptec", "easee", "wallbe", "go_e", "goe_", "keba", "ocpp", "zappi")


class NotThere(ConfigError):
    """Home Assistant does not know this entity. After a power cut it may appear a few minutes later."""


class HomeAssistant:
    """The few things the app asks of Home Assistant besides switching the charger."""

    def __init__(self, url: str = URL):
        self.url = url

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {http.read_token(TOKEN)}"}

    async def get(self, path: str):
        return await http.get_json(f"{self.url}/api/{path}", self._headers(), allow_http=True, max_bytes=BIG)

    async def post(self, path: str, data: dict) -> None:
        await http.post_json(f"{self.url}/api/{path}", data, self._headers(), timeout=30, allow_http=True)

    async def ask(self, *questions: dict) -> list:
        """Questions that Home Assistant answers only over its websocket."""
        from websockets.exceptions import WebSocketException

        try:
            return await self._ask(*questions)
        except (WebSocketException, TimeoutError) as e:
            raise http.HttpError(f"Home Assistant hung up ({type(e).__name__})") from None

    async def _ask(self, *questions: dict) -> list:
        from websockets.asyncio.client import connect

        ws_url = self.url.replace("http", "ws", 1) + ("/websocket" if self.url == URL else "/api/websocket")
        out = []
        async with asyncio.timeout(30), connect(ws_url, max_size=16 * 1024 * 1024) as ws:
            await ws.recv()
            await ws.send(json.dumps({"type": "auth", "access_token": http.read_token(TOKEN)}))
            if json.loads(await ws.recv()).get("type") != "auth_ok":
                raise ConfigError("Home Assistant did not accept the app's own token. Restart the app")
            for n, q in enumerate(questions, 1):
                await ws.send(json.dumps({"id": n, **q}))
                a = json.loads(await ws.recv())
                if not a.get("success"):
                    raise ConfigError(f"Home Assistant refused {q['type']}: {a.get('error', {}).get('message')}")
                out.append(a["result"])
        return out

    async def ready(self, wait: float = 10) -> dict:
        """After a power cut this app can be up long before Home Assistant is."""
        tries = 0
        while True:
            try:
                cfg = await self.get("config")
                if cfg.get("state", "RUNNING") == "RUNNING":
                    return cfg
            except http.HttpError as e:
                if e.status in (401, 403):
                    raise ConfigError("Home Assistant did not accept the app's own token. Restart the app") from None
            if tries % 30 == 0:
                log.info("waiting for Home Assistant to start")
            tries += 1
            await asyncio.sleep(wait)


class HaNotifier(Notifier):
    """Warnings show up in Home Assistant, and on your phone if you named it."""

    def __init__(self, cfg, ha: HomeAssistant, phone: str = ""):
        super().__init__(cfg)
        self.ha, self.phone = ha, phone

    async def _send(self, w: Warn) -> None:
        text = {"title": "offpeakev", "message": w.message}
        await self.ha.post(
            "services/persistent_notification/create", {**text, "notification_id": f"offpeakev_{w.code}"}
        )
        if self.phone:
            await self.ha.post(f"services/{self.phone.replace('.', '/', 1)}", text)


def _is(entity: str, *kinds: str) -> bool:
    return entity.split(".")[0] in kinds and "." in entity


def candidates(states: list[dict]) -> list[str]:
    """What in this Home Assistant looks like a charger, to copy into the settings."""
    found: dict[str, list[str]] = {}
    for s in states:
        entity, attr = s["entity_id"], s.get("attributes") or {}
        name = str(attr.get("friendly_name", ""))
        if not any(h in f"{entity} {name.lower().replace(' ', '_').replace('-', '_')}" for h in HINTS):
            continue
        unit = attr.get("unit_of_measurement")
        if _is(entity, "switch", "number"):
            kind = "charger_control"
        elif not _is(entity, "sensor"):
            continue
        elif unit in ("W", "kW"):
            kind = "charger_power"
        elif unit in ("Wh", "kWh"):
            kind = "charger_energy"
        elif unit is None:
            kind = "charger_status"
        else:
            continue
        found.setdefault(kind, []).append(f"{entity}  ({name}, now: {s.get('state')})")
    lines = []
    for kind in ("charger_control", "charger_status", "charger_power", "charger_energy"):
        lines.append(f"{kind}:")
        lines += [f"    {x}" for x in sorted(found.get(kind, []))[:15]] or ["    nothing found"]
    return lines


def to_config(opt: dict, tz: str, units: dict[str, str], timer: str, automation: str, state_dir: Path) -> Config:
    """The settings page has the few settings most people need. They go through the same checks as a config file."""
    area, control = opt["price_area"], opt["charger_control"]
    if area not in AREAS:
        raise ConfigError("price_area: choose where you buy your electricity")
    if OWN_FEED.get(area) is None and not opt.get("entsoe_token"):
        raise ConfigError(f"price_area {area} needs an entsoe_token. The Documentation tab says how to get one")
    if _is(control, "number") and not opt.get("charger_amps"):
        raise ConfigError("charger_amps: fill in the normal current of your charger, because its switch is a number")
    words = {k: list(v) for k, v in DEFAULT_STATUS_MAP.items()}
    for w in opt.get("status_words") or []:
        word = w["word"].strip().lower()
        for known in words.values():
            if word in known:
                known.remove(word)
        words[MEANS[w["means"]]].append(word)
    charger = {
        "url": URL,
        "token_env": TOKEN,
        "control_entity": control,
        "control": "current" if _is(control, "number") else "switch",
        "current_on": opt.get("charger_amps", 16),
        "status_entity": opt["charger_status"],
        "status_map": words,
        "watchdog_timer": timer,
        "watchdog_automation": automation,
        "watchdog_minutes": opt.get("watchdog_minutes", 30),
    }
    for name, default in (("power", "W"), ("energy", "kWh")):
        if entity := opt.get(f"charger_{name}"):
            charger |= {f"{name}_entity": entity, f"{name}_unit": units.get(entity) or default}
    raw: dict = {
        "timezone": tz,
        "state_dir": str(state_dir),
        "prices": {
            "provider": OWN_FEED.get(area, "entsoe"),
            "zone": area,
            "multiplier": opt.get("price_multiplier", 1),
            "add": opt.get("price_add", 0),
        },
        "charger": {"type": "homeassistant", "power_kw": opt["charger_kw"], "homeassistant": charger},
        "schedule": {
            "ready_by": opt["ready_by"],
            "energy_kwh": opt["energy_kwh"],
            "must_reach": opt.get("must_reach", False),
        },
        "dashboard": {"enabled": True, "host": "0.0.0.0", "only_from": PROXY},
    }
    if opt.get("price_cap") is not None:
        raw["safety"] = {"price_cap": opt["price_cap"]}
    if opt.get("calendar_url"):
        raw["calendar"] = {"source": opt["calendar_url"]}
    if opt.get("battery_sensor"):
        if not opt.get("battery_kwh"):
            raise ConfigError("battery_sensor also needs battery_kwh, the size of the car's battery")
        car = {"url": URL, "token_env": TOKEN, "entity": opt["battery_sensor"]}
        raw["car"] = {"adapter": "ha_sensor", "battery_kwh": opt.get("battery_kwh", 0), "ha_sensor": car}
    if opt.get("charge_to_percent"):
        if not opt.get("battery_sensor") or not opt.get("battery_kwh"):
            raise ConfigError("charge_to_percent also needs battery_sensor and battery_kwh")
        raw["schedule"]["target_percent"] = opt["charge_to_percent"]
    return config.from_dict(raw)


def automation_for(control: str, amps: float, status: str, words: dict[str, list[str]], timer: str) -> dict:
    """The watchdog of docs/CHARGERS.md, for this charger."""
    if _is(control, "number"):
        off = f"{{{{ states('{control}') | float(99) <= 0 }}}}"
        on = {"action": "number.set_value", "target": {"entity_id": control}, "data": {"value": amps}}
    else:
        off = f"{{{{ is_state('{control}', 'off') }}}}"
        on = {"action": f"{control.split('.')[0]}.turn_on", "target": {"entity_id": control}}

    def says(kind: str, no: str = "") -> str:
        return f"{{{{ states('{status}') | lower {no}in {json.dumps(words[kind])} }}}}"

    def when(template: str) -> dict:
        return {"condition": "template", "value_template": template}

    # Our timer is not running, we paused this charger not long ago, a car is there, and the charger is still off.
    # Without the second one a switch that its owner turned off for good would be turned on again all day.
    still = [
        {"condition": "state", "entity_id": timer, "state": "idle"},
        when(f"{{{{ now() - states['{timer}'].last_changed < timedelta(hours={WATCH_HOURS}) }}}}"),
        when(says("unplugged", "not ")),
        {"condition": "or", "conditions": [when(off), when(says("suspended_by_charger"))]},
    ]
    return {
        "alias": "offpeakev watchdog",
        "description": "Made by the offpeakev app: switches charging back on if the app dies while your car is paused. "
        "The app writes it again when it starts. Delete it if you remove the app.",
        "mode": "restart",
        "triggers": [
            {"trigger": "event", "event_type": "timer.finished", "event_data": {"entity_id": timer}},
            {"trigger": "homeassistant", "event": "start"},
            {"trigger": "time_pattern", "minutes": "/5"},
        ],
        "conditions": still,
        "actions": [
            on,
            {"delay": "00:01:00"},
            {
                "if": [*still, when(says("suspended_by_car", "not "))],  # some switches show "off" for a full car
                "then": [
                    {
                        "action": "persistent_notification.create",
                        "data": {
                            "title": "Car charger",
                            "message": "The charger still looks paused although offpeakev does not ask for a pause. "
                            "Trying again every 5 minutes.",
                            "notification_id": "offpeakev_watchdog",
                        },
                    }
                ],
            },
        ],
    }


async def make_timer(ha: HomeAssistant) -> str:
    """Our timer, made if it is not there. Returns its entity id, which people can change."""
    (timers, entities) = await ha.ask({"type": "timer/list"}, {"type": "config/entity_registry/list"})
    ours = next((t for t in timers if t["name"] == TIMER), None)
    if ours is None:
        if any(e["entity_id"] == f"timer.{TIMER}" for e in entities):
            return f"timer.{TIMER}"  # made in configuration.yaml
        (ours,) = await ha.ask(
            {"type": "timer/create", "name": TIMER, "icon": "mdi:ev-station", "duration": "00:30:00", "restore": True}
        )
        log.info("made the timer %s in Home Assistant", TIMER)
        (entities,) = await ha.ask({"type": "config/entity_registry/list"})
    elif not ours.get("restore"):  # a restart of Home Assistant would forget that the car is paused
        change = {k: ours[k] for k in ("name", "icon", "duration") if ours.get(k)}
        await ha.ask({"type": "timer/update", "timer_id": ours["id"], **change, "restore": True})
    for e in entities:
        if e.get("platform") == "timer" and e.get("unique_id") == ours["id"]:
            return e["entity_id"]
    return f"timer.{ours['id']}"


def _switch_on(automation: dict | None) -> tuple[str, dict] | None:
    """What our automation does first. None if somebody rewrote it beyond recognition."""
    try:
        a = automation["actions"][0]
        domain, service = a["action"].split(".")
        return f"services/{domain}/{service}", {"entity_id": a["target"]["entity_id"], **a.get("data", {})}
    except (KeyError, IndexError, TypeError, AttributeError, ValueError):
        return None


async def make_automation(ha: HomeAssistant, want: dict, timer: str, wait: float = 1) -> str:
    """Our automation, written if it is missing or different, and switched on. Returns its entity id."""
    path = f"config/automation/config/{AUTOMATION}"
    try:
        have = await ha.get(path)
    except http.HttpError as e:
        if e.status != 404:
            raise
        have = None
    if have is None or {k: v for k, v in have.items() if k != "id"} != want:
        last = _switch_on(have)
        if last and last != _switch_on(want) and (await ha.get(f"states/{timer}"))["state"] != "idle":
            # Another charger than last time. If that one was left paused, nothing else would switch it on again.
            try:
                await ha.post(*last)
            except http.HttpError as e:  # perhaps it was removed from Home Assistant
                log.warning("could not switch on the old charger %s (%s): check it", last[1]["entity_id"], e)
        await ha.post(path, want)
        log.info("wrote the automation '%s' in Home Assistant", want["alias"])
    for _ in range(15):
        for s in await ha.get("states"):
            if s["entity_id"].startswith("automation.") and s["attributes"].get("id") == AUTOMATION:
                if s["state"] == "on":
                    return s["entity_id"]
                if s["state"] == "off":
                    await ha.post("services/automation/turn_on", {"entity_id": s["entity_id"]})
        await asyncio.sleep(wait)
    raise ConfigError(
        "the safety automation 'offpeakev watchdog' does not work in Home Assistant, so the app does not touch your "
        "charger. Look under Settings, Automations. If it is missing there, your configuration.yaml needs the line "
        "'automation: !include automations.yaml'"
    )


async def prepare(opt: dict, ha: HomeAssistant, state_dir: Path) -> tuple[Config, Notifier] | None:
    opt = {k: v.strip() if isinstance(v, str) else v for k, v in opt.items() if v is not None}
    core = await ha.ready()
    states = {s["entity_id"]: s for s in await ha.get("states")}
    control, status = opt.get("charger_control"), opt.get("charger_status")
    if not control or not status:
        log.warning("Not set up yet. Fill in charger_control and charger_status on the Configuration tab, then start")
        log.warning("the app again. These look like they belong to a charger in your Home Assistant:")
        for line in candidates(list(states.values())):
            log.warning("  %s", line)
        return None
    if not _is(control, "switch", "input_boolean", "number"):
        raise ConfigError(f"charger_control: {control} is not a switch or a number")
    for name in ("charger_control", "charger_status", "charger_power", "charger_energy", "battery_sensor"):
        if opt.get(name) and opt[name] not in states:
            raise NotThere(f"{name}: Home Assistant does not know {opt[name]}. Copy it from Settings, Devices")
    units = {e: s["attributes"].get("unit_of_measurement") for e, s in states.items()}
    phone = opt.get("notify") or ""
    if phone:
        phone = phone if phone.startswith("notify.") else f"notify.{phone}"
        services = {d["domain"]: d["services"] for d in await ha.get("services")}
        if phone.split(".", 1)[1] not in services.get("notify", {}):
            log.warning(
                "notify: Home Assistant has no action %s now. It looks like notify.mobile_app_your_phone", phone
            )
    else:
        log.warning("no phone alerts: fill in 'Phone for warnings', or nobody sees a warning at night")
    # All settings are checked before anything is written into Home Assistant.
    draft = to_config(opt, core["time_zone"], units, f"timer.{TIMER}", "", state_dir)
    build_charger(draft, RealClock())
    timer = await make_timer(ha)
    o = draft.charger.options
    want = automation_for(control, o["current_on"], status, o["status_map"], timer)
    automation = await make_automation(ha, want, timer)
    cfg = to_config(opt, core["time_zone"], units, timer, automation, state_dir)
    return cfg, HaNotifier(cfg.notify, ha, phone)


def drop_root(folder: Path) -> None:
    """The settings file is readable by root only. After reading it, nothing here needs root."""
    folder.mkdir(exist_ok=True)
    if os.geteuid() != 0:
        return
    for p in (folder, *folder.iterdir()):
        os.chown(p, NOBODY, NOBODY, follow_symlinks=False)
    os.setgroups([])
    os.setgid(NOBODY)
    os.setuid(NOBODY)


def healthy(folder: Path, max_age: float = 600) -> bool:
    """Has the controller looked at the charger lately? A warning is no reason to restart it."""
    try:
        return time.time() - (folder / "status.json").stat().st_mtime < max_age
    except OSError:
        return False


async def serve(opt: dict, folder: Path, ha: HomeAssistant | None = None, wait: float = 15) -> int:
    ha = ha or HomeAssistant()
    for left in reversed(range(20)):
        try:
            ready = await prepare(opt, ha, folder)
            break
        except (ConfigError, http.HttpError, OSError) as e:
            if left and (isinstance(e, NotThere) or not isinstance(e, ConfigError)):  # it may be restarting
                log.warning("trying again: %s", e)
                await asyncio.sleep(wait)
                continue
            log.error("%s", e)
            text = f"The app stopped, so your car is not being planned. {e}"
            try:
                await ha.post(
                    "services/persistent_notification/create",
                    {"title": "offpeakev", "message": text, "notification_id": "offpeakev_start"},
                )
            except (http.HttpError, OSError):
                log.error("and Home Assistant could not be told")
            return 1
    return 0 if ready is None else await run(*ready)


def main(argv: list[str]) -> int:
    folder = DATA / "state"
    if argv == ["--health"]:
        return 0 if healthy(folder) else 1
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    log.info("offpeakev %s", __version__)
    opt = json.loads((DATA / "options.json").read_text(encoding="utf-8"))
    if opt.get("entsoe_token"):
        os.environ["ENTSOE_TOKEN"] = opt["entsoe_token"]
    drop_root(folder)
    return asyncio.run(serve(opt, folder))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
