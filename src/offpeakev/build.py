"""Turn a Config into live components. Imports of optional adapters are lazy so the core needs no dependencies."""

from __future__ import annotations

from types import UnionType
from typing import get_args, get_origin, get_type_hints

from .cars.base import Car
from .chargers.base import Charger
from .clock import Clock
from .config import Config, ConfigError, _check_type
from .prices.base import PriceFeed


def build_feed(cfg: Config) -> PriceFeed:
    p = cfg.prices
    try:
        if p.provider == "elprisetjustnu":
            from .prices.elprisetjustnu import ElprisetJustNu

            return ElprisetJustNu(p.zone, p.currency)
        if p.provider == "awattar":
            from .prices.awattar import Awattar

            return Awattar(p.zone, cfg.timezone)
        if p.provider == "entsoe":
            from .prices.entsoe import Entsoe

            return Entsoe(p.zone, p.token_env, cfg.timezone)
        from .prices.static import StaticPrices

        return StaticPrices(p.file or None, p.synthetic, cfg.timezone, p.minutes)
    except ValueError as e:
        raise ConfigError(f"[prices]: {e}") from None


def _options(cls, options: dict, where: str) -> dict:
    """The [charger.x] and [car.x] tables, checked like every other setting: "false" in quotes is not false."""
    hints = get_type_hints(cls.__init__)
    for k, v in options.items():
        if k not in hints or k in ("clock", "return"):
            raise ConfigError(f"unknown setting in [{where}]: {k}")
        kind = get_args(hints[k])[0] if isinstance(hints[k], UnionType) else hints[k]
        if get_origin(kind) is list and not (isinstance(v, list) and all(isinstance(x, str) for x in v)):
            raise ConfigError(f'{where}.{k}: expected a list such as ["a", "b"], got {v!r}')
        if get_origin(kind) is dict and not (
            isinstance(v, dict) and all(isinstance(x, list) and all(isinstance(y, str) for y in x) for x in v.values())
        ):
            raise ConfigError(f'{where}.{k}: expected lines such as charging = ["a", "b"]')
        _check_type(f"{where}.", k, v, kind)
    return options


def build_charger(cfg: Config, clock: Clock) -> Charger:
    c = cfg.charger
    try:
        if c.type == "simulated":
            from .chargers.simulated import SimulatedCharger

            return SimulatedCharger(
                clock, max_kw=c.power_kw, **_options(SimulatedCharger, c.options, "charger.simulated")
            )
        if c.type == "homeassistant":
            from .chargers.homeassistant import HomeAssistantCharger

            return HomeAssistantCharger(clock, **_options(HomeAssistantCharger, c.options, "charger.homeassistant"))
        try:
            from .chargers.ocpp import OcppCharger
        except ImportError:
            raise ConfigError(
                "charger type 'ocpp' needs the extra: pip install \".[ocpp]\" in the offpeakev folder"
            ) from None
        return OcppCharger(clock, **_options(OcppCharger, c.options, "charger.ocpp"))
    except TypeError as e:
        raise ConfigError(f"[charger.{c.type}]: {e}") from None
    except ValueError as e:
        raise ConfigError(f"[charger.{c.type}]: {e}") from None


def build_car(cfg: Config) -> Car | None:
    if cfg.car.adapter == "none":
        return None
    from .cars.ha_sensor import HaSensorCar

    try:
        return HaSensorCar(**_options(HaSensorCar, cfg.car.options, "car.ha_sensor"))
    except (TypeError, ValueError) as e:
        raise ConfigError(f"[car.ha_sensor]: {e}") from None
