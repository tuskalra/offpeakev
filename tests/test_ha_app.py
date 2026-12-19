"""The Home Assistant app: its settings page, and the timer and automation it makes in Home Assistant."""

import asyncio
import json
import os
import re
import tomllib
import urllib.request
from pathlib import Path

import pytest

from offpeakev import __version__, ha_app, http
from offpeakev.chargers.base import ChargerError
from offpeakev.config import ConfigError, DashboardCfg, NotifyCfg
from offpeakev.dashboard import Dashboard
from offpeakev.model import Warn

ROOT = Path(__file__).parent.parent
APP = ROOT / "homeassistant-app"
BASE = {
    "charger_control": "switch.c",
    "charger_status": "sensor.s",
    "charger_kw": 11.0,
    "price_area": "SE3",
    "ready_by": "07:00",
    "energy_kwh": 25,
}


class FakeHa(ha_app.HomeAssistant):
    """Remembers what it is told, like the real one: timers, automations and entity states."""

    def __init__(self, *, automations_load=True):
        super().__init__()
        self.states = {"switch.c": "off", "switch.other": "on", "sensor.s": "Paused", "sensor.p": "7"}
        self.units = {"sensor.p": "kW"}
        self.timers, self.entities, self.automation, self.calls = [], [], None, []
        self.automations_load = automations_load

    async def get(self, path):
        if path == "config":
            return {"state": "RUNNING", "time_zone": "Europe/Stockholm"}
        if path == "states":
            out = [self._state(e) for e in self.states]
            return out
        if path.startswith("states/"):
            return self._state(path.removeprefix("states/"))
        if path == "services":
            return [{"domain": "notify", "services": {"mobile_app_anna": {}}}]
        if self.automation is None:
            raise http.HttpError("HTTP 404", 404)
        return {"id": ha_app.AUTOMATION, **self.automation}

    def _state(self, e):
        a = {"unit_of_measurement": self.units[e]} if e in self.units else {}
        if e.startswith("automation."):
            a["id"] = ha_app.AUTOMATION
        return {"entity_id": e, "state": self.states[e], "attributes": a}

    async def post(self, path, data):
        self.calls.append((path, data))
        if path.startswith("config/automation/"):
            self.automation = json.loads(json.dumps(data))
            if self.automations_load:
                self.states.setdefault("automation.offpeakev_watchdog", "on")
        if path == "services/automation/turn_on":
            self.states[data["entity_id"]] = "on"

    async def ask(self, *questions):
        out = []
        for q in questions:
            self.calls.append((q["type"], q))
            if q["type"] == "timer/list":
                out.append(list(self.timers))
            elif q["type"] == "config/entity_registry/list":
                out.append(list(self.entities))
            elif q["type"] == "timer/create":
                t = {"id": "offpeakev", **{k: v for k, v in q.items() if k != "type"}}
                self.timers.append(t)
                self.entities.append({"platform": "timer", "unique_id": "offpeakev", "entity_id": "timer.offpeakev"})
                self.states["timer.offpeakev"] = "idle"
                out.append(t)
            else:
                self.timers[0]["restore"] = q["restore"]
                out.append(self.timers[0])
        return out

    def wrote(self):
        return [p for p, _ in self.calls if p.startswith(("config/automation/", "timer/create", "timer/update"))]


def prepare(ha, tmp_path, **opt):
    return asyncio.run(ha_app.prepare({**BASE, **opt}, ha, tmp_path))


def test_first_start_makes_the_safety_net_and_the_second_changes_nothing(tmp_path):
    ha = FakeHa()
    cfg, _ = prepare(ha, tmp_path, charger_power="sensor.p")
    assert ha.wrote() == ["timer/create", f"config/automation/config/{ha_app.AUTOMATION}"]
    assert ha.timers[0]["restore"] is True
    o = cfg.charger.options
    assert (o["watchdog_timer"], o["watchdog_automation"]) == ("timer.offpeakev", "automation.offpeakev_watchdog")
    assert o["power_unit"] == "kW" and cfg.timezone == "Europe/Stockholm" and cfg.prices.provider == "elprisetjustnu"
    ha.calls.clear()
    prepare(ha, tmp_path)
    assert ha.wrote() == []


def test_a_renamed_timer_is_found_and_restore_is_switched_on(tmp_path):
    ha = FakeHa()
    prepare(ha, tmp_path)
    ha.entities[0]["entity_id"] = "timer.my_car"
    ha.states["timer.my_car"] = ha.states.pop("timer.offpeakev")
    ha.timers[0]["restore"] = False
    cfg, _ = prepare(ha, tmp_path)
    assert cfg.charger.options["watchdog_timer"] == "timer.my_car" and ha.timers[0]["restore"] is True
    assert ha.automation["triggers"][0]["event_data"] == {"entity_id": "timer.my_car"}


