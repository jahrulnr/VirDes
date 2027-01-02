#!/usr/bin/env python3
"""UID-1000 desktop-session adapter for the separately privileged control API.

Serves the bounded operations that must run inside the human's graphical
session: AT-SPI snapshots for grounding, opening the desktop browser on a URL,
the clipboard, and files that a person sends or takes. Requests are single-line JSON objects; an ``op`` field selects the
operation ("snapshot" is the default when it is absent).
"""

from __future__ import annotations

import argparse
import grp
import json
import os
import re
import socketserver
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

try:
    import pyatspi
except ImportError:  # unit-test environments without AT-SPI bindings
    pyatspi = None

try:
    from a11y_snapshot import serialize_accessible
except ImportError:  # repo-layout import in unit tests
    from desktop.control.a11y_snapshot import serialize_accessible

try:
    from clipboard import MAX_CLIPBOARD_BYTES, Clipboard, ClipboardError
except ImportError:  # repo-layout import in unit tests
    from desktop.control.clipboard import MAX_CLIPBOARD_BYTES, Clipboard, ClipboardError

try:
    from files import CHUNK, STALL_SECONDS, DesktopFiles, FileError
except ImportError:  # repo-layout import in unit tests
    from desktop.control.files import CHUNK, STALL_SECONDS, DesktopFiles, FileError

try:
    from preview import web_ports
except ImportError:  # repo-layout import in unit tests
    from desktop.control.preview import web_ports

try:
    from ui_snapshot import RefError as UIRefError, observe as ui_observe, resolve as ui_resolve
except ImportError:  # repo-layout import in unit tests
    from desktop.control.ui_snapshot import RefError as UIRefError, observe as ui_observe, resolve as ui_resolve

try:
    from display import set_mode as display_set_mode
except ImportError:  # repo-layout import in unit tests
    from desktop.control.display import set_mode as display_set_mode

try:
    from tmux_bridge import (
        TerminalError,
        TerminalNotFoundError,
        TerminalValidationError,
        TmuxBridge,
    )
except ImportError:  # repo-layout import in unit tests
    from desktop.control.tmux_bridge import (
        TerminalError,
        TerminalNotFoundError,
        TerminalValidationError,
        TmuxBridge,
    )

try:
    from storage import CleanupConfig, StorageBusy, StorageService, storage_logger
except ImportError:  # repo-layout import in unit tests
    from desktop.control.storage import (
        CleanupConfig,
        StorageBusy,
        StorageService,
        storage_logger,
    )


ALLOWED_URL_SCHEMES = {"http", "https"}
MAX_URL_LENGTH = 2048
# Worst-case serialized size of one URL character: ensure_ascii encodes an
# astral code point as a \uXXXX\uXXXX surrogate pair.
MAX_URL_CHAR_WIRE_BYTES = 12
# A request is one JSON line carrying an op plus its fields; the largest legal
# payload besides clipboard text is open_url with a maximum-length URL. That bound must cover the
# serialized line — op wrapper, escaped URL field, newline — not the decoded
# character count, or full-length Unicode URLs would be truncated at transport
# instead of reaching _validate_url. The slack keeps URLs somewhat over
# MAX_URL_LENGTH inside the bound so they still earn the URL-specific
# "url is too long" error rather than the generic oversized-request one.
_REQUEST_WRAPPER_BYTES = (
    len(json.dumps({"op": "open_url", "url": ""}).encode("utf-8")) + 1
)
_URL_REJECT_SLACK_BYTES = 1024
MAX_REQUEST_BYTES = (
    _REQUEST_WRAPPER_BYTES
    + MAX_URL_LENGTH * MAX_URL_CHAR_WIRE_BYTES
    + _URL_REJECT_SLACK_BYTES
)
# A clipboard byte takes at most six on the wire, as in \u0001.
MAX_CLIPBOARD_REQUEST_BYTES = MAX_CLIPBOARD_BYTES * 6 + 1024
WINDOW_WAIT_SECONDS = 10.0
WINDOW_POLL_SECONDS = 0.25
# When `chromium <url>` delegates a new tab to the running instance no window is
# created; a second is only produced if the singleton handoff fails and a fresh
# process spawns. That failure surfaces quickly, so waiting longer just slows
# down the normal reuse path.
REUSE_GRACE_SECONDS = 2.0

