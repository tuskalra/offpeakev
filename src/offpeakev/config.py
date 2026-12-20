"""Configuration: one TOML file. Unknown keys are errors (a typo in a safety setting must never be silent)."""

from __future__ import annotations

import dataclasses
import math
import os
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones


class ConfigError(Exception):
    pass


@dataclass
class PricesCfg:
    provider: str = "elprisetjustnu"  # elprisetjustnu | awattar | entsoe | static
    zone: str = "SE3"
    currency: str = ""  # empty = what the provider delivers
    multiplier: float = 1.0  # price = feed * multiplier + add (VAT, markup, grid fee)
    add: float = 0.0
    refresh_minutes: int = 30
    token_env: str = "ENTSOE_TOKEN"  # entsoe: name of the environment variable holding your token
    file: str = ""  # static: JSON file
    synthetic: bool = False  # static: built-in made-up prices (demo)
    minutes: int = 60  # static synthetic: slot length


@dataclass
class ChargerCfg:
    type: str = "simulated"  # simulated | homeassistant | ocpp
    power_kw: float = 7.4  # what the charger+car can deliver at most
    options: dict[str, Any] = field(default_factory=dict)  # [charger.<type>] table, passed to the adapter


@dataclass
class ScheduleCfg:
    enabled: bool = True
    ready_by: str = "07:00"  # local time, every day
    energy_kwh: float = 10.0  # kWh to add by then; charging stops by itself when the car is full
    must_reach: bool = False  # true: treat as a hard deadline (may exceed price_cap, loud warning)
    target_percent: float | None = None  # needs [car]: charge to this % instead of a fixed kWh
    trip_window_hours: float = 36.0  # a trip's energy is bought in this many hours before it (not days ahead)


@dataclass
class TripCfg:
    ready_by: str = ""  # ISO date-time with or without offset, e.g. 2026-12-24T07:00
    energy_kwh: float = 0.0
    label: str = ""


@dataclass
class CalendarCfg:
    source: str = ""  # path or https URL of an .ics calendar
    refresh_minutes: int = 30
    tag: str = "offpeakev"  # events containing "offpeakev: 40 kWh" (or 80%) become trips
    buffer_minutes: int = 30  # be ready this long before the event starts
    all_day_ready_by: str = "07:00"
    allow_http: bool = False


@dataclass
class SafetyCfg:
    price_cap: float | None = None  # never pay more per kWh than this for optional charging
    on_no_prices: str = "charge_now"  # charge_now | wait
    full_detect_minutes: int = 10  # car refuses current this long while we ask for charge = full
    stall_minutes: int = 15  # charging but no energy flowing this long = stalled/full
    stall_kw: float = 0.3
    respect_manual: bool = True  # a charge someone starts after we paused it is left alone ...
    manual_max_hours: float = 6.0  # ... for at most this long
    power_derate: float = 0.9  # plan with this share of the power (taper, safety)
    tick_seconds: int = 60
    bridge_gap_minutes: int = 15  # keep charging through pauses shorter than this (spares the charger's relay)
    min_switch_minutes: int = 10  # at least this long between switching on and off, to spare the relay
    command_grace_seconds: int = 180  # a charger may take this long to show the effect of a command
    unreachable_warn_after: int = 3  # consecutive failed reads before a warning
    prices_stale_hours: float = 6.0
    plug_warn_hours: float = 12.0  # warn when a hard goal is this close and no car is plugged in
    release_on_exit: bool = True  # on clean shutdown, let the charger charge normally again


@dataclass
class CarCfg:
    adapter: str = "none"  # none | ha_sensor   (OFF by default; no car login is ever needed)
    battery_kwh: float = 0.0
    options: dict[str, Any] = field(default_factory=dict)


@dataclass
class NotifyCfg:
    ntfy_url: str = ""  # e.g. https://ntfy.sh/your-secret-topic ; empty = log and status.json only
    token_env: str = ""
    allow_http: bool = False  # only for your own server at home
    cooldown_minutes: int = 360


@dataclass
class DashboardCfg:
    enabled: bool = False
    host: str = "127.0.0.1"  # this computer only; 0.0.0.0 = everyone on your home network can look
    port: int = 8321
    allowed_names: list[str] = field(default_factory=list)  # other names you reach it by, such as "pi.home"
    only_from: str = ""  # answer this one address only: a proxy that checks who is looking, and may show it in a frame


@dataclass
class Config:
    timezone: str = "Europe/Stockholm"
    state_dir: str = "~/.local/state/offpeakev"
    prices: PricesCfg = field(default_factory=PricesCfg)
    charger: ChargerCfg = field(default_factory=ChargerCfg)
    schedule: ScheduleCfg = field(default_factory=ScheduleCfg)
    trips: list[TripCfg] = field(default_factory=list)
    calendar: CalendarCfg = field(default_factory=CalendarCfg)
    safety: SafetyCfg = field(default_factory=SafetyCfg)
    car: CarCfg = field(default_factory=CarCfg)
    notify: NotifyCfg = field(default_factory=NotifyCfg)
    dashboard: DashboardCfg = field(default_factory=DashboardCfg)

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def state_path(self) -> Path:
        return Path(os.path.expanduser(self.state_dir))


