"""The Home Assistant adapter against a real local HTTP server that speaks the documented REST shape."""

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from offpeakev import http
from offpeakev.cars.ha_sensor import HaSensorCar
from offpeakev.chargers.base import ChargerError
from offpeakev.chargers.homeassistant import HomeAssistantCharger
from offpeakev.clock import RealClock
from offpeakev.config import NotifyCfg
from offpeakev.model import Status, Warn
from offpeakev.notify import Notifier


@pytest.fixture
def ha(monkeypatch):
    states = {"sensor.s": "Charging", "sensor.p": "7200", "sensor.e": "3.5", "sensor.soc": "55"}
    calls = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, obj=None, headers=()):
            self.send_response(code)
            for k, v in headers:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(json.dumps(obj).encode())

        def do_GET(self):
            if self.path == "/elsewhere":
                return self._send(302, {}, [("Location", "http://localhost:1/steal")])
            if self.headers.get("Authorization") != "Bearer tok":
                return self._send(401, {})
            e = self.path.removeprefix("/api/states/")
            self._send(200, {"entity_id": e, "state": states[e]}) if e in states else self._send(404, {})

        def do_POST(self):
            calls.append((self.path, self.rfile.read(int(self.headers["Content-Length"])).decode(), dict(self.headers)))
            self._send(200, [])

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("HA_TOKEN", "tok")
    yield f"http://127.0.0.1:{srv.server_port}", states, calls
    srv.shutdown()


def make(url, **k):
    return HomeAssistantCharger(RealClock(), url, status_entity="sensor.s", control_entity="switch.c", **k)


def test_reads_state_power_energy(ha):
    url, states, _ = ha
    s = asyncio.run(make(url, power_entity="sensor.p", energy_entity="sensor.e").state())
    assert (s.status, s.power_kw, s.session_kwh) == (Status.CHARGING, 7.2, 3.5)
    states["sensor.p"] = "unavailable"
    assert asyncio.run(make(url, power_entity="sensor.p").state()).power_kw is None


@pytest.mark.parametrize("raw", ["unavailable", "unknown", "Laddar", ""])
def test_unmapped_state_is_unknown_not_guessed(ha, raw):
    url, states, _ = ha
    states["sensor.s"] = raw
    s = asyncio.run(make(url).state())
    assert s.status == Status.UNKNOWN and "status_map" in s.detail


def test_custom_status_map(ha):
    url, states, _ = ha
    states["sensor.s"] = "Laddar"
    assert asyncio.run(make(url, status_map={"charging": ["laddar"]}).state()).status == Status.CHARGING
    with pytest.raises(ValueError):
        make(url, status_map={"chargin": ["x"]})


def test_switch_and_current_control(ha):
    url, _, calls = ha
    asyncio.run(make(url).start())
    asyncio.run(make(url).stop())
    c = HomeAssistantCharger(
        RealClock(), url, status_entity="sensor.s", control_entity="number.a", control="current", current_on=13
    )
    asyncio.run(c.start())
    asyncio.run(c.stop())
    assert [(p, json.loads(b)) for p, b, _ in calls] == [
        ("/api/services/switch/turn_on", {"entity_id": "switch.c"}),
        ("/api/services/switch/turn_off", {"entity_id": "switch.c"}),
        ("/api/services/number/set_value", {"entity_id": "number.a", "value": 13}),
        ("/api/services/number/set_value", {"entity_id": "number.a", "value": 0.0}),
    ]


def test_errors_are_charger_errors_without_the_token(ha, monkeypatch):
    url, states, _ = ha
    monkeypatch.setenv("HA_TOKEN", "wrong-secret")
    with pytest.raises(ChargerError) as e:
        asyncio.run(make(url).state())
    assert "401" in str(e.value) and "wrong-secret" not in str(e.value)
    monkeypatch.delenv("HA_TOKEN")
    with pytest.raises(ChargerError, match="HA_TOKEN"):
        asyncio.run(make(url).state())
    monkeypatch.setenv("HA_TOKEN", "tok")
    with pytest.raises(ChargerError):
        asyncio.run(make("http://127.0.0.1:1").state())


def test_redirect_to_other_host_is_refused(ha):
    with pytest.raises(http.HttpError, match="another origin"):
        asyncio.run(http.get_bytes(ha[0] + "/elsewhere", {"Authorization": "Bearer tok"}, allow_http=True))


def test_plain_http_needs_permission_and_secrets_are_masked():
    with pytest.raises(ValueError) as e:
        http.check_url("http://x.example/?securityToken=abc")
    assert "abc" not in str(e.value)
    for bad in ("file:///etc/passwd", "ftp://x/y", "https://"):
        with pytest.raises(ValueError):
            http.check_url(bad, allow_http=True)


def test_car_sensor(ha, monkeypatch):
    url, states, _ = ha
    assert asyncio.run(HaSensorCar(url, "sensor.soc").battery_percent()) == 55
    for bad in ("unknown", "140", "nan"):
        states["sensor.soc"] = bad
        assert asyncio.run(HaSensorCar(url, "sensor.soc").battery_percent()) is None


def test_notifier_cooldown_and_failure(ha):
    from datetime import UTC, datetime, timedelta

    url, _, calls = ha
    n, sent, t = (
        Notifier(NotifyCfg(ntfy_url=url + "/topic", cooldown_minutes=60)),
        {},
        datetime(2026, 12, 19, tzinfo=UTC),
    )
    w = Warn("DEADLINE_AT_RISK", "Resan till Åre: 5 kWh saknas", "critical")

    async def go():
        for m in (0, 10, 61):
            await n.warn(w, "k", sent, t + timedelta(minutes=m))
        await Notifier(NotifyCfg(ntfy_url="http://127.0.0.1:1/x")).warn(w, "z", sent, t)  # must not raise

    asyncio.run(go())
    assert len(calls) == 2 and "Åre" in calls[0][1]
