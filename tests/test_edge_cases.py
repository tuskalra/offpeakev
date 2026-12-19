"""What an independent review found after everything else was green. Where a test describes a fault,
it was seen to fail before the fix."""

import asyncio
import json
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pytest

from offpeakev import cli, http
from offpeakev import config as cfgmod
from offpeakev.build import build_charger
from offpeakev.calendar import Trip, parse_ics
from offpeakev.cars.ha_sensor import HaSensorCar
from offpeakev.chargers.base import ChargerError
from offpeakev.chargers.homeassistant import HomeAssistantCharger
from offpeakev.chargers.simulated import SimulatedCharger
from offpeakev.clock import FakeClock
from offpeakev.config import ConfigError, from_dict
from offpeakev.controller import _dedupe
from offpeakev.dashboard import History
from offpeakev.model import ChargerState, Goal, Status, Warn
from offpeakev.prices.base import PriceError, tidy
from offpeakev.scheduler import plan

from .conftest import TZ, at, hourly
from .test_controller import LOOP, Rig

FLAT = [1] * 60
HA = {"url": "http://localhost", "status_entity": "sensor.s", "control_entity": "switch.c", "watchdog_timer": "timer.t"}


def trip(kwh=2, ready="2026-12-19T20:00"):
    return {"schedule": {"enabled": False}, "trip": [{"ready_by": ready, "energy_kwh": kwh}]}


def left(result):
    return [g["remaining_kwh"] for g in result.goals]


def until(rig, when):
    rig.run((when - rig.clock.now()).total_seconds() / 3600)
    return rig.tick()


class PretendHA:
    """A Home Assistant with a charger, whose calls can be accepted without doing anything."""

    def __init__(self, clock, **options):
        self.real = SimulatedCharger(clock, max_kw=7, soc=0.2)
        self.box = HomeAssistantCharger(clock, **HA, energy_entity="sensor.e", **options)
        self.box._read, self.box._call = self.read, self.call
        self.clock, self.timer, self.ends, self.calls, self.ignores = clock, "idle", None, [], set()

    async def read(self, name):
        s = await self.real.state()
        word = {Status.CHARGING: "charging", Status.UNPLUGGED: "unplugged"}.get(s.status, "paused")
        state = {"sensor.s": word, "sensor.e": str(s.session_kwh), "timer.t": self.timer}[name]
        return {"state": state, "attributes": {"finishes_at": self.ends}}

    async def call(self, domain, service, payload):
        self.calls.append(service)
        if service in self.ignores:
            return
        if domain == "timer":
            assert service == "start"  # it is never cancelled
            self.timer, self.ends = "active", str(self.clock.now() + timedelta(minutes=30))
        else:
            await (self.real.stop() if service == "turn_off" else self.real.start())


# ---- energy that is not in this car ------------------------------------------------------------------------------------
def test_another_charger_starts_from_zero(tmp_path):
    rig = Rig(tmp_path, prices=FLAT, **trip())
    rig.run(0.4)
    assert rig.ctl.state.total_kwh > 1.9
    ha = PretendHA(rig.clock)
    rig.cfg.charger.type, rig.cfg.charger.options = "homeassistant", dict(HA)
    rig.sim = ha.box
    rig.boot()
    assert left(rig.tick()) == [2.0]
    until(rig, at(2026, 12, 19, 20))
    assert ha.real.total_kwh == pytest.approx(2, abs=0.2)


def test_a_pause_left_on_the_old_charger_is_reported(tmp_path):
    rig = Rig(tmp_path, schedule={"ready_by": "07:00", "energy_kwh": 5})
    rig.tick()
    assert rig.ctl.state.pause_owed
    rig.cfg.charger.options = {"url": "http://other"}
    rig.boot()
    assert rig.tick() and "CHARGER_CHANGED" in rig.seen


@pytest.mark.parametrize("minutes, seen", [(2, True), (8, False), (40, False)])
def test_a_short_drive_or_a_missed_unplug_starts_the_count_again(tmp_path, minutes, seen):
    rig = Rig(tmp_path, prices=FLAT, **trip())
    rig.run(0.4)
    rig.sim.unplug()
    rig.sim.drive(2)
    rig.run(minutes / 60) if seen else rig.clock.advance(minutes * 60)
    rig.sim.plug_in()
    if not seen:
        rig.boot()
    assert left(rig.tick()) == [2.0]
    until(rig, at(2026, 12, 19, 20))
    assert rig.sim.session_kwh == pytest.approx(2, abs=0.1)


@pytest.mark.parametrize("restart", [True, False])
def test_no_energy_is_counted_for_the_time_before_the_plug(tmp_path, restart):
    rig = Rig(tmp_path, prices=FLAT, sim={"plugged": False, "report_session_kwh": False}, **trip(1.5))
    rig.tick()
    rig.clock.advance(900)
    rig.sim.plug_in()
    if restart:
        rig.boot()
    assert left(rig.tick()) == [1.5]
    until(rig, at(2026, 12, 19, 20))
    assert rig.sim.total_kwh == pytest.approx(1.5, abs=0.2)


def test_a_meter_that_answers_late_is_not_counted_twice(tmp_path):
    rig = Rig(tmp_path, prices=FLAT, sim={"report_session_kwh": False}, **trip(3.5))
    rig.run(0.25)
    rig.sim.report_session_kwh = True
    rig.tick()
    assert rig.ctl.state.total_kwh == pytest.approx(rig.sim.total_kwh, abs=0.01)


def test_a_lifetime_meter_that_answers_late_is_not_energy(tmp_path):
    rig = Rig(tmp_path, sim={"report_session_kwh": False}, **trip())
    rig.feed.slots = hourly(rig.start, [9, 1, 1])
    real, offset = rig.sim.state, 4.0

    async def state():
        s = await real()
        late = rig.clock.now() >= rig.start + timedelta(minutes=30)
        return ChargerState(s.status, s.at, s.power_kw, offset + rig.sim.total_kwh if late else None)

    rig.sim.state = state
    until(rig, at(2026, 12, 19, 20))
    assert rig.sim.total_kwh == pytest.approx(2, abs=0.2)


