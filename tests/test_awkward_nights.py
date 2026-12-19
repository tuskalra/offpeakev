"""Nights on which cars, chargers, sensors and people misbehave. Each one once left a car uncharged or a person unwarned."""

import asyncio
import json
import os
from datetime import timedelta

import pytest

from offpeakev.chargers.base import ChargerError
from offpeakev.model import ChargerState, Status
from offpeakev.prices.base import PriceError

from .conftest import at, hourly
from .test_controller import NIGHT, Rig


def relabel(rig, fn):
    """Change what the charger reports, not what it does."""
    real = rig.sim.state

    async def state():
        return fn(await real())

    rig.sim.state = state


def status_codes(rig):
    return {w["code"] for w in json.loads(rig.store.status_path.read_text())["warnings"]}


def sleepy(rig, wakes_after):
    """A car that takes nothing after a pause until it has been resumed `wakes_after` times."""
    real_start, n = rig.sim.start, {"starts": 0}
    rig.asleep = False

    async def stop():
        rig.asleep, rig.sim.paused = True, True
        rig.sim.commands.append((rig.clock.now(), "stop"))

    async def start():
        n["starts"] += 1
        if n["starts"] >= wakes_after:
            rig.asleep = False
            await real_start()
        else:
            rig.sim.commands.append((rig.clock.now(), "start"))
            n["on"] = True

    rig.sim.stop, rig.sim.start = stop, start
    relabel(
        rig,
        lambda s: (
            ChargerState(Status.SUSPENDED_BY_CAR, s.at, 0.0, s.session_kwh)
            if rig.asleep and rig.sim.commands[-1][1] == "start"
            else s
        ),
    )


def test_car_that_sleeps_through_the_start_is_woken_once_more(tmp_path):
    rig = Rig(tmp_path)
    sleepy(rig, wakes_after=2)
    rig.run(13)
    assert rig.sim.total_kwh == pytest.approx(14, abs=0.2)
    assert "CAR_NOT_DRAWING" not in rig.seen


def test_car_that_never_wakes_is_a_warning_that_stays(tmp_path):
    rig = Rig(tmp_path)
    sleepy(rig, wakes_after=10**6)
    rig.run(12)
    assert rig.seen["CAR_NOT_DRAWING"].severity == "warning"
    assert "CAR_NOT_DRAWING" in status_codes(rig)
    rig.run(2)
    assert "DEADLINE_MISSED" in rig.seen
    assert len([c for _, c in rig.sim.commands if c == "start"]) == 2  # one retry, not a loop


@pytest.mark.parametrize("reboot", [False, True])
def test_our_own_pause_reported_as_finished_still_resumes(tmp_path, reboot):
    rig = Rig(tmp_path)
    relabel(
        rig,
        lambda s: (
            ChargerState(Status.SUSPENDED_BY_CAR, s.at, s.power_kw, s.session_kwh)
            if s.status == Status.SUSPENDED_BY_CHARGER
            else s
        ),
    )
    rig.run(2)
    if reboot:
        rig.boot()
    rig.run(11)
    assert rig.sim.total_kwh == pytest.approx(14, abs=0.2)


def test_full_is_forgotten_if_the_car_was_away_while_we_were_not_looking(tmp_path):
    rig = Rig(tmp_path, sim={"soc": 0.95})
    rig.run(11)
    assert rig.ctl.state.full
    rig.clock.advance(3600 * 12)  # the computer sleeps; the car is driven and plugged in again
    rig.sim.unplug()
    rig.sim.drive(40)
    rig.sim.auto_start = False
    rig.sim.plug_in()
    rig.feed.slots = hourly(rig.clock.now(), NIGHT + [5] * 10)
    before = rig.sim.total_kwh
    rig.run(14)
    assert rig.sim.total_kwh - before == pytest.approx(14, abs=0.3)


