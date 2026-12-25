"""The agent's request that a person takes over, and what became of it."""

from __future__ import annotations

import secrets
import threading
import time
from collections.abc import Callable

from .domain import ConflictError, ControlLease, ValidationError

REASON_LIMIT = 300
# How a person takes control on the page: with a button, or with a click on the
# screen. "locked" also makes the server refuse, so that nobody disturbs a demo.
TAKEOVER_MODES = ("button", "click", "locked")
NOTE_LIMIT = 500
# A request that nobody answers ends by itself.
REQUEST_SECONDS = 15 * 60

OPEN = ("pending", "taken")


def _plain(value: object, name: str, limit: int) -> str:
    """One line of printable text; both sides show it as text only."""
    if not isinstance(value, str):
        raise ValidationError(f"{name} must be a string")
    text = " ".join("".join(c if c.isprintable() else " " for c in value).split())
    if len(text) > limit:
        raise ValidationError(f"{name} must be at most {limit} characters")
    return text


class HandoffRequest:
    """At most one request; the last one stays readable after it ended.

    pending -> taken -> handed_back, or pending -> declined | expired.
    """

    def __init__(
        self, lease: ControlLease, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._lease = lease
        self._clock = clock
        self._lock = threading.Lock()
        self._id: str | None = None
        self._status = "none"
        self._reason = ""
        self._note = ""
        self._expires_at = 0.0

    def _refresh(self) -> None:
        human = self._lease.state()["owner"] == "human"
        if self._status == "pending":
            if human:
                self._status = "taken"
            elif self._clock() >= self._expires_at:
                self._status = "expired"
        elif self._status == "taken" and not human:
            # Released without a note, or the page was closed and the lease ran out.
            self._status = "handed_back"

    def state(self) -> dict[str, object]:
        with self._lock:
            self._refresh()
            return self._state()

    def _state(self) -> dict[str, object]:
        document: dict[str, object] = {"status": self._status}
        if self._id is not None:
            document["id"] = self._id
            document["reason"] = self._reason
        if self._status == "pending":
            document["expiresInMs"] = round(max(0.0, self._expires_at - self._clock()) * 1000)
        if self._status == "handed_back" and self._note:
            document["note"] = self._note
        return document

    def ask(self, reason: object) -> dict[str, object]:
        text = _plain(reason, "reason", REASON_LIMIT)
        if not text:
            raise ValidationError("reason is required")
        with self._lock:
            self._refresh()
            if self._status in OPEN:
                # The same question again is a retry, not a second request.
                if text != self._reason:
                    raise ConflictError("another request to the person is still open")
                return self._state()
            self._id = secrets.token_hex(8)
            self._status = "pending"
            self._reason = text
            self._note = ""
            self._expires_at = self._clock() + REQUEST_SECONDS
            self._refresh()
            return self._state()

    def taken(self) -> None:
        """A person took control; call this once the lease is theirs."""
        self.state()

    def released(self, note: object = None) -> None:
        """The person released control, with an optional note for the agent."""
        text = "" if note is None else _plain(note, "note", NOTE_LIMIT)
        with self._lock:
            if self._status == "taken":
                self._status = "handed_back"
                self._note = text

    def decline(self, identifier: object) -> dict[str, object]:
        with self._lock:
            self._refresh()
            if self._status not in OPEN or identifier != self._id:
                raise ConflictError("this request is no longer open")
            if self._status == "taken":
                raise ConflictError("someone has already taken control for this request")
            self._status = "declined"
            return self._state()
