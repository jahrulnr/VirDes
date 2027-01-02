"""Compact AT-SPI outline with element refs for ui_inspect and ref input.

This module never imports pyatspi: the adapter (a11y_service) hands it the
desktop object, so unit tests run against plain fakes. Refs look like
``s412e7`` — ``s`` plus a per-process snapshot number and ``e`` plus the
element number inside that observation. Only the last observation's refs
stay valid; resolve() re-reads the live object before reporting a point.
"""

from __future__ import annotations

import json
import random
import re
import subprocess
import sys
import time
from pathlib import Path

MAX_ELEMENTS = 250
MAX_VISITED = 5000
TIME_LIMIT_SECONDS = 5.0
MAX_NAME = 120
MAX_VALUE = 120

# Roles that are controls on their own. "text" only counts through EDITABLE,
# and the item roles only through FOCUSABLE or SELECTABLE (see below).
CONTROL_ROLES = frozenset({
    "push button",
    "toggle button",
    "check box",
    "check button",
    "radio button",
    "menu",
    "menu item",
    "check menu item",
    "radio menu item",
    "entry",
    "password text",
    "combo box",
    "spin button",
    "slider",
    "link",
    "page tab",
    "icon",
})
CONDITIONAL_ROLES = frozenset({"list item", "table cell", "tree item"})

# Named non-control roles worth listing so the outline keeps landmarks an
# agent can quote back. Everything else is walked through unlisted.
INFO_ROLES = frozenset({
    "heading",
    "label",
    "static",
    "paragraph",
    "image",
    "status bar",
    "alert",
    "dialog",
    "notification",
    "table cell",
    "list item",
    "tool tip",
    "progress bar",
})

# Chromium decorates every node with these; they say nothing about
# interactivity.
IGNORED_ACTIONS = frozenset({"", "doDefault", "showContextMenu", "clickAncestor", "click-ancestor"})

OUTLINE_STATES = ("focused", "checked", "selected", "expanded", "disabled", "editable")

_REF_RE = re.compile(r"^s(\d{1,9})e(\d{1,5})$")

_snapshot_number = random.SystemRandom().randint(100, 999)
_last_snapshot = 0
_refs: dict[str, dict[str, object]] = {}
_display: tuple[int, int, int, int] | None = None


class RefError(Exception):
    """A ui_inspect ref failed live validation; observe again."""


def state_nicks(accessible: object) -> list[str]:
    """Ordered unique state names of an accessible.

    pyatspi returns gi.repository.Atspi.StateType values whose useful name is
    ``value_nick`` ("active", "has-tooltip"); plain test doubles may carry a
    ``name`` attribute or be plain strings like "STATE_SHOWING".
    """
    try:
        states = accessible.getState().getStates()  # type: ignore[attr-defined]
    except Exception:
        return []
    nicks: list[str] = []
    for state in states:
        nick = getattr(state, "value_nick", None)
        if isinstance(nick, str) and nick:
            text = nick.lower()
        else:
            text = str(getattr(state, "name", state)).lower()
            text = text.removeprefix("state_").replace("_", "-")
        if text and text not in nicks:
            nicks.append(text)
    return nicks


def _clean(text: object, limit: int = MAX_NAME) -> str:
    cleaned = "".join(" " if not character.isprintable() else character for character in str(text))
    return cleaned[:limit]


def _role(accessible: object) -> str:
    try:
        return str(accessible.getRoleName())  # type: ignore[attr-defined]
    except Exception:
        return ""


def _name(accessible: object) -> str:
    try:
        return " ".join(_clean(getattr(accessible, "name", "") or "").split())
    except Exception:
        return ""


def _bounds(accessible: object) -> dict[str, int] | None:
    """Desktop-coordinate extents, or None when the node has no component."""
    try:
        extents = accessible.queryComponent().getExtents(0)  # type: ignore[attr-defined]
        return {
            "x": int(extents.x),
            "y": int(extents.y),
            "width": int(extents.width),
            "height": int(extents.height),
        }
    except Exception:
        return None


def _actions(accessible: object) -> list[str]:
    try:
        action = accessible.queryAction()  # type: ignore[attr-defined]
        return [str(action.getName(index)) for index in range(int(action.nActions))]
    except Exception:
        return []


