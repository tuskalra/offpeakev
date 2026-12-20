"""Faults a review of version 0.2.0 found. Each test was seen to fail before the fix."""

import asyncio
import logging
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace as NS

import pytest

from offpeakev import cli, http
from offpeakev.calendar import Trip, parse_ics
from offpeakev.chargers.base import ChargerError
from offpeakev.chargers.homeassistant import HomeAssistantCharger
from offpeakev.clock import FakeClock
from offpeakev.config import CalendarCfg, ConfigError, from_dict
from offpeakev.ha_app import AUTOMATION, make_automation
from offpeakev.model import Status

from .conftest import TZ, at
from .test_controller import Rig
from .test_edge_cases import HA, trip

BATTERY = {"adapter": "ha_sensor", "battery_kwh": 60}


class ParkedCar:
    """Reports its battery when it is driven, not while it stands still."""

    def __init__(self, percent, read_at):
        self.percent, self.read_at = percent, read_at

    async def battery_percent(self):
        return self.percent


def parked_rig(tmp_path, car, **raw):
    raw.setdefault("schedule", {"enabled": False})
    rig = Rig(
        tmp_path, prices=[5] * 6 + [1] * 12, sim={"soc": 0.3, "plugged": False}, car=car, car_table=BATTERY, **raw
    )
    rig.tick()
    rig.clock.advance(300)
    rig.sim.plug_in()
    return rig


def percent_trip(rig, percent):
    async def keep(_now):
        rig.ctl.trips = [Trip("cal-1", at(2026, 12, 20, 8), None, percent, "Airport")]

    rig.ctl._refresh_calendar = keep


@pytest.mark.parametrize("percent, expected", [(30, 30), (85, 42), (None, 42)])
def test_a_percent_trip_is_charged_when_the_parked_car_says_nothing_new(tmp_path, percent, expected):
    car = ParkedCar(percent, at(2026, 12, 19, 18) - timedelta(minutes=2))
    rig = parked_rig(tmp_path, car)
    percent_trip(rig, 80)
    rig.run(14.5)
    assert rig.sim.total_kwh >= expected * 0.98
    assert "CAR_SOC_UNKNOWN" in rig.seen and "CALENDAR_PERCENT_NEEDS_CAR" not in rig.seen


def test_a_new_battery_reading_replaces_the_old_one(tmp_path):
    car = ParkedCar(None, None)
    rig = parked_rig(tmp_path, car)
    percent_trip(rig, 50)

    def awake(now):
        if rig.sim.total_kwh > 1:  # it starts to report once it charges
            car.percent, car.read_at = rig.sim.soc * 100, now

    rig.run(14.5, hook=awake)
    assert rig.sim.soc == pytest.approx(0.5, abs=0.02)


def test_a_daily_percent_uses_the_last_reading_too(tmp_path):
    car = ParkedCar(30, at(2026, 12, 19, 18) - timedelta(minutes=2))
    schedule = {"ready_by": "07:00", "target_percent": 80, "energy_kwh": 5}
    rig = parked_rig(tmp_path, car, schedule=schedule)
    rig.run(13)
    assert rig.sim.total_kwh >= 29.5


def test_a_frozen_power_sensor_does_not_hide_a_car_that_stopped(tmp_path):
    rig = Rig(tmp_path, prices=[1] * 24, sim={"soc": 0.5, "limit_soc": 0.6}, **trip(20, "2026-12-20T07:00"))
    real = rig.sim.state

    async def state():
        s = await real()
        return replace(s, status=Status.CHARGING, power_kw=7.0, stale=s.power_kw == 0)

    rig.sim.state = state
    rig.run(6)
    assert "CAR_STOPPED_EARLY" in rig.seen


