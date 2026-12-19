from __future__ import annotations

from datetime import timedelta
from typing import Protocol

from ..model import ChargerState

FRESH = timedelta(minutes=4)  # a power reading older than this may no longer be true


class ChargerError(Exception):
    """The charger could not be read or commanded."""


class Charger(Protocol):
    name: str

    async def state(self) -> ChargerState:
        """Current state. Raise ChargerError if it cannot be read (the controller then does nothing harmful)."""
        ...

    async def start(self) -> None:
        """Allow charging. Must be idempotent."""
        ...

    async def stop(self) -> None:
        """Pause charging (the car stays connected). Must be idempotent."""
        ...

    async def close(self) -> None: ...

    # Optional, looked up with getattr:
    #   pause_lapse: timedelta      how long a pause lasts if it is not renewed (the dead-man's switch)
    #   keep_paused()               called every round while a pause should last; renews it
    #   release()                   undo our pause without asking for a charge; start() is used when missing
    #   session_meter: bool         True if session_kwh certainly starts at zero when a car is plugged in
    #   start_server()              called once by `run`
    #   check() -> list[str]        extra problems for `offpeakev check`