def test_an_automation_that_is_off_is_switched_on(tmp_path):
    ha = FakeHa()
    prepare(ha, tmp_path)
    ha.states["automation.offpeakev_watchdog"] = "off"
    prepare(ha, tmp_path)
    assert ha.states["automation.offpeakev_watchdog"] == "on"


def test_no_safety_automation_means_the_charger_is_not_touched(tmp_path, monkeypatch):
    real = asyncio.sleep
    monkeypatch.setattr(ha_app.asyncio, "sleep", lambda _: real(0))
    with pytest.raises(ConfigError, match="automations.yaml"):
        prepare(FakeHa(automations_load=False), tmp_path)


@pytest.mark.parametrize("timer, switched_on", [("active", True), ("idle", False)])
def test_another_charger_does_not_leave_the_old_one_paused(tmp_path, timer, switched_on):
    ha = FakeHa()
    prepare(ha, tmp_path)
    ha.states["timer.offpeakev"] = timer  # active: the app died while switch.c was paused
    prepare(ha, tmp_path, charger_control="switch.other")
    assert (("services/switch/turn_on", {"entity_id": "switch.c"}) in ha.calls) is switched_on
    assert ha.automation["actions"][0]["target"] == {"entity_id": "switch.other"}


def test_mistakes_are_found_before_anything_is_written(tmp_path):
    for opt, text in (
        ({"price_area": "choose"}, "price_area"),
        ({"price_area": "FI"}, "entsoe_token"),
        ({"charger_control": "light.x"}, "not a switch"),
        ({"charger_status": "sensor.typo"}, "sensor.typo"),
        ({"charger_control": "number.amps"}, "charger_amps"),
        ({"charger_power": "sensor.p", "_unit": "MW"}, "power_unit"),
        ({"charge_to_percent": 80}, "battery_sensor"),
    ):
        ha = FakeHa()
        ha.states["number.amps"] = "10"
        ha.units["sensor.p"] = opt.pop("_unit", "kW")
        with pytest.raises(ConfigError, match=text):
            prepare(ha, tmp_path, **opt)
        assert ha.wrote() == []


def test_not_set_up_yet_lists_what_looks_like_a_charger(tmp_path, caplog):
    ha = FakeHa()
    ha.states |= {"switch.zaptec_charging": "on", "sensor.zaptec_power": "0", "switch.kitchen": "on"}
    ha.units["sensor.zaptec_power"] = "W"
    assert prepare(ha, tmp_path, charger_control="") is None
    assert "switch.zaptec_charging" in caplog.text and "sensor.zaptec_power" in caplog.text
    assert "kitchen" not in caplog.text and ha.wrote() == []


def test_own_status_words_win(tmp_path):
    cfg, _ = prepare(FakeHa(), tmp_path, status_words=[{"word": "Waiting", "means": "ready"}])
    m = cfg.charger.options["status_map"]
    assert "waiting" in m["ready"] and "waiting" not in m["suspended_by_charger"]
    assert "waiting" in ha_app.DEFAULT_STATUS_MAP["suspended_by_charger"]  # the defaults stay as they were


def test_a_charger_with_a_current_limit(tmp_path):
    ha = FakeHa()
    ha.states["number.amps"] = "16"
    cfg, _ = prepare(ha, tmp_path, charger_control="number.amps", charger_amps=10.0)
    assert cfg.charger.options["control"] == "current"
    assert ha.automation["actions"][0] == {
        "action": "number.set_value",
        "target": {"entity_id": "number.amps"},
        "data": {"value": 10.0},
    }


def test_warnings_go_to_home_assistant_and_the_phone(tmp_path):
    ha = FakeHa()
    n = ha_app.HaNotifier(NotifyCfg(), ha, "notify.mobile_app_anna")
    from .conftest import at

    assert asyncio.run(n.warn(Warn("X", "look", "warning"), "x", {}, at(2026, 12, 19)))
    assert [p for p, _ in ha.calls] == [
        "services/persistent_notification/create",
        "services/notify/mobile_app_anna",
    ]


@pytest.mark.parametrize("edited", [{"actions": []}, {"action": []}, {"actions": [{"delay": 1}]}, {"actions": "x"}])
def test_a_rewritten_automation_is_repaired(tmp_path, edited):
    ha = FakeHa()
    prepare(ha, tmp_path)
    good, ha.automation = ha.automation, edited
    ha.states["timer.offpeakev"] = "active"
    prepare(ha, tmp_path)
    assert ha.automation == good


