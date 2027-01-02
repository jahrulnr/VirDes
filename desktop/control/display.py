#!/usr/bin/env python3
"""The one owner of the desktop's screen size.

``set_mode`` switches the X screen with the xrandr command line. Xvfb runs
with ``-noreset``, so the server does not reset when its last client
disconnects and the RandR modes ``--newmode`` creates remain server resources
that outlive the xrandr process that made them.

The current size lives in a small state file so every process — the control
API, the session adapter, the recorder — agrees on it without a database. The
entrypoint writes the configured size on every container start; ``set_mode``
updates it only after the X geometry actually matches, so a failed switch never
leaves a stale size behind.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import time
from pathlib import Path

DEFAULT_SIZE = (1280, 720)
STATE_DIR = Path("/run/virdes-display")
STATE_NAME = "size"
SUBPROCESS_TIMEOUT = 15


def state_path(environ: dict[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    override = env.get("VIRDES_DISPLAY_FILE")
    return Path(override) if override else STATE_DIR / STATE_NAME


def orientation(width: int, height: int) -> str:
    return "portrait" if height > width else "landscape"


def _parse_size(text: str) -> tuple[int, int] | None:
    match = re.fullmatch(r"(\d{2,5})x(\d{2,5})", text.strip())
    if not match:
        return None
    width, height = int(match.group(1)), int(match.group(2))
    if width <= 0 or height <= 0:
        return None
    return width, height


def current_size(environ: dict[str, str] | None = None) -> tuple[int, int]:
    """The agreed screen size: a valid state file, else WIDTH/HEIGHT, else the
    default. A state file that does not parse is ignored rather than fatal —
    the env fallback still yields a working display."""
    env = os.environ if environ is None else environ
    try:
        size = _parse_size(state_path(env).read_text())
    except OSError:
        size = None
    if size is not None:
        return size
    try:
        width = int(env.get("WIDTH", ""))
        height = int(env.get("HEIGHT", ""))
    except ValueError:
        width = height = 0
    if width > 0 and height > 0:
        return width, height
    return DEFAULT_SIZE


def _env() -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("DISPLAY", ":0")
    return env


def _run(command: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=SUBPROCESS_TIMEOUT,
        env=_env(),
    )


def connected_output() -> str:
    """Name of the first connected RandR output (``screen connected`` line)."""
    result = _run(["xrandr", "--query"])
    if result.returncode != 0:
        raise RuntimeError(f"xrandr --query failed: {result.stderr.strip()}")
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "connected" and not parts[0].startswith(" "):
            return parts[0]
    raise RuntimeError("xrandr reports no connected output")


def display_geometry() -> tuple[int, int] | None:
    result = _run(["xdotool", "getdisplaygeometry"])
    parts = result.stdout.split()
    if result.returncode != 0 or len(parts) != 2:
        return None
    try:
        return int(parts[0]), int(parts[1])
    except ValueError:
        return None


def mode_timings(width: int, height: int) -> tuple[int, int, int, int, int, int, int, int]:
    """(dotClock, hSyncStart, hSyncEnd, hTotal, hSkew, vSyncStart, vSyncEnd,
    vTotal) in the units xrandr --newmode expects.

    Xvfb does not validate real signal timing for in-range sizes, so a simple
    blanking interval is enough; the dot clock stays plausible (~60 Hz)."""
    dot = max(width * height * 60, 1_000_000)
    return (
        dot,
        width + 4,
        width + 8,
        width + 40,
        0,
        height + 2,
        height + 4,
        height + 10,
    )


def _newmode_args(width: int, height: int) -> list[str]:
    dot, hs, he, ht, _skew, vs, ve, vt = mode_timings(width, height)
    name = f"{width}x{height}"
    # ModeLine: clock hdisp hsync-start hsync-end htotal vdisp vsync-start
    # vsync-end vtotal. xrandr wants the dot clock in MHz.
    return [
        "--newmode",
        name,
        f"{dot / 1_000_000:.3f}",
        str(width),
        str(hs),
        str(he),
        str(ht),
        str(height),
        str(vs),
        str(ve),
        str(vt),
    ]


def set_mode(width: int, height: int) -> tuple[int, int]:
    """Switch the X screen to ``width`` x ``height`` and record it.

    Returns the applied size. Raises RuntimeError when the geometry does not
    end up matching — the caller then knows nothing changed."""
    output = connected_output()
    name = f"{width}x{height}"
    # --newmode reports BadName when the mode already exists and --addmode is a
    # no-op when it is already attached; both are fine, so only the final
    # --output/--fb and the geometry check decide success.
    _run(["xrandr", *_newmode_args(width, height)])
    _run(["xrandr", "--addmode", output, name])
    result = _run(
        ["xrandr", "--output", output, "--mode", name, "--fb", f"{width}x{height}"]
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"xrandr could not set {width}x{height}: {result.stderr.strip()}"
        )
    deadline = time.monotonic() + 5
    geometry = display_geometry()
    while geometry != (width, height) and time.monotonic() < deadline:
        time.sleep(0.1)
        geometry = display_geometry()
    if geometry != (width, height):
        raise RuntimeError(
            f"display geometry is {geometry}, expected {(width, height)}"
        )
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{width}x{height}\n")
    return width, height


def write_configured_size(environ: dict[str, str] | None = None) -> None:
    """Entrypoint hook: record the configured WIDTHxHEIGHT for this boot."""
    env = os.environ if environ is None else environ
    width = int(env.get("WIDTH", DEFAULT_SIZE[0]))
    height = int(env.get("HEIGHT", DEFAULT_SIZE[1]))
    path = state_path(env)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{width}x{height}\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("apply", help="switch to the size in the state file")
    sub.add_parser("write-configured", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.command == "apply":
        width, height = set_mode(*current_size())
        print(f"display: {width}x{height} ({orientation(width, height)})")
    elif args.command == "write-configured":
        write_configured_size()


if __name__ == "__main__":
    main()