def test_a_replug_nobody_saw_and_a_meter_that_comes_back(tmp_path):
    rig = Rig(tmp_path, prices=FLAT, **trip(3, "2026-12-19T22:00"))
    rig.run(0.2)
    rig.sim.report_session_kwh = False
    rig.run(0.05)
    rig.sim.unplug()
    rig.sim.drive(1.5)
    rig.clock.advance(3600)
    rig.sim.plug_in()
    rig.run(0.2)
    rig.sim.report_session_kwh = True
    until(rig, at(2026, 12, 19, 22))
    assert 2.8 <= rig.sim.session_kwh <= 3.3


def test_another_car_soon_after_is_another_car(tmp_path):
    rig = Rig(tmp_path, prices=FLAT, **trip(4))
    rig.run(0.4)
    rig.sim.unplug()
    rig.run(1 / 60)
    rig.sim.plug_in()
    assert left(rig.tick()) == [4.0]


# ---- accepted is not done ----------------------------------------------------------------------------------------------
def test_an_ignored_resume_keeps_the_watchdog(tmp_path):
    rig = Rig(tmp_path, schedule={"ready_by": "07:00", "energy_kwh": 5})
    ha = PretendHA(rig.clock)
    rig.sim = ha.box
    rig.boot()
    rig.run(0.2)
    ha.ignores = {"turn_on"}
    rig.store.write_override({"boost_until": rig.clock.now() + timedelta(hours=1)})
    rig.run(0.1)
    assert "turn_on" in ha.calls and ha.timer == "active"  # runs out, and Home Assistant tries again by itself
    assert rig.ctl.state.pause_owed
    ha.ignores = set()
    rig.run(0.2)
    assert not rig.ctl.state.pause_owed


def test_no_pause_when_the_watchdog_does_not_run(monkeypatch):
    async def quick(_):
        pass

    monkeypatch.setattr("offpeakev.chargers.homeassistant.asyncio.sleep", quick)
    ha = PretendHA(FakeClock(at(2026, 12, 19, 18)))
    ha.ignores = {"start"}
    for timer in ("idle", "active"):  # also when an older countdown is still running
        ha.timer, ha.ends = timer, "soon"
        with pytest.raises(ChargerError, match="did not start"):
            asyncio.run(ha.box.stop())
    assert "turn_off" not in ha.calls


def test_a_pause_that_arrives_late_still_has_its_watchdog(tmp_path):
    """Pause at 18:00, boost at 18:01, and the charger obeys the pause only at 18:08."""
    rig = Rig(tmp_path, schedule={"ready_by": "07:00", "energy_kwh": 5})
    ha = PretendHA(rig.clock)
    rig.sim = ha.box
    rig.boot()
    ha.ignores = {"turn_off"}
    rig.tick()
    rig.store.write_override({"boost_until": rig.clock.now() + timedelta(hours=1)})
    rig.clock.advance(60)
    rig.run(0.1)
    LOOP.run(ha.real.stop())
    assert ha.timer == "active" and rig.ctl.state.pause_owed
    rig.run(0.1)
    assert LOOP.run(ha.real.state()).status == Status.CHARGING


def test_a_restart_does_not_repeat_a_start(tmp_path):
    rig = Rig(tmp_path, prices=FLAT, sim={"auto_start": False}, **trip())
    rig.run(1 / 30)
    assert [c for _, c in rig.sim.commands] == ["start"]
    rig.boot()
    rig.run(1 / 30)
    assert [c for _, c in rig.sim.commands] == ["start"]


def test_a_start_without_effect_stays_visible(tmp_path):
    rig = Rig(tmp_path, prices=FLAT, sim={"auto_start": False}, **trip())

    async def nothing():
        pass

    rig.sim.start = nothing
    rig.run(0.25)
    for _ in range(10):
        assert "START_NO_EFFECT" in {w.code for w in rig.tick().warnings}
        rig.clock.advance(60)


# ---- settings ----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "extra, word",
    [
        ({"no_watchdog": "false"}, "true or false"),
        ({"power_unit": "Watts"}, "power_unit"),
        ({"energy_unit": "J"}, "energy_unit"),
        ({"current_on": "16"}, "number"),
        ({"status_map": {"charging": "laddar"}}, "status_map"),
        ({"watchdog_minute": 30}, "watchdog_minute"),
    ],
)
def test_charger_settings_are_checked(extra, word):
    cfg = cfgmod.from_dict({"charger": {"type": "homeassistant", "homeassistant": {**HA, **extra}}})
    with pytest.raises(ConfigError, match=word):
        build_charger(cfg, FakeClock(at(2026, 12, 19)))


def test_alerts_need_https_unless_allowed():
    with pytest.raises(ConfigError, match="not encrypted"):
        cfgmod.from_dict({"notify": {"ntfy_url": "http://example.invalid/t"}})
    cfgmod.from_dict({"notify": {"ntfy_url": "http://pi.home/t", "allow_http": True}})


# ---- trips -------------------------------------------------------------------------------------------------------------
def calendar(*events):
    body = "".join(
        f"BEGIN:VEVENT\nUID:{uid}\nSUMMARY:{uid}\nDESCRIPTION:offpeakev: {what}\nDTSTART:{when}\nEND:VEVENT\n"
        for uid, what, when in events
    )
    return f"BEGIN:VCALENDAR\n{body}END:VCALENDAR\n"


def with_calendar(tmp_path, text, **kw):
    f = tmp_path / "c.ics"
    f.write_text(text)
    raw = {"schedule": {"enabled": False}, "calendar": {"source": str(f)}, "prices": FLAT, **kw}
    return f, Rig(tmp_path / "state", **raw)


