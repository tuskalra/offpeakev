import pytest

from offpeakev import calendar as cal
from offpeakev import config as cfgmod
from offpeakev.config import CalendarCfg, ConfigError

from .conftest import TZ, at


def ev(*lines):
    return "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:x\r\n" + "\r\n".join(lines) + "\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"


def parse(*lines):
    return cal.parse_ics(ev(*lines), CalendarCfg(), TZ)


@pytest.mark.parametrize(
    "dt,want",
    [
        ("DTSTART:20261224T060000Z", at(2026, 12, 24, 7)),
        ("DTSTART;TZID=Europe/Helsinki:20261224T080000", at(2026, 12, 24, 7)),
        ('DTSTART;TZID="Europe/Helsinki":20261224T080000', at(2026, 12, 24, 7)),
        ("DTSTART:20261224T070000", at(2026, 12, 24, 7)),
        ("DTSTART;VALUE=DATE:20261224", at(2026, 12, 24, 7)),
    ],
)
def test_start_times(dt, want):
    (t,), warns = parse("SUMMARY:Trip offpeakev: 40 kWh", dt)
    assert t.start == want and t.energy_kwh == 40 and not warns


def test_tag_in_folded_description_and_decimal_comma():
    (t,), _ = parse(
        "SUMMARY:Skiing", "DESCRIPTION:pack skis\\nOffpeakEV:  42\\,5", "  kWh please", "DTSTART:20261224T060000Z"
    )
    assert t.energy_kwh == 42.5 and t.label == "Skiing"


def test_percent():
    (t,), _ = parse("SUMMARY:offpeakev: 80%", "DTSTART:20261224T060000Z")
    assert t.percent == 80 and t.energy_kwh is None


def test_untagged_and_cancelled_are_ignored():
    assert parse("SUMMARY:Dentist", "RRULE:FREQ=DAILY", "DTSTART:20261224T060000Z") == ([], [])
    assert parse("SUMMARY:offpeakev: 9 kWh", "STATUS:CANCELLED", "DTSTART:20261224T060000Z") == ([], [])


def test_recurring_and_unreadable_are_reported():
    trips, warns = parse("SUMMARY:offpeakev: 9 kWh", "RRULE:FREQ=WEEKLY", "DTSTART:20261224T060000Z")
    assert not trips and warns[0].code == "CALENDAR_RECURRING_SKIPPED"
    trips, warns = parse("SUMMARY:offpeakev: 9 kWh", "DTSTART:tomorrow")
    assert not trips and warns[0].code == "CALENDAR_EVENT_UNREADABLE"


def test_unknown_zone_falls_back_with_warning():
    (t,), warns = parse("SUMMARY:offpeakev: 9 kWh", "DTSTART;TZID=Mars/Base:20261224T070000")
    assert t.start == at(2026, 12, 24, 7) and warns[0].code == "CALENDAR_TZ_UNKNOWN"


def test_alarm_inside_event_does_not_change_it():
    (t,), _ = parse(
        "SUMMARY:offpeakev: 9 kWh", "DTSTART:20261224T060000Z", "BEGIN:VALARM", "DESCRIPTION:x", "END:VALARM"
    )
    assert t.energy_kwh == 9