def test_trip_added_while_the_car_is_at_its_own_limit_is_warned_about(tmp_path):
    rig = Rig(tmp_path, sim={"soc": 0.5, "limit_soc": 0.5}, schedule={"enabled": False})
    rig.run(1)
    rig2 = Rig(
        tmp_path,
        sim={"soc": 0.5, "limit_soc": 0.5},
        schedule={"enabled": False},
        trip=[{"ready_by": "2026-12-20T07:00", "energy_kwh": 25, "label": "Trip"}],
    )
    rig2.run(5)
    assert "CAR_STOPPED_EARLY" in status_codes(rig2)
    assert rig2.seen["CAR_STOPPED_EARLY"].severity == "warning"
    rig2.run(9)
    assert "DEADLINE_MISSED" in rig2.seen


@pytest.mark.parametrize("every", [5, 15, 60])
def test_slow_energy_meter(tmp_path, every):
    rig = Rig(tmp_path, schedule={"ready_by": "07:00", "energy_kwh": 28}, sim={"soc": 0.1})
    shown = {"t": None, "kwh": 0.0}

    def slow(s):
        if shown["t"] is None or s.at - shown["t"] >= timedelta(minutes=every):
            shown.update(t=s.at, kwh=s.session_kwh)
        return ChargerState(s.status, s.at, None, shown["kwh"])

    relabel(rig, slow)
    rig.run(13)
    assert "METER_IMPLAUSIBLE" not in rig.seen and "CAR_STOPPED_EARLY" not in rig.seen
    # it may buy up to one meter step too much, never too little
    assert 27.8 <= rig.sim.total_kwh <= 28 + 7 * every / 60 + 0.5


def test_energy_during_an_outage_counts_once_it_is_back(tmp_path):
    rig = Rig(tmp_path, prices=[1] * 14)
    rig.run(0.5)
    rig.sim.fail_next(60)
    rig.run(1.2)
    assert "METER_IMPLAUSIBLE" not in rig.seen
    assert rig.ctl.state.total_kwh == pytest.approx(rig.sim.total_kwh, abs=0.2)


def test_meter_that_drops_out_every_other_minute_does_not_count_twice(tmp_path):
    rig = Rig(tmp_path)
    n = {"i": 0}

    def flaky(s):
        n["i"] += 1
        return s if n["i"] % 2 else ChargerState(s.status, s.at, s.power_kw, None)

    relabel(rig, flaky)
    rig.run(13)
    assert rig.sim.total_kwh == pytest.approx(14, abs=0.3)


def test_driving_after_a_midday_charge_starts_the_count_again(tmp_path):
    prices = [1, 1] + [6] * 11 + [2, 2, 2] + [6] * 8
    rig = Rig(tmp_path, start=at(2026, 12, 19, 12), prices=prices)
    rig.run(3)
    assert rig.sim.total_kwh == pytest.approx(14, abs=0.2)
    rig.sim.unplug()
    rig.run(1)
    rig.sim.drive(25)
    rig.run(2)
    rig.sim.plug_in()
    rig.run(13)
    assert rig.sim.total_kwh == pytest.approx(28, abs=0.4)


def test_battery_sensor_dropping_out_keeps_the_goal(tmp_path):
    class Car:
        soc = 20.0

        async def battery_percent(self):
            return self.soc

    car = Car()
    rig = Rig(
        tmp_path,
        car=car,
        schedule={"ready_by": "07:00", "energy_kwh": 10, "target_percent": 80},
        car_table={"adapter": "ha_sensor", "battery_kwh": 60, "ha_sensor": {"url": "http://x", "entity": "y"}},
    )
    rig.tick()
    car.soc = None
    rig.run(13)
    assert rig.sim.total_kwh == pytest.approx(36, abs=0.4)
    fresh = Rig(tmp_path / "b", car=car, schedule=rig.cfg.schedule.__dict__, car_table={
        "adapter": "ha_sensor", "battery_kwh": 60, "ha_sensor": {"url": "http://x", "entity": "y"}})  # fmt: skip
    fresh.tick()
    assert fresh.seen["CAR_SOC_UNKNOWN"].severity == "warning"


