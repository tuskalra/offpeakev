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
            if states.get("timers work", True) and "/timer/" in self.path:
                states[json.loads(calls[-1][1])["entity_id"]] = "active" if self.path.endswith("start") else "idle"
            self._send(200, [])

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("HA_TOKEN", "tok")
    yield f"http://127.0.0.1:{srv.server_port}", states, calls
    srv.shutdown()


def make(url, **k):
    return HomeAssistantCharger(
        RealClock(), url, status_entity="sensor.s", control_entity="switch.c", **{"no_watchdog": True, **k}
    )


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


def test_words_of_real_chargers(ha):
    url, states, _ = ha
    states["sensor.s"] = "SuspendedCHARGER"  # Zaptec Pro, 19 Dec 2026
    assert asyncio.run(make(url).state()).status == Status.SUSPENDED_BY_CHARGER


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
        RealClock(),
        url,
        status_entity="sensor.s",
        control_entity="number.a",
        control="current",
        current_on=13,
        no_watchdog=True,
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
        Notifier(NotifyCfg(ntfy_url=url + "/topic", cooldown_minutes=60, allow_http=True)),
        {},
        datetime(2026, 12, 19, tzinfo=UTC),
    )
    w = Warn("DEADLINE_AT_RISK", "Resan till Åre: 5 kWh saknas", "critical")

    async def go():
        for m in (0, 10, 61):
            await n.warn(w, "k", sent, t + timedelta(minutes=m))
        await Notifier(NotifyCfg(ntfy_url="http://127.0.0.1:1/x", allow_http=True)).warn(
            w, "z", sent, t
        )  # must not raise

    asyncio.run(go())
    assert len(calls) == 2 and "Åre" in calls[0][1]


def test_a_watchdog_is_required(ha):
    with pytest.raises(ValueError, match="watchdog_timer"):
        make(ha[0], no_watchdog=False)
    with pytest.raises(ValueError, match="timer"):
        make(ha[0], watchdog_timer="switch.x")


def test_timer_starts_before_the_pause_and_is_renewed(ha):
    from offpeakev.clock import FakeClock

    from .conftest import at

    url, _, calls = ha
    clock = FakeClock(at(2026, 12, 19, 18))
    c = HomeAssistantCharger(
        clock, url, status_entity="sensor.s", control_entity="switch.c", watchdog_timer="timer.t", watchdog_minutes=90
    )

    async def night():
        await c.stop()
        await c.keep_paused()  # still fresh
        clock.advance(31 * 60)
        await c.keep_paused()
        await c.start()
        assert "cancel" not in calls[-1][0]  # an accepted call is not yet a charging car: the safety net stays
        await c.settled()

    asyncio.run(night())
    assert [p.removeprefix("/api/services/") for p, _, _ in calls] == [
        "timer/start",
        "switch/turn_off",
        "timer/start",
        "switch/turn_on",
        "timer/cancel",
    ]
    assert json.loads(calls[0][1]) == {"entity_id": "timer.t", "duration": "01:30:00"}


def test_no_pause_without_its_timer(ha, monkeypatch):
    url, _, calls = ha
    c = make(url, watchdog_timer="timer.t")
    real = c._call

    async def call(domain, *a):
        if domain == "timer":
            raise ChargerError("no such timer")
        await real(domain, *a)

    c._call = call
    with pytest.raises(ChargerError):
        asyncio.run(c.stop())
    assert calls == []


def test_check_reads_every_entity(ha):
    url, states, _ = ha
    assert len(asyncio.run(make(url, watchdog_timer="timer.t").check())) == 2
    states.update({"switch.c": "on", "timer.t": "idle"})
    assert asyncio.run(make(url, watchdog_timer="timer.t").check()) == []
    states["switch.c"] = "unavailable"
    assert "switch.c" in asyncio.run(make(url).check())[0]


def test_token_with_a_line_ending_works_and_a_broken_one_never_leaks(ha, monkeypatch):
    url, _, _ = ha
    monkeypatch.setenv("HA_TOKEN", "tok\r\n")
    assert asyncio.run(make(url).state()).status == Status.CHARGING
    monkeypatch.setenv("HA_TOKEN", "SUPER\rSECRET")
    with pytest.raises(ChargerError) as e:
        asyncio.run(make(url).state())
    assert "SECRET" not in str(e.value) and "HA_TOKEN" in str(e.value)
    assert asyncio.run(HaSensorCar(url, "sensor.soc").battery_percent()) is None


def test_errors_show_the_host_only():
    for url in ("http://user:hunter2@127.0.0.1:1/private-abc", "http://user:hunter2@h/private-abc"):
        with pytest.raises((http.HttpError, ValueError)) as e:
            asyncio.run(http.get_bytes(url, allow_http="127" in url))
        assert "hunter2" not in str(e.value) and "private-abc" not in str(e.value)


def test_server_that_does_not_speak_http():
    import socket
    from datetime import UTC, datetime

    srv = socket.create_server(("127.0.0.1", 0))

    def babble():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            c.recv(4096)
            c.sendall(b"220 mail ready\r\n")
            c.close()

    threading.Thread(target=babble, daemon=True).start()
    url = f"http://127.0.0.1:{srv.getsockname()[1]}"
    with pytest.raises(http.HttpError):
        asyncio.run(http.get_bytes(url, allow_http=True))
    n = Notifier(NotifyCfg(ntfy_url=url, allow_http=True))
    asyncio.run(n.warn(Warn("X", "y"), "k", {}, datetime(2026, 12, 19, tzinfo=UTC)))  # must not raise
    srv.close()
