import asyncio
import http.client
import json
import re
import socket
from datetime import datetime, timedelta

import pytest

from offpeakev import cli
from offpeakev.config import ConfigError, DashboardCfg, from_dict
from offpeakev.dashboard import Dashboard, History, live_document, naive_cost, page
from offpeakev.demo import run_demo

from .conftest import TZ, hourly
from .test_controller import Rig


def get(board, path="/", host="localhost"):
    c = http.client.HTTPConnection("127.0.0.1", board.server.server_address[1], timeout=5)
    c.request("GET", path, headers={"Host": host})
    r = c.getresponse()
    return r.status, r.read(), r.headers


@pytest.fixture
def board():
    b = Dashboard(DashboardCfg(port=0, allowed_names=["pi.home"]))
    b.start()
    yield b
    b.close()


def embedded(html: str) -> dict:
    return json.loads(re.search(r'id="data">(.*?)</script>', html, re.S).group(1))


def test_serves_the_page_and_the_latest_news(board):
    status, body, headers = get(board)
    assert status == 200 and b"<title>offpeakev</title>" in body
    assert "default-src 'none'" in headers["Content-Security-Policy"]
    assert get(board, "/data.json")[1] == b"null"
    board.show({"a": 1})
    assert json.loads(get(board, "/data.json")[1]) == {"a": 1}
    assert get(board, "/icon.png")[1].startswith(b"\x89PNG")
    assert json.loads(get(board, "/manifest.webmanifest")[1])["name"] == "offpeakev"
    for path in ("/state.json", "/../state.json", "/%2e%2e/state.json"):
        assert get(board, path)[0] == 404


def test_answers_only_to_its_own_names(board):
    """Another website must not be able to read when you are away through your own browser (DNS rebinding)."""
    for ok in ("127.0.0.1:8321", "192.168.1.20:8321", "[::1]:8321", "pi.home", "PI.home:8321", socket.gethostname()):
        assert get(board, "/data.json", ok)[0] == 200, ok
    for bad in ("evil.example", "localhost.evil.example:8321", ""):
        assert get(board, "/data.json", bad)[0] == 403, bad


def test_cannot_change_anything(board):
    c = http.client.HTTPConnection("127.0.0.1", board.server.server_address[1], timeout=5)
    c.request("POST", "/", body="{}")
    assert c.getresponse().status == 501


def test_text_from_a_calendar_cannot_become_code():
    nasty = "</script><script>alert(1)</script>"
    html = page({"label": nasty})
    assert nasty not in html and embedded(html) == {"label": nasty}
    assert "innerHTML" not in page()


def test_naive_cost_needs_all_prices():
    start = datetime(2026, 12, 19, 18, tzinfo=TZ)
    slots = hourly(start, [2, 1])
    assert naive_cost(slots, start, 15, 10) == pytest.approx(25)
    assert naive_cost(slots, start + timedelta(minutes=30), 10, 10) == pytest.approx(15)
    assert naive_cost(slots, start, 25, 10) is None  # runs past the known prices
    assert naive_cost(slots[1:], start, 5, 10) is None


def night(tmp_path, hours=14.0):
    rig, hist = Rig(tmp_path), History(tmp_path / "history.json")
    docs = []
    for _ in range(int(hours * 60)):
        res = rig.tick()
        hist.update(rig.ctl, res)
        docs.append(live_document(rig.ctl, res, hist))
        rig.clock.advance(60)
    return rig, hist, docs


def test_adds_up_to_what_the_charger_delivered(tmp_path):
    rig, hist, docs = night(tmp_path)
    s = docs[-1]["frames"][0]["session"]
    assert s["kwh"] == pytest.approx(rig.sim.total_kwh, abs=0.2) and s["kwh"] > 5
    assert 0 < s["cost"] < s["at_once"]
    heads = {d["frames"][0]["headline"] for d in docs}
    assert all(d["frames"][0]["charging"] for d in docs if d["frames"][0]["headline"] == "Charging now")
    assert "Charging now" in heads and any(h.startswith("Waiting until ") for h in heads)
    done = docs[-1]["frames"][0]["done"]
    assert set(done) <= {x[0] for x in docs[-1]["slots"]}