def test_the_slow_end_of_one_charge_does_not_plan_the_next(tmp_path):
    rig = Rig(tmp_path, prices=[1] * 60, charger={"power_kw": 11}, sim={"max_kw": 11}, **trip(40, "2026-12-20T07:00"))
    rig.run(1)
    rig.sim.max_kw = 1.5
    rig.run(0.6)
    assert rig.ctl.state.observed_kw < 2
    assert rig.ctl.state.best_kw == pytest.approx(11)
    rig.sim.unplug()
    rig.run(0.1)
    rig.sim.max_kw = 11
    rig.sim.plug_in()
    rig.tick()
    assert rig.ctl.state.observed_kw == pytest.approx(11)


def test_late_meter_readings_are_kept(tmp_path):
    rig = Rig(tmp_path, prices=[1] * 5, charger={"power_kw": 11}, sim={"max_kw": 11}, **trip(20, "2026-12-19T22:00"))
    real = rig.sim.state

    async def state():
        s = await real()
        minute = round((rig.clock.now() - rig.start).total_seconds() / 60)
        shown = 0.0 if minute < 15 else 0.1 if minute == 15 else s.session_kwh
        return replace(s, session_kwh=shown)

    rig.sim.state = state
    rig.run(0.5)
    assert "METER_IMPLAUSIBLE" not in rig.seen
    assert rig.ctl.state.total_kwh == pytest.approx(rig.sim.total_kwh, abs=0.5)


def test_check_reads_every_entity_while_no_car_is_there():
    box = HomeAssistantCharger(
        FakeClock(at(2026, 12, 19, 18)),
        **HA,
        power_entity="sensor.typo",
        energy_entity="sensor.sleeping",
        watchdog_automation="automation.w",
    )
    states = {"switch.c": "on", "timer.t": "idle", "sensor.sleeping": "unavailable", "automation.w": "off"}

    async def read(name):
        if name not in states:
            raise ChargerError(f"cannot read {name}: HTTP 404")
        return {"state": states[name]}

    box._read = read
    problems = asyncio.run(box.check())
    assert len(problems) == 2 and "sensor.typo" in problems[0] and "automation.w" in problems[1]


def ics(*lines):
    body = "\r\n".join(lines)
    return f"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:1\r\n{body}\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"


def test_a_colon_in_a_quoted_time_zone_name():
    text = ics('DTSTART;TZID="(UTC+01:00) Amsterdam, Berlin; Rome":20261224T070000', "SUMMARY:Trip offpeakev: 40 kWh")
    trips, warns = parse_ics(text, CalendarCfg(), TZ)
    assert [t.start for t in trips] == [at(2026, 12, 24, 7)]
    assert [w.code for w in warns] == ["CALENDAR_TZ_UNKNOWN"]


@pytest.mark.parametrize(
    "lines, warned",
    [
        (["DTSTART:20200101T070000Z", "SUMMARY:offpeakev: full"], False),
        (["DTSTART:20301224T070000Z", "SUMMARY:offpeakev: full"], True),
        (["DTSTART;TZID=Nowhere:20200101T070000", "SUMMARY:offpeakev: 9 kWh"], False),
        (["DTSTART:20200101T070000Z", "RRULE:FREQ=WEEKLY", "SUMMARY:offpeakev: 9 kWh"], True),
        (["DTSTART:20200101T070000Z", "RRULE:FREQ=WEEKLY;UNTIL=20210101T000000Z", "SUMMARY:offpeakev: 9 kWh"], False),
        (["SUMMARY:offpeakev: 9 kWh"], True),
    ],
)
def test_old_events_do_not_warn(lines, warned):
    _, warns = parse_ics(ics(*lines), CalendarCfg(), TZ, at(2026, 12, 19, 18))
    assert bool(warns) is warned


def test_a_missed_deadline_is_told_when_the_driver_leaves_at_that_moment(tmp_path):
    rig = Rig(tmp_path, prices=[1] * 5, **trip(30, "2026-12-19T20:00"))
    rig.run(119 / 60)
    assert "DEADLINE_MISSED" not in rig.seen
    rig.clock.advance(75)
    rig.sim.unplug()
    rig.tick()
    w = rig.seen["DEADLINE_MISSED"]
    assert "16" in w.message or "15.9" in w.message, w.message


