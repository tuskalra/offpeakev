"""`offpeakev demo`: one simulated evening-to-morning with a pretend car. No hardware, no accounts, no network
(unless --live-prices). The planner and controller are the real ones; the charger, car and clock are pretend."""

from __future__ import annotations

import tempfile
import webbrowser
from datetime import datetime, time, timedelta
from pathlib import Path

from . import config as cfgmod
from .build import build_feed
from .chargers.simulated import SimulatedCharger
from .clock import FakeClock
from .controller import Controller
from .dashboard import History, document, frame, naive_cost, page
from .model import Slot
from .state import StateStore

BATTERY = 60.0
EVENT = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:demo
SUMMARY:Drive to the cabin
DESCRIPTION:offpeakev: {kwh:g} kWh
DTSTART:{start:%Y%m%dT%H%M%S}
END:VEVENT
END:VCALENDAR
"""


async def run_demo(
    live_zone: str | None = None,
    soc: float = 0.30,
    energy: float = 25.0,
    trip: float | None = None,
    plug_in: time = time(18),
    out=print,
    html: str | None = None,
    show: bool = False,
) -> int:
    with tempfile.TemporaryDirectory(prefix="offpeakev-demo-") as d:
        frames: list[dict] = []
        code, doc = await _run(Path(d), live_zone, soc, energy, trip, plug_in, out, frames)
    if doc and (html or show):
        # not in a temporary folder: some browsers (Firefox on Ubuntu) cannot read those
        target = Path(html or "offpeakev-night.html")
        target.write_text(page(doc), encoding="utf-8")
        out(f"\nThe night as a picture: {target.resolve()}")
        if show and not webbrowser.open(target.resolve().as_uri()):
            out("No browser found here: open that file yourself.")
    return code


def compared(paid: float, base: float | None) -> str:
    if base is None:
        return "."
    text = f"; charging right at plug-in would have cost {base:.2f}"
    if abs(base - paid) <= max(abs(base) / 100, 0.005):
        return text + " (about the same)."
    if paid > base:
        return text + f" ({paid - base:.2f} more than that)."
    # a percentage means nothing when a price is zero or negative
    return text + (f" ({(1 - paid / base) * 100:.0f}% less)." if paid >= 0 else f" ({base - paid:.2f} less).")


async def _run(
    folder: Path, live_zone, soc: float, energy: float, trip, plug_in: time, out, frames
) -> tuple[int, dict | None]:
    raw = {
        "timezone": "Europe/Stockholm",
        "prices": {"provider": "static", "synthetic": True, "minutes": 15},
        "charger": {"type": "simulated", "power_kw": 7.4},
        "schedule": {"ready_by": "07:00", "energy_kwh": energy, "enabled": not trip},
    }
    if live_zone:
        raw["prices"] = {"provider": "elprisetjustnu", "zone": live_zone}
    tz = cfgmod.from_dict(raw).tz
    day = datetime.now(tz).date()
    if live_zone:  # last night, because those prices are all published
        day -= timedelta(days=1)
    start = datetime.combine(day if plug_in >= time(12) else day + timedelta(days=1), plug_in, tzinfo=tz)
    ready = datetime.combine(day + timedelta(days=1), time(7), tzinfo=tz)
    if trip:  # a real calendar file, read the same way as yours would be
        ics = folder / "calendar.ics"
        ics.write_text(EVENT.format(kwh=trip, start=ready + timedelta(minutes=30)), encoding="utf-8")
        raw["calendar"] = {"source": str(ics)}
        energy = trip
    cfg = cfgmod.from_dict(raw)
    unit = "SEK" if live_zone else "kr (made-up sample prices)"
    clock = FakeClock(start)
    car = SimulatedCharger(clock, battery_kwh=BATTERY, soc=soc, max_kw=7.4)
    ctl = Controller(cfg, car, build_feed(cfg), clock, StateStore(folder))

    out(f"offpeakev demo: pretend car, {BATTERY:.0f} kWh battery at {soc:.0%}, plugged in at {start:%a %H:%M}.")
    if trip:
        out(
            f'Calendar: "Drive to the cabin", {ready + timedelta(minutes=30):%a %H:%M}, with the note "offpeakev: {trip:g} kWh".'
        )
    out(f"Goal: +{energy:g} kWh by {ready:%a %H:%M}.")
    out(
        "The pretend charger starts the moment you plug in, like most do. offpeakev pauses it and buys cheaper hours.\n"
    )

    def stamp() -> str:
        return f"{clock.now().astimezone(tz):%a %H:%M}"

    events: list[str] = []
    warned: dict[str, str] = {}
    slots: dict[datetime, Slot] = {}  # every price seen, also those dropped from memory after midnight
    paid = last_total = 0.0
    hist = History()
    first = True
    end = ready - timedelta(milliseconds=1)  # one last look just before the deadline
    looked = start
    while True:
        res = await ctl.tick()
        if res.prices_ok is False and first:
            out(f"No prices: {ctl.prices_error}")
            return 1, None
        if first:
            out("Plan made at plug-in:")
            for line in res.plan.lines(tz):
                out("  " + line)
            out("")
            first = False
        slots.update({s.start: s for s in ctl.slots})
        if res.action in ("start", "stop"):
            events.append(f"{stamp()}  {res.action.upper():5} {res.reason}  (battery {car.soc:.0%})")
        for w in res.warnings:
            if w.severity != "info" and w.code not in warned:
                warned[w.code] = w.message
                events.append(f"{stamp()}  WARN  {w.message}")
        now_slot = next((s for s in slots.values() if s.start <= looked < s.end), None)  # bought since the last look
        paid += (car.total_kwh - last_total) * (now_slot.price if now_slot else 0.0)
        last_total, looked = car.total_kwh, clock.now()
        if ctl.state.full and not any("  FULL " in e for e in events):
            events.append(f"{stamp()}  FULL  the car stopped drawing current (the charger told us, no car login)")
        hist.update(ctl, res)
        if clock.now().minute % 5 == 0 or res.action != "none" or clock.now() >= end:
            frames.append(frame(ctl, res, hist))
        if clock.now() >= end:
            break
        clock.advance(min(60, (end - clock.now()).total_seconds()))
    for e in events:
        out(e)
    delivered = car.total_kwh
    base = naive_cost(list(slots.values()), start, delivered, 7.4)
    out("")
    out(f"Delivered {delivered:.1f} kWh, battery now {car.soc:.0%}.")
    out(f"Paid {paid:.2f} {unit}" + compared(paid, base))
    out("Energy price only: no grid fee, tax or charging losses.")
    out("Warnings: " + (", ".join(warned) or "none"))
    doc = document(ctl, hist, frames, start, ready, demo="live" if live_zone else "sample")
    return (0 if delivered > 0 else 1), doc
