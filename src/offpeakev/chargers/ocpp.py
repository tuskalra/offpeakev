"""OCPP 1.6J: a small local central system. The charger connects to us at ws://<host>:<port>/<charge_point_id>.

Pause  = SetChargingProfile with limit 0 that EXPIRES (validTo). While paused it is renewed every round, so if
         offpeakev crashes or the machine loses power, the profile lapses and the charger charges normally again.
Resume = ClearChargingProfile of that profile, plus RemoteStartTransaction when no transaction is running.

EXPERIMENTAL on real hardware: tested against a simulated OCPP 1.6J charge point, not yet against a physical charger.
Needs the extra: pip install ".[ocpp]"."""

from __future__ import annotations

import asyncio
import base64
import hmac
import logging
import math
import os
from datetime import UTC, datetime, timedelta
from http import HTTPStatus

from ocpp.routing import on
from ocpp.v16 import ChargePoint, call, call_result
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from ..clock import Clock
from ..model import ChargerState, Status
from .base import FRESH, ChargerError

log = logging.getLogger("offpeakev.ocpp")
PROFILE_ID = 7101
STATUS = {
    "Available": Status.UNPLUGGED,
    "Preparing": Status.READY,
    "Charging": Status.CHARGING,
    "SuspendedEV": Status.SUSPENDED_BY_CAR,
    "SuspendedEVSE": Status.SUSPENDED_BY_CHARGER,
    "Finishing": Status.READY,
    "Reserved": Status.UNPLUGGED,
    "Unavailable": Status.FAULT,
    "Faulted": Status.FAULT,
}


def _time(v) -> datetime | None:
    try:
        d = datetime.fromisoformat(v)
        return d if d.tzinfo else d.replace(tzinfo=UTC)
    except (TypeError, ValueError):
        return None


def _z(d: datetime) -> str:
    return d.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class _Session(ChargePoint):
    """One connected charge point. Keeps what it tells us in the owner object."""

    def __init__(self, owner: OcppCharger, ws):
        super().__init__(owner.charge_point_id, ws, response_timeout=owner.timeout)
        self.owner = owner

    @property
    def current(self) -> bool:
        """A charger can reconnect while its old connection lingers: only the newest one tells us how it is."""
        return self.owner._session is self

    @on("BootNotification")
    def on_boot(self, **_):
        return call_result.BootNotification(current_time=_z(self.owner.clock.now()), interval=60, status="Accepted")

    @on("Heartbeat")
    def on_heartbeat(self, **_):
        return call_result.Heartbeat(current_time=_z(self.owner.clock.now()))

    @on("Authorize")
    def on_authorize(self, id_tag, **_):
        return call_result.Authorize(id_tag_info={"status": self.owner.tag_status(id_tag)})

    @on("StatusNotification")
    def on_status(self, connector_id, status, error_code="", **_):
        if self.current:
            self.owner.seen_status(connector_id, str(getattr(status, "value", status)), str(error_code))
        return call_result.StatusNotification()

    @on("StartTransaction")
    def on_start(self, connector_id, id_tag, meter_start, **_):
        st = self.owner.tag_status(id_tag)
        begin = self.owner.begin_transaction if self.current else self.owner.next_transaction
        return call_result.StartTransaction(
            transaction_id=begin(connector_id, meter_start) if st == "Accepted" else 0,
            id_tag_info={"status": st},
        )

    @on("StopTransaction")
    def on_stop(self, meter_stop, transaction_id, **_):
        if self.current:
            self.owner.end_transaction(transaction_id, meter_stop)
        return call_result.StopTransaction()

    @on("MeterValues")
    def on_meter(self, connector_id, meter_value, transaction_id=None, **_):
        if self.current:
            self.owner.seen_meter(connector_id, meter_value, transaction_id)
        return call_result.MeterValues()

    @on("DataTransfer")
    def on_data(self, **_):
        return call_result.DataTransfer(status="UnknownVendorId")