def test_a_missing_phone_does_not_stop_the_app(tmp_path, caplog):
    assert prepare(FakeHa(), tmp_path, notify="mobile_app_old")[1].phone == "notify.mobile_app_old"
    assert "mobile_app_old" in caplog.text


def test_a_start_that_fails_is_told_in_home_assistant(tmp_path):
    ha = FakeHa()
    assert asyncio.run(ha_app.serve({**BASE, "charger_status": "sensor.typo"}, tmp_path, ha, 0)) == 1
    path, data = ha.calls[-1]
    assert path == "services/persistent_notification/create" and "sensor.typo" in data["message"]


def test_a_hiccup_of_home_assistant_is_tried_again(tmp_path, monkeypatch):
    ha, real, fails = FakeHa(), FakeHa.ask, [1, 1, 1]

    async def ask(self, *q):
        if fails:
            fails.pop()
            raise http.HttpError("HTTP 502", 502)
        return await real(self, *q)

    async def run(*_):
        return 0

    monkeypatch.setattr(FakeHa, "ask", ask)
    monkeypatch.setattr(ha_app, "run", run)
    assert asyncio.run(ha_app.serve(BASE, tmp_path, ha, 0)) == 0 and not fails


def test_a_websocket_that_hangs_up_is_a_hiccup(monkeypatch):
    from websockets.asyncio.server import serve

    monkeypatch.setenv(ha_app.TOKEN, "t")

    async def go():
        async def hang_up(ws):
            await ws.send("{}")
            await ws.recv()
            await ws.send('{"type": "auth_ok"}')

        async with serve(hang_up, "127.0.0.1", 0) as srv:
            port = srv.sockets[0].getsockname()[1]
            with pytest.raises(http.HttpError, match="hung up"):
                await ha_app.HomeAssistant(f"http://127.0.0.1:{port}").ask({"type": "timer/list"})

    asyncio.run(go())


def test_no_pause_when_the_automation_is_off():
    from offpeakev.chargers.homeassistant import HomeAssistantCharger
    from offpeakev.clock import RealClock

    c = HomeAssistantCharger(
        RealClock(),
        "http://x",
        status_entity="sensor.s",
        control_entity="switch.c",
        watchdog_timer="timer.t",
        watchdog_automation="automation.w",
    )
    sent = []

    async def read(entity):
        return {"state": "off"}

    async def call(*a):
        sent.append(a)

    c._read, c._call = read, call
    with pytest.raises(ChargerError, match="automation.w"):
        asyncio.run(c.stop())
    assert sent == []


def test_dashboard_answers_only_the_proxy():
    for only_from, code in (("127.0.0.1", 200), ("172.30.32.2", 403)):
        d = Dashboard(DashboardCfg(enabled=True, port=0, only_from=only_from))
        d.start()
        try:
            req = urllib.request.Request(d.url, headers={"Host": "my-home.example"})
            try:
                with urllib.request.urlopen(req) as r:
                    got, csp = r.status, r.headers["Content-Security-Policy"]
            except urllib.error.HTTPError as e:
                got = e.code
            assert got == code
        finally:
            d.close()
        if code == 200:
            assert "frame-ancestors 'self'" in csp


def test_health_follows_the_status_file(tmp_path):
    assert not ha_app.healthy(tmp_path)
    (tmp_path / "status.json").write_text("{}")
    assert ha_app.healthy(tmp_path)
    os.utime(tmp_path / "status.json", (1, 1))
    assert not ha_app.healthy(tmp_path)


def test_the_app_files_fit_the_program():
    text = (APP / "config.yaml").read_text()
    versions = {__version__, re.search(r'^version: "(.+)"', text, re.M)[1]}
    versions |= {tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]}
    assert len(versions) == 1, versions
    assert f"## {__version__}" in (APP / "CHANGELOG.md").read_text()
    areas = re.search(r"price_area: list\(choose\|(.+)\)", text)[1].split("|")
    assert sorted(areas) == sorted(ha_app.AREAS)
    assert re.search(r"means: list\((.+)\)", text)[1].split("|") == list(ha_app.MEANS)
    schema = re.findall(r"^  (\w+):", text.split("\nschema:\n")[1], re.M)
    described = re.findall(r"^  (\w+):", (APP / "translations/en.yaml").read_text(), re.M)
    assert schema == described or sorted(schema) == sorted(described)
    used = set(re.findall(r'opt(?:\.get\(|\[)"(\w+)"', Path(ha_app.__file__).read_text()))
    assert used <= set(schema)