def test_a_trip_that_starts_within_its_own_buffer_is_still_charged(tmp_path):
    _, rig = with_calendar(tmp_path, calendar(("Soon", "2 kWh", "20261219T182500")))
    assert left(rig.tick()) == [2.0]
    rig.run(24 / 60)
    assert rig.sim.total_kwh == pytest.approx(2, abs=0.15)


def test_the_trip_window_does_not_touch_the_daily_goal(tmp_path):
    rig = Rig(tmp_path, prices=FLAT, schedule={"ready_by": "07:00", "energy_kwh": 10, "trip_window_hours": 1})
    assert left(rig.tick()) == [10.0] and rig.ctl.upcoming == []


def test_a_restart_without_a_calendar_remembers_the_trips(tmp_path):
    f, rig = with_calendar(tmp_path, calendar(("Far", "15 kWh", "20261221T190000")))
    rig.tick()
    assert len(rig.ctl.upcoming) == 1
    f.write_text("sign in, please")
    rig.clock.advance(24 * 3600)
    rig.boot()
    assert [g["label"] for g in rig.tick().goals] == ["Far"]


def test_a_percentage_without_a_sensor_does_not_keep_deleted_trips(tmp_path):
    when = "20261219T213000"
    f, rig = with_calendar(tmp_path, calendar(("Deleted", "4 kWh", when), ("Percent", "80%", when)))
    assert [g["label"] for g in rig.tick().goals] == ["Deleted"]
    f.write_text(calendar(("Percent", "80%", when)))
    rig.clock.advance(1800)
    assert rig.tick().goals == []


def test_a_moved_event_is_not_bought_twice(tmp_path):
    f, rig = with_calendar(tmp_path, calendar(("Trip", "2 kWh", "20261219T213000")))
    rig.run(0.5)
    f.write_text(calendar(("Trip", "2 kWh", "20261219T223000")))
    rig.run(1)
    assert rig.sim.total_kwh == pytest.approx(2, abs=0.15)


def test_an_event_moved_out_of_the_window_and_back_is_not_bought_twice(tmp_path):
    f, rig = with_calendar(tmp_path, calendar(("Trip", "2 kWh", "20261219T213000")))
    rig.run(0.5)
    f.write_text(calendar(("Trip", "2 kWh", "20261221T200000")))
    rig.run(14)
    assert rig.sim.total_kwh == pytest.approx(2, abs=0.15)


def test_the_end_of_a_long_buffer(tmp_path):
    text = calendar(("Trip", "2 kWh", "20261219T220000"))
    raw = {"calendar": {"source": str(tmp_path / "c.ics"), "buffer_minutes": 120}}
    _, rig = with_calendar(tmp_path, text, **raw, schedule={"enabled": False, "trip_window_hours": 1})
    until(rig, at(2026, 12, 19, 21, 55))
    assert rig.sim.total_kwh == pytest.approx(2, abs=0.15) and "TRIP_NOT_READY" not in rig.seen


def test_not_ready_when_the_buffer_begins_is_said(tmp_path):
    _, rig = with_calendar(tmp_path, calendar(("Trip", "9 kWh", "20261219T193000")))
    rig.run(1.1)
    assert rig.seen["TRIP_NOT_READY"].severity == "warning"


def test_trips_of_another_calendar_are_forgotten(tmp_path):
    _, rig = with_calendar(tmp_path, calendar(("Trip", "2 kWh", "20261219T213000")))
    rig.tick()
    rig.cfg.calendar.source = str(tmp_path / "other.ics")
    rig.boot()
    assert rig.tick().goals == []


def test_events_that_share_an_id_are_both_kept():
    text = calendar(("Same", "4 kWh", "20261224T080000"), ("Same", "9 kWh", "20261226T080000"))
    trips, _ = parse_ics(text, cfgmod.CalendarCfg(), TZ)
    assert len({t.id for t in trips}) == 2


def test_lower_case_time_zones():
    text = calendar(("X", "9 kWh", "20261224T080000")).replace("DTSTART", "DTSTART;tzid=Europe/Helsinki")
    trips, _ = parse_ics(text, cfgmod.CalendarCfg(), TZ)
    assert trips[0].start == datetime(2026, 12, 24, 6, tzinfo=UTC)


# ---- time and money ----------------------------------------------------------------------------------------------------
def test_the_relay_rest_never_costs_a_deadline(tmp_path):
    prices = hourly(at(2026, 12, 19, 18), [5, 1, 1])
    sched = {"ready_by": "19:10", "energy_kwh": 1, "must_reach": True}
    rig = Rig(tmp_path, start=at(2026, 12, 19, 18, 57), schedule=sched)
    rig.feed.slots = prices
    until(rig, at(2026, 12, 19, 19, 10))
    assert rig.sim.total_kwh >= 1 and "DEADLINE_MISSED" not in rig.seen


def test_a_short_gap_above_the_price_cap_is_not_bridged(tmp_path):
    prices = hourly(at(2026, 12, 19, 18), [1, 9, 1, 1], minutes=15)
    sched = {"ready_by": "19:00", "energy_kwh": 5}
    rig = Rig(tmp_path, schedule=sched, safety={"price_cap": 2, "power_derate": 1})
    rig.feed.slots = prices
    rig.run(0.25)
    before = rig.sim.total_kwh
    rig.run(0.25)
    assert rig.sim.total_kwh - before < 0.2


def test_the_same_hour_twice():
    slots = hourly(at(2026, 12, 19, 18), [5, 1])
    assert tidy(slots + slots) == slots
    with pytest.raises(PriceError, match="two different prices"):
        tidy(slots + hourly(at(2026, 12, 19, 18), [4]))