def test_ocpp_counts_on_after_our_own_restart(tmp_path):
    ocpp = pytest.importorskip("offpeakev.chargers.ocpp")
    clock = FakeClock(at(2026, 12, 19, 18))

    def wh(v):
        return [{"sampled_value": [{"value": str(v), "unit": "Wh"}]}]

    async def go():
        one = ocpp.OcppCharger(clock, "box")
        one._session = NS()
        one.seen_status(1, "Charging", "NoError")
        tx = one.begin_transaction(1, 100_000)
        one.seen_meter(1, wh(115_000), tx)
        assert (await one.state()).session_kwh == pytest.approx(15)
        out = []
        for number in (tx, tx + 1):
            two = ocpp.OcppCharger(clock, "box")
            two.session_mark = one.session_mark
            two._session = NS()
            two.seen_status(1, "Charging", "NoError")
            two.seen_meter(1, wh(116_000), number)
            out.append((await two.state()).session_kwh)
        return out

    assert asyncio.run(go()) == [pytest.approx(16), 0]


def test_the_session_mark_survives_a_restart(tmp_path):
    rig = Rig(tmp_path)
    rig.sim.session_mark = [7, 100.0]
    rig.tick()
    rig.sim.session_mark = None
    rig.boot()
    assert rig.sim.session_mark == [7, 100.0]


def test_ocpp_takes_the_time_of_the_reading_it_keeps():
    ocpp = pytest.importorskip("offpeakev.chargers.ocpp")

    async def go():
        clock = FakeClock(at(2026, 12, 19, 18))
        box = ocpp.OcppCharger(clock, "box")
        box._session = NS(call=lambda *a, **k: asyncio.sleep(0))
        box.seen_status(1, "Charging", "NoError")
        sample = [{"value": "7000", "measurand": "Power.Active.Import", "unit": "W"}]
        ages = [timedelta(minutes=m) for m in (9, 5, 0)]
        box.seen_meter(1, [{"timestamp": (clock.now() - a).isoformat(), "sampled_value": sample} for a in ages], 7)
        return (await box.state()).stale

    assert asyncio.run(go()) is False


def test_plan_knows_that_a_pause_runs_out():
    inner = NS(name="x", pause_lapse=timedelta(minutes=30), session_meter=True)
    dry = cli._Dry(inner)
    assert dry.pause_lapse == timedelta(minutes=30) and dry.session_meter
    assert not hasattr(cli._Dry(NS(name="x")), "pause_lapse")


def test_the_simulated_table_needs_no_type():
    assert from_dict({"charger": {"simulated": {"soc": 0.5}}}).charger.options == {"soc": 0.5}
    with pytest.raises(ConfigError, match="simulated"):
        from_dict({"charger": {"type": "simulated", "simulated": True}})


def test_a_removed_old_charger_does_not_stop_the_app(caplog):
    def auto(domain, entity):
        return {"alias": "w", "actions": [{"action": f"{domain}.turn_on", "target": {"entity_id": entity}}]}

    posts = []

    class HomeAssistant:
        async def get(self, path):
            if path.startswith("config/"):
                return auto("switch", "switch.old")
            if path == "states":
                return [{"entity_id": "automation.w", "state": "on", "attributes": {"id": AUTOMATION}}]
            return {"state": "active"}

        async def post(self, path, data):
            posts.append(path)
            if path.startswith("services/"):
                raise http.HttpError("HTTP 400")

    with caplog.at_level(logging.WARNING):
        assert (
            asyncio.run(make_automation(HomeAssistant(), auto("switch", "switch.new"), "timer.t", 0)) == "automation.w"
        )
    assert len(posts) == 2 and "switch.old" in caplog.text
