from __future__ import annotations

from typing import Protocol

from ..model import ChargerState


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