CHROMIUM_LOG_PATH = Path("/tmp/virdes-chromium.log")
# Launch-failure diagnostics read only the tail of newly appended browser
# output and cap the reported line, so verbose Chromium logs cannot balloon
# the error response.
CHROMIUM_LOG_TAIL_BYTES = 64 * 1024
CHROMIUM_LOG_LINE_CHARS = 1024


class LaunchError(Exception):
    """The desktop session could not open the requested window."""


class StorageUnavailableError(Exception):
    """The storage cleanup service is not configured on this adapter."""


def _validate_url(request: dict[str, object]) -> str:
    url = request.get("url")
    if not isinstance(url, str) or not url.strip():
        raise ValueError("url is required")
    url = url.strip()
    if len(url) > MAX_URL_LENGTH:
        raise ValueError("url is too long")
    parts = urlsplit(url)
    if parts.scheme not in ALLOWED_URL_SCHEMES or not parts.hostname:
        raise ValueError("url must be an http or https URL")
    if parts.username or parts.password:
        raise ValueError("url must not embed credentials")
    return url


def _chromium_windows() -> set[int]:
    result = subprocess.run(
        ["xdotool", "search", "--onlyvisible", "--class", "chromium"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    if result.returncode != 0:
        return set()
    return {int(line) for line in result.stdout.split() if line.isdigit()}


def _client_stacking() -> list[int]:
    result = subprocess.run(
        ["xprop", "-root", "_NET_CLIENT_LIST_STACKING"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    if result.returncode != 0:
        return []
    windows: list[int] = []
    for token in result.stdout.split():
        token = token.rstrip(",")
        if token.startswith("0x"):
            try:
                windows.append(int(token, 16))
            except ValueError:
                continue
    return windows


def _frontmost_chromium_window() -> int | None:
    """The visible Chromium window a coordinate click would hit first.

    Screenshots show whatever is topmost, so the agent's click coordinates are
    only meaningful against this window; reusing it keeps the two in sync.
    """
    visible = _chromium_windows()
    if not visible:
        return None
    for window_id in reversed(_client_stacking()):
        if window_id in visible:
            return window_id
    return max(visible)


def _window_title(window_id: int) -> str:
    result = subprocess.run(
        ["xdotool", "getwindowname", str(window_id)],
        capture_output=True,
        text=True,
        timeout=5,
    )
    return result.stdout.strip() if result.returncode == 0 else ""


def _active_window() -> int | None:
    result = subprocess.run(
        ["xdotool", "getactivewindow"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    if result.returncode != 0 or not result.stdout.strip().isdigit():
        return None
    return int(result.stdout.strip())


def _window_pid(window_id: int) -> int | None:
    result = subprocess.run(
        ["xdotool", "getwindowpid", str(window_id)],
        capture_output=True,
        text=True,
        timeout=5,
    )
    if result.returncode != 0 or not result.stdout.strip().isdigit():
        return None
    return int(result.stdout.strip())


def _active_window_info() -> dict[str, object] | None:
    """X active window identity (pid plus title) for ui_observe.

    AT-SPI reports ACTIVE unreliably — Chromium windows never carry it — so
    the X server is the authority on which window is active.
    """
    window_id = _active_window()
    if window_id is None:
        return None
    title = _window_title(window_id)
    return {"pid": _window_pid(window_id), "title": title or None}


def _spawn_chromium(command: list[str]) -> subprocess.Popen[bytes]:
    try:
        with CHROMIUM_LOG_PATH.open("ab") as log:
            return subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
    except OSError as error:
        raise LaunchError(f"chromium failed to start: {error}") from error


def _chromium_log_offset() -> int:
    try:
        return CHROMIUM_LOG_PATH.stat().st_size
    except OSError:
        return 0


def _last_chromium_log_line(offset: int) -> str:
    """Last nonempty line Chromium appended to the log after ``offset``."""
    try:
        with CHROMIUM_LOG_PATH.open("rb") as log:
            end = log.seek(0, os.SEEK_END)
            log.seek(max(offset, end - CHROMIUM_LOG_TAIL_BYTES))
            lines = log.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return "no browser output"
    for line in reversed(lines):
        line = line.strip()
        if line:
            return line[-CHROMIUM_LOG_LINE_CHARS:]
    return "no browser output"


def _sandbox_hint(root: Path = Path("/proc")) -> str:
    """What to do when the host does not let the browser build its sandbox."""
    try:
        limited = (root / "sys/kernel/apparmor_restrict_unprivileged_userns").read_text().strip()
        profile = (root / "self/attr/current").read_text().strip()
    except OSError:
        return ""
    if limited != "1" or profile != "unconfined":
        return ""
    return (
        ". This computer refuses the browser its sandbox. Ask the user to create the"
        " desktop again with VIRDES_APPARMOR=runc"
    )


def _launch_window(url: str) -> int:
    """Launch a fresh browser window when none exists yet."""
    before = _chromium_windows()
    log_offset = _chromium_log_offset()
    process = _spawn_chromium(["chromium", "--new-window", url])
    deadline = time.monotonic() + WINDOW_WAIT_SECONDS
    new_windows: set[int] = set()
    while not new_windows and time.monotonic() < deadline:
        # Only a nonzero exit fails fast: exit 0 can be Chromium delegating
        # the open to a running instance, which may still raise a window.
        if process.poll():
            break
        time.sleep(WINDOW_POLL_SECONDS)
        new_windows = _chromium_windows() - before
    if not new_windows:
        exit_code = process.poll()
        if exit_code:
            raise LaunchError(
                f"chromium exited with code {exit_code}: "
                f"{_last_chromium_log_line(log_offset)}{_sandbox_hint()}"
            )
        raise LaunchError("chromium window did not appear")
    return max(new_windows)


def _window_rect(request: dict[str, object]) -> tuple[int, int, int, int]:
    rect = request.get("window")
    if (
        not isinstance(rect, list)
        or len(rect) != 4
        or not all(isinstance(value, int) and not isinstance(value, bool) for value in rect)
        or min(rect) < 0
        or max(rect) > 16384
    ):
        raise ValueError("window must be [left, top, width, height] in pixels")
    return tuple(rect)  # type: ignore[return-value]


def _place_window(window_id: int, rect: tuple[int, int, int, int]) -> None:
    left, top, width, height = rect
    for command in (
        ["xdotool", "windowmove", str(window_id), str(left), str(top)],
        ["xdotool", "windowsize", str(window_id), str(width), str(height)],
    ):
        subprocess.run(command, capture_output=True, timeout=5)


def _present_window(window_id: int, rect: tuple[int, int, int, int]) -> None:
    """Pin the browser window to the rect of the active profile and raise it.

    Chromium ignores --window-position and --window-size for every window after
    the first, and the window manager moves each new one by a few pixels.
    The rect, not whatever the window manager cascaded to, is what agents are
    told to expect; keeping it fixed makes repeated open_url calls idempotent.
    windowactivate both focuses the window and raises it above anything else.
    """
    _place_window(window_id, rect)
    subprocess.run(
        ["xdotool", "windowactivate", str(window_id)], capture_output=True, timeout=5
    )


# Last observed browser launch outcome, reported through the browser_status
# op so health can surface it without waiting on a live browser. "unknown"
# means no validated open_url has completed since the adapter started.
_browser_state_lock = threading.Lock()
_browser_state = "unknown"
# The old single-threaded server serialized every op; on the threaded
# server this lock preserves that for the ops touching shared desktop
# state. open_url holds it for the whole launch, snapshot handlers take it
# around the AT-SPI walk. browser_status never takes it, so health stays
# responsive while a launch is in flight.
_launch_lock = threading.Lock()
# Terminal ops run tmux as the desktop user and may proceed alongside
# browser/snapshot work, but they serialize against each other on this
# dedicated lock so concurrent terminal requests cannot interleave.
_terminal_lock = threading.Lock()
_terminal_bridge: TmuxBridge | None = None

_clipboard = Clipboard()
_files = DesktopFiles(Path(os.environ.get("VIRDES_DESKTOP_HOME", "/home/desktop")))


def _terminals() -> TmuxBridge:
    """TmuxBridge bound to a desktop-owned socket directory.

    The default socket dir under XDG_RUNTIME_DIR is provisioned for the
    virdesapi control API and is not writable by this desktop-uid process,
    so the adapter uses its own sibling directory on first use.
    """
    global _terminal_bridge
    if _terminal_bridge is None:
        runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "/run/user/1000")
        _terminal_bridge = TmuxBridge(
            socket_dir=Path(runtime_dir) / "virdes-tmux-desktop"
        )
    return _terminal_bridge


def _set_browser_state(state: str) -> None:
    global _browser_state
    with _browser_state_lock:
        _browser_state = state


def browser_status() -> dict[str, object]:
    with _browser_state_lock:
        return {"status": _browser_state}


def _require_storage(storage: StorageService | None) -> StorageService:
    if storage is None:
        raise StorageUnavailableError("storage service is not configured")
    return storage


def open_url(request: dict[str, object]) -> dict[str, object]:
    """Open the URL in the desktop's single canonical browser window.

    A new window is only spawned when no visible Chromium window exists.
    Otherwise the URL opens as a tab in the frontmost window, which is then
    restored to its rect and raised — opening extra cascaded windows
    made coordinate clicks land on different windows than the screenshots
    showed, which broke small targets while large form controls kept working.
    """
    url = _validate_url(request)
    rect = _window_rect(request)
    with _launch_lock:
        try:
            window_id = _frontmost_chromium_window()
            if window_id is None:
                window_id = _launch_window(url)
            else:
                # Activate first so the running instance treats this window as the
                # most recently used one and opens the tab in it.
                subprocess.run(
                    ["xdotool", "windowactivate", str(window_id)],
                    capture_output=True,
                    timeout=5,
                )
                before = _chromium_windows()
                process = _spawn_chromium(["chromium", url])
                # A new window only appears if the singleton handoff failed and a
                # second instance spawned; prefer it, since it is what the agent sees.
                # The delegating CLI exits immediately, while a fresh browser process
                # keeps running — a quick exit means the URL went to the reused window.
                deadline = time.monotonic() + REUSE_GRACE_SECONDS
                while time.monotonic() < deadline:
                    new_windows = _chromium_windows() - before
                    if new_windows:
                        window_id = max(new_windows)
                        break
                    if process.poll() is not None:
                        break
                    time.sleep(WINDOW_POLL_SECONDS)
            _present_window(window_id, rect)
            result = {
                "url": url,
                "windowId": window_id,
                "title": _window_title(window_id),
                "focused": _active_window() == window_id,
            }
        except Exception:
            _set_browser_state("failed")
            raise
        _set_browser_state("ready")
        return result


def place_browser(request: dict[str, object]) -> dict[str, object]:
    """Move the open browser window to the rect of a newly chosen profile."""
    rect = _window_rect(request)
    with _launch_lock:
        window_id = _frontmost_chromium_window()
        if window_id is not None:
            _place_window(window_id, rect)
    return {"moved": window_id is not None}


# The panel at the top of the screen is 29 pixels high; application windows
# stay below it.
PANEL_HEIGHT = 29
# Window types that are not ordinary application windows: the panel, the
# desktop, and transient surfaces that must not be reflowed into the screen.
_NON_APP_WINDOW_TYPES = (
    "_NET_WM_WINDOW_TYPE_DOCK",
    "_NET_WM_WINDOW_TYPE_DESKTOP",
    "_NET_WM_WINDOW_TYPE_NOTIFICATION",
    "_NET_WM_WINDOW_TYPE_TOOLTIP",
    "_NET_WM_WINDOW_TYPE_MENU",
    "_NET_WM_WINDOW_TYPE_SPLASH",
    "_NET_WM_WINDOW_TYPE_DND",
)


def _window_type(window_id: int) -> str:
    result = subprocess.run(
        ["xprop", "-id", str(window_id), "_NET_WM_WINDOW_TYPE"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    return result.stdout if result.returncode == 0 else ""


def _client_geometry(window_id: int) -> tuple[int, int, int, int] | None:
    """The client window's rect in root coordinates, from xwininfo.

    xdotool getwindowgeometry reports a position the window manager does not
    agree with for decorated windows, so the real client rect comes from
    xwininfo's absolute coordinates instead.
    """
    result = subprocess.run(
        ["xwininfo", "-id", str(window_id)],
        capture_output=True,
        text=True,
        timeout=5,
    )
    if result.returncode != 0:
        return None
    x = y = width = height = None
    for line in result.stdout.splitlines():
        line = line.strip()
        if line.startswith("Absolute upper-left X:"):
            x = int(line.rsplit(":", 1)[1])
        elif line.startswith("Absolute upper-left Y:"):
            y = int(line.rsplit(":", 1)[1])
        elif line.startswith("Width:"):
            width = int(line.split(":", 1)[1])
        elif line.startswith("Height:"):
            height = int(line.split(":", 1)[1])
    if None in (x, y, width, height):
        return None
    return x, y, width, height  # type: ignore[return-value]


def _frame_extents(window_id: int) -> tuple[int, int, int, int]:
    """(left, right, top, bottom) decoration the window manager draws around a
    client window, from _NET_FRAME_EXTENTS. Windows without it have no frame."""
    result = subprocess.run(
        ["xprop", "-id", str(window_id), "_NET_FRAME_EXTENTS"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    match = re.search(r"=\s*(\d+),\s*(\d+),\s*(\d+),\s*(\d+)", result.stdout)
    if not match:
        return (0, 0, 0, 0)
    return tuple(int(value) for value in match.groups())  # type: ignore[return-value]


def _reflow_windows(width: int, height: int) -> None:
    """Move every application window fully inside the new screen.

    The window manager's frame (title bar and borders) counts as part of the
    window, so extents are read per window and the frame — not just the client
    — is kept below the panel and inside the screen, shrinking when larger.
    xdotool windowmove positions the frame while windowsize sets the client
    size, so the move gets frame coordinates and the resize client ones.
    """
    for window_id in _client_stacking():
        window_type = _window_type(window_id)
        if any(skip in window_type for skip in _NON_APP_WINDOW_TYPES):
            continue
        geometry = _client_geometry(window_id)
        if geometry is None:
            continue
        client_x, client_y, client_width, client_height = geometry
        left, right, top, bottom = _frame_extents(window_id)
        frame_width = min(client_width + left + right, width)
        frame_height = min(client_height + top + bottom, height - PANEL_HEIGHT)
        frame_x = min(max(client_x - left, 0), max(0, width - frame_width))
        frame_y = min(
            max(client_y - top, PANEL_HEIGHT),
            max(PANEL_HEIGHT, height - frame_height),
        )
        new_width = max(1, frame_width - left - right)
        new_height = max(1, frame_height - top - bottom)
        if (frame_x, frame_y) == (client_x - left, client_y - top) and (
            new_width,
            new_height,
        ) == (client_width, client_height):
            continue
        for command in (
            ["xdotool", "windowmove", str(window_id), str(frame_x), str(frame_y)],
            [
                "xdotool",
                "windowsize",
                str(window_id),
                str(new_width),
                str(new_height),
            ],
        ):
            subprocess.run(command, capture_output=True, timeout=5)


def set_display(request: dict[str, object]) -> dict[str, object]:
    """Rotate the X screen, then reflow windows into the new size.

    The screen turn is the part that must not be half-done: the mode change
    runs under the launch lock with a bounded wait, and a failure to acquire
    it fails before anything moves. Once the mode is set, a window that will
    not reflow is logged rather than fatal — the screen already turned, so the
    op still succeeds and the API and the display stay in agreement.
    """
    width = request.get("width")
    height = request.get("height")
    if (
        isinstance(width, bool)
        or not isinstance(width, int)
        or isinstance(height, bool)
        or not isinstance(height, int)
        or width <= 0
        or height <= 0
        or width > 16384
        or height > 16384
    ):
        raise ValueError("width and height must be positive integers")
    if not _launch_lock.acquire(timeout=5):
        raise TimeoutError("the desktop is busy placing a window; try again")
    try:
        display_set_mode(width, height)
        try:
            _reflow_windows(width, height)
        except Exception as error:
            print(f"a11y: window reflow after display rotate failed: {error}", flush=True)
    finally:
        _launch_lock.release()
    return {"width": width, "height": height}


def snapshot(request: dict[str, object]) -> dict[str, object]:
    maximum = request.get("maxNodes")
    if isinstance(maximum, bool) or not isinstance(maximum, int):
        raise ValueError("maxNodes must be an integer")
    if not 1 <= maximum <= 5000:
        raise ValueError("maxNodes must be between 1 and 5000")
    desktop = pyatspi.Registry.getDesktop(0)
    return serialize_accessible(
        desktop,
        {"remaining": maximum},
        desktop_coords=pyatspi.DESKTOP_COORDS,
    )


def _display_size() -> tuple[int, int] | None:
    result = subprocess.run(
        ["xdotool", "getdisplaygeometry"], capture_output=True, text=True, timeout=5
    )
    parts = result.stdout.split()
    if result.returncode != 0 or len(parts) != 2 or not all(part.isdigit() for part in parts):
        return None
    return int(parts[0]), int(parts[1])


def ui_observe_op(request: dict[str, object]) -> dict[str, object]:
    window = request.get("window", "")
    if not isinstance(window, str):
        raise ValueError("window must be a string")
    desktop = pyatspi.Registry.getDesktop(0)
    return ui_observe(desktop, window, _active_window_info(), _display_size())


def ui_resolve_op(request: dict[str, object]) -> dict[str, object]:
    ref = request.get("ref")
    if not isinstance(ref, str):
        raise ValueError("ref must be a string")
    # The screen may have turned since the ref's snapshot, so judge the ref
    # against the live size rather than the one observe() last recorded.
    return ui_resolve(ref, _display_size())


class SessionHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        try:
            raw = self.rfile.readline(MAX_CLIPBOARD_REQUEST_BYTES + 1)
            if not raw or len(raw) > MAX_CLIPBOARD_REQUEST_BYTES:
                raise ValueError("request is empty or too large")
            request = json.loads(raw)
            if not isinstance(request, dict):
                raise ValueError("request must be a JSON object")
            op = request.get("op") or "snapshot"
            if len(raw) > MAX_REQUEST_BYTES and op != "clipboard_write":
                raise ValueError("request is empty or too large")
            storage = getattr(getattr(self, "server", None), "storage", None)
            if op == "snapshot":
                with _launch_lock:
                    data = snapshot(request)
            elif op == "ui_observe":
                with _launch_lock:
                    data = ui_observe_op(request)
            elif op == "ui_resolve":
                with _launch_lock:
                    data = ui_resolve_op(request)
            elif op == "open_url":
                data = open_url(request)
            elif op == "place_browser":
                data = place_browser(request)
            elif op == "set_display":
                data = set_display(request)
            elif op == "clipboard_read":
                data = _clipboard.read()
            elif op == "clipboard_write":
                data = _clipboard.write(request.get("text"))
            elif op == "clipboard_forget":
                data = _clipboard.forget()
            elif op == "file_list":
                data = _files.list(request.get("folder"))
            elif op == "file_put":
                data = self._receive_file(request)
            elif op == "file_get":
                self._send_file(request)
                return
            elif op == "web_ports":
                data = web_ports()
            elif op == "browser_status":
                data = browser_status()
            elif op == "terminal_list":
                with _terminal_lock:
                    data = {"sessions": _terminals().list_sessions()}
            elif op == "terminal_create":
                with _terminal_lock:
                    data = _terminals().create(
                        request.get("name"), cwd=request.get("cwd")
                    )
            elif op == "terminal_destroy":
                with _terminal_lock:
                    data = _terminals().destroy(request.get("name"))
            elif op == "terminal_capture":
                with _terminal_lock:
                    data = _terminals().capture(
                        request.get("name"), request.get("lines", 100)
                    )
            elif op == "terminal_send":
                with _terminal_lock:
                    data = _terminals().send(
                        request.get("name"),
                        request.get("text"),
                        enter=request.get("enter", True),
                    )
            elif op == "storage_summary":
                data = _require_storage(storage).summary()
            elif op == "storage_status":
                data = _require_storage(storage).status()
            elif op == "storage_cleanup":
                action = request.get("action")
                if not isinstance(action, str):
                    raise ValueError("action must be a string")
                data = _require_storage(storage).start_job(action)
            else:
                raise ValueError(f"unsupported op {op!r}")
            response = {"ok": True, "data": data}
        except ValueError as error:
            response = {
                "ok": False,
                "error": {"code": "VALIDATION", "message": str(error)},
            }
        except UIRefError as error:
            response = {
                "ok": False,
                "error": {"code": "UI_REF", "message": str(error)},
            }
        except LaunchError as error:
            response = {
                "ok": False,
                "error": {"code": "LAUNCH_FAILED", "message": str(error)},
            }
        except FileError as error:
            response = {
                "ok": False,
                "error": {"code": error.code, "message": str(error)},
            }
        except ClipboardError as error:
            response = {
                "ok": False,
                "error": {"code": "CLIPBOARD_FAILED", "message": str(error)},
            }
        except TerminalValidationError as error:
            response = {
                "ok": False,
                "error": {"code": "TERMINAL_VALIDATION", "message": str(error)},
            }
        except TerminalNotFoundError as error:
            response = {
                "ok": False,
                "error": {"code": "TERMINAL_NOT_FOUND", "message": str(error)},
            }
        except TerminalError as error:
            response = {
                "ok": False,
                "error": {"code": "TERMINAL_FAILED", "message": str(error)},
            }
        except StorageBusy as error:
            response = {
                "ok": False,
                "error": {"code": "STORAGE_BUSY", "message": str(error)},
            }
        except StorageUnavailableError as error:
            response = {
                "ok": False,
                "error": {"code": "STORAGE_UNAVAILABLE", "message": str(error)},
            }
        except Exception:
            response = {
                "ok": False,
                "error": {"code": "ADAPTER_FAILED", "message": "desktop session adapter failed"},
            }
        try:
            self._reply(response)
        except BrokenPipeError:
            pass  # the control API stopped waiting

    def _reply(self, response: dict[str, object]) -> None:
        self.wfile.write(json.dumps(response, separators=(",", ":")).encode() + b"\n")

    def _receive_file(self, request: dict[str, object]) -> dict[str, object]:
        """Answers once when the bytes may come, and once when the file is saved."""
        self.connection.settimeout(STALL_SECONDS)
        return _files.receive(
            request.get("name"),
            request.get("size"),
            self.rfile,
            lambda: self._reply({"ok": True, "data": {}}),
        )

    def _send_file(self, request: dict[str, object]) -> None:
        file, info = _files.open(request.get("path"))
        with file:
            self._reply({"ok": True, "data": info})
            self.connection.settimeout(STALL_SECONDS)
            left = int(info["sizeBytes"])  # type: ignore[call-overload]
            try:
                while left and (chunk := file.read(min(left, CHUNK))):
                    self.wfile.write(chunk)
                    left -= len(chunk)
            except OSError:
                pass  # the reader went away


class SessionAdapterServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    # open_url can block for the full window wait; per-connection threads keep
    # a slow launch from stalling browser_status and snapshot lookups.
    daemon_threads = True

    def __init__(self, path: str, group: str, storage: StorageService | None = None) -> None:
        Path(path).unlink(missing_ok=True)
        super().__init__(path, SessionHandler)
        self.storage = storage
        os.chown(path, -1, grp.getgrnam(group).gr_gid)
        os.chmod(path, 0o660)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--socket", default="/run/virdes-access/a11y.sock")
    parser.add_argument("--group", default="virdesaccess")
    args = parser.parse_args()
    storage_logger()
    storage = StorageService(CleanupConfig.from_env())
    storage.start()
    _files.remove_leftovers()
    with SessionAdapterServer(args.socket, args.group, storage=storage) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
