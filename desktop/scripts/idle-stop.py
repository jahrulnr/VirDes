#!/usr/bin/env python3
"""Stop the desktop container after VIRDES_IDLE_STOP_SECONDS without use.

Runs as root under supervisord. The control API's /api/v1/health reports how
long it has been idle; at the limit this asks supervisord to shut everything
down, which ends the container with exit code 0. Docker's restart policy (or
the launcher) starts it again when that is wanted.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import time
import urllib.request
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "control"))

from idle import stop_after_seconds  # noqa: E402

HEALTH_URL = "http://127.0.0.1:8000/api/v1/health"
PID_FILE = Path("/run/supervisord.pid")


def idle_seconds(timeout: float = 5.0) -> int | None:
    """Seconds since last use as the control API reports them.

    None means the API could not be asked; the caller treats that as "not
    yet" and asks again on the next pass.
    """
    try:
        with urllib.request.urlopen(HEALTH_URL, timeout=timeout) as response:
            document = json.loads(response.read())
    except Exception:
        return None
    idle = document.get("idle") if isinstance(document, dict) else None
    seconds = idle.get("seconds") if isinstance(idle, dict) else None
    if isinstance(seconds, bool) or not isinstance(seconds, int):
        return None
    return seconds


def _announce(message: str) -> None:
    print(message, flush=True)


def stop_when_idle(
    limit: int,
    *,
    fetch: Callable[[], int | None] = idle_seconds,
    pid_file: Path = PID_FILE,
    emit: Callable[[str], None] = _announce,
    terminate: Callable[[int, signal.Signals], None] = os.kill,
) -> bool:
    """One check against the control API; True when the stop was requested."""
    seconds = fetch()
    if seconds is None or seconds < limit:
        return False
    emit(
        f"VirDes: not used for {limit} seconds, stopping. "
        "Files are kept; start the container to continue."
    )
    pid = int(pid_file.read_text(encoding="utf-8").strip())
    terminate(pid, signal.SIGTERM)
    return True


def main() -> int:
    try:
        limit = stop_after_seconds(os.environ)
    except ValueError as error:
        print(f"configuration error: {error}", file=sys.stderr, flush=True)
        return 64
    if limit is None:
        return 0
    interval = min(10.0, limit / 4)
    while True:
        time.sleep(interval)
        if stop_when_idle(limit):
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
