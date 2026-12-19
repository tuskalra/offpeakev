"""Whole days with the simulated charger, including everything that can go wrong."""

import asyncio
import atexit
import json
from datetime import timedelta

import pytest

from offpeakev import config as cfgmod
from offpeakev.chargers.simulated import SimulatedCharger
from offpeakev.clock import FakeClock
from offpeakev.controller import Controller
from offpeakev.model import ChargerState, Status
from offpeakev.prices.base import PriceError
from offpeakev.state import StateStore

from .conftest import at, hourly

# one event loop for all rounds: a new one for every simulated minute is slow, most of all on Windows
LOOP = asyncio.Runner()
atexit.register(LOOP.close)


class Feed:
    name, attribution = "test", ""

    def __init__(self, slots):
        self.slots, self.down = slots, False

    async def fetch(self, now):
        if self.down:
            raise PriceError("feed down")
        return [s for s in self.slots]


NIGHT = [5, 5, 5, 5, 4, 3, 1, 1, 1, 2, 3, 4, 5, 6]  # from 18:00; cheap 00:00-03:00


class Rig:
    def __init__(self, tmp_path, start=None, prices=NIGHT, sim=None, car=None, **raw):
        self.start = start or at(2026, 12, 19, 18)
        self.clock = FakeClock(self.start)
        raw.setdefault("schedule", {"ready_by": "07:00", "energy_kwh": 14})
        raw.setdefault("charger", {"type": "simulated", "power_kw": 7.0})
        if "car_table" in raw:
            raw["car"] = raw.pop("car_table")
        self.cfg = cfgmod.from_dict(raw)
        self.sim = SimulatedCharger(self.clock, **{"max_kw": 7.0, "soc": 0.2, "battery_kwh": 60, **(sim or {})})
        self.feed = Feed(hourly(self.start, prices))
        self.store = StateStore(tmp_path)
        self.car = car
        self.seen = {}
        self.boot()

    def boot(self):
        self.ctl = Controller(self.cfg, self.sim, self.feed, self.clock, self.store, car=self.car)

    def tick(self):
        r = LOOP.run(self.ctl.tick())
        for w in r.warnings:
            self.seen.setdefault(w.code, w)
        return r

    def run(self, hours, minutes=1, hook=None):
        end = self.clock.now() + timedelta(hours=hours)
        last = None
        while self.clock.now() < end:
            if hook:
                hook(self.clock.now())
            last = self.tick()
            self.clock.advance(60 * minutes)
        return last


def test_night_buys_cheap_hours_and_reaches_goal(tmp_path):
    rig = Rig(tmp_path)
    first = rig.tick()
    assert first.action == "stop"  # the charger started by itself at plug-in, in an expensive hour
    rig.run(13)
    assert rig.sim.total_kwh == pytest.approx(14, abs=0.2)
    starts = [t for t, c in rig.sim.commands if c == "start"]
    assert starts[0] >= at(2026, 12, 20, 0)
    assert not [w for w in rig.seen.values() if w.severity != "info"]


def test_car_full_stops_buying_until_unplugged(tmp_path):
    rig = Rig(tmp_path, sim={"soc": 0.95}, schedule={"ready_by": "07:00", "energy_kwh": 30})
    rig.run(12)
    assert rig.ctl.state.full
    assert rig.sim.soc == pytest.approx(1.0)
    n = len(rig.sim.commands)
    rig.run(1)
    assert len(rig.sim.commands) == n
    rig.sim.unplug()
    rig.run(0.1)
    assert not rig.ctl.state.full


def test_hard_goal_car_limit_is_reported(tmp_path):
    rig = Rig(
        tmp_path,
        sim={"soc": 0.75, "limit_soc": 0.8},
        schedule={"enabled": False},
        trip=[{"ready_by": "2026-12-20T07:00", "energy_kwh": 20, "label": "Trip"}],
    )
    rig.run(12)
    assert rig.seen["CAR_STOPPED_EARLY"].severity == "warning"


def test_price_feed_down_charges_now_with_warning(tmp_path):
    rig = Rig(tmp_path)
    rig.feed.down = True
    rig.run(3)
    assert rig.seen["NO_PRICES"].severity == "critical"
    assert rig.sim.total_kwh == pytest.approx(14, abs=0.2)


def test_price_feed_down_wait_is_opt_in(tmp_path):
    rig = Rig(tmp_path, safety={"on_no_prices": "wait"})
    rig.feed.down = True
    rig.run(3)
    assert rig.sim.total_kwh < 0.1 and "NO_PRICES" in rig.seen