def _check_type(path: str, name: str, value: Any, typ: Any) -> Any:
    t = str(typ)
    if "float" in t and "str" not in t.replace("str |", ""):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(f"{path}{name}: expected a number, got {value!r}")
        if not math.isfinite(value):
            raise ConfigError(f"{path}{name}: {value} is not a usable number")
        return float(value)
    if t in ("int", "<class 'int'>"):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(f"{path}{name}: expected a whole number, got {value!r}")
    elif t in ("bool", "<class 'bool'>"):
        if not isinstance(value, bool):
            raise ConfigError(f"{path}{name}: expected true or false, got {value!r}")
    elif t in ("str", "<class 'str'>"):
        if not isinstance(value, str):
            raise ConfigError(f"{path}{name}: expected text in quotes, got {value!r}")
    return value


def _build(cls, data: dict, path: str = ""):
    if not isinstance(data, dict):
        raise ConfigError(f"{path.rstrip('.')}: expected a table")
    fields = {f.name: f for f in dataclasses.fields(cls)}
    unknown = set(data) - set(fields)
    if unknown:
        raise ConfigError(
            f"unknown setting(s) in [{path.rstrip('.') or 'top level'}]: {', '.join(sorted(unknown))}"
            f" (valid: {', '.join(sorted(fields))})"
        )
    hints = {f.name: f.type for f in dataclasses.fields(cls)}
    kwargs = {}
    for k, v in data.items():
        kwargs[k] = _check_type(path, k, v, hints[k]) if k != "options" else v
    return cls(**kwargs)


def parse_time(text: str, where: str) -> time:
    try:
        h, m = text.split(":")
        return time(int(h), int(m))
    except (ValueError, AttributeError):
        raise ConfigError(f'{where}: expected a time like "07:00", got {text!r}') from None


def parse_dt(text: str, tz: ZoneInfo, where: str) -> datetime:
    try:
        d = datetime.fromisoformat(text)
    except (ValueError, TypeError):
        raise ConfigError(f"{where}: expected a date-time like 2026-12-24T07:00, got {text!r}") from None
    return d.replace(tzinfo=tz) if d.tzinfo is None else d


def from_dict(raw: dict) -> Config:
    raw = dict(raw)
    top = {k: raw.pop(k) for k in list(raw) if k in ("timezone", "state_dir")}
    cfg = Config(**{k: _check_type("", k, v, str) for k, v in top.items()})
    simple = {
        "prices": ("prices", PricesCfg),
        "schedule": ("schedule", ScheduleCfg),
        "calendar": ("calendar", CalendarCfg),
        "safety": ("safety", SafetyCfg),
        "notify": ("notify", NotifyCfg),
        "dashboard": ("dashboard", DashboardCfg),
    }
    for key, (attr, cls) in simple.items():
        if key in raw:
            setattr(cfg, attr, _build(cls, raw.pop(key), f"{key}."))
    for key, attr, cls in (("charger", "charger", ChargerCfg), ("car", "car", CarCfg)):
        if key in raw:
            if not isinstance(raw[key], dict):
                raise ConfigError(f"{key}: expected a table, written as [{key}]")
            tbl = dict(raw.pop(key))
            opts: dict[str, Any] = {}
            kind = tbl.get(
                "type" if key == "charger" else "adapter", getattr(cfg, attr).type if key == "charger" else ""
            )
            sub = tbl.get(kind) if isinstance(kind, str) else None
            if isinstance(sub, dict):
                opts = tbl.pop(kind)
            # reject sub-tables for adapters that are not selected (typos / forgotten switch)
            stray = [k for k, v in tbl.items() if isinstance(v, dict)]
            if stray:
                raise ConfigError(
                    f"[{key}.{stray[0]}] is set but {key} type is {tbl.get('type', tbl.get('adapter'))!r}"
                )
            obj = _build(cls, tbl, f"{key}.")
            obj.options = opts
            setattr(cfg, attr, obj)
    if "trip" in raw:
        if not isinstance(raw["trip"], list):
            raise ConfigError("trip: write each trip under its own [[trip]] heading (double brackets)")
        cfg.trips = [_build(TripCfg, t, "trip.") for t in raw.pop("trip")]
    if raw:
        raise ConfigError(f"unknown section(s): {', '.join(sorted(raw))}")
    validate(cfg)
    return cfg