def test_plan_shows_only_the_minutes_it_uses():
    start = at(2026, 12, 19, 18)
    goals = [(Goal("a", start + timedelta(hours=1), 1), 1.0), (Goal("b", start + timedelta(hours=2), 3), 3.0)]
    (window,) = plan(start, hourly(start, [1, 2]), goals, 6).windows()
    assert window == (start.astimezone(UTC), (start + timedelta(minutes=30)).astimezone(UTC))


def test_the_last_minute_of_an_hour_is_paid_at_its_own_price(tmp_path):
    rig = Rig(tmp_path, prices=[1, 9, 9], **trip(12, "2026-12-19T21:00"))
    h = History()
    for _ in range(61):
        h.update(rig.ctl, rig.tick())
        rig.clock.advance(60)
    first, second = sorted(h.kwh.items())[:2] if len(h.kwh) > 1 else (*h.kwh.items(), (None, 0))
    assert first[1] == pytest.approx(7, abs=0.01) and second[1] < 0.01


def test_check_shows_the_price_you_pay(tmp_path, capsys):
    now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    (tmp_path / "p.json").write_text(json.dumps([{"start": now.isoformat(), "minutes": 120, "price": 1.0}]))
    c = tmp_path / "c.toml"
    c.write_text(
        f'state_dir = "{(tmp_path / "s").as_posix()}"\n[prices]\nprovider = "static"\n'
        f'file = "{(tmp_path / "p.json").as_posix()}"\nmultiplier = 1.25\nadd = 0.5\n'
    )
    assert cli.main(["check", "-c", str(c)]) == 0
    assert "now 1.750" in capsys.readouterr().out


# ---- the car and its people --------------------------------------------------------------------------------------------
def test_boost_tries_a_car_that_had_stopped(tmp_path):
    rig = Rig(
        tmp_path, prices=FLAT, sim={"soc": 0.2, "limit_soc": 0.25}, schedule={"ready_by": "07:00", "energy_kwh": 9}
    )
    rig.run(1.5)
    assert rig.ctl.state.full
    rig.sim.limit_soc, rig.sim.idle = 0.9, True  # they raised the limit in the car, which waits for the charger
    rig.store.write_override({"boost_until": rig.clock.now() + timedelta(hours=1)})
    before = rig.sim.total_kwh
    rig.run(0.5)
    assert rig.sim.total_kwh > before + 3


def test_a_missed_must_reach_is_critical_even_if_the_car_stopped(tmp_path):
    sched = {"ready_by": "19:30", "energy_kwh": 9, "must_reach": True}
    rig = Rig(tmp_path, prices=FLAT, sim={"soc": 0.2, "limit_soc": 0.22}, schedule=sched)
    until(rig, at(2026, 12, 19, 19, 30))
    assert rig.seen["DEADLINE_MISSED"].severity == "critical"


def test_a_small_mandatory_trip_that_is_missed_is_reported(tmp_path):
    rig = Rig(
        tmp_path, prices=FLAT, sim={"plugged": False}, safety={"plug_warn_hours": 0}, **trip(0.5, "2026-12-19T18:30")
    )
    rig.run(0.6)
    assert rig.seen["DEADLINE_MISSED"].severity == "critical"


class Phone:
    def __init__(self, monkeypatch, fail=0):
        self.got, self.fail = [], fail
        monkeypatch.setattr(http, "post_text", self.post)

    async def post(self, url, text, headers, **_):
        self.got.append((headers["Title"], text))
        if sum(t == headers["Title"] for t, _ in self.got) <= self.fail:
            raise http.HttpError("HTTP 503")


NTFY = {"notify": {"ntfy_url": "https://example.invalid/t"}}


def test_a_missed_deadline_is_sent_until_it_arrives_and_then_only_once(tmp_path, monkeypatch):
    phone = Phone(monkeypatch, fail=2)
    rig = Rig(
        tmp_path,
        prices=FLAT,
        sim={"plugged": False},
        safety={"plug_warn_hours": 0},
        **NTFY,
        **trip(2, "2026-12-19T18:30"),
    )
    rig.run(9)
    assert [t for t, _ in phone.got if "MISSED" in t] == ["offpeakev DEADLINE_MISSED"] * 3


def test_a_warning_at_the_start_is_sent_again_until_it_arrives(tmp_path, monkeypatch):
    phone = Phone(monkeypatch, fail=1)
    rig = Rig(tmp_path, schedule={"ready_by": "07:00", "energy_kwh": 5}, **NTFY)
    rig.tick()
    rig.cfg.charger.options = {"url": "http://other"}
    rig.boot()
    rig.run(1)
    assert [t for t, _ in phone.got] == ["offpeakev CHARGER_CHANGED"] * 2


def test_a_number_that_changes_is_not_a_new_warning(tmp_path, monkeypatch):
    phone = Phone(monkeypatch)
    goal = {"ready_by": "2026-12-19T20:00", "energy_kwh": 20, "label": "Trip"}
    rig = Rig(tmp_path, prices=FLAT, sim={"max_kw": 4}, schedule={"enabled": False}, trip=[goal], **NTFY)
    rig.run(0.5)
    assert [t for t, _ in phone.got] == ["offpeakev DEADLINE_AT_RISK"]


@pytest.mark.parametrize("text", [None, "{", '{"updated": 5}'])
def test_the_watcher_calls_when_the_status_is_gone(tmp_path, monkeypatch, text):
    phone = Phone(monkeypatch)
    c = tmp_path / "c.toml"
    c.write_text(f'state_dir = "{tmp_path.as_posix()}"\n[notify]\nntfy_url = "https://example.invalid/t"\n')
    if text:
        (tmp_path / "status.json").write_text(text)
    assert cli.main(["status", "--check", "--notify", "-c", str(c)]) == 2
    assert len(phone.got) == 1