def test_feed_outage_after_fetch_keeps_known_prices(tmp_path):
    rig = Rig(tmp_path)
    rig.tick()
    rig.feed.down = True
    rig.run(13)
    assert rig.sim.total_kwh == pytest.approx(14, abs=0.2)
    assert "NO_PRICES" not in rig.seen and "PRICES_STALE" in rig.seen


def test_unpublished_prices_wait_for_the_night_then_recover(tmp_path):
    """Prices known only until midnight; they never arrive. Must still be charged by 07:00, with a warning."""
    rig = Rig(tmp_path, prices=[5] * 6)
    rig.feed.slots = hourly(at(2026, 12, 19, 0), [1] * 7 + [5] * 17)
    r = rig.tick()
    assert not r.want_on and all(a.estimated for a in r.plan.allocations)
    rig.run(13)
    assert rig.sim.total_kwh == pytest.approx(14, abs=0.2)
    assert "NO_PRICES" in rig.seen


def test_charger_unreachable_sends_nothing_warns_then_recovers(tmp_path):
    rig = Rig(tmp_path)
    rig.tick()
    n = len(rig.sim.commands)
    rig.sim.fail_next(60)
    rig.run(0.9)
    assert len(rig.sim.commands) == n and rig.seen["CHARGER_UNREACHABLE"].severity == "critical"
    rig.run(12)
    assert rig.sim.total_kwh == pytest.approx(14, abs=0.2)


def test_single_lost_read_is_not_news(tmp_path):
    rig = Rig(tmp_path)
    rig.tick()
    rig.sim.fail_next(1)
    rig.run(1)
    assert "CHARGER_UNREACHABLE" not in rig.seen


def test_hard_deadline_with_dead_charger_is_critical(tmp_path):
    rig = Rig(tmp_path, schedule={"ready_by": "07:00", "energy_kwh": 14, "must_reach": True})
    rig.tick()
    rig.sim.fail_next(10**6)
    rig.run(14)
    assert rig.seen["DEADLINE_AT_RISK"].severity == "critical"
    assert rig.seen["DEADLINE_MISSED"].severity == "critical"


def test_unknown_state_sends_nothing(tmp_path):
    rig = Rig(tmp_path)

    async def weird():
        return ChargerState(Status.UNKNOWN, rig.clock.now(), detail="status 'foo'")

    rig.sim.state = weird
    rig.run(1)
    assert rig.sim.commands == [] and "foo" in rig.seen["CHARGER_STATE_UNKNOWN"].message


def test_command_failures_warn_and_retry(tmp_path):
    rig = Rig(tmp_path)
    rig.sim.fail_commands(5)
    rig.run(0.2)
    assert "COMMAND_FAILING" in rig.seen
    assert rig.sim.paused  # the sixth attempt worked


def test_manual_charge_is_respected_then_bounded(tmp_path):
    rig = Rig(tmp_path, safety={"manual_max_hours": 2}, sim={"soc": 0.0})
    rig.run(0.5)
    n = len(rig.sim.commands)
    rig.sim.manual_start()
    rig.run(1.5)
    assert len(rig.sim.commands) == n and "MANUAL_CHARGE" in rig.seen
    rig.run(0.7)
    assert len(rig.sim.commands) == n + 1 and rig.sim.commands[-1][1] == "stop"


def test_charger_that_ignores_start_is_reported(tmp_path):
    rig = Rig(tmp_path)

    async def ignored():
        return None

    rig.tick()
    rig.sim.start = ignored
    rig.run(13)
    assert rig.seen["START_NO_EFFECT"].severity == "critical"


def test_charger_that_ignores_pause_is_reported(tmp_path):
    rig = Rig(tmp_path)

    async def ignored():
        return None

    rig.sim.stop = ignored
    rig.run(0.5)
    assert "PAUSE_NO_EFFECT" in rig.seen


def test_slow_charger_gets_one_stop_not_one_every_minute(tmp_path):
    """Seen on a real charger behind a cloud (Zaptec, 19 Dec 2026): it needed minutes, and every minute brought another stop."""
    rig, sent = Rig(tmp_path), []
    really_stop = rig.sim.stop

    async def slow():
        sent.append(rig.clock.now())

    rig.sim.stop = slow
    rig.run(2 / 60)
    assert len(sent) == 1
    asyncio.run(really_stop())  # now it reacts
    rig.run(1)
    assert len(sent) == 1
    assert not rig.seen