class OcppCharger:
    name = "ocpp"
    session_meter = True

    def __init__(
        self,
        clock: Clock,
        charge_point_id: str,
        host: str = "127.0.0.1",
        port: int = 9000,
        connector: int = 1,
        id_tag: str = "OFFPEAKEV",
        allowed_tags: list[str] | None = None,
        password_env: str = "",
        failsafe_minutes: int = 30,
        stack_level: int = 0,
        timeout: float = 20.0,
    ):
        if not charge_point_id:
            raise ValueError("charge_point_id is required (the name your charger uses at the end of its OCPP URL)")
        if failsafe_minutes < 5:
            raise ValueError("failsafe_minutes must be at least 5")
        self.clock, self.charge_point_id, self.host, self.port, self.connector = (
            clock,
            charge_point_id,
            host,
            port,
            connector,
        )
        self.id_tag, self.allowed_tags, self.password_env = id_tag, set(allowed_tags or []), password_env
        self.failsafe = self.pause_lapse = timedelta(minutes=failsafe_minutes)
        self.stack_level, self.timeout = stack_level, timeout
        self._server = None
        self._session: _Session | None = None
        self._status: str | None = None
        self._error = ""
        self._power: float | None = None
        self._power_at = self._asked_at = clock.now()
        self._asking: asyncio.Task | None = None
        self._register: float | None = None  # kWh, the charger's absolute meter
        self._register_start: float | None = None
        self._mark: list | None = None  # `session_mark` from before our own restart
        self._left = False  # the car was unplugged, and the controller has not heard it yet
        self._metered = False  # a real reading has arrived, not only the number a transaction began with
        self._tx: int | None = None
        self._next_tx = int(clock.now().timestamp()) % 1_000_000_000
        self._paused = False
        self._renewed: datetime | None = None
        self._start_sent: datetime | None = None

    # ---- server -------------------------------------------------------------------------------------------------------
    async def start_server(self) -> None:
        if self._server:
            return
        if self.password_env and not os.environ.get(self.password_env, "").strip():
            raise ChargerError(f"environment variable {self.password_env} (OCPP password) is not set")
        if self.host not in ("127.0.0.1", "::1", "localhost") and not self.password_env:
            log.warning(
                "OCPP server on %s has no password (password_env): anyone on that network can pose as the charger",
                self.host,
            )
        try:
            self._server = await serve(
                self._handle,
                self.host,
                self.port,
                subprotocols=["ocpp1.6"],  # type: ignore[list-item]
                process_request=self._gate,
                max_size=256 * 1024,
            )
        except OSError as e:
            raise ChargerError(f"cannot listen on {self.host}:{self.port}: {e.strerror or e}") from None
        self.port = next(iter(self._server.sockets)).getsockname()[1]
        log.info("waiting for charger at ws://%s:%s/%s", self.host, self.port, self.charge_point_id)

    def _gate(self, connection, request):
        if request.path.rstrip("/").rsplit("/", 1)[-1] != self.charge_point_id:
            return connection.respond(HTTPStatus.NOT_FOUND, "unknown charge point\n")
        if self.password_env:
            want = base64.b64encode(
                f"{self.charge_point_id}:{os.environ.get(self.password_env, '').strip()}".encode()
            ).decode()
            if not hmac.compare_digest(request.headers.get("Authorization", "").encode(), f"Basic {want}".encode()):
                return connection.respond(HTTPStatus.UNAUTHORIZED, "wrong credentials\n")
        return None

    async def _handle(self, ws) -> None:
        if ws.subprotocol != "ocpp1.6":
            await ws.close(1002, "ocpp1.6 required")
            return
        session, old = _Session(self, ws), self._session
        self._session = session  # the newest connection wins (chargers reconnect without saying goodbye)
        self._status = None
        self._renewed = None  # renew our pause on the new connection
        log.info("charger connected")
        ask = asyncio.create_task(self._ask_status(session))
        bye = asyncio.create_task(old._connection.close()) if old else None
        try:
            await session.start()
        except ConnectionClosed:
            pass
        except Exception:  # noqa: BLE001 - one bad message must not take the server down
            log.exception("OCPP session ended with an error")
        finally:
            ask.cancel()
            if bye:
                bye.cancel()
            if self._session is session:
                self._session, self._status = None, None
            log.info("charger disconnected")

    async def _ask_status(self, session: _Session) -> None:
        await asyncio.sleep(1)  # let the charger boot and speak first
        for what in ("StatusNotification", "MeterValues"):
            try:
                await session.call(
                    call.TriggerMessage(requested_message=what, connector_id=self.connector), suppress=False
                )
            except Exception as e:  # noqa: BLE001 - optional OCPP feature
                log.debug("TriggerMessage %s not supported: %s", what, e)

    # ---- what the charger tells us ------------------------------------------------------------------------------------
    def tag_status(self, tag: str) -> str:
        return "Accepted" if not self.allowed_tags or tag in self.allowed_tags or tag == self.id_tag else "Invalid"

    def seen_status(self, connector: int, status: str, error: str) -> None:
        if connector != self.connector:
            return
        self._status, self._error = status, "" if error == "NoError" else error
        if status == "Available":
            self._tx = self._register_start = self._mark = None
            self._left = True
        if status != "Charging":
            self._power = 0.0 if self._power is not None else None

    @property
    def session_mark(self) -> list | None:
        """[transaction number, meter at its start]. The controller saves it and gives it back after a restart."""
        if self._tx is None or self._register_start is None:
            return self._mark
        return [self._tx, self._register_start]

    @session_mark.setter
    def session_mark(self, mark: list | None) -> None:
        self._mark = mark

    def _first_reading(self, tx: int | None) -> float | None:
        """Where this session began. Only the transaction we numbered ourselves is sure to be the same one."""
        match self._mark:
            case [int(number), int() | float() as start] if tx == number and start <= (self._register or 0.0):
                return start
        return self._register

    def next_transaction(self, *_) -> int:
        self._next_tx += 1
        return self._next_tx

    def begin_transaction(self, connector: int, meter_start: int) -> int:
        self.next_transaction()
        if connector == self.connector:
            self._tx, self._register_start, self._register = self._next_tx, meter_start / 1000, meter_start / 1000
            self._metered = False
        return self._next_tx

    def end_transaction(self, tx: int, meter_stop: int) -> None:
        if tx == self._tx:
            self._register, self._tx, self._power = meter_stop / 1000, None, None
            self._metered = True

    def seen_meter(self, connector: int, meter_value: list, tx: int | None) -> None:
        if connector != self.connector:
            return
        if tx is not None and self._tx is None:
            self._tx = tx  # we restarted in the middle of a transaction
        phases: dict[str, float] = {}
        total = None
        now = measured = self.clock.now()
        for mv in meter_value:
            for sv in mv.get("sampled_value", []):
                try:
                    val = float(sv["value"])
                except (KeyError, ValueError, TypeError):
                    continue  # signed or broken sample: ignore it
                if not math.isfinite(val):
                    continue
                kind, unit, phase = (
                    sv.get("measurand", "Energy.Active.Import.Register"),
                    sv.get("unit"),
                    sv.get("phase"),
                )
                if kind == "Energy.Active.Import.Register" and not phase:
                    self._register, self._metered = val if unit == "kWh" else val / 1000, True
                    if self._register_start is None:
                        self._register_start = self._first_reading(tx)
                elif kind == "Power.Active.Import":
                    kw = val if unit == "kW" else val / 1000
                    measured = min(now, _time(mv.get("timestamp")) or now)  # of the reading we keep: the last one
                    if phase:
                        phases[phase] = kw
                    else:
                        total = kw
        if total is not None or phases:
            self._power = total if total is not None else sum(phases.values())
            self._power_at = measured  # some chargers send their readings late

    # ---- charger interface --------------------------------------------------------------------------------------------
    async def state(self) -> ChargerState:
        if self._session is None:
            raise ChargerError("the charger is not connected")
        if self._status is None:
            raise ChargerError("connected, waiting for its first status")
        if self._left:  # tell it once, even if the next car is already there
            self._left = False
            return ChargerState(Status.UNPLUGGED, self.clock.now(), detail="Available")
        status = STATUS.get(self._status, Status.UNKNOWN)
        if status == Status.SUSPENDED_BY_CAR and self._paused:
            status = Status.SUSPENDED_BY_CHARGER  # some chargers say SuspendedEV when WE set the limit to 0
        stale = status == Status.CHARGING and self._power is not None and self.clock.now() - self._power_at > FRESH
        if stale:
            self._ask_meter()
        kwh = None
        if self._metered and self._register is not None and self._register_start is not None:
            kwh = max(0.0, self._register - self._register_start)
        detail = " ".join(x for x in (self._status, self._error) if x)
        return ChargerState(status, self.clock.now(), self._power, kwh, detail, stale)

    def _ask_meter(self) -> None:
        """Ask for a new reading, at most once per FRESH. Not every charger answers."""
        if self.clock.now() - self._asked_at < FRESH or (self._asking and not self._asking.done()):
            return
        self._asked_at, session = self.clock.now(), self._session

        async def ask():
            try:
                await session.call(
                    call.TriggerMessage(requested_message="MeterValues", connector_id=self.connector), suppress=False
                )
            except Exception as e:  # noqa: BLE001 - optional OCPP feature
                log.debug("TriggerMessage not supported: %s", e)

        self._asking = asyncio.create_task(ask())

    async def _call(self, payload, ok=("Accepted",)) -> str:
        if self._session is None:
            raise ChargerError("the charger is not connected")
        name = type(payload).__name__
        try:
            res = await self._session.call(payload, suppress=False)
        except Exception as e:  # noqa: BLE001 - timeout, CALLERROR, closed connection
            raise ChargerError(f"{name}: {e!r}") from None
        status = str(getattr(res.status, "value", res.status))
        if status not in ok:
            raise ChargerError(f"{name} answered {status}")
        return status

    async def release(self) -> None:
        """Take our pause away without asking for a charge (no car, or offpeakev is stopping)."""
        await self._call(call.ClearChargingProfile(id=PROFILE_ID), ok=("Accepted", "Unknown"))
        self._paused = False

    async def start(self) -> None:
        before = self._status
        await self.release()
        if self._tx is None:
            # A session from before our own restart has no number we know. The charger may then refuse a second one.
            running = before in ("Charging", "SuspendedEVSE", "SuspendedEV")
            ok = ("Accepted", "Rejected") if running else ("Accepted",)
            await self._call(call.RemoteStartTransaction(id_tag=self.id_tag, connector_id=self.connector), ok=ok)

    async def stop(self) -> None:
        now = self.clock.now()
        profile = {
            "chargingProfileId": PROFILE_ID,
            "stackLevel": self.stack_level,
            "chargingProfilePurpose": "TxDefaultProfile",
            "chargingProfileKind": "Absolute",
            "validFrom": _z(now - timedelta(minutes=1)),
            "validTo": _z(now + self.failsafe),
            "chargingSchedule": {
                "startSchedule": _z(now - timedelta(minutes=1)),
                "chargingRateUnit": "A",
                "chargingSchedulePeriod": [{"startPeriod": 0, "limit": 0}],
            },
        }
        await self._call(call.SetChargingProfile(connector_id=self.connector, cs_charging_profiles=profile))
        self._paused, self._renewed = True, now

    async def keep_paused(self) -> None:
        """Called every round while we want the car paused: renew before the profile expires."""
        if self._renewed is None or self.clock.now() - self._renewed >= self.failsafe / 3:
            await self.stop()

    async def close(self) -> None:
        if self._server:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