def test_check_tells_when_the_test_message_failed(tmp_path, monkeypatch, capsys):
    Phone(monkeypatch, fail=9)
    c = tmp_path / "c.toml"
    c.write_text(
        f'state_dir = "{tmp_path.as_posix()}"\n[prices]\nprovider = "static"\nsynthetic = true\n'
        '[notify]\nntfy_url = "https://example.invalid/t"\n'
    )
    assert cli.main(["check", "--notify", "-c", str(c)]) == 1
    assert "FAILED" in capsys.readouterr().out


def test_verbose_never_shows_the_charger_password(monkeypatch):
    log = logging.getLogger("websockets")
    monkeypatch.setattr(log, "level", logging.NOTSET)
    monkeypatch.setattr(logging.getLogger(), "level", logging.DEBUG)
    log.manager._clear_cache()
    monkeypatch.setattr(cli, "cmd_run", lambda _: 0)
    cli.main(["-v", "run"])
    assert not logging.getLogger("websockets.server").isEnabledFor(logging.DEBUG)


# ---- memory ------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "name, value",
    [
        ("total_kwh", "much"),
        ("total_kwh", None),
        ("plugged", "yes"),
        ("goals", []),
        ("warn_sent", []),
        ("warn_sent", {"x": None}),
        ("trips", [{}]),
        ("sticky", [{}]),
    ],
)
def test_a_damaged_memory_is_replaced_not_obeyed(tmp_path, name, value):
    rig = Rig(tmp_path, prices=FLAT, **trip())
    rig.tick()
    raw = json.loads(rig.store.path.read_text())
    rig.store.path.write_text(json.dumps({**raw, name: value}))
    rig.boot()
    result = rig.tick()
    assert result.reason != "internal error" and "STATE_RESET" in rig.seen


# ---- OCPP --------------------------------------------------------------------------------------------------------------
def test_ocpp_without_an_energy_meter_uses_the_power(tmp_path):
    ocpp = pytest.importorskip("offpeakev.chargers.ocpp")
    box = ocpp.OcppCharger(FakeClock(at(2026, 12, 19, 18)), "box")
    box._session = object()
    box.seen_status(1, "Charging", "NoError")
    tx = box.begin_transaction(1, 10000)
    watts = {"value": "7000", "measurand": "Power.Active.Import", "unit": "W"}
    box.seen_meter(1, [{"sampled_value": [watts]}], tx)
    s = asyncio.run(box.state())
    assert (s.power_kw, s.session_kwh) == (7.0, None)
    box.seen_meter(1, [{"sampled_value": [{"value": "12000"}]}], tx)
    assert asyncio.run(box.state()).session_kwh == 2.0


def test_an_old_ocpp_power_reading_is_marked_and_asked_again():
    ocpp = pytest.importorskip("offpeakev.chargers.ocpp")
    clock = FakeClock(at(2026, 12, 19, 18))
    asked = []

    class Session:
        async def call(self, payload, suppress):
            asked.append(payload.requested_message)

    async def go():
        box = ocpp.OcppCharger(clock, "box")
        box._session = Session()
        box.seen_status(1, "Charging", "NoError")
        box.seen_meter(1, [{"sampled_value": [{"value": "7000", "measurand": "Power.Active.Import", "unit": "W"}]}], 7)
        powers = []
        for _ in range(20):
            powers.append((await box.state()).stale)
            await asyncio.sleep(0)
            clock.advance(60)
        return powers

    powers = asyncio.run(go())
    assert not powers[3] and powers[6] and powers[-1] and 2 <= len(asked) <= 5


def test_an_old_ocpp_connection_cannot_change_the_new_one():
    ocpp = pytest.importorskip("offpeakev.chargers.ocpp")

    class Wire:
        async def close(self):
            pass

    box = ocpp.OcppCharger(FakeClock(at(2026, 12, 19, 18)), "box")
    old, new = ocpp._Session(box, Wire()), ocpp._Session(box, Wire())
    box._session = new
    new.on_status(1, "Charging")
    tx = new.on_start(1, "CARD", 0).transaction_id
    old.on_status(1, "Available")
    old.on_stop(5000, tx)
    assert old.on_start(1, "CARD", 7000).transaction_id != tx
    old.on_meter(1, [{"sampled_value": [{"value": "9000"}]}], tx)
    assert (box._status, box._tx, box._register) == ("Charging", tx, 0)


# ---- third outside check ------------------------------------------------------------------------------------------


def test_a_car_swap_between_two_looks_is_still_seen():
    ocpp = pytest.importorskip("offpeakev.chargers.ocpp")

    async def go():
        box = ocpp.OcppCharger(FakeClock(at(2026, 12, 19, 18)), "box")
        box._session = object()
        box.seen_status(1, "SuspendedEVSE", "NoError")
        first = (await box.state()).status
        box.seen_status(1, "Available", "NoError")
        box.seen_status(1, "SuspendedEVSE", "NoError")
        return first, (await box.state()).status, (await box.state()).status

    first, between, after = asyncio.run(go())
    assert first != Status.UNPLUGGED and between == Status.UNPLUGGED and after != Status.UNPLUGGED


def test_the_battery_is_not_trusted_after_a_drive(tmp_path):
    class Car:
        soc = 85

        async def battery_percent(self):
            return self.soc

    car = Car()
    rig = Rig(
        tmp_path,
        sim={"soc": 0.85},
        prices=[1] * 30,
        car=car,
        car_table={"adapter": "ha_sensor", "battery_kwh": 60},
        schedule={"target_percent": 80, "must_reach": True, "energy_kwh": 10, "ready_by": "23:00"},
    )
    rig.run(0.25)
    rig.sim.unplug()
    car.soc = None  # the car's sensor is gone while it drives
    rig.run(1.5)
    rig.sim.drive(15)
    rig.sim.plug_in()
    rig.run(3.25)
    assert rig.sim.session_kwh >= 9.9


