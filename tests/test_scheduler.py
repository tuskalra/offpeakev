import itertools
import random
from datetime import timedelta

import pytest

from offpeakev.model import Goal
from offpeakev.scheduler import plan

from .conftest import at, hourly


def goal(id, deadline, kwh, hard=True):
    return Goal(id=id, deadline=deadline, energy_kwh=kwh, label=id, hard=hard)


def test_picks_cheapest_hours():
    now = at(2026, 12, 19, 18)
    slots = hourly(now, [5, 1, 4, 2, 9, 3, 8, 7])
    p = plan(now, slots, [(goal("a", at(2026, 12, 20, 2), 20), 20)], power_kw=10)
    assert [a.price for a in p.allocations] == [1, 2]
    assert p.total_kwh == pytest.approx(20)
    assert not p.shortfall


def test_partial_last_slot():
    now = at(2026, 12, 19, 18)
    slots = hourly(now, [3, 1, 2])
    p = plan(now, slots, [(goal("a", at(2026, 12, 19, 21), 15), 15)], power_kw=10)
    assert p.total_kwh == pytest.approx(15)
    assert sorted(a.price for a in p.allocations) == [1, 2]


def test_current_slot_is_trimmed_to_now():
    now = at(2026, 12, 19, 18, 30)
    slots = hourly(at(2026, 12, 19, 18), [1, 5])
    p = plan(now, slots, [(goal("a", at(2026, 12, 19, 20), 5), 5)], power_kw=10)
    first = p.allocations[0]
    assert first.start == now and first.kwh == pytest.approx(5)


def test_deadline_cuts_slots():
    now = at(2026, 12, 19, 18)
    slots = hourly(now, [9, 9, 1, 1])
    p = plan(now, slots, [(goal("a", at(2026, 12, 19, 20), 10), 10)], power_kw=10)
    assert all(a.end <= at(2026, 12, 19, 20) for a in p.allocations)


def test_shortfall_is_reported_loudly():
    now = at(2026, 12, 19, 18)
    slots = hourly(now, [1, 1])
    p = plan(now, slots, [(goal("trip", at(2026, 12, 19, 20), 50), 50)], power_kw=10)
    assert p.shortfall["trip"] == pytest.approx(30)
    assert any(w.code == "DEADLINE_AT_RISK" and w.severity == "critical" for w in p.warnings)


def test_no_prices_means_shortfall_not_crash():
    now = at(2026, 12, 19, 18)
    p = plan(now, [], [(goal("a", at(2026, 12, 20, 7), 10), 10)], power_kw=7)
    assert p.shortfall["a"] == pytest.approx(10)


def test_deadline_already_passed():
    now = at(2026, 12, 19, 18)
    p = plan(now, hourly(now, [1, 1]), [(goal("a", at(2026, 12, 19, 17), 10), 10)], power_kw=7)
    assert any(w.code == "DEADLINE_MISSED" for w in p.warnings)


def test_price_cap_soft_goal_skipped():
    now = at(2026, 12, 19, 18)
    p = plan(now, hourly(now, [5, 6]), [(goal("a", at(2026, 12, 19, 20), 5, hard=False), 5)], power_kw=10, price_cap=2)
    assert not p.allocations and p.skipped["a"] == pytest.approx(5)
    assert not p.shortfall


def test_price_cap_hard_goal_exceeds_with_warning():
    now = at(2026, 12, 19, 18)
    p = plan(now, hourly(now, [5, 6]), [(goal("a", at(2026, 12, 19, 20), 5), 5)], power_kw=10, price_cap=2)
    assert p.total_kwh == pytest.approx(5)
    assert any(w.code == "CAP_EXCEEDED_FOR_DEADLINE" for w in p.warnings)


def test_price_cap_hard_goal_prefers_cheap_under_cap():
    now = at(2026, 12, 19, 18)
    p = plan(now, hourly(now, [1, 5, 6]), [(goal("a", at(2026, 12, 19, 21), 15), 15)], power_kw=10, price_cap=2)
    assert p.total_kwh == pytest.approx(15)
    assert sorted(a.price for a in p.allocations) == [1, 5]


def test_nested_deadlines_earlier_goal_gets_slots_before_it():
    now = at(2026, 12, 19, 18)
    slots = hourly(now, [5, 6, 1, 1])  # cheap hours are after the first deadline
    d1, d2 = at(2026, 12, 19, 20), at(2026, 12, 19, 22)
    p = plan(now, slots, [(goal("g1", d1, 10), 10), (goal("g2", d2, 20), 20)], power_kw=10)
    assert sum(a.kwh for a in p.allocations if a.end <= d1) >= 10 - 1e-6
    assert p.total_kwh == pytest.approx(20)  # g2 counts the energy g1 already delivers
    assert not p.shortfall


def test_dst_spring_forward_day():
    now = at(2027, 3, 27, 20)  # Europe/Stockholm switches on 28 March 2027
    slots = hourly(now, [3, 1, 2, 4, 5, 6, 7, 8, 9, 10])
    p = plan(now, slots, [(goal("a", at(2027, 3, 28, 7), 10), 10)], power_kw=10)
    assert p.total_kwh == pytest.approx(10)


def test_zero_power_rejected():
    with pytest.raises(ValueError):
        plan(at(2026, 12, 19), [], [], power_kw=0)


def brute_force_cost(slots, goals, power, now):
    """Smallest cost over all subsets of whole slots (energy per slot = power*hours), for tiny cases."""
    cap = [power * s.minutes / 60 for s in slots]
    best = None
    for mask in itertools.product([0, 1], repeat=len(slots)):
        ok = True
        for dl, need in goals:
            got = sum(c for c, m, s in zip(cap, mask, slots, strict=True) if m and s.end <= dl)
            if got + 1e-9 < need:
                ok = False
                break
        if ok:
            cost = sum(c * s.price for c, m, s in zip(cap, mask, slots, strict=True) if m)
            best = cost if best is None else min(best, cost)
    return best


@pytest.mark.parametrize("seed", range(60))
def test_matches_brute_force_when_whole_slots(seed):
    rnd = random.Random(seed)
    now = at(2026, 12, 19, 18)
    n = rnd.randint(4, 8)
    slots = hourly(now, [rnd.randint(1, 9) for _ in range(n)])
    power = 10.0
    goals, bf = [], []
    for k in range(rnd.randint(1, 3)):
        dl = now + timedelta(hours=rnd.randint(1, n))
        kwh = 10.0 * rnd.randint(1, 3)  # whole slots
        goals.append((goal(f"g{k}", dl, kwh), kwh))
        bf.append((dl, kwh))
    want = brute_force_cost(slots, bf, power, now)
    p = plan(now, slots, goals, power_kw=power)
    if want is None:
        assert p.shortfall
    else:
        assert not p.shortfall
        assert p.cost == pytest.approx(want), (seed, [s.price for s in slots], bf)


def test_quarter_hour_slots():
    now = at(2026, 12, 19, 18)
    slots = hourly(now, [4, 1, 3, 2, 9, 9, 9, 9], minutes=15)
    p = plan(now, slots, [(goal("a", at(2026, 12, 19, 20), 5), 5)], power_kw=8)  # 2 kWh per slot
    assert sorted(a.price for a in p.allocations) == [1, 2, 3]
    assert p.total_kwh == pytest.approx(5)
