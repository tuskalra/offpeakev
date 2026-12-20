"""The controller: one `tick()` reads the charger, updates the energy ledger, rebuilds goals and the plan, and sends at
most one command. It never raises: every failure becomes a visible warning and a safe (no-op) decision.

Safety rules: unknown never acts; no prices -> charge now (default); a goal that cannot be met is always a warning; a
charge someone else starts is respected for a bounded time; deadline beats price cap; and a pause never outlives us: it
is written to disk before it is sent, has to be renewed every round (the adapter lets it lapse if we die or cannot read
the charger) and is always taken back when the car leaves or the program stops.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

from . import calendar as cal
from . import scheduler
from .cars.base import Car
from .chargers.base import Charger, ChargerError
from .clock import Clock
from .config import Config, parse_dt, parse_time
from .model import ChargerState, Goal, Plan, Slot, Status, Warn
from .notify import Notifier
from .prices.base import PriceFeed, adjust, extend, keep_known, tidy
from .state import GoalRec, State, StateStore

log = logging.getLogger("offpeakev")
EPS = scheduler.EPS


@dataclass
class TickResult:
    now: datetime
    action: str  # start | stop | none
    reason: str
    want_on: bool
    charger: ChargerState | None
    plan: Plan
    goals: list[dict]
    warnings: list[Warn]
    prices_ok: bool = True
    extra: dict = field(default_factory=dict)


STICKY = timedelta(hours=12)  # how long a missed deadline stays visible in status.json
GAP = timedelta(minutes=10)  # not seen the charger for this long: the car may have been away meanwhile
LATEST = timedelta(hours=3)  # an energy meter that updates rarely has shown everything after this long


def _iso(d: datetime) -> str:
    return d.isoformat()


def _small(g: Goal) -> float:
    """Missing less than this is not worth a message."""
    return min(0.5, g.energy_kwh / 5)


def _since(stamp: str | None, now: datetime) -> timedelta:
    """Time since a stored time stamp; zero if there is none."""
    return now - datetime.fromisoformat(stamp) if stamp else timedelta(0)


def charger_id(cfg: Config) -> str:
    """Which charger the saved numbers belong to."""
    o = cfg.charger.options
    which = [o.get(k, "") for k in ("url", "control_entity", "charge_point_id", "connector")]
    return hashlib.sha1("|".join(map(str, [cfg.charger.type, *which])).encode()).hexdigest()[:12]


class Controller:
    def __init__(
        self,
        cfg: Config,
        charger: Charger,
        feed: PriceFeed,
        clock: Clock,
        store: StateStore,
        notifier: Notifier | None = None,
        car: Car | None = None,
    ):
        self.cfg, self.charger, self.feed, self.clock, self.store = cfg, charger, feed, clock, store
        self.notifier = notifier or Notifier(cfg.notify)
        self.car = car
        self.state: State = store.load()
        self.slots: list[Slot] = []
        self.planned_on: list[Slot] = []  # `slots`, and guesses for the hours that are not published yet
        self.prices_fetched: datetime | None = None
        self.prices_ok_at: datetime | None = None
        self.prices_error = ""
        # the last calendar that could be read, so that a restart without one does not forget a trip
        c = cfg.calendar
        self.calendar_id = hashlib.sha1(f"{c.source}|{c.tag}|{c.all_day_ready_by}|{cfg.timezone}".encode()).hexdigest()[
            :12
        ]
        same = c.source and self.state.trips_from == self.calendar_id
        self.trips: list[cal.Trip] = [cal.Trip.load(t) for t in self.state.trips] if same else []
        self.late: set[str] = set()  # trips whose buffer has begun
        self.cal_fetched: datetime | None = None
        self.cal_error = ""
        self.cal_warns: list[Warn] = []
        self.upcoming: list[Goal] = []  # trips known but not yet inside their buying window
        self.soc_known, self.soc_old = False, False
        self.soc_before: float | None = None  # a reading from before the car was plugged in: it may have less by now
        self.first_tick = True
        self.keep: set[str] = set()  # trips whose size is not known this round (no battery %): keep what we knew
        self.tight = False  # no time left to wait for the relay
        self.boost = ""  # the running boost, by its end time
        self.startup_warn = (
            [Warn("STATE_RESET", "state file was unreadable and was reset; goals are counted from zero", "warning")]
            if store.recovered_from_corrupt
            else []
        )
        me, old = charger_id(cfg), self.state
        if old.charger_id and old.charger_id != me:  # another charger: what the old one delivered is not in this car
            if old.pause_owed:
                text = "the settings name another charger now. The old one may still be paused: check it"
                self.startup_warn.append(Warn("CHARGER_CHANGED", text, "critical"))
            self.state = State(warn_sent=old.warn_sent, missed=old.missed, sticky=old.sticky, trips=old.trips)
            self.state.trips_from = old.trips_from
        self.state.charger_id = me
        if hasattr(charger, "session_mark") and self.state.session_mark:
            charger.session_mark = self.state.session_mark  # so that it can go on counting where it was

    # ---- inputs -------------------------------------------------------------------------------------------------------
    async def _refresh_prices(self, now: datetime) -> None:
        due = self.prices_fetched is None or now - self.prices_fetched >= timedelta(
            minutes=self.cfg.prices.refresh_minutes
        )
        covers_now = any(s.start <= now < s.end for s in self.slots)
        if not (due or not covers_now):
            return
        if self.prices_fetched is not None and not covers_now and now - self.prices_fetched < timedelta(minutes=5):
            return  # do not hammer a service that is down
        self.prices_fetched = now
        try:
            fresh = tidy(await self.feed.fetch(now))
            fresh = adjust(fresh, self.cfg.prices.multiplier, self.cfg.prices.add)
            self.slots = keep_known(fresh, self.slots, now)
            self.prices_ok_at, self.prices_error = now, ""
        except Exception as e:  # noqa: BLE001 - any feed problem must degrade, never crash
            self.prices_error = str(e) or e.__class__.__name__
            log.warning("price fetch failed: %s", self.prices_error)

    async def _refresh_calendar(self, now: datetime) -> None:
        if not self.cfg.calendar.source:
            return
        if self.cal_fetched and now - self.cal_fetched < timedelta(minutes=self.cfg.calendar.refresh_minutes):
            return
        self.cal_fetched = now
        try:
            self.trips, self.cal_warns = await cal.load_trips(self.cfg.calendar, self.cfg.tz, now)
            self.cal_error = ""
            self.state.trips, self.state.trips_from = [t.dump() for t in self.trips], self.calendar_id
        except Exception as e:  # noqa: BLE001
            self.cal_error = str(e) or e.__class__.__name__
            log.warning("calendar fetch failed: %s", self.cal_error)

    async def _soc(self) -> float | None:
        if self.car is None:
            return None
        self.soc_old, self.soc_before = False, None
        try:
            soc = await self.car.battery_percent()
        except Exception:  # noqa: BLE001
            return None
        at = getattr(self.car, "read_at", None)
        if soc is not None and at and self.state.soc_from and at < datetime.fromisoformat(self.state.soc_from):
            self.soc_old, self.soc_before = True, soc  # from before the last drive
            return None
        return soc

    # ---- goals --------------------------------------------------------------------------------------------------------
    async def _source_goals(self, now: datetime, warns: list[Warn]) -> list[Goal]:
        cfg, tz = self.cfg, self.cfg.tz
        out: list[Goal] = []
        soc = known = None
        self.keep, self.late = set(), set()
        st_goals = self.state.goals
        need_soc = (cfg.schedule.enabled and cfg.schedule.target_percent) or any(t.percent for t in self.trips)
        if need_soc:
            soc = await self._soc()
        s = cfg.schedule
        if s.enabled and (s.energy_kwh > 0 or s.target_percent):
            t = parse_time(s.ready_by, "schedule.ready_by")
            local = now.astimezone(tz)
            day = local.date() if local.time() < t else local.date() + timedelta(days=1)
            dl = datetime.combine(day, t, tzinfo=tz)
            kwh = s.energy_kwh
            if s.target_percent:
                known = self.state.goals.get(f"daily-{day.isoformat()}")
                if soc is None and known and known.live:
                    kwh = known.energy_kwh  # the sensor dropped out: what was needed when it last answered still counts
                    warns.append(Warn("CAR_SOC_UNKNOWN", "battery % unavailable, using its last value", "info"))
                elif soc is None:
                    if self.soc_before is not None:
                        kwh = max(kwh, (s.target_percent - self.soc_before) / 100 * cfg.car.battery_kwh)
                    warns.append(
                        Warn(
                            "CAR_SOC_UNKNOWN",
                            f"battery % {'is from before the last drive' if self.soc_old else 'unavailable'}: charging {kwh:.3g} kWh instead of to {s.target_percent:g}%",
                            "warning",
                        )
                    )
                else:
                    kwh = max(0.0, (s.target_percent - soc) / 100 * cfg.car.battery_kwh)
            live = bool(s.target_percent) and (soc is not None or bool(known and known.live))
            out.append(
                Goal(
                    f"daily-{day.isoformat()}",
                    dl,
                    kwh,
                    f"daily ready by {s.ready_by}",
                    "schedule",
                    hard=s.must_reach,
                    live=live,
                )
            )
        for i, tr in enumerate(cfg.trips, 1):
            dl = parse_dt(tr.ready_by, tz, f"trip #{i}")
            gid = f"trip-{dl.astimezone(UTC):%Y%m%dT%H%M}-{i}"
            out.append(Goal(gid, dl, tr.energy_kwh, tr.label or f"trip {dl.astimezone(tz):%a %d %b %H:%M}", "trip"))
        for tr in self.trips:
            dl = cal.deadline_for(tr, cfg.calendar)
            if dl <= now:
                dl = tr.start.astimezone(UTC)  # too late for the buffer, but they have not left yet
                self.late.add(tr.id)
            kwh = tr.energy_kwh
            if kwh is None:
                known = st_goals.get(tr.id)
                if cfg.car.battery_kwh <= 0 or self.car is None:
                    self.keep.add(tr.id)
                    warns.append(
                        Warn(
                            "CALENDAR_PERCENT_NEEDS_CAR",
                            f"'{tr.label}': a % target needs [car] (adapter + battery_kwh); "
                            "use kWh instead, e.g. offpeakev: 40 kWh",
                            "warning",
                            tr.id,
                        )
                    )
                    continue
                if soc is None and known and known.live:
                    self.keep.add(tr.id)  # what was needed when it last answered still counts
                    kwh = known.energy_kwh
                elif soc is None:
                    # Not charging at all is the worst answer. The car has what it last said, or less. If that is enough
                    # already, or it never said anything, count from empty: most cars report again once they charge.
                    need = (tr.percent - (self.soc_before or 0)) / 100 * cfg.car.battery_kwh
                    kwh = need if need > 0 else tr.percent / 100 * cfg.car.battery_kwh
                else:
                    kwh = max(0.0, (tr.percent - soc) / 100 * cfg.car.battery_kwh)
                if soc is None:
                    text = (
                        f"'{tr.label}': no battery % since the car was plugged in, so charging up to {kwh:.3g} kWh "
                        f"instead of to {tr.percent:g}% until the car reports one"
                    )
                    warns.append(Warn("CAR_SOC_UNKNOWN", text, "warning", tr.id))
            out.append(Goal(tr.id, dl, kwh, tr.label, "calendar", live=tr.energy_kwh is None))
        self.soc_known = soc is not None
        window = timedelta(hours=cfg.schedule.trip_window_hours)
        out = [g for g in out if g.deadline > now]
        self.upcoming = sorted(
            (g for g in out if g.source != "schedule" and g.id not in self.late and g.deadline - now > window),
            key=lambda g: g.deadline,
        )
        return [g for g in out if g not in self.upcoming]

    def _merge_goals(self, now: datetime, sources: list[Goal]) -> list[tuple[Goal, float]]:
        st = self.state
        waiting = {g.id for g in self.upcoming}  # moved out of the buying window: what it already got still counts
        known = {g.id for g in sources} | waiting
        for gid in list(st.goals):
            if gid not in known:
                rec = st.goals[gid]
                if datetime.fromisoformat(rec.deadline) > now and gid not in self.keep:
                    del st.goals[gid]  # cancelled by the user: forget silently
        for g in sources:
            rec = st.goals.get(g.id)
            if rec is None:
                st.goals[g.id] = GoalRec(
                    g.id,
                    _iso(g.deadline),
                    g.energy_kwh,
                    st.total_kwh + st.unmetered_kwh,
                    g.label,
                    g.hard,
                    g.source,
                    g.live,
                )
            else:
                rec.deadline, rec.label, rec.hard, rec.live = _iso(g.deadline), g.label, g.hard, g.live
                rec.energy_kwh = g.energy_kwh
                if g.live and self.soc_known:
                    rec.baseline = st.total_kwh + st.unmetered_kwh  # the battery % already includes what was delivered
        pairs = []
        for rec in st.goals.values():
            if rec.id in waiting:
                continue
            g = Goal(
                rec.id, datetime.fromisoformat(rec.deadline), rec.energy_kwh, rec.label, rec.source, rec.hard, rec.live
            )
            delivered = max(0.0, st.total_kwh - rec.baseline)
            pairs.append((g, max(0.0, rec.energy_kwh - delivered)))
        return sorted(pairs, key=lambda p: p[0].deadline)

    # ---- the tick -----------------------------------------------------------------------------------------------------
    async def tick(self) -> TickResult:
        try:
            return await self._tick()
        except Exception as e:  # noqa: BLE001 - last line of defence: log loudly, stay alive
            log.exception("unexpected error in tick")
            now = self.clock.now().astimezone(UTC)
            w = Warn("INTERNAL_ERROR", f"unexpected error this round ({e.__class__.__name__}), see the log", "critical")
            await self.notifier.warn(w, "INTERNAL_ERROR", self.state.warn_sent, now)
            return TickResult(now, "none", "internal error", False, None, Plan(), [], [w])

    async def _tick(self) -> TickResult:
        cfg, st, now = self.cfg, self.state, self.clock.now().astimezone(UTC)
        warns: list[Warn] = []
        for w in self.startup_warn:  # shown for some hours, and sent again until it arrives
            st.sticky.append({**w.as_dict(), "goal": "", "until": _iso(now + STICKY)})
        self.startup_warn = []
        sf = cfg.safety

        if self.first_tick and st.pausing and st.plugged:
            # the program died between saving and sending a pause: assume it was sent
            st.commanded, st.commanded_at, st.pause_confirmed = "off", _iso(now), False
        self.first_tick = st.pausing = False

        # 1. charger
        cs: ChargerState | None = None
        try:
            cs = await self.charger.state()
            st.unreachable = 0
        except ChargerError as e:
            st.unreachable += 1
            log.warning("charger read failed (%d): %s", st.unreachable, e)
            if st.unreachable >= sf.unreachable_warn_after:
                warns.append(
                    Warn(
                        "CHARGER_UNREACHABLE",
                        f"cannot read the charger ({e}); no commands are sent until it answers",
                        "critical",
                    )
                )
        except Exception as e:  # noqa: BLE001
            st.unreachable += 1
            log.error("charger adapter error", exc_info=True)
            warns.append(Warn("CHARGER_UNREACHABLE", f"charger adapter error: {e.__class__.__name__}", "critical"))
        if cs is not None and cs.status == Status.UNKNOWN:
            warns.append(
                Warn(
                    "CHARGER_STATE_UNKNOWN",
                    f"charger state not understood ({cs.detail or 'no detail'}); no commands are sent",
                    "critical",
                )
            )
        readable = cs is not None and cs.status != Status.UNKNOWN

        # 2. ledger and plug transitions
        if readable:
            self._update_ledger(cs, now, warns)
            st.session_mark = getattr(self.charger, "session_mark", None)

        # 3. prices, calendar
        await self._refresh_prices(now)
        await self._refresh_calendar(now)
        have_prices = any(s.end > now for s in self.slots) and any(s.start <= now < s.end for s in self.slots)
        if not have_prices:
            warns.append(
                Warn(
                    "NO_PRICES",
                    f"no price for the current hour ({self.prices_error or 'the feed has a gap'})",
                    "critical",
                )
            )
        elif self.prices_ok_at and now - self.prices_ok_at > timedelta(hours=sf.prices_stale_hours):
            warns.append(
                Warn(
                    "PRICES_STALE",
                    f"prices have not refreshed for {(now - self.prices_ok_at).total_seconds() / 3600:.0f} h ({self.prices_error})",
                    "warning",
                )
            )
        if self.cal_error:
            warns.append(
                Warn(
                    "CALENDAR_UNAVAILABLE",
                    f"calendar not readable ({self.cal_error}); trips already known are kept",
                    "warning",
                )
            )
        warns += self.cal_warns

        # 4. goals + expiry
        sources = await self._source_goals(now, warns)
        pairs = self._merge_goals(now, sources)
        self._expire_goals(now, pairs, warns)
        pairs = [(g, r) for g, r in pairs if g.deadline > now]
        for g, r in pairs:
            if g.id in self.late and r > _small(g):
                text = f"{g.label or g.id}: not ready in time, {r:.1f} kWh still missing. Charging until it starts"
                warns.append(Warn("TRIP_NOT_READY", text, "warning", g.id))
        # a car that has stopped drawing cannot be sold more energy, but its open goals stay visible
        buy = [(g, 0.0 if st.full else r) for g, r in pairs]
        total_remaining = sum(r for _, r in buy)

        # 5. plan
        power = min(cfg.charger.power_kw, st.observed_kw or cfg.charger.power_kw) * sf.power_derate
        rest = (
            timedelta(minutes=sf.min_switch_minutes) - _since(st.switched_at, now) if st.switched_at else timedelta(0)
        )
        slack = max(rest, timedelta(0)) + timedelta(seconds=sf.tick_seconds)
        self.tight = any(r > EPS and g.deadline - now - slack < timedelta(hours=r / power) for g, r in buy)
        if have_prices:
            horizon = max((g.deadline for g, _ in pairs), default=now)
            self.planned_on = extend(self.slots, horizon)
            plan = scheduler.plan(now, self.planned_on, buy, power, sf.price_cap)
        else:
            plan = Plan()
        for g, rem in buy:
            rec, skipped = st.goals[g.id], plan.skipped.get(g.id, 0.0)
            # remembered as the deadline gets closer, forgotten once the whole goal fits under the cap again
            fits = have_prices and rem > EPS and not skipped and g.id not in plan.shortfall
            rec.cap_skipped = 0.0 if fits else max(rec.cap_skipped, skipped)
        if have_prices:
            away = readable and cs.status == Status.UNPLUGGED
            soft = {g.id for g, _ in pairs if not g.hard}
            for w in plan.warnings:
                if w.code == "DEADLINE_AT_RISK" and w.goal_id in soft:
                    if away:
                        continue  # no car at home: a daily top-up that cannot happen is not news
                    if plan.shortfall.get(w.goal_id, 0.0) <= st.goals[w.goal_id].cap_skipped:
                        continue  # their own price cap, their own choice
                    w = replace(w, severity="warning")
                warns.append(w)
        elif total_remaining > EPS:
            for g, r in buy:
                if r > EPS:
                    plan.shortfall[g.id] = r

        # 6. decide
        want_on, reason = self._decide(now, plan, have_prices, total_remaining, pairs)
        ov = self.store.read_override()
        self.boost = ""
        forced = ""  # "hold" or "boost": the owner's word beats everything below
        if "hold_until" in ov and ov["hold_until"] > now:
            forced = "hold"
            want_on, reason = False, f"on hold until {ov['hold_until'].astimezone(cfg.tz):%a %H:%M}"
            if total_remaining > EPS:
                warns.append(
                    Warn("HOLD_ACTIVE", "charging is on hold by your request while goals are still open", "warning")
                )
        elif "boost_until" in ov and ov["boost_until"] > now:
            forced, self.boost = "boost", _iso(ov["boost_until"])
            want_on, reason = True, f"boost until {ov['boost_until'].astimezone(cfg.tz):%a %H:%M}"

        # 7. person-visible risks that do not come from the plan
        if readable and cs.status == Status.UNPLUGGED:
            for g, r in pairs:
                if r > EPS and g.hard and g.deadline - now <= timedelta(hours=sf.plug_warn_hours):
                    warns.append(
                        Warn(
                            "PLUG_IN_NEEDED",
                            f"{g.label or g.id}: {r:.1f} kWh needed before {g.deadline.astimezone(cfg.tz):%a %H:%M} but no car is plugged in",
                            "warning",
                            g.id,
                        )
                    )
        if not readable:
            for g, r in buy:
                if r > EPS and g.hard and g.deadline - now <= timedelta(hours=sf.plug_warn_hours):
                    warns.append(
                        Warn(
                            "DEADLINE_AT_RISK",
                            f"{g.label or g.id}: charger unavailable and {r:.1f} kWh still needed before {g.deadline.astimezone(cfg.tz):%a %H:%M}",
                            "critical",
                            g.id,
                        )
                    )

        # 8. act
        action = "none"
        if readable:
            action, reason, extra_w = await self._act(now, cs, want_on, reason, forced, total_remaining)
            warns += extra_w
            warns += self._stopped_drawing(pairs)
        else:
            reason = "charger not readable: no action"

        # 9. persist, notify
        st.last_tick = _iso(now)
        if readable:
            st.last_readable = _iso(now)
        st.sticky = [w for w in st.sticky if datetime.fromisoformat(w["until"]) > now]
        warns = _dedupe(warns + [Warn(w["code"], w["message"], w["severity"], w.get("goal", "")) for w in st.sticky])
        for w in warns:  # the numbers in a message change every round, so they are not part of the key
            once = STICKY if w.code in {s["code"] for s in st.sticky} else None
            await self.notifier.warn(w, f"{w.code}:{w.goal_id}:{w.severity}", st.warn_sent, now, once)
        oldest = now - max(STICKY, timedelta(minutes=cfg.notify.cooldown_minutes))
        st.warn_sent = {k: v for k, v in st.warn_sent.items() if datetime.fromisoformat(v) > oldest}
        self.store.save(st, routine=True)
        goals_view = [
            {
                "id": g.id,
                "label": g.label,
                "deadline": _iso(g.deadline),
                "remaining_kwh": round(r, 2),
                "energy_kwh": g.energy_kwh,
                "hard": g.hard,
            }
            for g, r in pairs
        ]
        res = TickResult(now, action, reason, want_on, cs, plan, goals_view, warns, have_prices)
        self.store.write_status(self.status_dict(res))
        return res

    # ---- pieces -------------------------------------------------------------------------------------------------------
    def _update_ledger(self, cs: ChargerState, now: datetime, warns: list[Warn]) -> None:
        st, cfg = self.state, self.cfg
        dt_h = min(_since(st.last_tick, now).total_seconds() / 3600, 0.25)
        gap = _since(st.last_readable, now)
        charging = cs.status == Status.CHARGING
        flowed, st.was_charging = st.plugged and st.was_charging and gap <= GAP, charging
        if cs.status == Status.UNPLUGGED:
            st.plugged, st.full, st.owned, st.commanded = False, False, True, None
            if st.unplugged_since is None:
                self._start_over()  # it may be driven, or another car may come: what was charged is gone
            st.was_full = st.not_woken = st.wake_tried = False
            st.manual_since = st.suspended_since = st.progress_at = st.ready_since = st.rate_at = None
            st.last_session_kwh = st.meter_changed_at = st.start_total_kwh = None
            st.estimated_kwh = st.guessed_kwh = st.charging_h = 0.0
            if getattr(self.charger, "session_meter", False):
                st.unmetered_kwh = 0.0  # otherwise a lifetime meter may still show it when the next car is there
            st.unplugged_since = st.unplugged_since or _iso(now)
            return
        if not st.plugged:  # new plug-in session
            if st.unplugged_since and _since(st.unplugged_since, now) > LATEST:
                st.unmetered_kwh = 0.0
            self._start_over()
            st.plugged, st.owned, st.unplugged_since = True, True, None
            st.observed_kw, st.best_kw = st.best_kw or st.observed_kw, None  # not the slow end of the last charge
            st.progress_at, st.commanded_at = _iso(now), None
        elif gap > GAP and st.full:
            st.full = st.not_woken = st.wake_tried = False  # it may have been driven while we could not look
        # A session counter that falls means another session, maybe with another car. Some chargers also start counting at
        # zero when charging is switched on or off. One fall right after our own command can be either, so it counts as
        # another car; from the second one on we know that this charger works like that.
        two_looks = timedelta(seconds=2 * cfg.safety.tick_seconds)
        fell = None not in (cs.session_kwh, st.last_session_kwh) and cs.session_kwh < st.last_session_kwh - 0.05
        if fell and gap <= max(two_looks, timedelta(minutes=3)) and st.commanded_at:
            if _since(st.commanded_at, now) <= max(two_looks, timedelta(minutes=3)):
                if st.commanded == "on" or not charging:  # charging although we just paused: plugged in again
                    st.counter_restarts += 1
                    fell = st.counter_restarts < 2
        if fell:
            st.commanded = st.commanded_at = st.manual_since = None  # plugged in again meanwhile: a new session
            st.owned, st.estimated_kwh, st.guessed_kwh, st.unmetered_kwh = True, 0.0, 0.0, 0.0
            self._start_over()
        if gap > timedelta(minutes=5):
            st.progress_at = _iso(now)  # no news during an outage says nothing about the car

        if charging or flowed:
            st.charging_h += dt_h
        if gap > GAP and cs.session_kwh is None:  # no counter to bridge the time nobody looked
            st.last_session_kwh = st.meter_changed_at = None
            st.estimated_kwh = st.guessed_kwh = st.unmetered_kwh = st.charging_h = 0.0

        # `total_kwh` = what the counter showed + `estimated_kwh` for the time the counter could not be read
        delta = 0.0
        if cs.session_kwh is not None:
            prev, guess = st.last_session_kwh, st.estimated_kwh
            if flowed:
                st.unmetered_kwh += self._rate(cs) * dt_h
            if prev is None or cs.session_kwh != prev:
                # a counter that went down (or is first seen) restarted: everything it shows now is new energy
                delta = cs.session_kwh - prev if prev is not None and cs.session_kwh >= prev else cs.session_kwh
                # Sanity: more energy than the charger can physically deliver since the counter last moved is not
                # energy. It is a lifetime meter seen for the first time, or a wrong unit. And a counter that is new to
                # us is only believed if the charger says it counts this session, or if it matches the power we measured.
                elapsed = _since(st.meter_changed_at or st.last_tick, now).total_seconds() / 3600
                if prev is None:
                    elapsed, seen = st.charging_h, st.estimated_kwh
                    matches = st.guessed_kwh == 0 and seen * 0.8 - 0.2 <= delta <= seen * 1.2 + 0.2
                    st.lifetime_meter = not (matches or getattr(self.charger, "session_meter", False))
                    if not getattr(self.charger, "session_meter", False):
                        delta = min(delta, seen)  # it may be a lifetime meter that happens to be close
                late = st.unmetered_kwh if prev is not None else 0.0  # old readings: it flowed, and is only shown now
                if delta > cfg.charger.power_kw * 1.25 * elapsed + late + 0.2 or (prev is None and st.lifetime_meter):
                    if prev is not None:
                        warns.append(
                            Warn(
                                "METER_IMPLAUSIBLE",
                                f"the energy meter jumped {delta:.1f} kWh, more than possible: ignored "
                                "(check energy_unit and power_kw)",
                                "warning",
                            )
                        )
                    else:
                        st.lifetime_meter = True
                        st.total_kwh -= st.guessed_kwh  # what was measured still counts, what was only guessed does not
                    delta = 0.0
                else:
                    st.total_kwh -= st.estimated_kwh  # the counter includes what we had to guess
                if prev is not None:  # some meters report old readings: what is still missing will show up later
                    late = st.unmetered_kwh - max(0.0, delta - guess)
                    st.unmetered_kwh = min(max(0.0, late), self._rate(cs) / 2)
                st.estimated_kwh = st.guessed_kwh = 0.0
                st.last_session_kwh, st.meter_changed_at = cs.session_kwh, _iso(now)
            elif not flowed and st.meter_changed_at and _since(st.meter_changed_at, now) > LATEST:
                st.unmetered_kwh = 0.0  # it would have arrived by now
            st.total_kwh += delta
        elif charging and flowed:
            kw = cs.power_kw if cs.power_kw is not None else cfg.charger.power_kw * cfg.safety.power_derate
            delta = kw * dt_h
            st.total_kwh += delta
            st.estimated_kwh += delta  # if there is a counter, it will tell the truth when it can be read
            if cs.power_kw is None or cs.stale:
                st.guessed_kwh += delta
        if gap > GAP:
            # Nobody looked, so the car may have been driven and plugged in again. Since it was last plugged in, it
            # cannot have received more than the session counter shows. Without such a counter: count from zero.
            sure = cs.session_kwh if cs.session_kwh is not None and not st.lifetime_meter else 0.0
            self._start_over(sure)
        for rec in st.goals.values():  # a corrected estimate may have lowered the ledger
            rec.baseline = min(rec.baseline, st.total_kwh + st.unmetered_kwh)
        if st.guessed_kwh > (0 if cs.power_kw is not None else 0.1):
            # Expected with a charger that has no readings at all, and then the owner knows. A reading that stopped is news.
            text = f"{st.guessed_kwh:.1f} kWh is a guess, because the charger sends no new readings. Check the car"
            warns.append(Warn("ENERGY_ESTIMATED", text, "warning" if cs.power_kw is not None else "info"))
        if delta >= 0.005:
            st.progress_at = _iso(now)
            st.not_woken = False
            if st.full and charging:
                st.full = False  # it draws again, so it was not full after all
        if not charging:
            st.progress_at = _iso(now)  # the stall clock only runs while charging
            if st.commanded == "off":
                st.pause_confirmed = True
        self._observe_power(cs, now, delta)

    def _rate(self, cs: ChargerState) -> float:
        if cs.power_kw:
            return cs.power_kw
        return min(self.cfg.charger.power_kw, self.state.observed_kw or self.cfg.charger.power_kw)

    def _start_over(self, sure: float = 0.0) -> None:
        """The car may have been driven since we last looked: only `sure` kWh is certain to be in it, and only a battery
        % that the car reports from now on is believed."""
        st = self.state
        st.soc_from = _iso(self.clock.now())
        now = self.clock.now()
        over = {k for k, rec in st.goals.items() if datetime.fromisoformat(rec.deadline) <= now}  # still to be judged
        st.goals = {k: rec for k, rec in st.goals.items() if not rec.live or k in over}
        for rec in (rec for k, rec in st.goals.items() if k not in over):
            rec.baseline = max(rec.baseline, st.total_kwh + (0.0 if sure else st.unmetered_kwh) - sure)

    def _observe_power(self, cs: ChargerState, now: datetime, delta: float) -> None:
        """Learn what the car really draws: a plug-in hybrid on an 11 kW charger may take 3.7 kW."""
        st = self.state
        kw = None
        if cs.status != Status.CHARGING:
            st.rate_at = None
        elif cs.power_kw is not None:
            kw = cs.power_kw  # also a stale one: some sensors only speak when the value changes
        elif cs.session_kwh is not None and delta > 0:  # no power sensor: measure with the energy counter
            hours = _since(st.rate_at, now).total_seconds() / 3600
            if hours >= 1 / 6:
                kw = (st.total_kwh - st.rate_kwh) / hours
            if st.rate_at is None or kw is not None:
                st.rate_at, st.rate_kwh = _iso(now), st.total_kwh
        if kw is not None and kw >= 1.0:
            st.observed_kw = kw if st.observed_kw is None else 0.8 * st.observed_kw + 0.2 * kw
            st.best_kw = max(st.best_kw or 0.0, st.observed_kw)

    def _decide(self, now, plan: Plan, have_prices: bool, remaining: float, pairs) -> tuple[bool, str]:
        sf = self.cfg.safety
        if remaining <= EPS:
            return False, "full / no open goal: nothing to buy" if self.state.full else "no open goal: nothing to buy"
        if not have_prices:
            if sf.on_no_prices == "charge_now":
                return True, "no prices: charging now to protect the deadline"
            return False, "no prices: waiting (on_no_prices = wait)"
        if plan.is_on(now):
            a = next(a for a in plan.allocations if a.start <= now < a.end)
            return True, f"cheap hour: {a.price:.2f} {self.cfg.prices.currency}/kWh"
        nxt = next((a for a in plan.allocations if a.start > now), None)
        bridge = nxt and nxt.start - now <= timedelta(minutes=sf.bridge_gap_minutes) and not self._over_cap(now)
        if bridge and self.state.commanded == "on":
            return True, f"short pause until {nxt.start.astimezone(self.cfg.tz):%H:%M}: keep charging"
        if nxt:
            return (
                False,
                f"waiting for a cheaper hour, next at {nxt.start.astimezone(self.cfg.tz):%a %H:%M} ({nxt.price:.2f})",
            )
        return False, "waiting: nothing scheduled"

    def _over_cap(self, now: datetime) -> bool:
        cap = self.cfg.safety.price_cap
        return cap is not None and any(s.price > cap for s in self.slots if s.start <= now < s.end)

    def _expire_goals(self, now: datetime, pairs, warns: list[Warn]) -> None:
        st = self.state
        for g, r in pairs:
            if g.deadline <= now:
                rec = st.goals.get(g.id)
                # an optional goal left unfilled because of the owner's own price cap is their choice, not a fault
                capped = rec.cap_skipped if rec and not g.hard else 0.0
                took_all = st.full and not st.not_woken  # the car itself stopped: most likely it is full
                key = f"{g.id}@{_iso(g.deadline)}"  # an event that was moved can be missed again
                if (
                    r - capped > _small(g)
                    and (g.hard or st.plugged)
                    and key not in st.missed
                    and (g.hard or not took_all)
                ):
                    st.missed.append(key)
                    w = Warn(
                        "DEADLINE_MISSED",
                        f"{g.label or g.id}: deadline passed with {r:.1f} kWh not delivered"
                        + (" (the car had stopped drawing: full, or its own limit)" if took_all else ""),
                        "critical" if g.hard else "warning",
                        key,
                    )
                    st.sticky.append({**w.as_dict(), "goal": key, "until": _iso(now + STICKY)})
                st.goals.pop(g.id, None)
        st.missed = st.missed[-50:]

    async def _act(
        self, now, cs: ChargerState, want_on: bool, reason: str, forced: str, remaining: float
    ) -> tuple[str, str, list[Warn]]:
        warns: list[Warn] = []
        try:
            action, reason = await self._act_inner(now, cs, want_on, reason, forced, remaining, warns)
            self.state.command_failures = 0
            return action, reason, warns
        except Exception as e:  # noqa: BLE001 - whatever the adapter throws, the command did not work
            if not isinstance(e, ChargerError):
                log.error("charger adapter error", exc_info=True)
            why = str(e) if isinstance(e, ChargerError) else e.__class__.__name__
            st = self.state
            st.command_failures += 1
            log.warning("command failed (%d): %s", st.command_failures, why)
            if st.command_failures >= self.cfg.safety.unreachable_warn_after:
                warns.append(
                    Warn("COMMAND_FAILING", f"the charger rejects commands ({why}); retrying every round", "critical")
                )
            return "none", f"command failed: {why}", warns

    async def _act_inner(
        self, now, cs: ChargerState, want_on: bool, reason: str, forced: str, remaining: float, warns: list[Warn]
    ) -> tuple[str, str]:
        st, sf = self.state, self.cfg.safety
        if cs.status == Status.UNPLUGGED:
            if st.pause_owed:
                await self._release_charger()  # never leave a charger switched off behind a car that has gone
                st.pause_owed = False
            return "none", "no car plugged in"
        if cs.status == Status.FAULT:
            warns.append(Warn("CHARGER_FAULT", f"charger reports a fault ({cs.detail}); no commands sent", "critical"))
            return "none", "charger fault"
        charging = cs.status == Status.CHARGING
        if self.boost and self.boost != st.boost_tried and st.full and not charging:
            # "charge now" also means: try again a car that had stopped (its own limit may have been raised)
            await self.charger.start()
            st.boost_tried, st.commanded, st.commanded_at, st.switched_at = self.boost, "on", _iso(now), _iso(now)
            st.full = st.not_woken = st.wake_tried = False
            st.suspended_since, st.progress_at, st.start_total_kwh = None, _iso(now), st.total_kwh
            return "start", reason

        # a pause that was not renewed in time has lapsed by design: the charger resumed by itself, nobody started it
        lapse = getattr(self.charger, "pause_lapse", None)
        if charging and st.commanded == "off" and lapse and _since(st.pause_renewed_at, now) > lapse * 0.6:
            log.info("our pause lapsed while offpeakev was away")
            st.commanded, st.commanded_at, st.manual_since, st.owned = None, None, None, True

        # has the car stopped drawing?
        why = ""
        if cs.status == Status.SUSPENDED_BY_CAR and not st.held:
            st.suspended_since = st.suspended_since or _iso(now)
            if _since(st.suspended_since, now) >= timedelta(minutes=sf.full_detect_minutes):
                why = "the car stopped drawing current"
        else:
            st.suspended_since = None
        if charging and (cs.session_kwh is not None or cs.power_kw is not None):
            # energy counters may move only once an hour, so without a power reading wait much longer
            kw = None if cs.stale else cs.power_kw  # an old reading says nothing about now
            limit = timedelta(minutes=sf.stall_minutes * (10 if kw is None else 1))
            idle = _since(st.progress_at, now)
            if idle >= limit and (kw is None or kw < sf.stall_kw):
                why = f"charging but no energy for {idle.total_seconds() / 60:.0f} min"
        if why and not st.full:
            asleep = (
                st.start_total_kwh is not None and st.total_kwh - st.start_total_kwh < 0.05 and not st.was_full
            )  # it took nothing at all since we resumed: cars sometimes sleep through it
            if asleep and not st.wake_tried and remaining > 0.5:
                await self._pause(now)
                st.wake_tried, st.suspended_since, st.switched_at = True, None, None
                return "stop", "the car did not wake up: pausing and resuming once more"
            st.full, st.was_full, st.not_woken = True, True, asleep
            log.info("car considered full: %s", why)
        if st.full and not (forced == "hold" and charging):
            # Leave the charger enabled: if the car wants more after all it can take it, and we then see it is not full.
            return "none", "the car stopped drawing (full, or its own limit): nothing more to buy"

        # a charge someone started: after our pause, or after the charger had been waiting for a while
        in_grace = bool(st.commanded_at) and _since(st.commanded_at, now) < timedelta(seconds=sf.command_grace_seconds)
        ignored_pause = charging and st.commanded == "off" and not in_grace and not st.pause_confirmed
        by_hand = charging and (
            (st.commanded == "off" and not in_grace and st.pause_confirmed)
            or (st.commanded is None and _since(st.ready_since, now) >= timedelta(minutes=15))
        )
        if cs.status == Status.READY and st.commanded is None:
            st.ready_since = st.ready_since or _iso(now)
        else:
            st.ready_since = None
        if by_hand and sf.respect_manual and not st.manual_since:
            st.manual_since, st.owned = _iso(now), False
        if st.manual_since:
            over = _since(st.manual_since, now) > timedelta(hours=sf.manual_max_hours)
            if not charging or over or forced == "hold":
                st.manual_since, st.owned, st.commanded = None, True, None
            else:
                st.pause_owed = False  # they switched it on: there is no pause of ours left to undo
                until = datetime.fromisoformat(self.state.manual_since) + timedelta(hours=sf.manual_max_hours)
                warns.append(
                    Warn(
                        "MANUAL_CHARGE",
                        "someone started this charge: leaving it alone until it stops, at the latest until "
                        f"{until.astimezone(self.cfg.tz):%a %H:%M}",
                        "info",
                    )
                )
                return "none", "manual charge in progress: left alone"
        if ignored_pause:
            warns.append(
                Warn(
                    "PAUSE_NO_EFFECT",
                    "the charger accepted the pause but keeps charging: check the control settings. Retrying",
                    "warning",
                )
            )

        recently = st.switched_at is not None and _since(st.switched_at, now) < timedelta(minutes=sf.min_switch_minutes)
        paused = cs.status in (Status.READY, Status.SUSPENDED_BY_CHARGER) or (
            cs.status == Status.SUSPENDED_BY_CAR and st.held  # some chargers call our own pause this
        )
        if want_on and paused:
            if st.commanded == "on":
                if not in_grace:
                    st.start_attempts += 1
                if st.start_attempts >= 2:
                    warns.append(
                        Warn(
                            "START_NO_EFFECT",
                            "the charger accepted the start but is not charging: it may need a replug, "
                            "an authorisation, or it is held by its own schedule. Retrying.",
                            "critical",
                        )
                    )
                if in_grace:
                    return "none", reason + " (waiting for the charger to react)"
            elif recently and not forced and not self.tight:
                await self._renew_pause(now)
                return "none", reason + " (switched a moment ago, sparing the relay)"
            await self.charger.start()
            if st.commanded != "on":
                st.start_total_kwh = st.total_kwh
            st.commanded, st.commanded_at, st.switched_at = "on", _iso(now), _iso(now)
            st.manual_since = None  # `pause_owed` stays until we see it charge: an accepted start is only a promise
            return "start", reason
        if charging:
            st.start_attempts = 0
        if want_on and charging:
            if st.commanded == "off":  # our pause was sent and may still be on its way: take it back
                await self.charger.start()
                st.commanded, st.commanded_at, st.switched_at = "on", _iso(now), _iso(now)
                return "start", reason
            if st.commanded != "on":
                st.commanded, st.commanded_at = "on", _iso(now)
            # It charges, so our pause is over. But a pause that was never seen may still arrive, so wait for that one.
            if st.pause_confirmed or _since(st.pause_renewed_at, now) > (lapse or timedelta(minutes=30)):
                st.pause_owed = False
            return "none", reason
        if not want_on and charging and st.owned:
            if recently and not forced and st.commanded == "on" and remaining > EPS and not self._over_cap(now):
                return "none", reason + " (switched a moment ago, sparing the relay)"
            if st.commanded == "off" and in_grace:  # chargers behind a cloud need a minute or two: do not pile up stops
                await self._renew_pause(now)
                return "none", reason + " (waiting for the charger to react)"
            if ignored_pause and _since(st.pause_renewed_at, now) < timedelta(minutes=5):
                return "none", reason + " (the charger ignores the pause)"
            await self._pause(now)
            return "stop", reason
        if not want_on:
            await self._renew_pause(now)
        return "none", reason

    async def _pause(self, now: datetime) -> None:
        st = self.state
        st.pause_owed = st.pausing = True
        self.store.save(st)  # first on disk: if we die right after the command, the next start knows about it
        await self.charger.stop()
        if st.commanded != "off":
            st.commanded_at = st.switched_at = _iso(now)  # repeats do not extend the grace period
            st.pause_confirmed = False
        st.commanded, st.pause_renewed_at, st.pausing = "off", _iso(now), False

    async def _renew_pause(self, now: datetime) -> None:
        """Pauses run out by themselves unless renewed. Only called when the charger could be read and has no fault."""
        if self.state.held:
            if hasattr(self.charger, "keep_paused"):
                await self.charger.keep_paused()
            self.state.pause_renewed_at = _iso(now)

    async def _release_charger(self) -> None:
        await getattr(self.charger, "release", self.charger.start)()

    def _stopped_drawing(self, pairs) -> list[Warn]:
        """The car stopped before a goal was met. Nobody but the car knows why, so say so for as long as it lasts."""
        st, out = self.state, []
        if not st.full:
            return out
        for g, left in pairs:
            if left <= _small(g):
                continue
            what = f"{g.label or g.id}: {left:.1f} of {g.energy_kwh:.1f} kWh not delivered. "
            if st.not_woken:
                out.append(
                    Warn(
                        "CAR_NOT_DRAWING",
                        what + "The car took nothing after the pause, also after a second try. If it is not full, "
                        "unplug it and plug it in again",
                        "warning",
                        g.id,
                    )
                )
            else:
                out.append(
                    Warn(
                        "CAR_STOPPED_EARLY",
                        what
                        + "The car stopped by itself: it is full, or its own charge limit or schedule holds it back",
                        "warning" if g.hard else "info",
                        g.id,
                    )
                )
        return out

    async def release(self) -> None:
        """On clean shutdown: take back our pause, whatever state the charger reports, so a car is never left paused."""
        if not self.cfg.safety.release_on_exit or not self.state.pause_owed:
            return
        try:
            await self._release_charger()
            self.state.commanded = "on"  # `pause_owed` stays until the next start sees it charge
            self.store.save(self.state)
            log.info("released the charger on exit")
        except Exception as e:  # noqa: BLE001
            log.error(
                "could not release the charger on exit, it may still be paused: %s",
                e if isinstance(e, ChargerError) else e.__class__.__name__,
            )

    def status_dict(self, r: TickResult) -> dict:
        tz = self.cfg.tz
        return {
            "version": 1,
            "updated": _iso(r.now),
            "action": r.action,
            "reason": r.reason,
            "want_charging": r.want_on,
            "charger": None
            if r.charger is None
            else {
                "status": r.charger.status.value,
                "power_kw": r.charger.power_kw,
                "session_kwh": r.charger.session_kwh,
                "detail": r.charger.detail,
            },
            "car_stopped_drawing": self.state.full,
            "goals": r.goals,
            "upcoming": [
                {"label": g.label, "deadline": _iso(g.deadline), "energy_kwh": g.energy_kwh} for g in self.upcoming
            ],
            "plan": [
                {
                    "start": a.start.astimezone(tz).isoformat(),
                    "end": a.end.astimezone(tz).isoformat(),
                    "kwh": round(a.kwh, 2),
                    "price": round(a.price, 4),
                    "goal": a.goal_id,
                    "estimated": a.estimated,
                }
                for a in r.plan.allocations
            ],
            "plan_cost": round(r.plan.cost, 2),
            "prices": {
                "ok": r.prices_ok,
                "last_ok": None if not self.prices_ok_at else _iso(self.prices_ok_at),
                "error": self.prices_error,
                "provider": self.feed.name,
            },
            "warnings": [w.as_dict() for w in r.warnings],
            "energy_ledger_kwh": round(self.state.total_kwh, 3),
        }


def _dedupe(ws: list[Warn]) -> list[Warn]:
    seen, out = set(), []
    for w in ws:
        k = (w.code, w.message, w.goal_id)
        if k not in seen:
            seen.add(k)
            out.append(w)
    return out
