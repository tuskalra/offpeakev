"""`offpeakev demo`: one simulated evening-to-morning with a pretend car. No hardware, no accounts, no network
(unless --live-prices). Same controller code as the real thing, driven by a fake clock."""

from __future__ import annotations

import tempfile
from datetime import datetime, timedelta
from pathlib import Path

from . import config as cfgmod
from .chargers.simulated import SimulatedCharger
from .clock import FakeClock
from .controller import Controller
from .model import Slot
from .prices.elprisetjustnu import ElprisetJustNu
from .prices.static import StaticPrices
from .state import StateStore

BATTERY = 60.0


def naive_cost(slots: list[Slot], start: datetime, kwh: float, power: float) -> float:
    """What charging immediately at plug-in would have cost for the same energy."""
    cost, left, t = 0.0, kwh, start
    for s in sorted(slots):
        if s.end <= t or left <= 0:
            continue
        a = max(s.start, t)
        hrs = (s.end - a).total_seconds() / 3600
        take = min(left, power * hrs)
        cost += take * s.price
        left -= take
    return cost


async def run_demo(
    live_zone: str | None = None,
    soc: float = 0.30,
    energy: float = 25.0,
    trip: bool = False,
    quiet: bool = False,
    out=print,
) -> int:
    tzname = "Europe/Stockholm"
    raw = {
        "timezone": tzname,
        "prices": {"provider": "static", "synthetic": True},
        "charger": {"type": "simulated", "power_kw": 7.4},
        "schedule": {"ready_by": "07:00", "energy_kwh": energy},
    }
    cfg = cfgmod.from_dict(raw)
    tz = cfg.tz
    if live_zone:
        feed = ElprisetJustNu(live_zone, "SEK", tzname)
        # last night, because those prices are all published: yesterday 18:00 until this morning
        d = datetime.now(tz).date() - timedelta(days=1)
        start = datetime(d.year, d.month, d.day, 18, 0, tzinfo=tz)
        unit = "SEK"
    else:
        feed = StaticPrices(synthetic=True, tz=tzname, minutes=15)
        d = datetime.now(tz).date()
        start = datetime(d.year, d.month, d.day, 18, 0, tzinfo=tz)
        unit = "kr (made-up sample prices)"
    clock = FakeClock(start)
    car = SimulatedCharger(clock, battery_kwh=BATTERY, soc=soc, max_kw=7.4)
    store = StateStore(Path(tempfile.mkdtemp(prefix="offpeakev-demo-")))
    if trip:
        nxt = (start + timedelta(days=1)).astimezone(tz).replace(hour=18, minute=0)
        raw["trip"] = [{"ready_by": nxt.isoformat(), "energy_kwh": 40, "label": "trip tomorrow evening"}]
        cfg = cfgmod.from_dict(raw)
    ctl = Controller(cfg, car, feed, clock, store)
    out(
        f"offpeakev demo: pretend car {BATTERY:.0f} kWh at {soc:.0%}, plugged in at {start:%a %H:%M}. Goal: +{energy:g} kWh by 07:00."
    )
    out(
        "The charger starts charging the moment you plug in (like most do). offpeakev pauses it and buys the cheap hours.\n"
    )

    first = await ctl.tick()
    events = []
    if first.action in ("start", "stop"):
        events.append(
            f"{clock.now().astimezone(tz):%a %H:%M}  {first.action.upper():5} {first.reason}  (battery {car.soc:.0%})"
        )
    out("Plan made at plug-in:")
    for a in first.plan.allocations:
        out(
            f"  {a.start.astimezone(tz):%H:%M}-{a.end.astimezone(tz):%H:%M}  {a.kwh:4.1f} kWh at {a.price:.2f}"
            + ("  (estimate, price not published yet)" if a.estimated else "")
        )
    out("")
    paid, last_total = 0.0, 0.0
    end = start + timedelta(hours=24 if trip else 13)  # 13 h after 18:00 is 07:00, the deadline
    while clock.now() < end:
        res = await ctl.tick()
        if res.action in ("start", "stop"):
            events.append(
                f"{clock.now().astimezone(tz):%a %H:%M}  {res.action.upper():5} {res.reason}  (battery {car.soc:.0%})"
            )
        slot = next((s for s in ctl.slots if s.start <= clock.now() < s.end), None)
        paid += (car.total_kwh - last_total) * (slot.price if slot else 0.0)
        last_total = car.total_kwh
        if (
            res.charger
            and res.charger.status.value == "suspended_by_car"
            and not any("full" in e for e in events)
            and ctl.state.full
        ):
            events.append(
                f"{clock.now().astimezone(tz):%a %H:%M}  FULL  the car stopped drawing current: charger signal, no car login needed"
            )
        clock.advance(60)
    for e in events:
        out(e)
    delivered = car.total_kwh
    slots = ctl.slots
    base = naive_cost(slots, start, delivered, 7.4)
    out("")
    out(f"Delivered {delivered:.1f} kWh, battery now {car.soc:.0%}.")
    out(
        f"Paid {paid:.2f} {unit}; charging right at plug-in would have cost {base:.2f}"
        + (f" ({(1 - paid / base) * 100:.0f}% less)." if base > 0 else ".")
    )
    warn = [w for w in first.warnings if w.severity != "info"]
    out("Warnings: " + ("none" if not warn else "; ".join(f"{w.code}" for w in warn)))
    return 0 if delivered > 0 else 1