def _pid(accessible: object) -> int | None:
    for attr in ("get_process_id", "process_id", "pid"):
        try:
            value = getattr(accessible, attr, None)
            value = value() if callable(value) else value
        except Exception:
            continue
        try:
            if value:
                return int(value)
        except (TypeError, ValueError):
            continue
    return None


def _intersects(bounds: dict[str, int], display: tuple[int, int, int, int]) -> bool:
    dx, dy, dw, dh = display
    return (
        bounds["x"] < dx + dw
        and bounds["x"] + bounds["width"] > dx
        and bounds["y"] < dy + dh
        and bounds["y"] + bounds["height"] > dy
    )


def _visible_center(
    bounds: dict[str, int], display: tuple[int, int, int, int] | None
) -> tuple[int, int] | None:
    """Centre of the part of bounds that lies on the display."""
    x0, y0 = bounds["x"], bounds["y"]
    x1, y1 = x0 + bounds["width"], y0 + bounds["height"]
    if display is not None:
        dx, dy, dw, dh = display
        x0, y0 = max(x0, dx), max(y0, dy)
        x1, y1 = min(x1, dx + dw), min(y1, dy + dh)
    if x1 <= x0 or y1 <= y0:
        return None
    return (x0 + x1) // 2, (y0 + y1) // 2


def _children(accessible: object) -> list[object]:
    try:
        count = int(getattr(accessible, "childCount", 0) or 0)
    except Exception:
        return []
    children = []
    for index in range(count):
        try:
            children.append(accessible.getChildAtIndex(index))  # type: ignore[attr-defined]
        except Exception:
            continue
    return children


def _is_active(pid: int | None, title: str, active: dict[str, object] | None) -> bool:
    """The X active window is the authority: Chromium skips the ACTIVE state."""
    if not active or pid is None:
        return False
    active_pid = active.get("pid")
    active_title = active.get("title")
    return (
        isinstance(active_pid, int)
        and active_pid == pid
        and isinstance(active_title, str)
        and bool(active_title)
        and active_title == title
    )


def _outline_states(nicks: list[str], sensitive: bool, control: bool) -> list[str]:
    states = []
    for wanted in OUTLINE_STATES:
        if wanted == "disabled":
            if control and not sensitive:
                states.append("disabled")
        elif wanted in nicks:
            states.append(wanted)
    return states


class _Walk:
    """Shared budgets and ref registry for one observation."""

    def __init__(self, display: tuple[int, int, int, int] | None, snapshot: int) -> None:
        self.display = display
        self.snapshot = snapshot
        self.visited = 0
        self.listed = 0
        self.refs: dict[str, dict[str, object]] = {}
        self.next_element = 0
        self.truncated = False
        self.deadline = time.monotonic() + TIME_LIMIT_SECONDS

    def over_budget(self) -> bool:
        if self.truncated:
            return True
        if self.visited >= MAX_VISITED or self.listed >= MAX_ELEMENTS:
            self.truncated = True
            return True
        if self.visited % 32 == 0 and time.monotonic() > self.deadline:
            self.truncated = True
            return True
        return False

    def visit(self, node: object, depth: int, ancestor_name: str, window: object, out: list[dict[str, object]], pid: int | None) -> None:
        if self.over_budget():
            return
        self.visited += 1
        nicks = state_nicks(node)
        if "showing" not in nicks:
            return
        bounds = _bounds(node)
        # A node without usable on-display bounds is not listed, but its
        # children still are: GTK reports -1x-1 on containers (page tabs,
        # scrolled panes) whose real content lives in the children.
        listable = (
            bounds is not None
            and bounds["width"] > 0
            and bounds["height"] > 0
            and (self.display is None or _intersects(bounds, self.display))
        )

        role = _role(node)
        name = _name(node)
        sensitive = "sensitive" in nicks
        editable = "editable" in nicks
        focusable = "focusable" in nicks
        selectable = "selectable" in nicks
        control = (
            role in CONTROL_ROLES
            or (role in CONDITIONAL_ROLES and (focusable or selectable))
            or editable
            or any(action not in IGNORED_ACTIONS for action in _actions(node))
        )

        interactive = sensitive and control
        listed = listable and (
            interactive
            or (control and not sensitive)
            or (
                not control
                and role in INFO_ROLES
                and bool(name)
                and name != ancestor_name
            )
        )
        if not listed:
            for child in _children(node):
                self.visit(child, depth, ancestor_name, window, out, pid)
            return

        if self.over_budget():
            return
        self.listed += 1
        element: dict[str, object] = {
            "depth": depth,
            "role": role,
            "name": name,
            "states": _outline_states(nicks, sensitive, control),
            "bounds": bounds,
        }
        if editable and role != "password text":
            try:
                text = node.queryText().getText(0, MAX_VALUE)  # type: ignore[attr-defined]
                element["value"] = _clean(text or "", MAX_VALUE)
            except Exception:
                element["value"] = ""
        if interactive:
            self.next_element += 1
            ref = f"s{self.snapshot}e{self.next_element}"
            element["ref"] = ref
            self.refs[ref] = {
                "node": node,
                "role": role,
                "name": name,
                "bounds": bounds,
                "window": window,
                "pid": _pid(node) or pid,
            }
        out.append(element)
        for child in _children(node):
            self.visit(child, depth + 1, name, window, out, pid)


