"""Print the window that a click at a point reaches, as one line of JSON.

    python3 -I window_at.py <x> <y>
    {"pid":1515,"title":"notes.txt","popup":false,"bounds":{"x":0,...}}

Runs as its own process like release_input.py, because an Xlib error exits the
caller: a window can close while this looks at it.
"""

from __future__ import annotations

import ctypes
import json
import sys
from collections.abc import Iterator

INPUT_OUTPUT = 1
IS_VIEWABLE = 2
# A tooltip goes away when the pointer arrives, and a drag icon follows it.
PASSING_TYPES = ("_NET_WM_WINDOW_TYPE_TOOLTIP", "_NET_WM_WINDOW_TYPE_DND")
# A frame of the window manager holds the program's window one or two levels down.
MAX_DEPTH = 3


class Attributes(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_int), ("y", ctypes.c_int),
        ("width", ctypes.c_int), ("height", ctypes.c_int),
        ("border_width", ctypes.c_int), ("depth", ctypes.c_int),
        ("visual", ctypes.c_void_p), ("root", ctypes.c_ulong),
        ("window_class", ctypes.c_int),
        ("bit_gravity", ctypes.c_int), ("win_gravity", ctypes.c_int),
        ("backing_store", ctypes.c_int),
        ("backing_planes", ctypes.c_ulong), ("backing_pixel", ctypes.c_ulong),
        ("save_under", ctypes.c_int), ("colormap", ctypes.c_ulong),
        ("map_installed", ctypes.c_int), ("map_state", ctypes.c_int),
        ("all_event_masks", ctypes.c_long), ("your_event_mask", ctypes.c_long),
        ("do_not_propagate_mask", ctypes.c_long),
        ("override_redirect", ctypes.c_int), ("screen", ctypes.c_void_p),
    ]


class Display:
    def __init__(self) -> None:
        x11 = self._x11 = ctypes.CDLL("libX11.so.6")
        window, pointer = ctypes.c_ulong, ctypes.c_void_p
        x11.XOpenDisplay.restype = pointer
        x11.XDefaultRootWindow.restype = window
        x11.XDefaultRootWindow.argtypes = [pointer]
        x11.XInternAtom.restype = ctypes.c_ulong
        x11.XInternAtom.argtypes = [pointer, ctypes.c_char_p, ctypes.c_int]
        x11.XQueryTree.argtypes = [pointer, window] + [pointer] * 4
        x11.XGetWindowAttributes.argtypes = [pointer, window, pointer]
        x11.XGetWindowProperty.argtypes = [
            pointer, window, ctypes.c_ulong, ctypes.c_long, ctypes.c_long,
            ctypes.c_int, ctypes.c_ulong,
        ] + [pointer] * 5
        x11.XFree.argtypes = [pointer]
        self._display = x11.XOpenDisplay(None)
        if not self._display:
            raise RuntimeError("cannot open the X display")
        self.root = x11.XDefaultRootWindow(self._display)
        self._passing = {self._atom(name) for name in PASSING_TYPES}

    def _atom(self, name: str) -> int:
        return self._x11.XInternAtom(self._display, name.encode(), 0)

    def children(self, window: int) -> list[int]:
        """Child windows, bottom of the stack first."""
        root, parent = ctypes.c_ulong(), ctypes.c_ulong()
        found, count = ctypes.POINTER(ctypes.c_ulong)(), ctypes.c_uint()
        if not self._x11.XQueryTree(
            self._display, window, ctypes.byref(root), ctypes.byref(parent),
            ctypes.byref(found), ctypes.byref(count),
        ):
            return []
        children = found[: count.value]
        if count.value:
            self._x11.XFree(found)
        return children

    def attributes(self, window: int) -> Attributes | None:
        attributes = Attributes()
        found = self._x11.XGetWindowAttributes(self._display, window, ctypes.byref(attributes))
        return attributes if found else None

    def _property(self, window: int, name: str) -> tuple[int, int, bytes]:
        """(format, items, raw bytes). A 32-bit item fills a C long."""
        kind, size = ctypes.c_ulong(), ctypes.c_int()
        items, rest = ctypes.c_ulong(), ctypes.c_ulong()
        data = ctypes.c_void_p()
        self._x11.XGetWindowProperty(
            self._display, window, self._atom(name), 0, 1024, 0, 0,
            ctypes.byref(kind), ctypes.byref(size), ctypes.byref(items),
            ctypes.byref(rest), ctypes.byref(data),
        )
        if not data.value:
            return 0, 0, b""
        width = {8: 1, 16: 2, 32: ctypes.sizeof(ctypes.c_long)}.get(size.value, 0)
        raw = ctypes.string_at(data, items.value * width)
        self._x11.XFree(data)
        return size.value, items.value, raw

    def numbers(self, window: int, name: str) -> list[int]:
        size, count, raw = self._property(window, name)
        return list((ctypes.c_ulong * count).from_buffer_copy(raw)) if size == 32 else []

    def text(self, window: int, name: str) -> str:
        size, _, raw = self._property(window, name)
        return raw.decode("utf-8", "replace") if size == 8 else ""

    def family(self, window: int, depth: int = 0) -> Iterator[int]:
        yield window
        if depth < MAX_DEPTH:
            for child in reversed(self.children(window)):
                yield from self.family(child, depth + 1)

    def is_passing(self, window: int) -> bool:
        return bool(self._passing & set(self.numbers(window, "_NET_WM_WINDOW_TYPE")))


def window_at(display: Display, x: int, y: int) -> dict[str, object] | None:
    for top in reversed(display.children(display.root)):
        shape = display.attributes(top)
        if (
            shape is None
            or shape.map_state != IS_VIEWABLE
            or shape.window_class != INPUT_OUTPUT
            or not shape.x <= x < shape.x + shape.width
            or not shape.y <= y < shape.y + shape.height
        ):
            continue
        for window in display.family(top):
            pid = display.numbers(window, "_NET_WM_PID")
            if not pid:
                continue
            if display.is_passing(window):
                break
            return {
                "pid": pid[0],
                "title": display.text(window, "_NET_WM_NAME") or display.text(window, "WM_NAME"),
                "popup": bool(shape.override_redirect),
                "bounds": {
                    "x": shape.x, "y": shape.y, "width": shape.width, "height": shape.height,
                },
            }
        # Without a program behind it, this is an overlay of the compositor.
    return None


def main(arguments: list[str]) -> int:
    x, y = (int(argument) for argument in arguments)
    print(json.dumps(window_at(Display(), x, y), separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