def test_restart_in_the_middle_keeps_the_count(tmp_path):
    rig = Rig(tmp_path)
    rig.run(7.5)  # 01:30, part delivered
    part = rig.sim.total_kwh
    assert 1 < part < 14
    rig.boot()
    rig.run(5.5)
    assert rig.sim.total_kwh == pytest.approx(14, abs=0.3)


@pytest.mark.parametrize(
    "junk", ["{not json", "[]", '{"nope": 1}', '{"last_tick": "yesterday"}', '{"last_tick": "2026-12-19T10:00"}']
)
def test_corrupt_state_recovers(tmp_path, junk):
    (tmp_path / "state.json").write_text(junk)
    rig = Rig(tmp_path)
    rig.run(13)
    assert "STATE_RESET" in rig.seen and "INTERNAL_ERROR" not in rig.seen
    assert rig.sim.total_kwh == pytest.approx(14, abs=0.2)


@pytest.mark.parametrize(
    "junk", ["{", "[]", '{"boost_until": "soon"}', '{"hold_until": "2099-01-01T00:00"}', '{"hold_until": 5}']
)
def test_broken_override_file_is_ignored(tmp_path, junk):
    (tmp_path / "override.json").write_text(junk)
    rig = Rig(tmp_path)
    rig.run(13)
    assert rig.sim.total_kwh == pytest.approx(14, abs=0.2) and "INTERNAL_ERROR" not in rig.seen


def test_boost_and_hold(tmp_path):
    rig = Rig(tmp_path)
    rig.store.write_override({"boost_until": (rig.start + timedelta(hours=1)).isoformat()})
    rig.run(1)
    assert rig.sim.total_kwh == pytest.approx(7, abs=0.2)
    rig.store.write_override({"hold_until": (rig.start + timedelta(hours=20)).isoformat()})
    rig.run(12)
    assert rig.sim.total_kwh == pytest.approx(7, abs=0.3) and "HOLD_ACTIVE" in rig.seen


def test_lifetime_meter_does_not_fake_a_met_goal(tmp_path):
    rig = Rig(tmp_path)
    real = rig.sim.state

    async def lifetime():
        s = await real()
        return ChargerState(s.status, s.at, s.power_kw, 4321.0 + rig.sim.total_kwh)

    rig.sim.state = lifetime
    rig.run(13)
    assert rig.sim.total_kwh == pytest.approx(14, abs=0.6)


def test_meter_jump_is_ignored_with_warning(tmp_path):
    rig = Rig(tmp_path)
    rig.tick()
    rig.clock.advance(60)
    rig.sim.session_kwh += 500
    rig.tick()
    assert "METER_IMPLAUSIBLE" in rig.seen and rig.ctl.state.total_kwh < 1


@pytest.mark.parametrize("kwh,power", [(True, False), (False, True), (False, False)])
def test_works_with_whatever_the_charger_reports(tmp_path, kwh, power):
    rig = Rig(tmp_path, sim={"report_session_kwh": kwh, "report_power": power})
    rig.run(13)
    assert rig.sim.total_kwh == pytest.approx(14, abs=1.7)


def test_stall_while_charging_counts_as_full_and_clears_if_it_resumes(tmp_path):
    rig = Rig(tmp_path, prices=[1] * 14)
    total = {"k": 0.0, "p": 0.0}

    async def st():
        return ChargerState(Status.CHARGING, rig.clock.now(), total["p"], total["k"])

    rig.sim.state = st
    rig.run(0.5)
    assert rig.ctl.state.full
    total["p"] = 7.0

    def flow(_):
        total["k"] += 7 / 60

    rig.run(0.2, hook=flow)
    assert not rig.ctl.state.full


def test_ready_charger_waits_for_us(tmp_path):
    rig = Rig(tmp_path, sim={"auto_start": False})
    rig.run(13)
    assert rig.sim.total_kwh == pytest.approx(14, abs=0.2)


def test_plug_in_warning_only_for_hard_goals(tmp_path):
    rig = Rig(tmp_path, sim={"plugged": False})
    rig.run(13)
    assert not [w for w in rig.seen.values() if w.severity != "info"]
    rig2 = Rig(tmp_path / "b", sim={"plugged": False}, trip=[{"ready_by": "2026-12-20T06:00", "energy_kwh": 20}])
    rig2.run(13)
    assert "PLUG_IN_NEEDED" in rig2.seen and "DEADLINE_MISSED" in rig2.seen


def test_old_trips_are_silent(tmp_path):
    rig = Rig(tmp_path, trip=[{"ready_by": "2026-11-01T06:00", "energy_kwh": 20}])
    rig.run(1)
    assert "DEADLINE_MISSED" not in rig.seen