# (section, setting): lowest, highest. A value outside would silently switch off a safety rule or never make sense.
RANGES = {
    ("prices", "multiplier"): (0.01, 1000),
    ("prices", "add"): (-1000, 1000),
    ("prices", "refresh_minutes"): (5, 360),  # at least 5: be kind to free price services
    ("charger", "power_kw"): (0.5, 350),
    ("schedule", "energy_kwh"): (0, 1000),
    ("schedule", "trip_window_hours"): (1, 168),
    ("calendar", "refresh_minutes"): (5, 360),
    ("calendar", "buffer_minutes"): (0, 1440),
    ("safety", "price_cap"): (0, 100000),
    ("safety", "full_detect_minutes"): (2, 120),
    ("safety", "stall_minutes"): (5, 120),
    ("safety", "stall_kw"): (0.05, 1.3),
    ("safety", "manual_max_hours"): (0.25, 168),
    ("safety", "power_derate"): (0.1, 1.0),
    ("safety", "tick_seconds"): (10, 300),
    ("safety", "bridge_gap_minutes"): (0, 120),
    ("safety", "min_switch_minutes"): (0, 30),
    ("safety", "command_grace_seconds"): (0, 1800),
    ("safety", "unreachable_warn_after"): (1, 60),
    ("safety", "prices_stale_hours"): (1, 48),
    ("safety", "plug_warn_hours"): (0, 168),
    ("car", "battery_kwh"): (0, 1000),
    ("notify", "cooldown_minutes"): (5, 10080),
    ("dashboard", "port"): (0, 65535),  # 0 = any free port
}


def validate(cfg: Config) -> None:
    euro = cfg.prices.provider in ("awattar", "entsoe")
    if euro and cfg.prices.multiplier == 1 and cfg.prices.currency not in ("", "EUR"):
        raise ConfigError(
            f"prices.currency: {cfg.prices.provider} gives prices in EUR. Remove the currency line, or set "
            f"prices.multiplier to what one euro costs in {cfg.prices.currency}"
        )
    if not cfg.prices.currency:
        cfg.prices.currency = "EUR" if euro else "SEK"
    if cfg.prices.minutes not in (15, 30, 60):
        raise ConfigError(f"prices.minutes must be 15, 30 or 60, got {cfg.prices.minutes}")
    for (section, name), (low, high) in RANGES.items():
        v = getattr(getattr(cfg, section), name)
        if v is not None and not low <= v <= high:
            raise ConfigError(f"{section}.{name} must be between {low:g} and {high:g}, got {v:g}")
    try:
        ZoneInfo(cfg.timezone)
    except (ZoneInfoNotFoundError, ValueError):
        if not available_timezones():
            raise ConfigError("this computer has no time zone data. Install it with: pip install tzdata") from None
        raise ConfigError(f"timezone {cfg.timezone!r} is not a valid IANA name, e.g. Europe/Stockholm") from None
    if cfg.prices.provider not in ("elprisetjustnu", "awattar", "entsoe", "static"):
        raise ConfigError(f"prices.provider {cfg.prices.provider!r}: use elprisetjustnu, awattar, entsoe or static")
    if cfg.charger.type not in ("simulated", "homeassistant", "ocpp"):
        raise ConfigError(f"charger.type {cfg.charger.type!r}: use simulated, homeassistant or ocpp")
    if cfg.safety.on_no_prices not in ("charge_now", "wait"):
        raise ConfigError("safety.on_no_prices must be charge_now or wait")
    if cfg.car.adapter not in ("none", "ha_sensor"):
        raise ConfigError("car.adapter must be none or ha_sensor")
    parse_time(cfg.schedule.ready_by, "schedule.ready_by")
    parse_time(cfg.calendar.all_day_ready_by, "calendar.all_day_ready_by")
    if cfg.schedule.target_percent is not None:
        if cfg.car.adapter == "none" or cfg.car.battery_kwh <= 0:
            raise ConfigError("schedule.target_percent needs [car] with an adapter and battery_kwh")
        if not 1 <= cfg.schedule.target_percent <= 100:
            raise ConfigError("schedule.target_percent must be between 1 and 100")
    for i, t in enumerate(cfg.trips, 1):
        parse_dt(t.ready_by, cfg.tz, f"trip #{i} ready_by")
        if not 0 < t.energy_kwh <= 1000:
            raise ConfigError(f"trip #{i}: energy_kwh must be between 0 and 1000")
    if not isinstance(cfg.dashboard.allowed_names, list) or not all(
        isinstance(n, str) for n in cfg.dashboard.allowed_names
    ):
        raise ConfigError('dashboard.allowed_names must be a list such as ["pi.home"]')
    if cfg.dashboard.only_from not in ("", "127.0.0.1", "::1") and cfg.dashboard.host in ("127.0.0.1", "localhost"):
        raise ConfigError(
            f"dashboard.only_from = {cfg.dashboard.only_from!r} cannot reach the page while host is this computer only. "
            'Set host = "0.0.0.0"; other addresses still get no answer'
        )
    if cfg.notify.ntfy_url and not cfg.notify.ntfy_url.startswith(("https://", "http://")):
        raise ConfigError("notify.ntfy_url must start with https://")
    if cfg.notify.ntfy_url.startswith("http://") and not cfg.notify.allow_http:
        raise ConfigError(
            "notify.ntfy_url is not encrypted. Use https, or allow_http = true for your own server at home"
        )


def load(path: str | os.PathLike) -> Config:
    p = Path(path).expanduser()
    try:
        raw = tomllib.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {p}  (create one with: offpeakev init)") from None
    except (OSError, UnicodeDecodeError) as e:
        raise ConfigError(f"cannot read {p}: {e}") from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{p}: not valid TOML: {e}") from None
    return from_dict(raw)
