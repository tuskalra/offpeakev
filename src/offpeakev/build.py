"""Turn a Config into live components. Imports of optional adapters are lazy so the core needs no dependencies."""

from __future__ import annotations

from .cars.base import Car
from .chargers.base import Charger
from .clock import Clock
from .config import Config, ConfigError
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


def build_charger(cfg: Config, clock: Clock) -> Charger:
    c = cfg.charger
    try:
        if c.type == "simulated":
            from .chargers.simulated import SimulatedCharger

            return SimulatedCharger(clock, max_kw=c.power_kw, **c.options)
        if c.type == "homeassistant":
            from .chargers.homeassistant import HomeAssistantCharger

            return HomeAssistantCharger(clock, **c.options)
        try:
            from .chargers.ocpp import OcppCharger
        except ImportError:
            raise ConfigError(
                "charger type 'ocpp' needs the extra: pip install \".[ocpp]\" in the offpeakev folder"
            ) from None
        return OcppCharger(clock, **c.options)
    except TypeError as e:
        raise ConfigError(f"[charger.{c.type}]: {e}") from None
    except ValueError as e:
        raise ConfigError(f"[charger.{c.type}]: {e}") from None


def build_car(cfg: Config) -> Car | None:
    if cfg.car.adapter == "none":
        return None
    from .cars.ha_sensor import HaSensorCar

    try:
        return HaSensorCar(**cfg.car.options)
    except (TypeError, ValueError) as e:
        raise ConfigError(f"[car.ha_sensor]: {e}") from None
