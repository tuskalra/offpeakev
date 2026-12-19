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
        f'state_dir = "{tmp_path / "state"}"\n[prices]\nprovider = "static"\nsynthetic = true\n[schedule]\nenergy_kwh = 10\n'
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
    assert "Delivered 40.0 kWh" in capsys.readouterr().out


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
