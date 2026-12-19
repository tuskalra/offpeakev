import asyncio
import json
import os
import signal
import subprocess
import sys
import time

import pytest

from offpeakev import cli
from offpeakev.demo import run_demo


@pytest.fixture
def conf(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text(
        f'state_dir = "{(tmp_path / "state").as_posix()}"\n[prices]\nprovider = "static"\nsynthetic = true\n[schedule]\nenergy_kwh = 10\n'
    )
    return str(p)


def test_demo_reaches_its_goal(capsys):
    assert cli.main(["demo"]) == 0
    out = capsys.readouterr().out
    assert "Delivered 25.0 kWh" in out and "Warnings: none" in out


def test_demo_reports_a_full_car():
    lines = []
    assert asyncio.run(run_demo(soc=0.9, energy=25, out=lines.append)) == 0
    assert any("FULL" in x for x in lines)


def test_demo_trip(capsys):
    assert cli.main(["demo", "--trip"]) == 0
    out = capsys.readouterr().out
    assert "Delivered 40.0 kWh" in out and "Drive to the cabin" in out
    assert cli.main(["demo", "--trip", "40", "--plug-in", "03:00"]) == 0
    out = capsys.readouterr().out
    assert "only 26.6 of 40.0 kWh can be delivered in time" in out and "about the same" in out
    assert cli.main(["demo", "--soc", "1"]) == 1  # a full car: nothing delivered, and no crash
    assert "Delivered 0.0 kWh" in capsys.readouterr().out
    for bad in ("09:00", "noon"):
        assert cli.main(["demo", "--plug-in", bad]) == 2


def test_demo_compares_with_the_price_at_plug_in(monkeypatch):
    """Evening prices leave the controller's memory after midnight; the comparison must still use them."""
    from offpeakev.prices.elprisetjustnu import ElprisetJustNu

    from .conftest import TZ, hourly

    async def two_days(self, now):
        day = now.astimezone(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
        return hourly(day, [1] * 18 + [5] * 6 + [1] * 24)

    monkeypatch.setattr(ElprisetJustNu, "fetch", two_days)
    lines = []
    assert asyncio.run(run_demo(live_zone="SE3", out=lines.append)) == 0
    assert any("80% less" in x for x in lines), lines


def test_init_check_plan(tmp_path, conf, capsys):
    new = str(tmp_path / "new" / "config.toml")
    assert cli.main(["init", "-c", new]) == 0
    assert cli.main(["init", "-c", new]) == 1  # never overwrites
    assert cli.main(["check", "-c", conf]) == 0
    assert "ALL OK" in capsys.readouterr().out
    assert cli.main(["plan", "-c", conf]) == 0
    assert "Now:" in capsys.readouterr().out
    assert not (tmp_path / "state").exists()  # plan and check leave no trace


def test_config_errors_exit_2(tmp_path, capsys):
    bad = tmp_path / "bad.toml"
    bad.write_text("[safety]\nprice_capp = 1\n")
    assert cli.main(["run", "-c", str(bad)]) == 2
    assert "price_capp" in capsys.readouterr().err


def test_boost_hold_release_status(conf, tmp_path, capsys):
    assert cli.main(["status", "-c", conf]) == 2  # nothing running yet
    for cmd, key in (("boost", "boost_until"), ("hold", "hold_until")):
        assert cli.main([cmd, "-c", conf, "--hours", "1"]) == 0
        assert key in json.loads((tmp_path / "state" / "override.json").read_text())
    assert cli.main(["release", "-c", conf]) == 0
    assert json.loads((tmp_path / "state" / "override.json").read_text()) == {}


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
def test_run_as_a_process_and_stop_cleanly(conf, tmp_path):
    p = subprocess.Popen([sys.executable, "-m", "offpeakev", "run", "-c", conf], stderr=subprocess.PIPE, text=True)
    status = tmp_path / "state" / "status.json"
    end = time.time() + 20
    while not status.exists() and time.time() < end:
        time.sleep(0.1)
    assert status.exists()
    assert cli.main(["status", "-c", conf, "--check"]) == 0
    p.send_signal(signal.SIGTERM)
    _, err = p.communicate(timeout=20)
    assert p.returncode == 0, err
    assert "Traceback" not in err
    old = json.loads(status.read_text())
    old["updated"] = "2026-01-01T00:00:00+00:00"
    status.write_text(json.dumps(old))
    assert cli.main(["status", "-c", conf, "--check"]) == 2  # stale: the program is not running


def test_plan_shows_a_hold_and_sends_nothing(conf, capsys, monkeypatch):
    from offpeakev import http

    async def post(*_, **__):
        raise AssertionError("plan must not notify")

    monkeypatch.setattr(http, "post_text", post)
    cli.main(["hold", "-c", conf, "--hours", "1"])
    cli.main(["plan", "-c", conf])
    assert "Now: WAIT: on hold" in capsys.readouterr().out


@pytest.mark.parametrize(
    "args",
    [
        ["demo", "--live-prices", "XX"],
        ["demo", "--soc", "nan"],
        ["boost", "--hours", "1e12"],
        ["boost", "--hours", "nan"],
        ["run", "-c", "/no/such/file"],
    ],
)
def test_mistakes_give_one_clear_line(args, conf, capsys):
    if args[0] == "boost":
        args = [*args, "-c", conf]
    assert cli.main(args) == 2
    assert "Traceback" not in capsys.readouterr().err


def test_ocpp_start_problems_give_one_clear_line(tmp_path, capsys, monkeypatch):
    pytest.importorskip("ocpp")
    import socket

    busy = socket.create_server(("127.0.0.1", 0))
    base = f'state_dir = "{tmp_path.as_posix()}"\n[charger]\ntype = "ocpp"\n[charger.ocpp]\ncharge_point_id = "x"\nhost = "127.0.0.1"\n'
    c = tmp_path / "c.toml"
    c.write_text(base + f"port = {busy.getsockname()[1]}\n")
    assert cli.main(["run", "-c", str(c)]) == 2
    assert "cannot listen" in capsys.readouterr().err
    c.write_text(base + 'password_env = "NOT_SET_ANYWHERE"\n')
    assert cli.main(["run", "-c", str(c)]) == 2
    assert "NOT_SET_ANYWHERE" in capsys.readouterr().err
    busy.close()


def test_stale_status_can_call_for_help(conf, tmp_path, monkeypatch):
    from offpeakev import http

    sent = []

    async def post(url, text, *_, **__):
        sent.append(text)

    monkeypatch.setattr(http, "post_text", post)
    with open(conf, "a") as f:
        f.write('[notify]\nntfy_url = "https://example.invalid/t"\n')
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "status.json").write_text('{"updated": "2026-01-01T00:00:00+00:00"}')
    assert cli.main(["status", "-c", conf, "--check", "--notify"]) == 2
    assert cli.main(["status", "-c", conf, "--check", "--notify"]) == 2
    assert len(sent) == 1 and "not running" in sent[0]
