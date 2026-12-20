"""Command line: init, check, plan, run, demo, status, boost, hold, release."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import shutil
import signal
import sys
import tempfile
from datetime import datetime, time, timedelta
from importlib import resources
from pathlib import Path

from . import __version__
from . import config as cfgmod
from .build import build_car, build_charger, build_feed
from .chargers.base import ChargerError
from .clock import RealClock
from .config import Config, ConfigError
from .controller import Controller, TickResult
from .dashboard import Dashboard, History, live_document
from .model import Status, Warn
from .notify import Notifier
from .prices.base import adjust, tidy
from .state import StateStore

log = logging.getLogger("offpeakev")
DEFAULT_CONFIG = os.environ.get("OFFPEAKEV_CONFIG") or "~/.config/offpeakev/config.toml"


def _load(args) -> Config:
    return cfgmod.load(args.config)


def _fmt_plan(res: TickResult, cfg: Config) -> str:
    tz = cfg.tz
    lines = []
    if res.charger:
        c = res.charger
        lines.append(f"Charger: {c.status.value}" + (f" ({c.detail})" if c.detail else ""))
    for g in res.goals:
        dl = datetime.fromisoformat(g["deadline"]).astimezone(tz)
        lines.append(
            f"Goal: {g['label'] or g['id']}: {g['remaining_kwh']:.1f} kWh still needed before {dl:%a %d %b %H:%M}"
        )
    wins = res.plan.windows()
    if wins:
        lines.append("Planned charging:")
        lines += ["  " + ln for ln in res.plan.lines(tz, f" {cfg.prices.currency}/kWh")]
        lines.append(f"  estimated cost {res.plan.cost:.2f} {cfg.prices.currency}")
    else:
        lines.append("Planned charging: none")
    lines.append(f"Now: {'CHARGE' if res.want_on else 'WAIT'}: {res.reason}")
    for w in res.warnings:
        lines.append(f"[{w.severity.upper()}] {w.code}: {w.message}")
    return "\n".join(lines)


def cmd_init(args) -> int:
    dest = Path(args.config).expanduser()
    if dest.exists() and not args.force:
        print(f"{dest} already exists (use --force to overwrite)", file=sys.stderr)
        return 1
    dest.parent.mkdir(parents=True, exist_ok=True)
    text = resources.files("offpeakev").joinpath("example_config.toml").read_text(encoding="utf-8")
    dest.unlink(missing_ok=True)
    with open(os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
        f.write(text)  # readable only by you: a calendar link in it is a password
    print(f"wrote {dest}\nnext: offpeakev check -c {dest}")
    return 0


class _Dry:
    """Reads the charger, never commands it (used by `plan` and `check`)."""

    def __init__(self, inner):
        self.inner, self.name = inner, inner.name
        for k in ("pause_lapse", "session_meter"):  # what the controller wants to know about a charger
            if hasattr(inner, k):
                setattr(self, k, getattr(inner, k))

    async def state(self):
        return await self.inner.state()

    async def start(self):
        return None

    async def stop(self):
        return None

    async def close(self):
        return await self.inner.close()


class _Silent:
    """`plan` only looks: it sends no notifications."""

    async def warn(self, *_):
        return None


async def cmd_plan(args) -> int:
    cfg = _load(args)
    clock = RealClock()
    with tempfile.TemporaryDirectory(prefix="offpeakev-plan-") as d:  # works on a copy of the state
        tmp = StateStore(Path(d))
        for name in (tmp.path.name, tmp.override_path.name):
            if (cfg.state_path / name).is_file():
                shutil.copy(cfg.state_path / name, tmp.dir / name)
        charger = _Dry(build_charger(cfg, clock))
        ctl = Controller(cfg, charger, build_feed(cfg), clock, tmp, _Silent(), build_car(cfg))
        res = await ctl.tick()
        await charger.close()
    print(_fmt_plan(res, cfg))
    if getattr(ctl.feed, "attribution", ""):
        print(f"\nPrices: {ctl.feed.attribution}")
    return 1 if any(w.severity == "critical" for w in res.warnings) else 0


async def cmd_check(args) -> int:
    cfg = _load(args)
    feed = build_feed(cfg)
    print(f"config OK ({args.config})")
    problems = 0
    clock = RealClock()
    try:
        slots = adjust(tidy(await feed.fetch(clock.now())), cfg.prices.multiplier, cfg.prices.add)
        now = clock.now()
        cur = next((s for s in slots if s.start <= now < s.end), None)
        print(
            f"prices OK: {len(slots)} slots from {feed.name}; now {cur.price:.3f} {cfg.prices.currency}/kWh"
            if cur
            else f"prices: {len(slots)} slots but none covers now"
        )
        problems += cur is None
    except Exception as e:  # noqa: BLE001
        print(f"prices FAILED: {e}")
        problems += 1
    charger = build_charger(cfg, clock)
    try:
        st = await charger.state()
        print(f"charger OK: status={st.status.value} power_kw={st.power_kw} session_kwh={st.session_kwh} {st.detail}")
        if st.status == Status.UNKNOWN:
            print("  this state word is not in status_map, see docs/CHARGERS.md")
            problems += 1
        for p in await charger.check() if hasattr(charger, "check") else []:
            print(f"  problem: {p}")
            problems += 1
    except Exception as e:  # noqa: BLE001
        print(f"charger FAILED: {e}")
        problems += 1
    finally:
        await charger.close()
    car = build_car(cfg)
    if car:
        soc = await car.battery_percent()
        print("car battery sensor FAILED: no percentage" if soc is None else f"car battery sensor OK: {soc:g} %")
        problems += soc is None
    if cfg.calendar.source:
        from . import calendar as cal

        try:
            trips, warns = await cal.load_trips(cfg.calendar, cfg.tz, clock.now())
            print(f"calendar OK: {len(trips)} tagged event(s)")
            for w in warns:
                print(f"  [{w.severity}] {w.code}: {w.message}")
        except Exception as e:  # noqa: BLE001
            print(f"calendar FAILED: {e}")
            problems += 1
    if args.notify and cfg.notify.ntfy_url:
        sent: dict[str, str] = {}
        test = Warn("TEST", "Test message from offpeakev check", "warning")
        if await Notifier(cfg.notify).warn(test, "t", sent, clock.now()):
            print("test message sent, look at your phone")
        else:
            print("test message FAILED, see the line above")
            problems += 1
    if args.notify and not cfg.notify.ntfy_url:
        print("test message FAILED: [notify] ntfy_url is not set")
        problems += 1
    elif not cfg.notify.ntfy_url:
        print("note: no [notify] ntfy_url, so warnings reach only the log and status.json, not your phone")
    print("ALL OK" if not problems else f"{problems} problem(s)")
    return 1 if problems else 0


async def cmd_run(args) -> int:
    return await run(_load(args))


async def run(cfg: Config, notifier: Notifier | None = None) -> int:
    clock = RealClock()
    charger = build_charger(cfg, clock)
    ctl = Controller(cfg, charger, build_feed(cfg), clock, StateStore(cfg.state_path), notifier, build_car(cfg))
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
    log.info("offpeakev %s running, tick every %ss. Ctrl-C to stop.", __version__, cfg.safety.tick_seconds)
    if cfg.charger.type != "simulated" and not notifier and not cfg.notify.ntfy_url:
        log.warning("no phone alerts: set [notify] ntfy_url, or nobody sees a warning at night")
    board = hist = None
    if cfg.dashboard.enabled:
        try:
            hist = History(cfg.state_path / "history.json")
            board = Dashboard(cfg.dashboard)
            board.start()
            log.info("dashboard: %s", "through the proxy" if cfg.dashboard.only_from else board.url)
        except Exception as e:  # noqa: BLE001 - a picture is never worth an uncharged car
            board = None
            log.warning("no dashboard, port %s: %s", cfg.dashboard.port, e)
    start = getattr(charger, "start_server", None)
    if start:
        await start()
    try:
        while not stop.is_set():
            res = await ctl.tick()
            log.info("%s: %s", res.action, res.reason)
            if board:
                try:
                    hist.update(ctl, res)
                    board.show(live_document(ctl, res, hist))
                except Exception:  # noqa: BLE001 - the same: charging goes on
                    log.exception("dashboard not updated")
            try:
                await asyncio.wait_for(stop.wait(), timeout=cfg.safety.tick_seconds)
            except TimeoutError:
                pass
    finally:
        await ctl.release()
        await charger.close()
        if board:
            board.close()
            try:
                hist.save(ctl.store)
            except Exception:  # noqa: BLE001
                log.debug("history not saved", exc_info=True)
    return 0


async def cmd_status(args) -> int:
    cfg = _load(args)
    store = StateStore(cfg.state_path)

    async def stale(msg: str) -> int:
        print(f"STALE: {msg}", file=sys.stderr)
        if args.check and args.notify:
            sent = store.read_alerts()  # remembered between runs, so this does not message you every half hour
            await Notifier(cfg.notify).warn(Warn("STALE", msg, "critical"), "stale", sent, RealClock().now())
            store.write_alerts(sent)
        return 2

    try:
        data = json.loads(store.status_path.read_text())
    except (OSError, ValueError):
        return await stale("no status yet: is `offpeakev run` running?")
    try:
        age = (datetime.now().astimezone() - datetime.fromisoformat(data["updated"])).total_seconds()
    except (KeyError, TypeError, ValueError):
        return await stale("status.json is not readable")
    print(json.dumps(data, indent=2))
    if args.check:
        if age > args.max_age:
            return await stale(
                f"last update {age / 60:.0f} min ago: offpeakev is not running, so nothing is being planned"
            )
        if not args.alive and any(w["severity"] == "critical" for w in data.get("warnings", [])):
            print("CRITICAL warning present", file=sys.stderr)
            return 1
    return 0


async def cmd_override(args) -> int:
    cfg = _load(args)
    store = StateStore(cfg.state_path)
    if args.cmd != "release" and not (math.isfinite(args.hours) and 0 < args.hours <= 168):
        raise ConfigError("--hours must be more than 0 and at most 168")
    until = (datetime.now().astimezone() + timedelta(hours=args.hours)).isoformat(timespec="seconds")
    soon = "Takes effect within about a minute, if `offpeakev run` is running."
    if args.cmd == "boost":
        ov = {"boost_until": until}
        print(f"will charge until {until}. {soon}")
    elif args.cmd == "hold":
        ov = {"hold_until": until}
        print(f"will not charge until {until}. {soon}")
    else:
        ov = {}
        print(f"boost and hold cleared. {soon}")
    store.write_override(ov)
    return 0


def cmd_demo(args) -> int:
    from .demo import run_demo

    if not (0 <= args.soc <= 1 and 0 < args.energy <= 1000 and (args.trip is None or 0 < args.trip <= 1000)):
        raise ConfigError("--soc must be 0 to 1, --energy and --trip more than 0 and at most 1000")
    try:
        plug_in = time.fromisoformat(args.plug_in)
    except ValueError:
        raise ConfigError("--plug-in must be a time such as 03:00") from None
    if not (plug_in >= time(12) or plug_in < time(7)) or plug_in.tzinfo:
        raise ConfigError("--plug-in must be between 12:00 and 07:00 the next morning")
    return asyncio.run(
        run_demo(
            live_zone=args.live_prices,
            soc=args.soc,
            energy=args.energy,
            trip=args.trip,
            plug_in=plug_in,
            html=args.html,
            show=args.show,
        )
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="offpeakev", description="Charge your car in the cheapest electricity hours.")
    ap.add_argument("--version", action="version", version=f"offpeakev {__version__}")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def cfg_arg(p):
        p.add_argument("-c", "--config", default=DEFAULT_CONFIG, help=f"config file (default {DEFAULT_CONFIG})")
        return p

    p = cfg_arg(sub.add_parser("init", help="write an example config"))
    p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_init)
    p = cfg_arg(sub.add_parser("check", help="test config, prices, charger and calendar"))
    p.add_argument("--notify", action="store_true", help="also send a test message to your phone")
    p.set_defaults(fn=cmd_check)
    cfg_arg(sub.add_parser("plan", help="show what would happen now (sends no commands)")).set_defaults(fn=cmd_plan)
    cfg_arg(sub.add_parser("run", help="run the controller")).set_defaults(fn=cmd_run)
    p = cfg_arg(sub.add_parser("status", help="show the last status written by `run`"))
    p.add_argument("--check", action="store_true", help="exit non-zero if stale or critical (for monitoring)")
    p.add_argument("--alive", action="store_true", help="with --check: a critical warning is fine, stale is not")
    p.add_argument("--notify", action="store_true", help="with --check: send a phone message if stale")
    p.add_argument("--max-age", type=int, default=300, help="seconds before status counts as stale")
    p.set_defaults(fn=cmd_status)
    for name, helptext in (
        ("boost", "charge now for a while"),
        ("hold", "do not charge for a while"),
        ("release", "clear boost/hold"),
    ):
        p = cfg_arg(sub.add_parser(name, help=helptext))
        if name != "release":
            p.add_argument("--hours", type=float, default=2.0)
        else:
            p.set_defaults(hours=0)
        p.set_defaults(fn=cmd_override)
    p = sub.add_parser("demo", help="simulate a day with a pretend car: no hardware, no accounts")
    p.add_argument("--live-prices", metavar="ZONE", help="use real prices for SE1-SE4 instead of the built-in sample")
    p.add_argument("--soc", type=float, default=0.30, help="starting battery level 0-1 (default 0.30)")
    p.add_argument("--energy", type=float, default=25.0, help="kWh to add by 07:00 (default 25)")
    p.add_argument(
        "--trip",
        type=float,
        nargs="?",
        const=40.0,
        metavar="KWH",
        help="add a calendar event tomorrow morning that asks for this much (default 40)",
    )
    p.add_argument("--plug-in", default="18:00", metavar="HH:MM", help="when the car is plugged in (default 18:00)")
    p.add_argument("--show", action="store_true", help="watch the night as a picture in your browser")
    p.add_argument("--html", metavar="FILE", help="save that picture as one file you can open or share")
    p.set_defaults(fn=cmd_demo)

    args = ap.parse_args(argv)
    quiet = logging.ERROR if args.cmd in ("demo", "plan") else logging.INFO  # these print everything themselves
    logging.basicConfig(level=logging.DEBUG if args.verbose else quiet, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("websockets").setLevel(logging.INFO)  # its debug lines contain the charger's password
    try:
        r = args.fn(args)
        return asyncio.run(r) if asyncio.iscoroutine(r) else r
    except ConfigError as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2
    except (ChargerError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
