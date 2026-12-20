"""Persistent state: one JSON file, written atomically. A lost or corrupt file is safe: the worst case is that
goals are counted from zero again, which buys a little extra cheap energy, never less."""

from __future__ import annotations

import json
import math
import os
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from types import UnionType
from typing import get_args, get_origin, get_type_hints

from .calendar import Trip


@dataclass
class GoalRec:
    id: str
    deadline: str  # ISO
    energy_kwh: float
    baseline: float  # ledger total when first seen
    label: str = ""
    hard: bool = True
    source: str = "config"
    live: bool = False
    cap_skipped: float = 0.0  # kWh left out of the last plan because of the owner's price cap


@dataclass
class State:
    total_kwh: float = 0.0  # monotonic energy ledger (sum of what the charger delivered)
    charger_id: str = ""  # which charger these numbers belong to
    last_session_kwh: float | None = None
    lifetime_meter: bool = False  # the energy counter does not start at zero when a car is plugged in
    charging_h: float = 0.0  # hours it was seen charging since it was plugged in
    was_charging: bool = False  # in the last round
    boost_tried: str = ""  # end time of the boost for which a car that had stopped was tried again
    last_tick: str | None = None
    plugged: bool = False
    full: bool = False  # car stopped drawing: probably full. Nothing more to buy until it draws again or is unplugged
    was_full: bool = False  # it has been `full` in this plug-in session
    not_woken: bool = False  # `full`, but the car never drew anything after our pause: perhaps it did not wake up
    wake_tried: bool = False  # we already paused and resumed once to wake the car
    start_total_kwh: float | None = None  # ledger at our last start after a pause
    owned: bool = True  # we may pause the current charge
    commanded: str | None = None  # "on" | "off" | None, last command that succeeded
    commanded_at: str | None = None
    pause_owed: bool = False  # we (may) have paused the charger and not resumed it. Saved BEFORE the pause is sent
    pausing: bool = False  # saved, and about to be sent: after a crash we cannot know whether it was
    pause_renewed_at: str | None = None  # last round in which the pause was known to be held
    switched_at: str | None = None  # last start or stop, to limit how often the relay switches
    ready_since: str | None = None  # plugged in and waiting, without any command from us
    unplugged_since: str | None = None
    last_readable: str | None = None
    manual_since: str | None = None  # someone started a charge after we paused it
    suspended_since: str | None = None
    progress_at: str | None = None  # last time energy flowed
    meter_changed_at: str | None = None  # last time the energy counter moved (some update only every few minutes)
    estimated_kwh: float = 0.0  # part of the ledger that is estimated, until the counter is readable again
    guessed_kwh: float = 0.0  # the part of that for which there was no fresh reading at all
    unmetered_kwh: float = 0.0  # what must have flowed but the counter has not shown yet
    counter_restarts: int = 0  # how often the session counter fell right after our own command
    soc_from: str | None = None  # a battery % from before this moment is not believed: the car may have been driven
    rate_at: str | None = None  # start of the current power measurement from the energy counter
    rate_kwh: float = 0.0
    observed_kw: float | None = None
    best_kw: float | None = (
        None  # the highest `observed_kw` since the car was plugged in: charging slows down at the end
    )
    session_mark: list | None = None  # the charger's own note about the running session, given back after a restart
    unreachable: int = 0
    command_failures: int = 0
    start_attempts: int = 0  # starts accepted without any charging seen since
    pause_confirmed: bool = False  # seen not charging since our last stop
    goals: dict[str, GoalRec] = field(default_factory=dict)
    warn_sent: dict[str, str] = field(default_factory=dict)
    missed: list[str] = field(default_factory=list)
    sticky: list[dict] = field(default_factory=list)  # past misses, shown in status.json for some hours
    trips: list[dict] = field(default_factory=list)  # the last calendar that could be read
    trips_from: str = ""  # which calendar that was

    @property
    def held(self) -> bool:
        """We are holding the charger. Not so after our start, even while its effect has not been seen yet."""
        return self.pause_owed and self.commanded != "on"


def _checked(cls, raw: dict):
    """Build `cls`, refusing a value of the wrong kind: it would break every later round."""
    hints = get_type_hints(cls)
    raw = {k: v for k, v in raw.items() if k in hints}  # saved by another version
    for name, value in raw.items():
        want = hints[name]
        kinds = get_args(want) if isinstance(want, UnionType) else (want,)
        kinds = tuple(get_origin(k) or k for k in kinds)
        ok = type(value) in kinds or (type(value) is int and float in kinds)
        if not ok or (type(value) is float and not math.isfinite(value)):
            raise ValueError(f"unusable value for {name}")
    return cls(**raw)


