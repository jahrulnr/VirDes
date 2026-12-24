"""Release every key and pointer button that X still reports as pressed.

A cancelled xdotool can die between press and release. X then repeats the key
into whatever has focus, so a takeover would hand the human a typing desktop.
xdotool can release a key only by name, while the X keymap says exactly which
keys are down.

This runs as its own process because an Xlib connection error exits the caller.
With --check it changes nothing and exits 1 when something is pressed.
"""

from __future__ import annotations

import ctypes
import sys
import time

# The X server may still be reading the cancelled client's last request, so
# one clean reading is not enough.
CLEAN_READS = 2
MAX_READS = 40
READ_INTERVAL = 0.005
POINTER_BUTTONS = range(1, 6)


def pressed_keycodes(keymap: bytes) -> list[int]:
    return [
        index * 8 + bit
        for index, byte in enumerate(keymap)
        for bit in range(8)
        if byte & (1 << bit)
    ]


def pressed_buttons(mask: int) -> list[int]:
    return [button for button in POINTER_BUTTONS if mask & (1 << (7 + button))]


class Display:
    def __init__(self) -> None:
        self._x11 = ctypes.CDLL("libX11.so.6")
        self._xtst = ctypes.CDLL("libXtst.so.6")
        self._x11.XOpenDisplay.restype = ctypes.c_void_p
        self._x11.XDefaultRootWindow.restype = ctypes.c_ulong
        handle = self._x11.XOpenDisplay(None)
        if not handle:
            raise RuntimeError("cannot open the X display")
        self._display = ctypes.c_void_p(handle)
        self._root = ctypes.c_ulong(self._x11.XDefaultRootWindow(self._display))

    def pressed(self) -> tuple[list[int], list[int]]:
        keymap = ctypes.create_string_buffer(32)
        self._x11.XQueryKeymap(self._display, keymap)
        window = ctypes.c_ulong()
        number = ctypes.c_int()
        mask = ctypes.c_uint()
        self._x11.XQueryPointer(
            self._display,
            self._root,
            ctypes.byref(window),
            ctypes.byref(window),
            ctypes.byref(number),
            ctypes.byref(number),
            ctypes.byref(number),
            ctypes.byref(number),
            ctypes.byref(mask),
        )
        return pressed_keycodes(keymap.raw), pressed_buttons(mask.value)

    def release(self, keycodes: list[int], buttons: list[int]) -> None:
        now = ctypes.c_ulong(0)
        for keycode in keycodes:
            self._xtst.XTestFakeKeyEvent(self._display, keycode, 0, now)
        for button in buttons:
            self._xtst.XTestFakeButtonEvent(self._display, button, 0, now)
        self._x11.XSync(self._display, 0)


def release_all(display: Display) -> bool:
    """Return True once nothing is pressed on consecutive reads."""
    clean = 0
    for _ in range(MAX_READS):
        keycodes, buttons = display.pressed()
        if keycodes or buttons:
            clean = 0
            display.release(keycodes, buttons)
        else:
            clean += 1
            if clean == CLEAN_READS:
                return True
        time.sleep(READ_INTERVAL)
    return False


def main(arguments: list[str]) -> int:
    display = Display()
    if arguments == ["--check"]:
        keycodes, buttons = display.pressed()
        if keycodes or buttons:
            print(f"pressed keycodes={keycodes} buttons={buttons}")
            return 1
        return 0
    return 0 if release_all(display) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