def _window_candidates(
    desktop: object,
    active: dict[str, object] | None,
    display: tuple[int, int, int, int] | None,
) -> list[dict[str, object]]:
    candidates = []
    for app in _children(desktop):
        try:
            app_name = _clean(getattr(app, "name", "") or "")
        except Exception:
            app_name = ""
        if app_name.lower() == "xfdesktop":
            continue
        app_pid = _pid(app)
        for window in _children(app):
            nicks = state_nicks(window)
            if "showing" not in nicks:
                continue
            bounds = _bounds(window)
            if bounds is None or bounds["width"] <= 0 or bounds["height"] <= 0:
                continue
            if display is not None and not _intersects(bounds, display):
                continue
            title = _name(window)
            pid = _pid(window) or app_pid
            candidates.append({
                "app": app_name,
                "node": window,
                "title": title,
                "pid": pid,
                "bounds": bounds,
                "active": _is_active(pid, title, active),
            })
    candidates.sort(key=lambda item: not item["active"])
    return candidates


def observe(
    desktop: object,
    window: str,
    active: dict[str, object] | None,
    display: tuple[int, int] | None = None,
) -> dict[str, object]:
    """Build the compact outline for the desktop's readable elements.

    ``window`` is "" for every window, "active" for the X-active one, or a
    case-insensitive substring of a window title. ``display`` is the size of
    the X screen; AT-SPI keeps reporting the size the desktop started with.
    """
    global _snapshot_number, _last_snapshot, _refs, _display
    _display = (0, 0, *display) if display else None
    candidates = _window_candidates(desktop, active, _display)

    if window == "":
        selected = candidates
    elif window == "active":
        selected = [item for item in candidates if item["active"]]
    else:
        needle = window.lower()
        selected = [item for item in candidates if needle in item["title"].lower()]
    if not selected and window:
        titles = ", ".join(json.dumps(item["title"], ensure_ascii=False) for item in candidates) or "none"
        raise ValueError(f'no window matches "{window}"; open windows: {titles}')

    _snapshot_number += 1
    snapshot = _snapshot_number
    _last_snapshot = snapshot
    walk = _Walk(_display, snapshot)
    windows = []
    for item in selected:
        if walk.truncated:
            break
        elements: list[dict[str, object]] = []
        # The window title stands in as the nearest listed ancestor so an
        # element repeating it verbatim is not listed twice.
        for child in _children(item["node"]):
            walk.visit(child, 1, item["title"], item["node"], elements, item["pid"])
        if not elements:
            continue
        windows.append({
            "title": item["title"],
            "app": item["app"],
            "active": item["active"],
            "bounds": item["bounds"],
            "elements": elements,
        })
    _refs = walk.refs
    return {"snapshot": snapshot, "windows": windows, "truncated": walk.truncated}