@pytest.mark.parametrize("total", [0.5, 4, 8, 900])
def test_a_late_lifetime_meter_is_not_this_session(tmp_path, total):
    rig = Rig(tmp_path, prices=[1, 1, 1], charger={"type": "simulated", "power_kw": 11}, sim={"max_kw": 2.4}, **trip(4))
    rig.sim.session_meter = False  # Home Assistant cannot say what kind of meter it is
    real = rig.sim.state

    async def state():
        s = await real()
        late = rig.clock.now() >= rig.start + timedelta(minutes=30)
        return replace(s, session_kwh=total + s.session_kwh if late else None)

    rig.sim.state = state
    rig.run(2)
    rig.tick()
    assert rig.sim.total_kwh >= 3.5 or rig.seen, (rig.sim.total_kwh, rig.ctl.state.total_kwh)


def test_an_old_power_reading_is_told(tmp_path):
    rig = Rig(tmp_path, prices=[1, 1, 1], **trip(2))
    real = rig.sim.state

    async def state():
        return replace(await real(), session_kwh=None, power_kw=7.0, stale=True)

    rig.sim.state = state
    rig.run(0.2)
    assert [w.severity for w in rig.seen.values() if w.code == "ENERGY_ESTIMATED"] == ["warning"]


def test_home_assistant_marks_a_quiet_sensor():
    clock = FakeClock(at(2026, 12, 19, 18))
    box = PretendHA(clock).box
    old, new = (clock.now() - timedelta(minutes=6)).isoformat(), clock.now().isoformat()
    assert box._old({"last_updated": old}) and not box._old({"last_updated": new})
    assert not box._old({"last_updated": old, "last_reported": new}) and not box._old({})


def test_the_same_miss_at_another_time_is_told_again():
    one = Warn("DEADLINE_MISSED", "Airport: 2.0 kWh not delivered", "critical", "cal-1@18:10")
    assert len(_dedupe([one, one, replace(one, goal_id="cal-1@18:30")])) == 2


