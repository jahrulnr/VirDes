"""Pure control-lease domain logic."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import TypeVar

T = TypeVar("T")


class ControlError(Exception):
    """Base class for errors safe to map to an API response."""


class ConflictError(ControlError):
    """The requested action conflicts with the current controller."""


class ControlLockedError(ConflictError):
    def __init__(self) -> None:
        super().__init__("taking control is locked; a person has to unlock it first")


class ObservationPausedError(ConflictError):
    """The screen is private while a person has control."""

    def __init__(self) -> None:
        super().__init__(
            "a person has control, so the screen is private for now; wait until they "
            "finish (wait_for_idle in the computer tool), then look again"
        )


class ValidationError(ControlError):
    """External input failed validation."""


class ControlLease:
    """Coordinates one cooperative controller for a shared desktop."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        agent_ttl: float = 12.0,
        human_ttl: float = 30.0,
    ) -> None:
        self._clock = clock
        self._ttls = {"agent": agent_ttl, "human": human_ttl}
        self._owner = "none"
        self._owner_id: str | None = None
        self._expires_at = 0.0
        self._takeovers = 0
        self._lock = threading.RLock()

    def _expire(self) -> None:
        if self._owner != "none" and self._clock() >= self._expires_at:
            self._owner = "none"
            self._owner_id = None
            self._expires_at = 0.0

    def _set_owner(self, actor: str, owner_id: str) -> dict[str, object]:
        if not isinstance(owner_id, str) or not 1 <= len(owner_id) <= 128:
            raise ValidationError("ownerId must contain 1 to 128 characters")
        self._owner = actor
        self._owner_id = owner_id
        self._expires_at = self._clock() + self._ttls[actor]
        return self.state()

    def state(self) -> dict[str, object]:
        with self._lock:
            self._expire()
            remaining = max(0.0, self._expires_at - self._clock())
            return {
                "owner": self._owner,
                "ownerId": self._owner_id,
                "expiresInMs": round(remaining * 1000),
                "takeovers": self._takeovers,
            }

    def claim_human(self, owner_id: str) -> dict[str, object]:
        """A human claim always preempts an agent claim."""
        with self._lock:
            self._expire()
            previous = self._owner
            state = self._set_owner("human", owner_id)
            if previous != "human":
                self._takeovers += 1
                state["takeovers"] = self._takeovers
            return state

    def observe(self, look: Callable[[], T]) -> T:
        """Run one look at the desktop, only while no person has control.

        A takeover during the look discards the result: it may show what the
        person did.
        """
        before = self.state()
        if before["owner"] == "human":
            raise ObservationPausedError()
        seen = look()
        after = self.state()
        if after["owner"] == "human" or after["takeovers"] != before["takeovers"]:
            raise ObservationPausedError()
        return seen

    def assert_no_human(self) -> None:
        if self.state()["owner"] == "human":
            raise ConflictError("a human currently controls the desktop")

    def claim_agent(self, owner_id: str) -> dict[str, object]:
        with self._lock:
            self._expire()
            if self._owner == "human":
                raise ConflictError("a human currently controls the desktop")
            if self._owner == "agent" and self._owner_id != owner_id:
                raise ConflictError("another agent currently controls the desktop")
            return self._set_owner("agent", owner_id)

    def heartbeat(self, actor: str, owner_id: str) -> dict[str, object]:
        with self._lock:
            self.assert_owner(actor, owner_id)
            self._expires_at = self._clock() + self._ttls[actor]
            return self.state()

    def release(self, actor: str, owner_id: str) -> dict[str, object]:
        with self._lock:
            self.assert_owner(actor, owner_id)
            self._owner = "none"
            self._owner_id = None
            self._expires_at = 0.0
            return self.state()

    def assert_owner(self, actor: str, owner_id: str) -> None:
        with self._lock:
            self._expire()
            if actor not in self._ttls:
                raise ValidationError("actor must be human or agent")
            if self._owner != actor or self._owner_id != owner_id:
                raise ConflictError(f"{actor} does not hold the control lease")

    def extend_if_owner(self, actor: str, owner_id: str) -> None:
        """Renew TTL for the current owner without expiring a still-matching lease."""
        with self._lock:
            if self._owner == actor and self._owner_id == owner_id:
                self._expires_at = self._clock() + self._ttls[actor]
                return
            self.assert_owner(actor, owner_id)