def test_price_cap_does_not_hide_a_miss_with_another_cause(tmp_path):
    rig = Rig(tmp_path, safety={"price_cap": 50})

    async def ignored():
        return None

    rig.sim.start = ignored
    rig.run(14)
    assert "DEADLINE_MISSED" in rig.seen


def test_a_miss_stays_visible_for_hours(tmp_path):
    rig = Rig(tmp_path, sim={"plugged": False}, trip=[{"ready_by": "2026-12-19T20:00", "energy_kwh": 5}])
    rig.run(6)
    assert "DEADLINE_MISSED" in status_codes(rig)
    rig.run(10)
    assert "DEADLINE_MISSED" not in status_codes(rig)


@pytest.mark.parametrize("word", [Status.CHARGING, Status.SUSPENDED_BY_CAR, Status.SUSPENDED_BY_CHARGER])
def test_stopping_always_takes_back_our_pause(tmp_path, word):
    rig = Rig(tmp_path)
    rig.tick()
    assert rig.sim.paused
    relabel(rig, lambda s: ChargerState(word, s.at, 0.0, s.session_kwh))  # the sensor lags or has its own words
    asyncio.run(rig.ctl.release())
    assert not rig.sim.paused


def test_unplugging_takes_back_our_pause(tmp_path):
    rig = Rig(tmp_path)
    rig.tick()
    real = rig.sim.paused
    rig.sim.plugged = False  # the switch stays off when the cable is pulled
    rig.run(0.1)
    assert real and not rig.sim.paused and rig.sim.commands[-1][1] == "release"


def test_death_between_saving_and_sending_a_pause(tmp_path):
    """The pause reached the charger but the program died before it could note that down."""
    rig = Rig(tmp_path)
    real = rig.sim.stop

    async def stop_then_die():
        await real()
        raise KeyboardInterrupt

    rig.sim.stop = stop_then_die
    with pytest.raises(KeyboardInterrupt):
        rig.tick()
    rig.sim.stop = real
    rig.boot()
    assert rig.ctl.state.pause_owed
    rig.run(13)
    assert rig.sim.total_kwh == pytest.approx(14, abs=0.2)
    rig.boot()


def test_odd_exception_from_an_adapter_is_a_failed_command(tmp_path):
    rig = Rig(tmp_path)

    async def boom():
        raise RuntimeError("Bearer SECRET")

    rig.sim.stop = boom
    rig.run(0.2)
    assert rig.seen["COMMAND_FAILING"].severity == "critical" and "INTERNAL_ERROR" not in rig.seen
    assert "SECRET" not in rig.store.status_path.read_text()


def lapsing(rig, minutes=30):
    """Give the simulated charger a pause that runs out by itself, like OCPP and the Home Assistant timer."""
    rig.sim.pause_lapse = timedelta(minutes=minutes)
    rig.held = None
    real_stop = rig.sim.stop

    async def keep():
        rig.held = rig.clock.now()

    async def stop():
        await real_stop()
        rig.held = rig.clock.now()

    rig.sim.keep_paused, rig.sim.stop = keep, stop

    def step():
        if rig.sim.paused and rig.held and rig.clock.now() - rig.held >= rig.sim.pause_lapse:
            rig.sim._advance()
            rig.sim.paused = False

    return step


def test_lapsed_pause_is_not_mistaken_for_a_person(tmp_path):
    rig = Rig(tmp_path)
    step = lapsing(rig)
    rig.run(1)
    for _ in range(40):  # offpeakev or the Wi-Fi is down
        rig.clock.advance(60)
        step()
    assert not rig.sim.paused  # the safety net did its job
    rig.run(0.2)
    assert rig.sim.paused and "MANUAL_CHARGE" not in rig.seen  # and we are back in control


@pytest.mark.parametrize("state", [Status.UNKNOWN, Status.FAULT])
def test_a_charger_we_cannot_read_is_not_kept_paused(tmp_path, state):
    rig = Rig(tmp_path)
    step = lapsing(rig)
    rig.run(1)
    real = rig.sim.state

    async def odd():
        return ChargerState(state, rig.clock.now())

    rig.sim.state = odd
    rig.run(0.7, hook=lambda _: step())
    assert not rig.sim.paused
    rig.sim.state = real


