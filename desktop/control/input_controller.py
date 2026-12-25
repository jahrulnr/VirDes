"""Validated XTEST input adapter for the agent operator."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from .domain import ConflictError, ControlLease, ValidationError
from .profiles import DEFAULT_PROFILE, PROFILES, Pace


def _split_by_ascii(text: str) -> list[tuple[bool, str]]:
    """Group text into maximal runs of ASCII vs non-ASCII characters."""
    runs: list[tuple[bool, str]] = []
    for char in text:
        ascii_char = ord(char) < 128
        if runs and runs[-1][0] == ascii_char:
            runs[-1] = (ascii_char, runs[-1][1] + char)
        else:
            runs.append((ascii_char, char))
    return runs


class CommandRunner(Protocol):
    def run(
        self,
        command: list[str],
        cancelled: Callable[[], bool] | None = None,
    ) -> None: ...

    def cancel_current(self) -> None: ...


class SubprocessRunner:
    # xdotool parses text and key names through the process locale; a UTF-8
    # locale keeps it from rejecting or mangling non-ASCII input.
    CHILD_LOCALE = {"LC_ALL": "C.UTF-8", "LANG": "C.UTF-8"}

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._current: subprocess.Popen[bytes] | None = None

    def run(
        self,
        command: list[str],
        cancelled: Callable[[], bool] | None = None,
    ) -> None:
        with self._lock:
            if cancelled is not None and cancelled():
                raise ConflictError("desktop input was preempted")
            process = subprocess.Popen(command, env={**os.environ, **self.CHILD_LOCALE})
            self._current = process
        try:
            return_code = process.wait(timeout=15)
            if return_code != 0:
                raise subprocess.CalledProcessError(return_code, command)
        except subprocess.TimeoutExpired:
            self._stop(process)
            raise
        finally:
            with self._lock:
                if self._current is process:
                    self._current = None

    def cancel_current(self) -> None:
        with self._lock:
            process = self._current
        if process is not None and process.poll() is None:
            self._stop(process)

    @staticmethod
    def _stop(process: subprocess.Popen[bytes]) -> None:
        process.terminate()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=1)


RELEASE_ALL_COMMAND = [
    sys.executable or "python3",
    "-I",
    str(Path(__file__).with_name("release_input.py")),
]


class InputController:
    BUTTONS = {"left": "1", "middle": "2", "right": "3"}
    KEY_PATTERN = re.compile(r"^[A-Za-z0-9_]+$")
    MAX_TEXT_DELAY_MS = 200
    # The xdotool version in the desktop image halves --delay once for key-down
    # and once again for key-up. Double the wire value to keep the wanted time
    # between two characters.
    XDOTOOL_DELAY_FACTOR = 2

    # Canonical X11 keysyms xdotool accepts. Names outside this map (after
    # alias resolution) are rejected instead of being silently ignored by
    # xdotool, which exits 0 for unknown key names.
    KEY_ALIASES = {
        "enter": "Return",
        "return": "Return",
        "kp_enter": "KP_Enter",
        "esc": "Escape",
        "escape": "Escape",
        "backspace": "BackSpace",
        "delete": "Delete",
        "del": "Delete",
        "insert": "Insert",
        "ins": "Insert",
        "tab": "Tab",
        "space": "space",
        "pgup": "Prior",
        "pageup": "Prior",
        "prior": "Prior",
        "pgdn": "Next",
        "pgdown": "Next",
        "next": "Next",
        "home": "Home",
        "end": "End",
        "up": "Up",
        "down": "Down",
        "left": "Left",
        "right": "Right",
        "caps_lock": "Caps_Lock",
        "capslock": "Caps_Lock",
        "num_lock": "Num_Lock",
        "numlock": "Num_Lock",
        "scroll_lock": "Scroll_Lock",
        "print": "Print",
        "printscreen": "Print",
        "prtsc": "Print",
        "pause": "Pause",
        "menu": "Menu",
    }
    MODIFIERS = {"ctrl", "alt", "shift", "super", "meta"}
    # Verified against the container's xdotool build.
    KEY_SYMBOLS = {
        *KEY_ALIASES.values(),
        "shift_r",
        "control_r",
        "alt_r",
        "super_r",
        "meta_r",
        "F1", "F2", "F3", "F4", "F5", "F6",
        "F7", "F8", "F9", "F10", "F11", "F12",
        "F13", "F14", "F15", "F16", "F17", "F18",
        "F19", "F20", "F21", "F22", "F23", "F24",
        "KP_Add", "KP_Subtract", "KP_Multiply", "KP_Divide",
        "KP_0", "KP_1", "KP_2", "KP_3", "KP_4",
        "KP_5", "KP_6", "KP_7", "KP_8", "KP_9",
    }

    def __init__(
        self,
        *,
        width: int,
        height: int,
        runner: CommandRunner,
        lease: ControlLease,
    ) -> None:
        self.width = width
        self.height = height
        self.runner = runner
        self.lease = lease
        # The control API replaces this with the pace of the active profile.
        self.pace: Callable[[], Pace] = lambda: PROFILES[DEFAULT_PROFILE].pace
        self._state_lock = threading.Lock()
        self._generation = 0
        self._held_buttons: set[str] = set()
        self._held_keys: set[str] = set()
        self._pointer_observer: Callable[[int | None, int | None], None] | None = None
        self._action_observer: Callable[
            [str, float, float, int | None, int | None], None
        ] | None = None
        self._pointer_position: tuple[int, int] | None = None

    def set_pointer_observer(
        self, observer: Callable[[int | None, int | None], None]
    ) -> None:
        """Attach the presentation camera without adding another agent action."""
        self._pointer_observer = observer

    def set_action_observer(
        self,
        observer: Callable[[str, float, float, int | None, int | None], None],
    ) -> None:
        """Attach the recording action log; it never sees typed content."""
        self._action_observer = observer

    def apply(self, owner_id: str, actions: object) -> None:
        self.lease.assert_owner("agent", owner_id)
        commands = self._validate_batch(actions)
        assert isinstance(actions, list)
        with self._state_lock:
            generation = self._generation
        for action, action_commands in zip(actions, commands, strict=True):
            started = time.monotonic()
            self._assert_active(owner_id, generation)
            assert isinstance(action, dict)
            self._mark_held(action)
            try:
                for command in action_commands:
                    self.runner.run(
                        command,
                        lambda: self._cancelled(generation),
                    )
            except Exception:
                self._release_held()
                # After a takeover the pressed keys may be the human's, and
                # preempt() has already released the agent's. The generation
                # check keeps this thread from touching them.
                self._release_all(lambda: self._cancelled(generation))
                self._notify_action(action, started, time.monotonic())
                if self._cancelled(generation):
                    raise ConflictError("desktop input was preempted") from None
                raise
            else:
                self._complete_action(action)
                self._report_pointer_activity(action)
                self._remember_pointer(action)
                self._notify_action(action, started, time.monotonic())

    def _report_pointer_activity(self, action: dict[object, object]) -> None:
        observer = self._pointer_observer
        if observer is None:
            return
        action_type = action.get("type")
        try:
            if action_type == "move":
                observer(int(action["x"]), int(action["y"]))
            elif action_type == "drag":
                observer(int(action["toX"]), int(action["toY"]))
            elif action_type in {"click", "button"}:
                # Scrolling is excluded on purpose: it never moves the pointer,
                # so letting it report would zoom the observer view for nothing.
                observer(None, None)
        except Exception as error:
            # The X action has already succeeded. Surfacing a camera failure as
            # an input error could make an agent retry a destructive click.
            print(f"input-controller: showcase camera update failed: {error}", flush=True)

    def _remember_pointer(self, action: dict[object, object]) -> None:
        action_type = action.get("type")
        if action_type == "move":
            self._pointer_position = (int(action["x"]), int(action["y"]))
        elif action_type == "drag":
            self._pointer_position = (int(action["toX"]), int(action["toY"]))
        elif action_type in {"click", "button"}:
            x, y = action.get("x"), action.get("y")
            if (
                isinstance(x, int)
                and not isinstance(x, bool)
                and isinstance(y, int)
                and not isinstance(y, bool)
            ):
                self._pointer_position = (x, y)

    def _notify_action(
        self,
        action: dict[object, object],
        start: float,
        end: float,
    ) -> None:
        observer = self._action_observer
        if observer is None:
            return
        action_type = action.get("type")
        kinds = {
            "move": "move",
            "click": "click",
            "drag": "drag",
            "button": "click",
            "text": "type",
            "key": "key",
            "hold_key": "key",
            "scroll": "scroll",
        }
        kind = kinds.get(action_type)  # type: ignore[arg-type]
        if kind is None:
            return
        x = y = None
        if action_type == "move":
            x, y = int(action["x"]), int(action["y"])
        elif action_type == "drag":
            x, y = int(action["toX"]), int(action["toY"])
        elif action_type in {"click", "button"}:
            known_x, known_y = action.get("x"), action.get("y")
            if (
                isinstance(known_x, int)
                and not isinstance(known_x, bool)
                and isinstance(known_y, int)
                and not isinstance(known_y, bool)
            ):
                x, y = known_x, known_y
            elif self._pointer_position is not None:
                x, y = self._pointer_position
        try:
            observer(kind, start, end, x, y)
        except Exception as error:
            # The X action already ran; a broken action log must never turn
            # into an input error the agent could retry destructively.
            print(f"input-controller: action log failed: {error}", flush=True)

    def preempt(self, release_all: bool = True) -> None:
        """Cancel live AI input and release any X state before human claim returns.

        Pass release_all=False when a human already had control: the keys that
        are down then belong to them.
        """
        with self._state_lock:
            self._generation += 1
        cancel = getattr(self.runner, "cancel_current", None)
        if callable(cancel):
            cancel()
        self._release_held()
        if release_all:
            self._release_all()

    def _assert_active(self, owner_id: str, generation: int) -> None:
        # Renew before expiry checks so long batches (smooth paths, hold_key, wait)
        # can exceed the 12-second agent TTL without losing mid-batch ownership.
        self.lease.extend_if_owner("agent", owner_id)
        if self._cancelled(generation):
            raise ConflictError("desktop input was preempted")

    def _cancelled(self, generation: int) -> bool:
        with self._state_lock:
            return generation != self._generation

    def _mark_held(self, action: dict[object, object]) -> None:
        with self._state_lock:
            if action.get("type") in {"drag", "button"}:
                button = action.get("button", "left")
                if isinstance(button, str):
                    self._held_buttons.add(button)
            if action.get("type") == "hold_key":
                key = action.get("key")
                if isinstance(key, str):
                    self._held_keys.add(key)

    def _complete_action(self, action: dict[object, object]) -> None:
        with self._state_lock:
            action_type = action.get("type")
            if action_type == "drag" or (
                action_type == "button" and action.get("state") == "up"
            ):
                button = action.get("button", "left")
                if isinstance(button, str):
                    self._held_buttons.discard(button)
            if action_type == "hold_key":
                key = action.get("key")
                if isinstance(key, str):
                    self._held_keys.discard(key)

    def _release_held(self) -> None:
        with self._state_lock:
            buttons = sorted(self._held_buttons)
            keys = sorted(self._held_keys)
            self._held_buttons.clear()
            self._held_keys.clear()
        for key in keys:
            self._cleanup(["xdotool", "keyup", key])
        for button in buttons:
            self._cleanup(["xdotool", "mouseup", self.BUTTONS[button]])

    def _release_all(self, cancelled: Callable[[], bool] | None = None) -> None:
        """Release keys a stopped xdotool left down; `type` does not track them."""
        try:
            self.runner.run(RELEASE_ALL_COMMAND, cancelled)
        except ConflictError:
            pass
        except (OSError, subprocess.SubprocessError) as error:
            print(f"input-controller: releasing pressed keys failed: {error}", flush=True)

    def _cleanup(self, command: list[str]) -> None:
        try:
            self.runner.run(command)
        except (OSError, subprocess.SubprocessError):
            pass

    def _validate_batch(self, actions: object) -> list[list[list[str]]]:
        if not isinstance(actions, list) or not 1 <= len(actions) <= 50:
            raise ValidationError("actions must contain between 1 and 50 items")
        return [self._commands_for(action) for action in actions]

    def _commands_for(self, action: object) -> list[list[str]]:
        if not isinstance(action, dict):
            raise ValidationError("each action must be an object")
        if action.get("type") == "text":
            return self._text(action)
        return [self._command_for(action)]

    def _command_for(self, action: dict[object, object]) -> list[str]:
        action_type = action.get("type")
        if action_type == "move":
            return self._move(action)
        if action_type == "click":
            return self._click(action)
        if action_type == "key":
            return self._key(action)
        if action_type == "scroll":
            return self._scroll(action)
        if action_type == "drag":
            return self._drag(action)
        if action_type == "button":
            return self._button(action)
        if action_type == "hold_key":
            return self._hold_key(action)
        if action_type == "wait":
            return self._wait(action)
        raise ValidationError("unsupported action type")

    def _coordinates(
        self,
        action: dict[object, object],
        x_name: str = "x",
        y_name: str = "y",
    ) -> tuple[int, int]:
        x, y = action.get(x_name), action.get(y_name)
        if isinstance(x, bool) or not isinstance(x, int) or not 0 <= x < self.width:
            raise ValidationError(f"{x_name} is outside the desktop")
        if isinstance(y, bool) or not isinstance(y, int) or not 0 <= y < self.height:
            raise ValidationError(f"{y_name} is outside the desktop")
        return x, y

    def _move(self, action: dict[object, object]) -> list[str]:
        x, y = self._coordinates(action)
        # The Go MCP service emits paced paths. The subprocess itself is
        # awaited by SubprocessRunner, so adding --sync would wait for an X11
        # motion notification that is not emitted reliably by every X server.
        return ["xdotool", "mousemove", str(x), str(y)]

    def _click(self, action: dict[object, object]) -> list[str]:
        button = action.get("button", "left")
        if button not in self.BUTTONS:
            raise ValidationError("button must be left, middle, or right")
        count = action.get("count", 1)
        if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 3:
            raise ValidationError("click count must be between 1 and 3")
        command = ["xdotool", "click"]
        if count > 1:
            command.extend(["--repeat", str(count), "--delay", "80"])
        command.append(self.BUTTONS[button])
        return command

    # The xdotool build in the desktop image cannot emit non-ASCII through
    # `type` at all (it drops every non-ASCII character), while `key U<hex>`
    # reaches the full Unicode range. Text is therefore segmented: ASCII runs
    # go through `type` for human-visible pacing, and each run of non-ASCII
    # characters becomes one `key U<hex>...` sequence.
    UNICODE_KEYS_PER_CALL = 32

    def _text(self, action: dict[object, object]) -> list[list[str]]:
        value = action.get("text")
        if not isinstance(value, str) or not 1 <= len(value) <= 4096:
            raise ValidationError("text must contain between 1 and 4096 characters")
        delay = action.get("delayMs", self.pace().character_ms)
        if (
            isinstance(delay, bool)
            or not isinstance(delay, int)
            or not 1 <= delay <= self.MAX_TEXT_DELAY_MS
        ):
            raise ValidationError(f"delayMs must be between 1 and {self.MAX_TEXT_DELAY_MS}")
        wire_delay = str(delay * self.XDOTOOL_DELAY_FACTOR)
        commands: list[list[str]] = []
        for ascii_run, chunk in _split_by_ascii(value):
            if ascii_run:
                commands.append(
                    [
                        "xdotool",
                        "type",
                        "--clearmodifiers",
                        "--delay",
                        wire_delay,
                        "--",
                        chunk,
                    ]
                )
                continue
            for index in range(0, len(chunk), self.UNICODE_KEYS_PER_CALL):
                keysyms = [f"U{ord(char):04X}" for char in chunk[index:index + self.UNICODE_KEYS_PER_CALL]]
                commands.append(
                    [
                        "xdotool",
                        "key",
                        "--clearmodifiers",
                        "--delay",
                        wire_delay,
                        *keysyms,
                    ]
                )
        return commands

    def _key(self, action: dict[object, object]) -> list[str]:
        keys = action.get("keys")
        if not isinstance(keys, list) or not 1 <= len(keys) <= 5:
            raise ValidationError("keys must contain between 1 and 5 names")
        resolved = [self._key_name(name, "key") for name in keys]
        if len(resolved) > 1:
            # In a chord a single uppercase letter means its base key:
            # ctrl+L should act as ctrl+l, not ctrl+shift+l. The shifted
            # keysym remains expressible as ctrl+shift+l.
            resolved = [name.lower() if len(name) == 1 else name for name in resolved]
        return ["xdotool", "key", "--clearmodifiers", "+".join(resolved)]

    def _scroll(self, action: dict[object, object]) -> list[str]:
        delta = action.get("delta")
        if isinstance(delta, bool) or not isinstance(delta, int) or delta == 0 or not -10 <= delta <= 10:
            raise ValidationError("scroll delta must be an integer from -10 to 10, excluding zero")
        direction = action.get("direction")
        if direction is None:
            direction = "up" if delta > 0 else "down"
        if direction not in {"up", "down", "left", "right"}:
            raise ValidationError("scroll direction must be up, down, left, or right")
        button = {"up": "4", "down": "5", "left": "6", "right": "7"}[direction]
        return ["xdotool", "click", "--repeat", str(abs(delta)), "--delay", "35", button]

    def _drag(self, action: dict[object, object]) -> list[str]:
        x, y = self._coordinates(action)
        to_x, to_y = self._coordinates(action, "toX", "toY")
        button = action.get("button", "left")
        if button not in self.BUTTONS:
            raise ValidationError("button must be left, middle, or right")
        number = self.BUTTONS[button]
        return [
            "xdotool",
            "mousemove",
            str(x),
            str(y),
            "mousedown",
            number,
            "mousemove",
            str(to_x),
            str(to_y),
            "mouseup",
            number,
        ]

    def _button(self, action: dict[object, object]) -> list[str]:
        button = action.get("button", "left")
        if button not in self.BUTTONS:
            raise ValidationError("button must be left, middle, or right")
        state = action.get("state")
        if state not in {"down", "up"}:
            raise ValidationError("button state must be down or up")
        return ["xdotool", f"mouse{state}", self.BUTTONS[button]]

    def _hold_key(self, action: dict[object, object]) -> list[str]:
        key = action.get("key")
        if not isinstance(key, str):
            raise ValidationError("key is required for hold_key")
        resolved = self._key_name(key, "hold_key")
        duration = action.get("durationMs")
        if (
            isinstance(duration, bool)
            or not isinstance(duration, int)
            or not 1 <= duration <= 10_000
        ):
            raise ValidationError("durationMs must be between 1 and 10000")
        seconds = f"{duration / 1000:.3f}"
        return ["xdotool", "keydown", resolved, "sleep", seconds, "keyup", resolved]

    @classmethod
    def _key_name(cls, value: object, action: str) -> str:
        """Resolve one key name to a canonical xdotool keysym.

        Accepts LLM-friendly aliases (enter, esc, pgup, ctrl, ...) and the
        canonical X11 keysym (Return, Escape, Prior, ctrl, ...). Unknown
        names raise instead of reaching xdotool, which silently ignores
        invalid key names while still exiting 0.
        """
        if not isinstance(value, str) or not cls.KEY_PATTERN.fullmatch(value):
            raise ValidationError(
                f"{action} key names may contain only letters, numbers, and underscore"
            )
        lowered = value.lower()
        if lowered in cls.MODIFIERS:
            return lowered
        if lowered in cls.KEY_ALIASES:
            return cls.KEY_ALIASES[lowered]
        for symbol in cls.KEY_SYMBOLS:
            if symbol.lower() == lowered:
                return symbol
        if len(value) == 1 and value.isalnum():
            # Single characters are printable keysyms (a, L, 5); xdotool
            # resolves them directly.
            return value
        raise ValidationError(
            f"unknown key name {value!r}; use canonical keysyms "
            f"(Return, Escape, BackSpace, Up) or aliases (enter, esc, backspace, arrows)"
        )

    @staticmethod
    def _wait(action: dict[object, object]) -> list[str]:
        duration = action.get("durationMs")
        if (
            isinstance(duration, bool)
            or not isinstance(duration, int)
            or not 1 <= duration <= 10_000
        ):
            raise ValidationError("durationMs must be between 1 and 10000")
        return ["xdotool", "sleep", f"{duration / 1000:.3f}"]