def test_every_planned_hour_is_on_the_picture(tmp_path):
    _, _, docs = night(tmp_path, 8)
    for d in docs:
        assert set(d["frames"][0]["plan"]) <= {x[0] for x in d["slots"]}


def test_hours_without_a_published_price_are_shown_as_guesses(tmp_path):
    rig, hist = Rig(tmp_path), History()
    rig.feed.slots = [s for s in rig.feed.slots if s.start.astimezone(TZ).day == rig.clock.now().astimezone(TZ).day]
    res = rig.tick()
    hist.update(rig.ctl, res)
    slots = live_document(rig.ctl, res, hist)["slots"]
    assert any(s[3] for s in slots) and not slots[0][3]
    times = [datetime.fromisoformat(s[0]) for s in slots]
    assert all(b - a == timedelta(minutes=s[1]) for a, b, s in zip(times, times[1:], slots, strict=False))  # no gaps


def test_survives_a_restart_and_a_broken_file(tmp_path):
    rig, hist, _ = night(tmp_path, 9)
    again = History(tmp_path / "history.json")
    assert again.plugged_at == hist.plugged_at and again.slots == hist.slots
    again.update(rig.ctl, rig.tick())  # energy since the last save is credited, not lost
    assert sum(again.kwh.values()) == pytest.approx(rig.ctl.state.total_kwh, abs=0.2)
    for junk in ("{", "[]", '{"slots": [[1]]}', '{"slots": [["2026-12-19T10:00", 60, 1, 0]]}'):
        (tmp_path / "history.json").write_text(junk)
        assert History(tmp_path / "history.json").slots == {}


def test_unplugging_starts_a_new_sum(tmp_path):
    rig, hist, _ = night(tmp_path, 13)
    rig.sim.unplug()
    res = rig.tick()
    hist.update(rig.ctl, res)
    f = live_document(rig.ctl, res, hist)["frames"][0]
    assert f["headline"] == "No car plugged in" and f["session"]["kwh"] == 0 and not f["plugged"]


def test_demo_saves_the_night(tmp_path):
    out = tmp_path / "night.html"
    lines = []
    assert asyncio.run(run_demo(trip=40, html=str(out), out=lines.append)) == 0
    doc = embedded(out.read_text(encoding="utf-8"))
    last = doc["frames"][-1]
    assert doc["demo"] == "sample" and len(doc["frames"]) > 150
    assert last["session"]["kwh"] == pytest.approx(40, abs=0.1)
    paid, at_once = re.search(r"Paid ([\d.]+) .* have cost ([\d.]+)", "\n".join(lines)).groups()
    assert last["session"]["cost"] == pytest.approx(float(paid), abs=0.02)  # the picture and the text agree
    assert last["session"]["at_once"] == pytest.approx(float(at_once), abs=0.02)
    assert doc["frames"][0]["goals"][0]["label"] == "Drive to the cabin"


def test_demo_show_opens_the_browser(monkeypatch, capsys):
    seen = []
    monkeypatch.setattr("webbrowser.open", lambda u: seen.append(u) or False)
    assert cli.main(["demo", "--show"]) == 0
    assert seen[0].startswith("file://") and "open that file yourself" in capsys.readouterr().out


def test_a_busy_port_does_not_stop_the_charging(tmp_path, monkeypatch, caplog):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        conf = tmp_path / "c.toml"
        conf.write_text(
            f'state_dir = "{(tmp_path / "s").as_posix()}"\n[prices]\nprovider = "static"\nsynthetic = true\n'
            f"[dashboard]\nenabled = true\nport = {s.getsockname()[1]}\n"
        )
        real, ticks = cli.Controller.tick, []

        async def once(self):
            ticks.append(1)
            if len(ticks) > 1:
                raise KeyboardInterrupt
            return await real(self)

        async def no_wait(aw, timeout):
            aw.close()
            raise TimeoutError

        monkeypatch.setattr(cli.Controller, "tick", once)
        monkeypatch.setattr(cli.asyncio, "wait_for", no_wait)
        assert cli.main(["run", "-c", str(conf)]) == 130
    assert len(ticks) == 2 and "no dashboard" in caplog.text


def test_settings_are_checked():
    for bad in ({"port": 99999}, {"allowed_names": "pi.home"}, {"allowed_names": [1]}, {"hots": "x"}):
        with pytest.raises(ConfigError):
            from_dict({"dashboard": bad})
