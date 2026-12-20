"""The scheduler: a pure function, no I/O, no clock.

Model: the car needs energy. Every goal j says "at least r_j kWh must be delivered before deadline D_j".
Energy flows at `power_kw` during price slots. We pick the cheapest slots so that every goal holds.

Algorithm: goals in deadline order. For goal j, count what earlier picks already deliver before D_j, then add the
cheapest free slots that end before D_j until r_j is met. Slots are first cut at `now` and at every deadline, so each
piece lies entirely inside or outside every window. tests/test_scheduler.py checks the result against brute force.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from .model import Alloc, Goal, Plan, Slot, Warn

EPS = 0.05  # kWh: below this a goal counts as met (float noise, a sliver of a slot)
SLOT_EPS = 1e-9


@dataclass(frozen=True)
class _Piece:
    start: datetime
    end: datetime
    price: float
    estimated: bool = False

    @property
    def hours(self) -> float:
        return (self.end - self.start).total_seconds() / 3600


def _cut(slots: Sequence[Slot], now: datetime, cuts: Sequence[datetime]) -> list[_Piece]:
    points = sorted(set(cuts) | {now})
    out: list[_Piece] = []
    for s in sorted(slots):
        start, end = max(s.start, now), s.end
        if end <= start:
            continue
        for p in points:
            if start < p < end:
                out.append(_Piece(start, p, s.price, s.estimated))
                start = p
        out.append(_Piece(start, end, s.price, s.estimated))
    return out


def plan(
    now: datetime,
    slots: Sequence[Slot],
    goals: Sequence[tuple[Goal, float]],
    power_kw: float,
    price_cap: float | None = None,
) -> Plan:
    """`goals`: (goal, remaining_kwh) pairs, remaining already net of delivered energy.
    Returns the chosen allocations, the per-goal shortfall and warnings. Never raises on missing prices:
    a goal that cannot be filled is reported as shortfall."""
    if power_kw <= 0:
        raise ValueError("power_kw must be positive")
    result = Plan()
    for g, r in goals:
        if r > EPS and g.deadline <= now:
            result.shortfall[g.id] = r
            result.warnings.append(
                Warn(
                    "DEADLINE_MISSED", f"{g.label or g.id}: deadline passed with {r:.1f} kWh still missing", "critical"
                )
            )
    live = sorted(((g, r) for g, r in goals if r > EPS and g.deadline > now), key=lambda x: (x[0].deadline, x[0].id))
    if not live:
        return result

    pieces = _cut(slots, now, [g.deadline for g, _ in live])
    free = [power_kw * p.hours for p in pieces]
    parts: list[Alloc] = []

    def delivered_before(deadline: datetime) -> float:
        return sum(a.kwh for a in parts if a.end <= deadline)

    def take(goal: Goal, need: float, allow_expensive: bool) -> float:
        order = sorted(
            (i for i, p in enumerate(pieces) if p.end <= goal.deadline and free[i] > SLOT_EPS),
            key=lambda i: (pieces[i].price, pieces[i].start),
        )
        for i in order:
            if need <= EPS:
                break
            p = pieces[i]
            if not allow_expensive and price_cap is not None and p.price > price_cap:
                continue
            kwh = min(free[i], need)
            start = p.end - timedelta(hours=free[i] / power_kw)  # after what another goal already took of it
            free[i] -= kwh
            need -= kwh
            end = p.end if free[i] <= SLOT_EPS else start + timedelta(hours=kwh / power_kw)
            parts.append(Alloc(start, end, kwh, p.price, goal.id, p.estimated))
        return max(need, 0.0)

    for g, r in live:
        need = r - delivered_before(g.deadline)
        if need <= EPS:
            continue
        left = take(g, need, allow_expensive=False)
        if left > EPS and price_cap is not None:
            if g.hard:
                before = left
                left = take(g, left, allow_expensive=True)
                if before - left > EPS:
                    result.warnings.append(
                        Warn(
                            "CAP_EXCEEDED_FOR_DEADLINE",
                            f"{g.label or g.id}: {before - left:.1f} kWh bought above the price cap {price_cap:g} to meet the deadline",
                            goal_id=g.id,
                        )
                    )
            else:
                # only what an hour above the cap could have delivered is the owner's choice; the rest is a real shortfall
                dear = sum(free[i] for i, p in enumerate(pieces) if p.end <= g.deadline and p.price > price_cap)
                skipped = min(left, dear)
                if skipped > EPS:
                    result.skipped[g.id] = skipped
                left -= skipped
        if left > EPS:
            result.shortfall[g.id] = left
            result.warnings.append(
                Warn(
                    "DEADLINE_AT_RISK",
                    f"{g.label or g.id}: only {r - left:.1f} of {r:.1f} kWh can be delivered in time",
                    "critical",
                    g.id,
                )
            )
    for g, r in live:  # what a later goal bought before this deadline counts for both
        if g.id not in result.skipped:
            continue
        skipped = min(result.skipped.pop(g.id), r - delivered_before(g.deadline))
        if skipped > EPS:
            result.skipped[g.id] = skipped
            result.warnings.append(
                Warn(
                    "SKIPPED_PRICE_CAP",
                    f"{g.label or g.id}: {skipped:.1f} kWh not scheduled, the hours left before the deadline cost more than the price cap {price_cap:g}",
                    "info",
                    g.id,
                )
            )
    result.allocations = sorted(parts, key=lambda a: (a.start, a.goal_id))
    return result