def test_the_last_stretch_of_a_slow_meter_is_paid_for(tmp_path):
    sim = {"max_kw": 6, "limit_soc": 0.35}
    rig = Rig(tmp_path, prices=[1, 10, 10], sim=sim, safety={"tick_seconds": 300}, **trip(10))
    real, history = rig.sim.state, History()

    async def state():
        s = await real()
        return replace(s, session_kwh=s.session_kwh if minute % 45 == 0 else minute // 45 * 4.5)

    rig.sim.state = state
    for minute in range(0, 91, 5):  # noqa: B007 - `state` reads it
        history.update(rig.ctl, rig.tick())
        rig.clock.advance(300)
    assert history.session(6)["cost"] == pytest.approx(36, abs=0.1)


@pytest.mark.parametrize("provider,money", [("awattar", "EUR"), ("entsoe", "EUR"), ("elprisetjustnu", "SEK")])
def test_prices_carry_the_money_the_feed_delivers(provider, money):
    assert from_dict({"prices": {"provider": provider, "zone": "DE"}}).prices.currency == money


@pytest.mark.parametrize("bad", [{"code": []}, {"message": None}, {"severity": 3}, {"until": 5}])
def test_a_damaged_saved_warning_does_not_stop_the_charging(tmp_path, bad):
    rig = Rig(tmp_path, prices=[1, 1], **trip(2))
    rig.tick()
    raw = json.loads(rig.store.path.read_text())
    until = (rig.start + timedelta(hours=12)).isoformat()
    raw["sticky"] = [{"code": "X", "message": "y", "severity": "critical", "until": until, "goal": ""} | bad]
    rig.store.path.write_text(json.dumps(raw))
    rig.boot()
    assert "error" not in rig.tick().reason and "error" not in rig.tick().reason


# ---- fourth outside check -----------------------------------------------------------------------------------------


def test_a_battery_reading_from_before_the_drive_is_not_believed(tmp_path, monkeypatch):
    car = HaSensorCar("http://localhost", "sensor.battery")
    rig = Rig(
        tmp_path,
        sim={"soc": 0.85},
        prices=[1] * 30,
        car=car,
        car_table={"adapter": "ha_sensor", "battery_kwh": 60},
        schedule={"target_percent": 80, "must_reach": True, "energy_kwh": 10, "ready_by": "23:00"},
    )
    shown = {"state": "85", "last_updated": rig.start.isoformat(), "last_reported": rig.start.isoformat()}

    async def read(*_, **__):
        return shown

    monkeypatch.setattr(http, "read_token", lambda *_: "x")
    monkeypatch.setattr(http, "get_json", read)
    rig.run(0.25)
    assert not rig.seen
    rig.sim.unplug()
    rig.run(1.5)
    rig.sim.drive(15)
    rig.sim.plug_in()
    rig.run(0.5)
    assert rig.sim.session_kwh > 1 and "CAR_SOC_UNKNOWN" in rig.seen
    shown.update(state="75", last_updated=rig.clock.now().isoformat(), last_reported=rig.clock.now().isoformat())
    goal = rig.tick().goals[0]
    assert goal["energy_kwh"] == pytest.approx(3)  # it reported again: 75 to 80% of 60 kWh


def swapped(tmp_path, meter_fails):
    rig = Rig(tmp_path, prices=[1] * 17, safety={"tick_seconds": 300}, **trip(2, "2026-12-20T07:00"))
    ha = PretendHA(rig.clock)
    rig.ctl.charger = ha.box

    async def read(entity):
        if meter_fails and entity == "sensor.e":
            if not ha.real.plugged:
                raise ChargerError("HTTP 503")
            return {"state": str(100 + ha.real.total_kwh)}
        return await ha.read(entity)

    ha.box._read = read
    for minute in range(300):
        if minute == 31:
            assert ha.real.paused
            ha.real.unplug()
        if minute == (36 if meter_fails else 34):
            ha.real.plug_in()
            ha.real.paused = "turn_on" not in ha.calls
        if minute % 5 == 0:
            rig.tick()
        rig.clock.advance(60)
    return ha.real.session_kwh


def test_the_second_car_gets_its_energy_after_a_quick_swap(tmp_path):
    assert swapped(tmp_path, meter_fails=False) >= 1.9


def test_unplugging_gets_through_when_the_meter_fails(tmp_path):
    assert swapped(tmp_path, meter_fails=True) >= 1.9


def test_a_counter_that_restarts_when_we_resume_is_learned(tmp_path):
    """The first time it could be another car. After that this charger is known to count from each resume."""
    rig = Rig(tmp_path, prices=[1, 9] * 6, schedule={"ready_by": "02:00", "energy_kwh": 20})
    real, start, since = rig.sim.state, rig.sim.start, {"kwh": 0.0}

    async def state():
        s = await real()
        return replace(s, session_kwh=s.session_kwh - since["kwh"])

    async def resume():
        since["kwh"] = rig.sim.session_kwh
        await start()

    rig.sim.state, rig.sim.start = state, resume
    rig.run(7.5)
    first = 7  # bought again once
    assert rig.ctl.state.counter_restarts >= 2 and rig.sim.total_kwh == pytest.approx(20 + first, abs=0.5)


def test_a_lifetime_meter_that_is_almost_right_adds_nothing(tmp_path):
    rig = Rig(tmp_path, prices=[1, 1, 1], charger={"power_kw": 11}, sim={"max_kw": 6}, **trip(7))
    rig.sim.session_meter = False
    real = rig.sim.state

    async def state():
        s = await real()
        return replace(s, session_kwh=1 + s.session_kwh if rig.clock.now() >= rig.start + timedelta(hours=1) else None)

    rig.sim.state = state
    rig.run(2)
    assert rig.sim.total_kwh >= 6.9


def test_a_slow_meter_does_not_pay_a_trip_with_older_energy(tmp_path):
    rig = Rig(
        tmp_path,
        prices=[1, 1, 1],
        schedule={"ready_by": "20:00", "energy_kwh": 4.5, "trip_window_hours": 1},
        trip=[{"ready_by": "2026-12-19T19:30", "energy_kwh": 3}],
        sim={"max_kw": 6},
        charger={"power_kw": 6},
    )
    real = rig.sim.state

    async def state():
        s = await real()
        return replace(s, session_kwh=s.session_kwh if minute % 45 == 0 else minute // 45 * 4.5)

    rig.sim.state = state
    for minute in range(46):  # noqa: B007 - `state` reads it
        res = rig.tick()
        rig.clock.advance(60)
    assert {g["label"][:4]: g["remaining_kwh"] for g in res.goals} == {"trip": 1.5, "dail": 0}


def test_the_picture_remembers_that_it_was_charging(tmp_path):
    rig = Rig(tmp_path, prices=[1], **trip(5))
    history = History(tmp_path / "history.json")
    history.update(rig.ctl, rig.tick())
    history.save(rig.store)
    assert history.was_charging and History(rig.store.dir / "history.json").was_charging


@pytest.mark.parametrize("what", ["goal", "trip"])
def test_damaged_ids_in_the_memory_do_not_stop_the_charging(tmp_path, what):
    rig = Rig(tmp_path, prices=[1, 1], **trip(2))
    rig.tick()
    raw = json.loads(rig.store.path.read_text())
    if what == "goal":
        next(iter(raw["goals"].values()))["id"] = "other"
    else:
        when = rig.start.isoformat()
        raw["trips"] = [{"id": [], "start": when, "energy_kwh": 2, "percent": None, "label": "x", "all_day": False}]
    rig.store.path.write_text(json.dumps(raw))
    rig.boot()
    assert "error" not in rig.tick().reason and "error" not in rig.tick().reason


def test_a_swap_right_after_a_pause_is_another_car(tmp_path):
    rig = Rig(tmp_path, prices=[1, 9, 9, 1, 1, 1], safety={"tick_seconds": 300}, **trip(10, "2026-12-19T23:00"))
    for minute in range(360):
        if minute == 63:
            assert rig.sim.paused
            rig.sim.unplug()
            rig.sim.plug_in()
        if minute % 5 == 0:
            rig.tick()
        rig.clock.advance(60)
    assert rig.sim.session_kwh >= 9.9


# ---- fifth outside check ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("swap", [21, 26, 31])
def test_a_swap_while_paused_is_another_car(tmp_path, swap):
    rig = Rig(tmp_path, prices=[1] * 17, safety={"tick_seconds": 300}, **trip(2, "2026-12-20T07:00"))
    for minute in range(120):
        if minute == swap:
            assert rig.sim.paused
            rig.sim.unplug()
            rig.sim.plug_in()
            rig.sim.paused = True  # the switch stays off
        if minute % 5 == 0:
            rig.tick()
        rig.clock.advance(60)
    assert rig.sim.session_kwh >= 1.9


def test_a_battery_reading_from_the_start_of_the_drive_is_not_believed(tmp_path):
    class Car:
        read_at = None

        async def battery_percent(self):
            return 81

    car = Car()
    rig = Rig(
        tmp_path,
        sim={"soc": 0.81},
        prices=[1] * 30,
        car=car,
        car_table={"adapter": "ha_sensor", "battery_kwh": 60},
        schedule={"target_percent": 80, "must_reach": True, "energy_kwh": 10, "ready_by": "23:00"},
    )
    rig.run(0.25)
    rig.sim.unplug()
    car.read_at = rig.clock.now() + timedelta(seconds=1)
    rig.run(0.2)
    rig.sim.drive(3)
    rig.sim.plug_in()
    rig.run(3)
    assert rig.sim.session_kwh >= 9.9 and "CAR_SOC_UNKNOWN" in rig.seen


def test_a_meter_that_reports_late_does_not_pay_a_new_trip(tmp_path):
    rig = Rig(
        tmp_path,
        prices=[1, 1, 1],
        schedule={"ready_by": "20:00", "energy_kwh": 4.5, "trip_window_hours": 1},
        trip=[{"ready_by": "2026-12-19T19:30", "energy_kwh": 3}],
        sim={"max_kw": 6},
        charger={"power_kw": 6},
    )
    real, shown = rig.sim.state, []

    async def state():
        s = await real()
        shown.append(s.session_kwh)
        return replace(s, session_kwh=shown[0 if minute < 30 else 15 if minute < 45 else minute // 15 * 15])

    rig.sim.state = state
    for minute in range(91):  # noqa: B007 - `state` reads it
        rig.tick()
        if minute == 30:
            before = rig.sim.total_kwh
        rig.clock.advance(60)
    assert rig.sim.total_kwh - before >= 2.9


def test_ocpp_readings_keep_the_time_they_were_taken():
    ocpp = pytest.importorskip("offpeakev.chargers.ocpp")

    async def go():
        clock = FakeClock(at(2026, 12, 19, 18))
        box = ocpp.OcppCharger(clock, "box")
        box._session = NS(call=lambda *a, **k: asyncio.sleep(0))
        box.seen_status(1, "Charging", "NoError")
        sample = [{"value": "7000", "measurand": "Power.Active.Import", "unit": "W"}]
        out = []
        for age in (0, 9):
            when = (clock.now() - timedelta(minutes=age)).isoformat()
            box.seen_meter(1, [{"timestamp": when, "sampled_value": sample}], 7)
            out.append((await box.state()).stale)
        return out

    assert asyncio.run(go()) == [False, True]


def test_energy_during_an_outage_gets_no_made_up_price(tmp_path):
    rig = Rig(tmp_path, prices=[1, 10, 10], charger={"power_kw": 6}, sim={"max_kw": 6}, **trip(11))
    history = History()
    for minute in range(101):
        if minute == 30:
            rig.sim.fail_next(40)
        history.update(rig.ctl, rig.tick())
        rig.clock.advance(60)
    seen = history.session(6)
    assert seen["unpriced"] == pytest.approx(4, abs=0.3) and seen["cost"] == pytest.approx(3 * 1 + 2.9 * 10, abs=1)


@pytest.mark.parametrize("bad", [{"energy_kwh": []}, {"percent": 80}, {"energy_kwh": None}, {"energy_kwh": True}])
def test_a_damaged_trip_is_not_loaded(bad):
    good = {"id": "a", "start": "2026-12-19T20:00:00+01:00", "energy_kwh": 2, "percent": None, "label": "x"}
    assert Trip.load(good).energy_kwh == 2
    with pytest.raises(ValueError):
        Trip.load(good | bad)


# ---- sixth outside check ------------------------------------------------------------------------------------------


def test_a_slow_lifetime_meter_does_not_pay_for_the_next_car(tmp_path):
    rig = Rig(tmp_path, prices=[1, 9, 9, 1, 1, 1, 1], safety={"tick_seconds": 300}, **trip(2.9, "2026-12-19T23:30"))
    rig.sim.session_meter = False
    real, shown = rig.sim.state, {}

    async def state():
        s = await real()
        total = shown.setdefault(minute // 100, 100 + rig.sim.total_kwh)
        return replace(s, power_kw=None, session_kwh=None if s.status == Status.UNPLUGGED else total)

    rig.sim.state = state
    for minute in range(390):  # noqa: B007 - `state` reads it
        if minute == 45:
            rig.sim.unplug()
        if minute == 61:
            rig.sim.plug_in()
        if minute % 5 == 0:
            rig.tick()
        rig.clock.advance(60)
    assert rig.sim.session_kwh >= 2.8


def test_a_battery_reading_is_not_believed_after_a_restart_and_a_drive(tmp_path):
    class Car:
        read_at = None

        async def battery_percent(self):
            return 81

    car = Car()
    rig = Rig(
        tmp_path,
        sim={"soc": 0.81},
        prices=[1] * 30,
        car=car,
        car_table={"adapter": "ha_sensor", "battery_kwh": 60},
        schedule={"target_percent": 80, "must_reach": True, "energy_kwh": 10, "ready_by": "23:00"},
    )
    rig.run(0.25)
    rig.sim.unplug()
    rig.tick()
    car.read_at = rig.clock.now() + timedelta(seconds=1)
    rig.clock.advance(12 * 60)
    rig.sim.drive(3)
    rig.sim.plug_in()
    rig.boot()
    rig.run(3)
    assert rig.sim.session_kwh >= 9.9 and "CAR_SOC_UNKNOWN" in rig.seen


def test_a_price_is_not_made_up_when_the_meter_is_late_after_an_outage(tmp_path):
    rig = Rig(tmp_path, prices=[1, 10, 10], charger={"power_kw": 6}, sim={"max_kw": 6}, **trip(11))
    real, history, frozen = rig.sim.state, History(), []

    async def state():
        s = await real()
        if minute == 29:
            frozen.append(s.session_kwh)
        return replace(s, session_kwh=frozen[0]) if 70 <= minute < 75 else s

    rig.sim.state = state
    for minute in range(101):  # noqa: B007 - `state` reads it
        if minute == 30:
            rig.sim.fail_next(40)
        history.update(rig.ctl, rig.tick())
        rig.clock.advance(60)
    assert history.session(6)["unpriced"] >= 4


def test_a_trip_with_an_impossible_amount_is_not_loaded():
    with pytest.raises(ValueError):
        Trip.load({"id": "a", "start": "2026-12-19T20:00:00+01:00", "energy_kwh": 1e12, "percent": None, "label": "x"})