def test_far_trip_is_upcoming_not_at_risk(tmp_path):
    rig = Rig(tmp_path, trip=[{"ready_by": "2026-12-24T06:00", "energy_kwh": 50, "label": "Xmas"}])
    r = rig.tick()
    assert "DEADLINE_AT_RISK" not in rig.seen
    assert len(r.goals) == 1
    assert json.loads(rig.store.status_path.read_text())["upcoming"][0]["label"] == "Xmas"


def test_price_cap(tmp_path):
    rig = Rig(tmp_path, safety={"price_cap": 0.5})
    rig.run(14)
    assert rig.sim.total_kwh < 0.2
    assert not [w for w in rig.seen.values() if w.severity != "info"]  # their own cap, their own choice
    hard = Rig(
        tmp_path / "b", safety={"price_cap": 0.5}, schedule={"ready_by": "07:00", "energy_kwh": 14, "must_reach": True}
    )
    hard.run(13)
    assert hard.sim.total_kwh == pytest.approx(14, abs=0.2) and "CAP_EXCEEDED_FOR_DEADLINE" in hard.seen


def test_calendar_trip_and_outage(tmp_path):
    ics = tmp_path / "c.ics"
    ics.write_text(
        "BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:1\nSUMMARY:Grandma\nDESCRIPTION:offpeakev: 28 kWh\n"
        "DTSTART;TZID=Europe/Stockholm:20261220T073000\nEND:VEVENT\nEND:VCALENDAR\n"
    )
    rig = Rig(tmp_path / "s", calendar={"source": str(ics)}, schedule={"enabled": False})
    r = rig.tick()
    assert r.goals[0]["label"] == "Grandma"
    ics.unlink()  # calendar disappears and the program restarts: the trip must survive
    rig.boot()
    rig.run(13)
    assert "CALENDAR_UNAVAILABLE" in rig.seen
    assert rig.sim.total_kwh == pytest.approx(28, abs=0.3)


def test_deleted_calendar_event_is_forgotten(tmp_path):
    ics = tmp_path / "c.ics"
    body = "BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:1\nSUMMARY:offpeakev: 28 kWh\nDTSTART:20261220T063000Z\nEND:VEVENT\nEND:VCALENDAR\n"
    ics.write_text(body)
    rig = Rig(tmp_path / "s", calendar={"source": str(ics)}, schedule={"enabled": False})
    assert rig.tick().goals
    ics.write_text("BEGIN:VCALENDAR\nEND:VCALENDAR\n")
    rig.clock.advance(3600)
    assert not rig.tick().goals


class Soc:
    sim = None

    async def battery_percent(self):
        return self.sim.soc * 100


def test_percent_goal_with_car_sensor(tmp_path):
    car = Soc()
    rig = Rig(
        tmp_path,
        car=car,
        sim={"soc": 0.5},
        schedule={"ready_by": "07:00", "energy_kwh": 5, "target_percent": 80},
        car_table={"adapter": "ha_sensor", "battery_kwh": 60, "ha_sensor": {"url": "http://x", "entity": "y"}},
    )
    car.sim = rig.sim
    rig.run(13)
    assert rig.sim.soc == pytest.approx(0.8, abs=0.01)


def test_dst_nights_reach_the_goal(tmp_path):
    for i, (y, m, d) in enumerate([(2027, 3, 27), (2027, 10, 30)]):
        rig = Rig(tmp_path / str(i), start=at(y, m, d, 18), prices=NIGHT + [6, 6])
        rig.run(12 if m == 3 else 14)
        assert rig.sim.total_kwh == pytest.approx(14, abs=0.2)
        assert not [w for w in rig.seen.values() if w.severity != "info"]


def test_release_on_exit(tmp_path):
    rig = Rig(tmp_path)
    rig.tick()
    assert rig.sim.paused
    asyncio.run(rig.ctl.release())
    assert not rig.sim.paused


def test_week_of_daily_use(tmp_path):
    """Seven days: driven every day, plugged in every evening. Every morning the daily goal is met."""
    start = at(2026, 12, 14, 18)
    rig = Rig(tmp_path, start=start, prices=(NIGHT + [5] * 10) * 8, sim={"soc": 0.6})
    for _ in range(7):
        before = rig.sim.total_kwh
        rig.run(13.5)
        assert rig.sim.total_kwh - before == pytest.approx(14, abs=0.3)
        rig.sim.unplug()
        rig.run(0.5)
        rig.sim.drive(14)
        rig.run(10)
        rig.sim.plug_in()
    assert not [w for w in rig.seen.values() if w.severity != "info"], rig.seen
