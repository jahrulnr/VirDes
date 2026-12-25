#!/usr/bin/env python3
"""Idle auto-stop: how long the desktop may sit unused before it stops itself.

VIRDES_IDLE_STOP_SECONDS is 0 or unset for never, else a whole number of
seconds from 10 to 604800. validate-config.sh runs this file standalone to
reject a bad value before supervisord starts.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from collections.abc import Callable, Mapping

MIN_STOP_SECONDS = 10
MAX_STOP_SECONDS = 604800


def stop_after_seconds(environ: Mapping[str, str]) -> int | None:
    """The configured idle limit, or None when the container never stops."""
    raw = environ.get("VIRDES_IDLE_STOP_SECONDS")
    if raw is None:
        return None
    text = raw.strip()
    if not text or text == "0":
        return None
    if text.isascii() and text.isdigit():
        value = int(text)
        if MIN_STOP_SECONDS <= value <= MAX_STOP_SECONDS:
            return value
    raise ValueError(
        "VIRDES_IDLE_STOP_SECONDS must be 0 or a whole number from "
        f"{MIN_STOP_SECONDS} to {MAX_STOP_SECONDS}"
    )


class IdleClock:
    """Seconds since the last sign of use; busy work counts as use."""

    def __init__(
        self,
        stop_after: int | None,
        busy: Callable[[], bool],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._stop_after = stop_after
        self._busy = busy
        self._clock = clock
        self._lock = threading.Lock()
        self._last = clock()

    def touch(self) -> None:
        with self._lock:
            self._last = self._clock()

    def state(self) -> dict[str, object]:
        with self._lock:
            now = self._clock()
            try:
                busy = bool(self._busy())
            except Exception:
                # Never stop on a guess: an unreadable state counts as busy.
                busy = True
            if busy:
                self._last = now
            return {
                "seconds": max(0, int(now - self._last)),
                "stopAfterSeconds": self._stop_after,
            }


def main() -> int:
    try:
        stop_after_seconds(os.environ)
    except ValueError as error:
        print(f"configuration error: {error}", file=sys.stderr)
        return 64
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
