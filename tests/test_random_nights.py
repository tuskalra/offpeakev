"""The promise, on random nights: either the energy is there at the deadline, or a visible warning was raised.
Faults are mixed at random: lost connections, refused commands, reboots, sleeping computers, gaps in meter and prices."""

import random
from datetime import timedelta

import pytest

from offpeakev.model import ChargerState, Status

from .conftest import hourly
from .test_awkward_nights import lapsing
from .test_controller import Rig


def night(tmp_path, seed):
    rnd = random.Random(seed)
    hard = rnd.random() < 0.5
    need = rnd.choice([5, 14, 30, 60])
    rig = Rig(
        tmp_path,
        prices=[round(rnd.uniform(0.1, 5), 2) for _ in range(14)],
        sim={"soc": rnd.choice([0.0, 0.2]), "battery_kwh": 80, "report_power": rnd.random() < 0.7},
        schedule={"ready_by": "07:00", "energy_kwh": need, "must_reach": hard},
    )
    step = lapsing(rig)
    real, word = rig.sim.state, rnd.choice([Status.SUSPENDED_BY_CHARGER, Status.READY, Status.SUSPENDED_BY_CAR])
    meter_fails = rnd.choice([0, 0, 0.3])

    async def state():
        s = await real()
        status = word if s.status == Status.SUSPENDED_BY_CHARGER else s.status  # chargers name our pause differently
        kwh = None if rnd.random() < meter_fails else s.session_kwh
        return ChargerState(status, s.at, s.power_kw, kwh)

    rig.sim.state = state
    end = rig.start + timedelta(hours=13)
    while rig.clock.now() < end:
        step()
        x = rnd.random()
        if x < 0.004:
            rig.sim.fail_next(rnd.randint(1, 90))
        elif x < 0.008:
            rig.sim.fail_commands(rnd.randint(1, 20))
        elif x < 0.011:
            rig.boot()
        elif x < 0.013:
            for _ in range(rnd.randint(5, 120)):
                rig.clock.advance(60)
                step()
        elif x < 0.015:
            rig.feed.slots = hourly(rig.start, [rnd.uniform(0.1, 5) for _ in range(rnd.randint(1, 14))])
        rig.tick()
        rig.clock.advance(60)
    got = rig.sim.total_kwh
    rig.run(0.2)
    return need, got, {w.code for w in rig.seen.values() if w.severity != "info"}, rig


@pytest.mark.parametrize("seed", range(40))
def test_delivered_or_warned(tmp_path, seed):
    need, got, warned, _ = night(tmp_path, seed)
    assert got >= need - 0.6 or warned, f"seed {seed}: {got:.1f} of {need} kWh and nobody was told"
