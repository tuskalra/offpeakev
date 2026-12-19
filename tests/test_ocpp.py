"""Our central system against a simulated OCPP 1.6J charge point: a real WebSocket client on localhost."""

import asyncio
import base64

import pytest

pytest.importorskip("ocpp")
from datetime import datetime, timedelta

from ocpp.routing import on
from ocpp.v16 import ChargePoint, call, call_result
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from offpeakev import config as cfgmod
from offpeakev.chargers.base import ChargerError
from offpeakev.chargers.ocpp import OcppCharger
from offpeakev.clock import FakeClock
from offpeakev.controller import Controller
from offpeakev.model import Status
from offpeakev.state import StateStore

from .conftest import at, hourly

NOW = "2026-12-19T17:00:00Z"


class Box(ChargePoint):
    """A small pretend charger that follows the profile and transaction messages."""

    def __init__(self, ws, clock):
        super().__init__("box1", ws)
        self.clock, self.status, self.tx, self.wh, self.profile, self.got = clock, "Available", None, 1000.0, None, []
        self.answer = "Accepted"

    async def say(self, status):
        self.status = status
        await self.call(call.StatusNotification(connector_id=1, error_code="NoError", status=status))

    async def plug(self):
        await self.say("Preparing")
        r = await self.call(
            call.StartTransaction(connector_id=1, id_tag="CARD", meter_start=int(self.wh), timestamp=NOW)
        )
        self.tx = r.transaction_id
        await self.say("Charging")

    async def meter(self, kw):
        vals = [
            {"value": str(self.wh), "measurand": "Energy.Active.Import.Register", "unit": "Wh"},
            *(
                {"value": str(kw * 1000 / 3), "measurand": "Power.Active.Import", "unit": "W", "phase": p}
                for p in ("L1", "L2", "L3")
            ),
            {"value": "not-a-number"},
        ]
        await self.call(
            call.MeterValues(
                connector_id=1, transaction_id=self.tx, meter_value=[{"timestamp": NOW, "sampledValue": vals}]
            )
        )

    @on("SetChargingProfile")
    def _set(self, connector_id, cs_charging_profiles, **_):
        self.got.append("set")
        if self.answer == "Accepted":
            self.profile = cs_charging_profiles
            asyncio.get_running_loop().call_soon(lambda: asyncio.ensure_future(self.say("SuspendedEV")))
        return call_result.SetChargingProfile(status=self.answer)

    @on("ClearChargingProfile")
    def _clear(self, **_):
        self.got.append("clear")
        had, self.profile = self.profile, None
        if self.tx:
            asyncio.get_running_loop().call_soon(lambda: asyncio.ensure_future(self.say("Charging")))
        return call_result.ClearChargingProfile(status="Accepted" if had else "Unknown")

    @on("RemoteStartTransaction")
    def _remote(self, id_tag, **_):
        self.got.append(f"remote:{id_tag}")
        return call_result.RemoteStartTransaction(status="Rejected" if self.tx else "Accepted")

    @on("TriggerMessage")
    def _trigger(self, requested_message, **_):
        self.got.append(f"trigger:{requested_message}")
        if requested_message == "StatusNotification":
            asyncio.get_running_loop().call_soon(lambda: asyncio.ensure_future(self.say(self.status)))
        return call_result.TriggerMessage(status="Accepted")


async def until(cond, timeout=5):
    async with asyncio.timeout(timeout):
        while not cond():
            await asyncio.sleep(0.01)


class Link:
    def __init__(self, clock, box_status="Available", tx=None, **opts):
        self.clock, self.opts, self.box_status, self.tx = clock, opts, box_status, tx

    async def __aenter__(self):
        self.srv = OcppCharger(self.clock, "box1", port=0, **self.opts)
        await self.srv.start_server()
        self.ws = await connect(f"ws://127.0.0.1:{self.srv.port}/box1", subprotocols=["ocpp1.6"])
        self.box = Box(self.ws, self.clock)
        self.box.status, self.box.tx = self.box_status, self.tx
        self.task = asyncio.create_task(self._run())
        await self.box.call(call.BootNotification(charge_point_model="m", charge_point_vendor="v"))
        return self

    async def _run(self):
        try:
            await self.box.start()
        except ConnectionClosed:
            pass

    async def __aexit__(self, *a):
        await self.ws.close()
        await self.srv.close()
        self.task.cancel()


def test_full_session():
    async def go():
        clock = FakeClock(at(2026, 12, 19, 18))
        async with Link(clock) as k:
            await k.box.say("Available")
            assert (await k.srv.state()).status == Status.UNPLUGGED
            await k.box.plug()
            k.box.wh += 2500
            await k.box.meter(7.2)
            s = await k.srv.state()
            assert (
                s.status == Status.CHARGING and s.session_kwh == pytest.approx(2.5) and s.power_kw == pytest.approx(7.2)
            )
            await k.srv.stop()
            await until(lambda: k.box.status == "SuspendedEV")
            s = await k.srv.state()
            assert s.status == Status.SUSPENDED_BY_CHARGER  # our own pause is never mistaken for a full car
            assert k.box.profile["charging_schedule"]["charging_schedule_period"][0]["limit"] == 0
            valid_to = datetime.fromisoformat(k.box.profile["valid_to"].replace("Z", "+00:00"))
            assert valid_to - clock.now() == timedelta(minutes=30)  # the pause expires if we die
            await k.srv.keep_paused()
            assert k.box.got.count("set") == 1
            clock.advance(11 * 60)
            await k.srv.keep_paused()
            assert k.box.got.count("set") == 2
            await k.srv.start()
            await until(lambda: k.box.status == "Charging")
            assert k.box.profile is None and not any(g.startswith("remote") for g in k.box.got)
            await k.box.say("SuspendedEV")
            assert (await k.srv.state()).status == Status.SUSPENDED_BY_CAR

    asyncio.run(go())