def _window_owner(x: int, y: int) -> dict[str, object] | None:
    """The X window that a click at this point reaches, via window_at.py."""
    command = [
        sys.executable or "python3",
        "-I",
        str(Path(__file__).with_name("window_at.py")),
        str(x),
        str(y),
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=5)
        data = json.loads(result.stdout) if result.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _desc(role: str, name: str) -> str:
    return f'{role} "{name}"' if name else role


def _ref_error(ref: str) -> str:
    match = _REF_RE.match(ref)
    if match and int(match.group(1)) < _last_snapshot:
        return f'"{ref}" is from an older observation. Call ui_inspect again and use a new ref.'
    return f'"{ref}" is not in the last observation. Call ui_inspect and use a ref from its answer.'


def _same_place(first: dict[str, int] | None, second: object) -> bool:
    """Whether two rectangles are the same window, give or take its shadow."""
    if first is None or not isinstance(second, dict):
        return False
    return all(
        abs(first[key] - int(second[key])) <= 40 for key in ("x", "y", "width", "height")
    )


def _covered_by(entry: dict[str, object], owner: dict[str, object]) -> str | None:
    """What a click would hit instead of the element's own window, if anything."""
    pid = owner.get("pid")
    if not isinstance(pid, int) or not isinstance(entry["pid"], int):
        return None
    title = owner.get("title")
    named = f'the window "{title}"' if title else "another window"
    if pid != entry["pid"]:
        return named
    # The title is read now: typing turns "Untitled" into "*Untitled".
    window = entry["window"]
    if owner.get("popup"):
        # An open menu or list is a window of the same program. The element is
        # reachable only when it lies in that menu. GTK reports menu items under
        # the main window, so those go by their role.
        in_popup = "menu" in str(entry["role"]) or _same_place(_bounds(window), owner.get("bounds"))
        return None if in_popup else "an open menu or list"
    own_title = _name(window)
    return named if title and own_title and " ".join(_clean(title).split()) != own_title else None


def resolve(ref: str, display: tuple[int, int] | None = None) -> dict[str, object]:
    """Re-validate a ref against the live tree and return its click point.

    ``display`` is the current screen size; when omitted, the size recorded by
    the last observe() is used. Pass it when the screen may have turned since.
    """
    entry = _refs.get(ref)
    if entry is None:
        raise RefError(_ref_error(ref))
    node = entry["node"]
    role = str(entry["role"])
    name = str(entry["name"])
    gone = f"{_desc(role, name)} is no longer there. Call ui_inspect again."
    try:
        current_role = _role(node)
        nicks = state_nicks(node)
        current_name = _name(node)
        bounds = _bounds(node)
    except Exception:
        raise RefError(gone) from None
    if "defunct" in nicks or current_role != role:
        raise RefError(gone)
    if current_name != name:
        raise RefError(f'{_desc(role, name)} now reads "{current_name}". Call ui_inspect again.')
    if bounds is None or bounds["width"] <= 0 or bounds["height"] <= 0 or "showing" not in nicks:
        raise RefError(f"{_desc(role, name)} is not visible now. Call ui_inspect again.")
    screen = (0, 0, *display) if display is not None else _display
    if screen is not None and not _intersects(bounds, screen):
        raise RefError(f"{_desc(role, name)} is not visible now. Call ui_inspect again.")
    if "sensitive" not in nicks:
        raise RefError(f"{_desc(role, name)} is disabled now.")

    center = _visible_center(bounds, screen)
    if center is None:
        raise RefError(f"{_desc(role, name)} is not visible now. Call ui_inspect again.")
    x, y = center
    owner = _window_owner(x, y)
    cover = _covered_by(entry, owner) if owner is not None else None
    if cover == "an open menu or list":
        raise RefError(
            f"{_desc(role, name)} is covered by {cover}. Close that with Escape, then try again."
        )
    if cover is not None:
        raise RefError(
            f"{_desc(role, name)} is covered by {cover}. "
            "Bring its own window to the front, then call ui_inspect again."
        )
    return {
        "ref": ref,
        "role": current_role,
        "name": current_name,
        "x": x,
        "y": y,
        "bounds": bounds,
        "moved": bounds != entry["bounds"],
    }