def test_failed_refresh_of_tomorrow_keeps_the_prices_we_had(tmp_path):
    rig = Rig(tmp_path)
    rig.tick()
    cheap = [a.start for a in rig.tick().plan.allocations]
    rig.feed.slots = rig.feed.slots[:6]  # only until midnight now
    rig.clock.advance(3600)
    r = rig.tick()
    assert [a.start for a in r.plan.allocations] == cheap and not any(a.estimated for a in r.plan.allocations)


def test_start_by_hand_after_waiting_is_respected_and_hold_beats_it(tmp_path):
    rig = Rig(tmp_path, sim={"auto_start": False, "soc": 0.0})
    rig.run(1)
    rig.sim.manual_start()
    rig.run(1)
    assert "MANUAL_CHARGE" in rig.seen and not rig.sim.paused
    rig.store.write_override({"hold_until": (rig.clock.now() + timedelta(hours=1)).isoformat()})
    rig.run(0.1)
    assert rig.sim.paused


def test_ignored_pause_is_retried_all_night(tmp_path):
    rig = Rig(tmp_path, sim={"soc": 0.0})
    tries = []

    async def ignored():
        tries.append(rig.clock.now())

    rig.sim.stop = ignored
    rig.run(3)
    assert len(tries) > 30 and "MANUAL_CHARGE" not in rig.seen


def test_relay_is_spared_on_a_jagged_price_curve(tmp_path):
    rig = Rig(tmp_path, schedule={"ready_by": "07:00", "energy_kwh": 40}, sim={"soc": 0.0})
    rig.feed.slots = hourly(rig.start, [1, 9] * 80, minutes=5)
    rig.run(13)
    times = [t for t, _ in rig.sim.commands]
    assert all(b - a >= timedelta(minutes=10) for a, b in zip(times, times[1:], strict=False))
    assert rig.sim.total_kwh >= 39.8


def test_plug_in_hybrid_on_a_strong_charger_is_measured(tmp_path):
    """11 kW configured, the car takes 3.7 kW, and there is no power sensor."""
    rig = Rig(
        tmp_path,
        charger={"type": "simulated", "power_kw": 11},
        sim={"max_kw": 3.7, "report_power": False},
        prices=[2] + NIGHT[1:],
    )
    rig.run(13)
    assert rig.ctl.state.observed_kw == pytest.approx(3.7, abs=0.3)
    assert rig.sim.total_kwh == pytest.approx(14, abs=0.4)


def test_tapering_car_does_not_switch_back_and_forth(tmp_path):
    rig = Rig(tmp_path, schedule={"ready_by": "07:00", "energy_kwh": 30}, sim={"soc": 0.7})

    def taper(_):
        rig.sim.max_kw = 7.0 if rig.sim.soc < 0.8 else max(0.4, 35 * (1 - rig.sim.soc))

    rig.run(13, hook=taper)
    assert rig.sim.soc > 0.98
    assert len(rig.sim.commands) <= 6


def test_unpublished_then_dead_feed_is_never_silent(tmp_path):
    rig = Rig(tmp_path)

    async def none(_):
        raise PriceError("down")

    rig.feed.fetch = none
    rig.run(1)
    assert "NO_PRICES" in status_codes(rig)


def test_release_that_fails_is_remembered(tmp_path):
    rig = Rig(tmp_path)
    rig.tick()

    async def fail():
        raise ChargerError("gone")

    rig.sim.release = fail
    asyncio.run(rig.ctl.release())
    rig.boot()
    assert rig.ctl.state.pause_owed


@pytest.mark.skipif(os.name == "nt", reason="file modes")
def test_files_are_private(tmp_path):
    from offpeakev import cli

    conf = tmp_path / "c" / "config.toml"
    assert cli.main(["init", "-c", str(conf)]) == 0
    assert conf.stat().st_mode & 0o077 == 0
    rig = Rig(tmp_path / "s")
    rig.tick()
    assert rig.store.path.stat().st_mode & 0o077 == 0