@pytest.mark.parametrize(
    "raw,msg",
    [
        ({"safety": {"price_capp": 1}}, "price_capp"),
        ({"saftey": {}}, "saftey"),
        ({"timezone": "Mars/Base"}, "timezone"),
        ({"charger": {"type": "unheard-of"}}, "charger.type"),
        ({"charger": {"type": "simulated", "ocpp": {"port": 1}}}, "charger.ocpp"),
        ({"charger": {"power_kw": "7"}}, "number"),
        ({"charger": 5}, "charger"),
        ({"charger": {"power_kw": 0}}, "power_kw"),
        ({"schedule": {"ready_by": "7 am"}}, "ready_by"),
        ({"schedule": {"ready_by": "25:00"}}, "ready_by"),
        ({"schedule": {"enabled": "yes"}}, "true or false"),
        ({"schedule": {"target_percent": 80}}, "target_percent"),
        ({"trip": [{"ready_by": "tomorrow", "energy_kwh": 5}]}, "trip #1"),
        ({"trip": [{"ready_by": "2026-12-24T07:00"}]}, "energy_kwh"),
        ({"trip": {"ready_by": "2026-12-24T07:00"}}, "trip"),
        ({"prices": {"provider": "nordpool"}}, "provider"),
        ({"prices": {"refresh_minutes": 1}}, "refresh"),
        ({"safety": {"on_no_prices": "panic"}}, "on_no_prices"),
        ({"notify": {"ntfy_url": "ntfy.sh/x"}}, "ntfy_url"),
        ({"safety": {"price_cap": float("nan")}}, "price_cap"),
        ({"prices": {"multiplier": -1.0}}, "multiplier"),
        ({"safety": {"full_detect_minutes": -5}}, "full_detect_minutes"),
        ({"safety": {"stall_minutes": 0}}, "stall_minutes"),
    ],
)
def test_bad_config_is_a_clear_error(raw, msg):
    with pytest.raises(ConfigError, match=msg):
        cfgmod.from_dict(raw)


def test_example_config_loads():
    import tomllib
    from importlib import resources

    raw = tomllib.loads(resources.files("offpeakev").joinpath("example_config.toml").read_text(encoding="utf-8"))
    assert cfgmod.from_dict(raw).charger.type == "simulated"


def test_missing_and_broken_file(tmp_path):
    with pytest.raises(ConfigError, match="init"):
        cfgmod.load(tmp_path / "no.toml")
    (tmp_path / "bad.toml").write_text("a = = 1")
    with pytest.raises(ConfigError, match="TOML"):
        cfgmod.load(tmp_path / "bad.toml")


@pytest.mark.parametrize("text", ["offpeakev 40 kWh", "offpeakev=40kwh", "offpeakev:40 KWH"])
def test_forgiving_tags(text):
    (t,), warns = parse(f"SUMMARY:{text}", "DTSTART:20261224T060000Z")
    assert t.energy_kwh == 40 and not warns


@pytest.mark.parametrize(
    "text", ["offpeakev: 40", "offpeakev: 40 kW", "offpeakev: lots", "offpeakev: 0 kWh", "offpeakev: 900%"]
)
def test_mistyped_tags_are_reported(text):
    trips, warns = parse(f"SUMMARY:{text}", "DTSTART:20261224T060000Z")
    assert not trips and warns[0].code == "CALENDAR_TAG_UNREADABLE"
    assert parse("SUMMARY:Talk about offpeakev", "DTSTART:20261224T060000Z") == ([], [])


@pytest.mark.parametrize("text", ["", "<html>Please sign in</html>", "BEGIN:VCALENDAR\r\nBEGIN:VEVENT"])
def test_something_that_is_not_a_calendar_is_an_error_not_an_empty_one(text):
    with pytest.raises(ValueError):
        cal.parse_ics(text, CalendarCfg(), TZ)


def test_all_day_event_is_ready_at_the_configured_time():
    (t,), _ = parse("SUMMARY:offpeakev: 9 kWh", "DTSTART;VALUE=DATE:20261224")
    assert cal.deadline_for(t, CalendarCfg()) == at(2026, 12, 24, 7)
    (t,), _ = parse("SUMMARY:offpeakev: 9 kWh", "DTSTART:20261224T070000")
    assert cal.deadline_for(t, CalendarCfg()) == at(2026, 12, 24, 6, 30)


def test_a_reminder_is_not_the_event():
    reminder = ("BEGIN:VALARM", "DESCRIPTION:offpeakev: 99 kWh", "SUMMARY:Reminder", "END:VALARM")
    trips, _ = parse(*reminder, "SUMMARY:Cabin", "DESCRIPTION:offpeakev: 28 kWh", "DTSTART:20261220T063000Z")
    assert [(t.label, t.energy_kwh) for t in trips] == [("Cabin", 28)]
