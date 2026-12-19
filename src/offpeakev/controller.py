"""The controller: one `tick()` reads the charger, updates the energy ledger, rebuilds goals and the plan, and sends at
most one command. It never raises: every failure becomes a visible warning and a safe (no-op) decision.

Safety rules (see PLAN.md): unknown never acts; no prices -> charge now (default); a goal that cannot be met is always
a warning; a charge someone else starts after we paused is respected for a bounded time; deadline beats price cap.
"""

from __future__ import annotations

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
from .prices.base import PriceFeed, adjust, extend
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


def _iso(d: datetime) -> str:
    return d.isoformat()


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
        self.prices_fetched: datetime | None = None
        self.prices_ok_at: datetime | None = None
        self.prices_error = ""
        self.trips: list[cal.Trip] = []
        self.cal_fetched: datetime | None = None
        self.cal_error = ""
        self.cal_warns: list[Warn] = []
        self.upcoming: list[Goal] = []  # trips known but not yet inside their buying window
        self.keep_calendar = False  # calendar or battery sensor unreadable: keep the trips we know
        self.startup_warn = (
            [Warn("STATE_RESET", "state file was unreadable and was reset; goals are counted from zero", "warning")]
            if store.recovered_from_corrupt
            else []
        )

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
            fresh = await self.feed.fetch(now)
            self.slots = adjust(fresh, self.cfg.prices.multiplier, self.cfg.prices.add)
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
            self.trips, self.cal_warns = await cal.load_trips(self.cfg.calendar, self.cfg.tz)
            self.cal_error = ""
        except Exception as e:  # noqa: BLE001
            self.cal_error = str(e) or e.__class__.__name__
            log.warning("calendar fetch failed: %s", self.cal_error)

    async def _soc(self) -> float | None:
        if self.car is None:
            return None
        try:
            return await self.car.battery_percent()
        except Exception:  # noqa: BLE001
            return None

    # ---- goals --------------------------------------------------------------------------------------------------------
    async def _source_goals(self, now: datetime, warns: list[Warn]) -> list[Goal]:
        cfg, tz = self.cfg, self.cfg.tz
        out: list[Goal] = []
        soc = None
        self.keep_calendar = bool(self.cal_error)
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
                if soc is None:
                    warns.append(
                        Warn("CAR_SOC_UNKNOWN", "battery % unavailable, using schedule.energy_kwh instead", "info")
                    )
                else:
                    kwh = max(0.0, (s.target_percent - soc) / 100 * cfg.car.battery_kwh)
            live = bool(s.target_percent) and soc is not None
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
            kwh = tr.energy_kwh
            if kwh is None:
                if soc is None or cfg.car.battery_kwh <= 0:
                    self.keep_calendar = True
                    warns.append(
                        Warn(
                            "CALENDAR_PERCENT_NEEDS_CAR",
                            f"'{tr.label}': a % target needs [car] (adapter + battery_kwh) and a readable battery sensor; "
                            "use kWh instead, e.g. offpeakev: 40 kWh",
                            "warning",
                        )
                    )
                    continue
                kwh = max(0.0, (tr.percent - soc) / 100 * cfg.car.battery_kwh)
            out.append(Goal(tr.id, dl, kwh, tr.label, "calendar", live=tr.energy_kwh is None))
        window = timedelta(hours=cfg.schedule.trip_window_hours)
        out = [g for g in out if g.deadline > now]
        self.upcoming = sorted((g for g in out if g.deadline - now > window), key=lambda g: g.deadline)
        return [g for g in out if g.deadline - now <= window]

    def _merge_goals(self, now: datetime, sources: list[Goal]) -> list[tuple[Goal, float]]:
        st = self.state
        by_id = {g.id: g for g in sources}
        for gid in list(st.goals):
            if gid not in by_id:
                rec = st.goals[gid]
                if datetime.fromisoformat(rec.deadline) > now and not (rec.source == "calendar" and self.keep_calendar):
                    del st.goals[gid]  # cancelled by the user: forget silently
        for g in sources:
            rec = st.goals.get(g.id)
            if rec is None:
                st.goals[g.id] = GoalRec(
                    g.id, _iso(g.deadline), g.energy_kwh, st.total_kwh, g.label, g.hard, g.source, g.live
                )
            else:
                rec.deadline, rec.label, rec.hard, rec.live = _iso(g.deadline), g.label, g.hard, g.live
                rec.energy_kwh = g.energy_kwh
                if g.live:
                    rec.baseline = (
                        st.total_kwh
                    )  # energy follows the battery %, which already includes what was delivered
        pairs = []
        for rec in st.goals.values():
            g = Goal(
                rec.id, datetime.fromisoformat(rec.deadline), rec.energy_kwh, rec.label, rec.source, rec.hard, rec.live
            )
            delivered = max(0.0, st.total_kwh - rec.baseline)
            remaining = 0.0 if st.full else max(0.0, rec.energy_kwh - delivered)
            pairs.append((g, remaining))
        return sorted(pairs, key=lambda p: p[0].deadline)

    # ---- the tick -----------------------------------------------------------------------------------------------------
    async def tick(self) -> TickResult:
        try:
            return await self._tick()
        except Exception as e:  # noqa: BLE001 - last line of defence: log loudly, stay alive
            log.exception("unexpected error in tick")
            now = self.clock.now().astimezone(UTC)
            w = Warn("INTERNAL_ERROR", f"unexpected error, no action taken this round: {e!r}", "critical")
            await self.notifier.warn(w, "INTERNAL_ERROR", self.state.warn_sent, now)
            return TickResult(now, "none", "internal error", False, None, Plan(), [], [w])

    async def _tick(self) -> TickResult:
        cfg, st, now = self.cfg, self.state, self.clock.now().astimezone(UTC)
        warns: list[Warn] = list(self.startup_warn)
        self.startup_warn = []
        sf = cfg.safety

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
            warns.append(Warn("CHARGER_UNREACHABLE", f"charger adapter error: {e!r}", "critical"))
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
        total_remaining = sum(r for _, r in pairs)

        # 5. plan
        power = min(cfg.charger.power_kw, st.observed_kw or cfg.charger.power_kw) * sf.power_derate
        if have_prices:
            horizon = max((g.deadline for g, _ in pairs), default=now)
            plan = scheduler.plan(now, extend(self.slots, horizon), pairs, power, sf.price_cap)
        else:
            plan = Plan()
        if have_prices:
            away = readable and cs.status == Status.UNPLUGGED
            soft = {g.id for g, _ in pairs if not g.hard}
            for w in plan.warnings:
                if w.code == "DEADLINE_AT_RISK" and w.goal_id in soft:
                    if away:
                        continue  # no car at home: a daily top-up that cannot happen is not news
                    w = replace(w, severity="warning")
                warns.append(w)
        elif total_remaining > EPS:
            for g, r in pairs:
                if r > EPS:
                    plan.shortfall[g.id] = r

        # 6. decide
        want_on, reason = self._decide(now, plan, have_prices, total_remaining, pairs)
        ov = self.store.read_override()
        if "hold_until" in ov and ov["hold_until"] > now:
            want_on, reason = False, f"on hold until {ov['hold_until'].astimezone(cfg.tz):%a %H:%M}"
            if total_remaining > EPS:
                warns.append(
                    Warn("HOLD_ACTIVE", "charging is on hold by your request while goals are still open", "warning")
                )
        elif "boost_until" in ov and ov["boost_until"] > now:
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
                        )
                    )
        if not readable:
            for g, r in pairs:
                if r > EPS and g.hard and g.deadline - now <= timedelta(hours=sf.plug_warn_hours):
                    warns.append(
                        Warn(
                            "DEADLINE_AT_RISK",
                            f"{g.label or g.id}: charger unavailable and {r:.1f} kWh still needed before {g.deadline.astimezone(cfg.tz):%a %H:%M}",
                            "critical",
                        )
                    )

        # 8. act
        action = "none"
        if readable:
            action, reason, extra_w = await self._act(now, cs, want_on, reason)
            warns += extra_w
        else:
            reason = "charger not readable: no action"

        # 9. persist, notify
        st.last_tick = _iso(now)
        for w in warns:
            await self.notifier.warn(w, w.code + ":" + w.message[:24], st.warn_sent, now)
        self.store.save(st)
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
        res = TickResult(now, action, reason, want_on, cs, plan, goals_view, _dedupe(warns), have_prices)
        self.store.write_status(self.status_dict(res))
        return res

    # ---- pieces -------------------------------------------------------------------------------------------------------
    def _update_ledger(self, cs: ChargerState, now: datetime, warns: list[Warn]) -> None:
        st = self.state
        last = datetime.fromisoformat(st.last_tick) if st.last_tick else None
        dt_h = min(((now - last).total_seconds() / 3600) if last else 0.0, 0.25)
        plugged_now = cs.status != Status.UNPLUGGED
        if not plugged_now:
            st.plugged, st.full, st.owned, st.commanded = False, False, True, None
            st.manual_since = st.suspended_since = st.progress_at = None
            st.last_session_kwh = None
            return
        if not st.plugged:  # new plug-in session
            st.plugged, st.full, st.owned, st.manual_since, st.suspended_since = True, False, True, None, None
            st.last_session_kwh, st.progress_at, st.commanded, st.commanded_at = None, _iso(now), None, None
            st.session_start_kwh = st.total_kwh
        delta = 0.0
        if cs.session_kwh is not None:
            prev = st.last_session_kwh
            # a counter that went down (or is first seen) restarted: everything it shows now is new energy
            delta = cs.session_kwh - prev if prev is not None and cs.session_kwh >= prev else cs.session_kwh
            st.last_session_kwh = cs.session_kwh
            # Sanity: more energy than the charger can physically deliver since the last round is not energy. It is a
            # lifetime meter seen for the first time, or a wrong unit. Believing it would mark goals as met.
            elapsed = ((now - last).total_seconds() / 3600) if last else 0.0
            most = self.cfg.charger.power_kw * 1.25 * elapsed + 0.2
            if delta > most:
                if prev is not None:
                    warns.append(
                        Warn(
                            "METER_IMPLAUSIBLE",
                            f"the energy meter jumped {delta:.1f} kWh, more than possible: ignored "
                            "(check energy_unit and power_kw)",
                            "warning",
                        )
                    )
                delta = 0.0
        elif cs.power_kw is not None and cs.status == Status.CHARGING:
            delta = cs.power_kw * dt_h
        elif cs.status == Status.CHARGING:
            delta = self.cfg.charger.power_kw * self.cfg.safety.power_derate * dt_h  # estimate: no meter at all
        if delta > 0:
            st.total_kwh += delta
        if delta >= 0.005:
            st.progress_at = _iso(now)
            if st.full and cs.status == Status.CHARGING:
                st.full = False  # it draws again, so it was not full after all
        if cs.status != Status.CHARGING:
            st.progress_at = _iso(now)  # the stall clock only runs while charging
            if st.commanded == "off":
                st.pause_confirmed = True
        if cs.status == Status.CHARGING and cs.power_kw and cs.power_kw >= 1.0:
            st.observed_kw = cs.power_kw if st.observed_kw is None else 0.8 * st.observed_kw + 0.2 * cs.power_kw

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
        if nxt and self.state.commanded == "on" and nxt.start - now <= timedelta(minutes=sf.bridge_gap_minutes):
            return True, f"short pause until {nxt.start.astimezone(self.cfg.tz):%H:%M}: keep charging"
        if nxt:
            return (
                False,
                f"waiting for a cheaper hour, next at {nxt.start.astimezone(self.cfg.tz):%a %H:%M} ({nxt.price:.2f})",
            )
        return False, "waiting: nothing scheduled"

    def _expire_goals(self, now: datetime, pairs, warns: list[Warn]) -> None:
        st = self.state
        for g, r in pairs:
            if g.deadline <= now:
                if r > 0.5 and (g.hard or st.plugged) and g.id not in st.missed and not self._cap_skipped(g):
                    st.missed.append(g.id)
                    warns.append(
                        Warn(
                            "DEADLINE_MISSED",
                            f"{g.label or g.id}: deadline passed with {r:.1f} kWh not delivered",
                            "critical" if g.hard else "warning",
                        )
                    )
                st.goals.pop(g.id, None)
        st.missed = st.missed[-50:]

    def _cap_skipped(self, g: Goal) -> bool:
        """An optional goal left unfilled because of the owner's own price cap is their choice, not a fault."""
        return not g.hard and self.cfg.safety.price_cap is not None

    async def _act(self, now, cs: ChargerState, want_on: bool, reason: str) -> tuple[str, str, list[Warn]]:
        st, sf = self.state, self.cfg.safety
        warns: list[Warn] = []
        if cs.status == Status.UNPLUGGED:
            return "none", "no car plugged in", warns
        if cs.status == Status.FAULT:
            warns.append(Warn("CHARGER_FAULT", f"charger reports a fault ({cs.detail}); no commands sent", "critical"))
            return "none", "charger fault", warns

        # full / stall detection
        if cs.status == Status.SUSPENDED_BY_CAR and st.commanded != "off":
            st.suspended_since = st.suspended_since or _iso(now)
            if (
                now - datetime.fromisoformat(st.suspended_since) >= timedelta(minutes=sf.full_detect_minutes)
                and not st.full
            ):
                self._mark_full(now, warns, "the car stopped drawing current")
        else:
            st.suspended_since = None
        if (
            cs.status == Status.CHARGING
            and st.progress_at
            and (cs.session_kwh is not None or cs.power_kw is not None)
            and not st.full
        ):
            # energy meters may update slowly, so without a power reading wait three times as long
            idle = now - datetime.fromisoformat(st.progress_at)
            limit = timedelta(minutes=sf.stall_minutes * (3 if cs.power_kw is None else 1))
            if idle >= limit and (cs.power_kw is None or cs.power_kw < sf.stall_kw):
                self._mark_full(now, warns, f"charging but no energy for {idle.total_seconds() / 60:.0f} min")
        if st.full:
            # Leave the charger enabled: if the car wants more after all it can take it, and we then see it is not full.
            return "none", "car stopped drawing (full, or its own limit): nothing more to buy", warns

        # manual start detection: we paused it, now it charges and we never asked
        in_grace = bool(st.commanded_at) and now - datetime.fromisoformat(st.commanded_at) < timedelta(
            seconds=sf.command_grace_seconds
        )
        if cs.status == Status.CHARGING and st.commanded == "off" and sf.respect_manual and not in_grace:
            st.manual_since = st.manual_since or _iso(now)
            st.owned = False
            if st.pause_confirmed:
                warns.append(
                    Warn(
                        "MANUAL_CHARGE", "someone started a charge after offpeakev paused it: leaving it alone", "info"
                    )
                )
            else:
                warns.append(
                    Warn(
                        "PAUSE_NO_EFFECT",
                        "the charger accepted the pause but kept charging: check the control settings",
                        "warning",
                    )
                )
        if st.manual_since:
            age = now - datetime.fromisoformat(st.manual_since)
            if cs.status != Status.CHARGING or age > timedelta(hours=sf.manual_max_hours):
                st.manual_since, st.owned = None, True
            else:
                return "none", "manual charge in progress: left alone", warns

        try:
            if want_on and cs.status in (Status.READY, Status.SUSPENDED_BY_CHARGER):
                if st.commanded == "on":
                    if in_grace:
                        return "none", reason + " (waiting for the charger to react)", warns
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
                await self.charger.start()
                st.commanded, st.commanded_at, st.command_failures, st.manual_since = "on", _iso(now), 0, None
                return "start", reason, warns
            if cs.status == Status.CHARGING:
                st.start_attempts = 0
            if want_on and cs.status == Status.CHARGING:
                if st.commanded != "on":
                    st.commanded, st.commanded_at = "on", _iso(now)
                return "none", reason, warns
            if not want_on and cs.status == Status.CHARGING and st.owned:
                await self.charger.stop()
                if st.commanded != "off":
                    st.commanded_at = _iso(now)  # the first pause starts the grace period, repeats do not extend it
                st.commanded, st.command_failures = "off", 0
                st.pause_confirmed = False
                return "stop", reason, warns
            if not want_on and st.commanded == "off" and hasattr(self.charger, "keep_paused"):
                await self.charger.keep_paused()  # pauses that expire by themselves need renewing
        except ChargerError as e:
            st.command_failures += 1
            log.warning("command failed (%d): %s", st.command_failures, e)
            if st.command_failures >= sf.unreachable_warn_after:
                warns.append(
                    Warn("COMMAND_FAILING", f"the charger rejects commands ({e}); retrying every round", "critical")
                )
            return "none", f"command failed: {e}", warns
        return "none", reason, warns

    def _mark_full(self, now: datetime, warns: list[Warn], why: str) -> None:
        st = self.state
        st.full = True
        log.info("car considered full: %s", why)
        for r in st.goals.values():
            left = r.energy_kwh - (st.total_kwh - r.baseline)
            if left > 0.5 and datetime.fromisoformat(r.deadline) > now:
                warns.append(
                    Warn(
                        "CAR_STOPPED_EARLY",
                        f"{r.label or r.id}: {why} with {left:.1f} of {r.energy_kwh:.1f} kWh not delivered. The car is full, "
                        "or its own charge limit or schedule is holding it back",
                        "warning" if r.hard else "info",
                    )
                )

    async def release(self) -> None:
        """On clean shutdown: let the charger charge normally again so a stopped daemon never leaves a car paused."""
        if not self.cfg.safety.release_on_exit:
            return
        try:
            cs = await self.charger.state()
            if cs.status in (Status.SUSPENDED_BY_CHARGER, Status.READY) and self.state.commanded == "off":
                await self.charger.start()
                self.state.commanded = "on"
                self.store.save(self.state)
                log.info("released the charger on exit")
        except Exception as e:  # noqa: BLE001
            log.warning("could not release the charger on exit: %s", e)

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
            "car_full": self.state.full,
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
        k = (w.code, w.message)
        if k not in seen:
            seen.add(k)
            out.append(w)
    return out