def test_remote_start_when_waiting():
    async def go():
        async with Link(FakeClock(at(2026, 12, 19, 18))) as k:
            await k.box.say("Preparing")
            assert (await k.srv.state()).status == Status.READY
            await k.srv.start()
            assert "remote:OFFPEAKEV" in k.box.got

    asyncio.run(go())


def test_asks_for_status_after_our_restart_and_keeps_the_transaction():
    async def go():
        async with Link(FakeClock(at(2026, 12, 19, 18)), box_status="Charging", tx=77) as k:
            with pytest.raises(ChargerError, match="first status"):
                await k.srv.state()
            await until(lambda: k.srv._status is not None)
            await k.box.meter(7)
            assert (await k.srv.state()).status == Status.CHARGING
            await k.srv.start()
            assert not any(g.startswith("remote") for g in k.box.got)

    asyncio.run(go())


def test_resumes_a_session_it_paused_before_its_own_restart():
    async def go():
        async with Link(FakeClock(at(2026, 12, 19, 18)), box_status="SuspendedEVSE", tx=77) as k:
            k.box.profile = {"limit": 0}
            await until(lambda: k.srv._status is not None)
            await k.srv.start()  # the box refuses a second session, and that is fine
            assert k.box.profile is None and k.box.got[-1].startswith("remote")
            await k.box.say("Preparing")
            with pytest.raises(ChargerError, match="Rejected"):
                await k.srv.start()

    asyncio.run(go())


def test_rejections_and_disconnect_are_charger_errors():
    async def go():
        async with Link(FakeClock(at(2026, 12, 19, 18))) as k:
            await k.box.plug()
            k.box.answer = "Rejected"
            with pytest.raises(ChargerError, match="Rejected"):
                await k.srv.stop()
            await k.ws.close()
            await until(lambda: k.srv._session is None)
            for f in (k.srv.state, k.srv.stop, k.srv.start):
                with pytest.raises(ChargerError, match="not connected"):
                    await f()

    asyncio.run(go())


def test_wrong_name_and_password_are_refused(monkeypatch):
    monkeypatch.setenv("BOX_PW", "right")

    async def go():
        srv = OcppCharger(FakeClock(at(2026, 12, 19, 18)), "box1", port=0, password_env="BOX_PW")
        await srv.start_server()
        url = f"ws://127.0.0.1:{srv.port}"

        def auth(pw):
            return {"Authorization": "Basic " + base64.b64encode(f"box1:{pw}".encode()).decode()}

        for path, head in (("/other", auth("right")), ("/box1", {}), ("/box1", auth("wrong"))):
            with pytest.raises(InvalidStatus):
                await connect(url + path, subprotocols=["ocpp1.6"], additional_headers=head)
        ws = await connect(url + "/box1", subprotocols=["ocpp1.6"], additional_headers=auth("right"))
        await ws.close()
        await srv.close()

    asyncio.run(go())


def test_unknown_card_is_refused_when_tags_are_limited():
    c = OcppCharger(FakeClock(at(2026, 12, 19, 18)), "box1", allowed_tags=["MINE"])
    assert (c.tag_status("MINE"), c.tag_status("OFFPEAKEV"), c.tag_status("x")) == ("Accepted", "Accepted", "Invalid")


def test_controller_runs_a_night_over_ocpp(tmp_path):
    async def go():
        clock = FakeClock(at(2026, 12, 19, 18))

        class Feed:
            name, attribution = "t", ""

            async def fetch(self, now):
                return hourly(at(2026, 12, 19, 18), [5, 5, 5, 5, 4, 3, 1, 1, 1, 2, 3, 4, 5])

        cfg = cfgmod.from_dict(
            {
                "charger": {"type": "ocpp", "power_kw": 7.0, "ocpp": {"charge_point_id": "box1"}},
                "schedule": {"ready_by": "07:00", "energy_kwh": 14},
            }
        )
        async with Link(clock) as k:
            await k.box.plug()
            ctl = Controller(cfg, k.srv, Feed(), clock, StateStore(tmp_path))
            begin, codes = k.box.wh, set()
            for _ in range(13 * 12):
                r = await ctl.tick()
                codes |= {w.code for w in r.warnings}
                await asyncio.sleep(0.005)
                clock.advance(300)
                charging = k.box.status == "Charging"
                k.box.wh += 7000 / 12 if charging else 0
                await k.box.meter(7.0 if charging else 0.0)
            assert (k.box.wh - begin) / 1000 == pytest.approx(14, abs=0.7)
            assert not codes, codes

    asyncio.run(go())
