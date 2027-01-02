#!/usr/bin/env python3
"""The dev and demo profiles: the only place that holds their values.

The control API uses them directly, the Go MCP service reads the pace from
GET /api/v1/profile, and Chromium gets its first window size from the command
line of this file.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

try:
    from .display import current_size
except ImportError:
    # `python3 -I profiles.py chromium-flags` drops the script directory from
    # sys.path, so put it back before importing the sibling display module.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from display import current_size


@dataclass(frozen=True)
class Pace:
    """How fast agent input runs."""

    character_ms: int
    # One text is never typed for longer than this; a long one goes faster.
    # An MCP call has to end within two minutes.
    text_max_ms: int
    # Characters in one input request.
    text_chunk: int
    # Wait after a click or a key press.
    settle_ms: int
    # Points on the way of a pointer move, and the wait between two of them.
    move_steps: int
    move_delay_ms: int

    def as_dict(self) -> dict[str, int]:
        return {
            "characterMs": self.character_ms,
            "textMaxMs": self.text_max_ms,
            "textChunk": self.text_chunk,
            "settleMs": self.settle_ms,
            "moveSteps": self.move_steps,
            "moveDelayMs": self.move_delay_ms,
        }


@dataclass(frozen=True)
class Profile:
    name: str
    pace: Pace
    # Zoom of the live view while the agent moves the pointer; 1 is no zoom.
    observer_zoom: float
    # Largest browser window, or None to use the whole screen.
    browser_size: tuple[int, int] | None

    def browser_rect(self, width: int, height: int) -> tuple[int, int, int, int]:
        """Left, top, width, and height of the browser on this display."""
        # The panel at the top is 29 pixels high. The launcher hides itself.
        # A portrait screen is narrow, so every profile uses the full-screen
        # rect there rather than a centered window that would not fit.
        if self.browser_size is None or height > width:
            left, top = 20, 40
            return left, top, max(200, width - 2 * left), max(200, height - top - 20)
        top = 60
        window_width = min(self.browser_size[0], width)
        window_height = min(self.browser_size[1], height - top)
        return (width - window_width) // 2, top, window_width, window_height


PROFILES = {
    profile.name: profile
    for profile in (
        Profile(
            name="dev",
            pace=Pace(
                character_ms=6,
                text_max_ms=60_000,
                text_chunk=200,
                settle_ms=50,
                move_steps=4,
                move_delay_ms=8,
            ),
            observer_zoom=1.0,
            browser_size=None,
        ),
        Profile(
            name="demo",
            pace=Pace(
                character_ms=110,
                text_max_ms=60_000,
                # Word-sized, so that a viewer sees whole words appear.
                text_chunk=12,
                settle_ms=180,
                move_steps=24,
                move_delay_ms=24,
            ),
            observer_zoom=2.0,
            browser_size=(1100, 760),
        ),
    )
}
DEFAULT_PROFILE = "dev"


def startup_profile(environ: Mapping[str, str]) -> Profile:
    name = environ.get("VIRDES_PROFILE") or DEFAULT_PROFILE
    if name not in PROFILES:
        raise ValueError(f"VIRDES_PROFILE must be one of {', '.join(PROFILES)}")
    return PROFILES[name]


def display_size(environ: Mapping[str, str]) -> tuple[int, int]:
    return int(environ.get("WIDTH") or 1280), int(environ.get("HEIGHT") or 720)


def main(arguments: list[str]) -> int:
    try:
        profile = startup_profile(os.environ)
    except ValueError as error:
        print(f"configuration error: {error}", file=sys.stderr)
        return 64
    if arguments == ["chromium-flags"]:
        left, top, width, height = profile.browser_rect(*current_size(os.environ))
        print(f"--window-size={width},{height} --window-position={left},{top}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