class StateStore:
    def __init__(self, directory: Path):
        self.dir = Path(directory)
        self.path = self.dir / "state.json"
        self.status_path = self.dir / "status.json"
        self.override_path = self.dir / "override.json"
        self.recovered_from_corrupt = False
        self._on_disk: tuple | None = None  # what the last forced write said, see save()

    def load(self) -> State:
        try:
            raw = json.loads(self.path.read_text())
            if "total_kwh" not in raw:
                raise ValueError("not our file")
            goals = {k: _checked(GoalRec, v) for k, v in raw.pop("goals", {}).items()}
            if any(k != g.id for k, g in goals.items()):
                raise ValueError("goal ids do not match")
            st = _checked(State, raw)
            st.goals = goals
            for t in st.trips:
                Trip.load(t)
            for w in st.sticky:
                if not all(isinstance(w[k], str) for k in ("code", "message", "severity", "until", "goal")):
                    raise ValueError("unusable warning")
            stamps = [
                st.last_tick,
                st.commanded_at,
                st.manual_since,
                st.suspended_since,
                st.progress_at,
            ]
            stamps += [
                st.pause_renewed_at,
                st.switched_at,
                st.ready_since,
                st.unplugged_since,
                st.last_readable,
                st.meter_changed_at,
                st.rate_at,
                st.soc_from,
            ]
            required = [g.deadline for g in goals.values()] + [w["until"] for w in st.sticky] + [*st.warn_sent.values()]
            for s in [
                x for x in stamps if x is not None
            ] + required:  # a bad time stamp must not break every later round
                if datetime.fromisoformat(s).tzinfo is None:
                    raise ValueError("naive time stamp")
            return st
        except FileNotFoundError:
            return State()
        except (ValueError, TypeError, KeyError, AttributeError, IsADirectoryError):
            self.recovered_from_corrupt = True
            try:
                os.replace(self.path, self.path.with_suffix(".corrupt"))
            except OSError:
                pass
            return State()

    def save(self, st: State, routine: bool = False) -> None:
        """Write the state. A `routine` save (every round) is only forced onto the disk when something changed that a
        power cut must not undo, or once per kWh: forcing it every minute wears out SD cards."""
        key = (st.pause_owed, st.commanded, st.owned, st.plugged, st.full, tuple(st.goals), int(st.total_kwh))
        durable = not routine or key != self._on_disk
        self._atomic(self.path, asdict(st), durable=durable)
        if durable:
            self._on_disk = key

    def write_status(self, data: dict) -> None:
        self._atomic(self.status_path, data, durable=False)  # rewritten every round: spare the SD card

    def write_history(self, data: dict) -> None:
        self._atomic(self.dir / "history.json", data, durable=False)  # only for the dashboard

    def _atomic(self, path: Path, data: dict, durable: bool = True) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.dir, prefix=path.name, suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(data, f, indent=2, default=str)
                if durable:
                    f.flush()
                    os.fsync(f.fileno())
            os.replace(tmp, path)
            if durable and os.name == "posix":  # the new name must survive a power cut too
                folder = os.open(self.dir, os.O_RDONLY)
                try:
                    os.fsync(folder)
                except OSError:  # some network drives cannot
                    pass
                finally:
                    os.close(folder)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # overrides: written by `offpeakev boost` / `hold`, read by the daemon every tick
    def read_override(self) -> dict[str, datetime]:
        """{"boost_until": dt} or {"hold_until": dt}; anything unreadable counts as no override."""
        out = {}
        try:
            for k, v in json.loads(self.override_path.read_text()).items():
                d = datetime.fromisoformat(v)
                if d.tzinfo is not None:
                    out[k] = d
        except (OSError, ValueError, TypeError, AttributeError):
            return {}
        return out

    # sent by `status --check --notify`, which runs as its own short process
    def read_alerts(self) -> dict[str, str]:
        try:
            raw = json.loads((self.dir / "alerts.json").read_text())
            return {k: v for k, v in raw.items() if datetime.fromisoformat(v).tzinfo is not None}
        except (OSError, ValueError, TypeError, AttributeError):
            return {}

    def write_alerts(self, data: dict[str, str]) -> None:
        self._atomic(self.dir / "alerts.json", data)

    def write_override(self, data: dict) -> None:
        self._atomic(self.override_path, data)
