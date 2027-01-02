#!/usr/bin/env python3
"""Single-origin HTTP contract for human handoff and AI desktop control."""

from __future__ import annotations

import argparse
import base64
import datetime
import json
import os
import pwd
import re
import socket
import subprocess
import tempfile
import threading
import time
import traceback
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import BinaryIO, Protocol
from urllib.parse import unquote, urlsplit

from . import display
from .auth import secrets_match
from .domain import (
    ConflictError,
    ControlLease,
    ControlLockedError,
    ObservationPausedError,
    ValidationError,
)
from .embed import PROTOCOL_VERSION, TICKET_SECONDS as EMBED_TICKET_SECONDS
from .embed import EmbedTickets, allowed_origins
from .evidence import (
    RECORDING_NAME,
    SCREENSHOT_NAME,
    TICKET_SECONDS,
    EvidenceStore,
    byte_range,
    limit_bytes,
)
from .files import LINK_SECONDS, FileError, FileTransfer, upload_limit
from .handoff import NOTE_LIMIT, TAKEOVER_MODES, HandoffRequest
from .events import EventLog
from .idle import IdleClock, stop_after_seconds
from . import install_feed
from .input_controller import InputController, SubprocessRunner
from .metrics import MetricsRegistry
from .recording import (
    RecordingConflictError,
    RecordingError,
    RecordingNotFoundError,
    ScreenRecorder,
)
from .preview import PreviewError, Previews, listening
from .profiles import DEFAULT_PROFILE, PROFILES, Pace, startup_profile
from .showcase import ShowcaseCamera
from .tmux_bridge import (
    TerminalError,
    TerminalNotFoundError,
    TerminalValidationError,
    TmuxBridge,
    resolve_terminal_cwd,
    validate_capture_lines,
    validate_session_name,
    validate_terminal_input,
)


class Broker(Protocol):
    def request(self, document: dict[str, object]) -> dict[str, object]: ...


class ScreenshotSource(Protocol):
    def capture(self) -> bytes: ...


class AccessibilitySource(Protocol):
    def snapshot(self) -> dict[str, object]: ...
    def observe(self, window: str) -> dict[str, object]: ...
    def resolve(self, ref: str) -> dict[str, object]: ...


class LauncherSource(Protocol):
    def open_url(self, url: str, window: Sequence[int]) -> dict[str, object]: ...
    def place_browser(self, window: Sequence[int]) -> dict[str, object]: ...
    def read_clipboard(self) -> dict[str, object]: ...
    def write_clipboard(self, text: object) -> dict[str, object]: ...
    def forget_clipboard(self) -> dict[str, object]: ...
    def browser_status(self) -> dict[str, object]: ...


class CursorSource(Protocol):
    def position(self) -> dict[str, int]: ...


class TerminalBackend(Protocol):
    def list_sessions(self) -> list[dict[str, object]]: ...
    def create(self, name: str, *, cwd: str | None = None) -> dict[str, object]: ...
    def destroy(self, name: str) -> dict[str, object]: ...
    def capture(self, name: str, lines: int = 100) -> dict[str, object]: ...
    def send(self, name: str, text: str, *, enter: bool = True) -> dict[str, object]: ...


class SessionAdapterError(Exception):
    """The desktop session adapter could not complete the operation."""


class UIRefError(Exception):
    """A ui_inspect ref failed live validation; the caller must observe again."""


class BrokerClient:
    def __init__(self, path: str) -> None:
        self.path = path

    def request(self, document: dict[str, object]) -> dict[str, object]:
        payload = json.dumps(document).encode("utf-8") + b"\n"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(920)
            client.connect(self.path)
            client.sendall(payload)
            response = bytearray()
            while not response.endswith(b"\n") and len(response) <= 65536:
                chunk = client.recv(65536)
                if not chunk:
                    break
                response.extend(chunk)
        if len(response) > 65536:
            raise RuntimeError("install broker response is too large")
        document = json.loads(response)
        if not document.get("ok"):
            error = document.get("error", {})
            message = error.get("message", "install broker rejected the request")
            raise ValidationError(message)
        return document["data"]


DEFAULT_IDLE_LIMIT_SECONDS = 300


def idle_limit_seconds(env: Mapping[str, str]) -> int:
    """How long a viewer keeps human control without input; 0 means no limit."""
    raw = env.get("VIRDES_CONTROL_IDLE_SECONDS", "").strip()
    if not raw:
        return DEFAULT_IDLE_LIMIT_SECONDS
    if raw.isascii() and raw.isdigit() and (int(raw) == 0 or int(raw) >= 10):
        return int(raw)
    print(
        "control-api: VIRDES_CONTROL_IDLE_SECONDS must be 0 or at least 10; "
        f"using {DEFAULT_IDLE_LIMIT_SECONDS}",
        flush=True,
    )
    return DEFAULT_IDLE_LIMIT_SECONDS


class ScrotScreenshot:
    def capture(self) -> bytes:
        descriptor, raw_path = tempfile.mkstemp(prefix="virdes-shot-", suffix=".png")
        os.close(descriptor)
        path = Path(raw_path)
        try:
            subprocess.run(["scrot", "--overwrite", str(path)], check=True, timeout=15)
            return path.read_bytes()
        finally:
            path.unlink(missing_ok=True)


class SocketAccessibility:
    def __init__(self, path: str) -> None:
        self.path = path

    def _call(self, document: dict[str, object]) -> dict[str, object]:
        request = json.dumps(document).encode("utf-8") + b"\n"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(15)
            client.connect(self.path)
            client.sendall(request)
            response = bytearray()
            while not response.endswith(b"\n") and len(response) <= 2 * 1024 * 1024:
                chunk = client.recv(65536)
                if not chunk:
                    break
                response.extend(chunk)
        if len(response) > 2 * 1024 * 1024:
            raise RuntimeError("accessibility response is too large")
        reply = json.loads(response)
        if not isinstance(reply, dict):
            raise RuntimeError("accessibility adapter returned an invalid response")
        return reply

    def snapshot(self) -> dict[str, object]:
        reply = self._call({"maxNodes": 1000})
        if not reply.get("ok"):
            raise RuntimeError("accessibility adapter failed")
        return reply["data"]

    def observe(self, window: str) -> dict[str, object]:
        return self._ui_call({"op": "ui_observe", "window": window})

    def resolve(self, ref: str) -> dict[str, object]:
        return self._ui_call({"op": "ui_resolve", "ref": ref})

    def _ui_call(self, document: dict[str, object]) -> dict[str, object]:
        reply = self._call(document)
        if reply.get("ok") is True:
            data = reply.get("data")
            if not isinstance(data, dict):
                raise SessionAdapterError("session adapter returned an invalid response")
            return data
        error = reply.get("error")
        code = error.get("code") if isinstance(error, dict) else None
        message = (
            error.get("message", "session adapter rejected the request")
            if isinstance(error, dict)
            else "session adapter rejected the request"
        )
        if code == "UI_REF":
            raise UIRefError(str(message))
        if code == "VALIDATION":
            raise ValidationError(str(message))
        raise SessionAdapterError(str(message))


# Holds a full clipboard, whose bytes can take six each as JSON.
ADAPTER_RESPONSE_LIMIT = 512 * 1024


class SocketLauncher:
    """Client for the browser window and clipboard ops of the UID-1000 session adapter."""

    def __init__(self, path: str) -> None:
        self.path = path

    def open_url(self, url: str, window: Sequence[int]) -> dict[str, object]:
        return self._call({"op": "open_url", "url": url, "window": list(window)}, 20)

    def place_browser(self, window: Sequence[int]) -> dict[str, object]:
        """Move the open browser window, if there is one."""
        return self._call({"op": "place_browser", "window": list(window)}, 5)

    def set_display(self, width: int, height: int) -> dict[str, object]:
        """Rotate the screen through the desktop-user session adapter."""
        return self._call(
            {"op": "set_display", "width": width, "height": height}, 20
        )

    def read_clipboard(self) -> dict[str, object]:
        return self._call({"op": "clipboard_read"}, 6)

    def write_clipboard(self, text: object) -> dict[str, object]:
        return self._call({"op": "clipboard_write", "text": text}, 10)

    def forget_clipboard(self) -> dict[str, object]:
        """Empty the clipboard if it still holds the last write."""
        return self._call({"op": "clipboard_forget"}, 10)

    def browser_status(self) -> dict[str, object]:
        """Last observed browser launch state from the session adapter.

        Bounded tightly: health calls this on every request, so a stuck
        adapter must degrade to unavailable rather than stall the endpoint.
        """
        return self._call({"op": "browser_status"}, 0.5)

    def web_ports(self) -> dict[str, object]:
        return self._call({"op": "web_ports"}, 5)

    def _call(self, request: dict[str, object], timeout: float) -> dict[str, object]:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(timeout)
            client.connect(self.path)
            client.sendall(json.dumps(request).encode("utf-8") + b"\n")
            response = bytearray()
            while not response.endswith(b"\n") and len(response) <= ADAPTER_RESPONSE_LIMIT:
                chunk = client.recv(65536)
                if not chunk:
                    break
                response.extend(chunk)
        document = json.loads(response)
        if not document.get("ok"):
            error = document.get("error", {})
            message = error.get("message", "session adapter rejected the request")
            if error.get("code") == "VALIDATION":
                raise ValidationError(message)
            raise SessionAdapterError(message)
        data = document.get("data")
        if not isinstance(data, dict):
            raise SessionAdapterError("session adapter returned an invalid response")
        return data


TERMINAL_RESPONSE_LIMIT = 1024 * 1024
TERMINAL_SOCKET_TIMEOUT = 25


class SocketTerminals:
    """Terminal backend that dispatches ops to the desktop-user session adapter.

    Every method applies the same validation as TmuxBridge before touching
    the socket, so malformed input fails as a 422 without a round trip; the
    adapter then validates independently through its own TmuxBridge. Socket
    failures and malformed replies surface as TerminalError (503), never as
    a silent fallback to a local tmux run.
    """

    def __init__(self, path: str, *, home: Path | None = None) -> None:
        self.path = path
        self.home = home or Path(os.environ.get("VIRDES_DESKTOP_HOME", "/home/desktop"))

    def _request(self, document: dict[str, object]) -> dict[str, object]:
        payload = json.dumps(document).encode("utf-8") + b"\n"
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(TERMINAL_SOCKET_TIMEOUT)
                client.connect(self.path)
                client.sendall(payload)
                response = bytearray()
                while not response.endswith(b"\n") and len(response) <= TERMINAL_RESPONSE_LIMIT:
                    chunk = client.recv(65536)
                    if not chunk:
                        break
                    response.extend(chunk)
        except OSError as error:
            raise TerminalError(f"session adapter request failed: {error}") from error
        if len(response) > TERMINAL_RESPONSE_LIMIT:
            raise TerminalError("session adapter response is too large")
        try:
            reply = json.loads(response)
        except json.JSONDecodeError as error:
            raise TerminalError("session adapter returned malformed JSON") from error
        if not isinstance(reply, dict) or reply.get("ok") is not True:
            error = reply.get("error") if isinstance(reply, dict) else None
            code = error.get("code") if isinstance(error, dict) else None
            message = (
                error.get("message", "session adapter rejected the request")
                if isinstance(error, dict)
                else "session adapter rejected the request"
            )
            if code == "TERMINAL_VALIDATION":
                raise TerminalValidationError(str(message))
            if code == "TERMINAL_NOT_FOUND":
                raise TerminalNotFoundError(str(message))
            raise TerminalError(str(message))
        data = reply.get("data")
        if not isinstance(data, dict):
            raise TerminalError("session adapter returned an invalid response")
        return data

    def list_sessions(self) -> list[dict[str, object]]:
        data = self._request({"op": "terminal_list"})
        sessions = data.get("sessions")
        if not isinstance(sessions, list):
            raise TerminalError("session adapter returned an invalid response")
        return sessions

    def create(self, name: str, *, cwd: str | None = None) -> dict[str, object]:
        name = validate_session_name(name)
        workdir = resolve_terminal_cwd(self.home, cwd)
        return self._request(
            {"op": "terminal_create", "name": name, "cwd": str(workdir)}
        )

    def destroy(self, name: str) -> dict[str, object]:
        name = validate_session_name(name)
        return self._request({"op": "terminal_destroy", "name": name})

    def capture(self, name: str, lines: int = 100) -> dict[str, object]:
        name = validate_session_name(name)
        lines = validate_capture_lines(lines)
        return self._request({"op": "terminal_capture", "name": name, "lines": lines})

    def send(self, name: str, text: str, *, enter: bool = True) -> dict[str, object]:
        name = validate_session_name(name)
        validate_terminal_input(text, enter)
        return self._request(
            {"op": "terminal_send", "name": name, "text": text, "enter": enter}
        )


class StorageBusyError(Exception):
    """A storage cleanup job is already running on the session adapter."""


STORAGE_RESPONSE_LIMIT = 1024 * 1024
STORAGE_SOCKET_TIMEOUT = 1.0


class SocketStorage:
    """Storage status/cleanup client for the desktop-user session adapter.

    All ops are cheap on the adapter side: status/summary read cached state
    and cleanup only reserves a background job, so the socket timeout stays
    near one second and scans never block this caller.
    """

    def __init__(self, path: str) -> None:
        self.path = path

    def _request(self, document: dict[str, object]) -> dict[str, object]:
        payload = json.dumps(document).encode("utf-8") + b"\n"
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(STORAGE_SOCKET_TIMEOUT)
                client.connect(self.path)
                client.sendall(payload)
                response = bytearray()
                while (
                    not response.endswith(b"\n")
                    and len(response) <= STORAGE_RESPONSE_LIMIT
                ):
                    chunk = client.recv(65536)
                    if not chunk:
                        break
                    response.extend(chunk)
        except OSError as error:
            raise SessionAdapterError(f"session adapter request failed: {error}") from error
        if len(response) > STORAGE_RESPONSE_LIMIT:
            raise SessionAdapterError("session adapter response is too large")
        try:
            reply = json.loads(response)
        except json.JSONDecodeError as error:
            raise SessionAdapterError("session adapter returned malformed JSON") from error
        if not isinstance(reply, dict) or reply.get("ok") is not True:
            error = reply.get("error") if isinstance(reply, dict) else None
            code = error.get("code") if isinstance(error, dict) else None
            message = (
                error.get("message", "session adapter rejected the request")
                if isinstance(error, dict)
                else "session adapter rejected the request"
            )
            if code == "STORAGE_BUSY":
                raise StorageBusyError(str(message))
            if code == "VALIDATION":
                raise ValidationError(str(message))
            raise SessionAdapterError(str(message))
        data = reply.get("data")
        if not isinstance(data, dict):
            raise SessionAdapterError("session adapter returned an invalid response")
        return data

    def summary(self) -> dict[str, object]:
        return self._request({"op": "storage_summary"})

    def status(self) -> dict[str, object]:
        return self._request({"op": "storage_status"})

    def cleanup(self, action: str) -> dict[str, object]:
        return self._request({"op": "storage_cleanup", "action": action})


class XdotoolCursor:
    FIELDS = {"X": "x", "Y": "y", "SCREEN": "screen", "WINDOW": "window"}

    def position(self) -> dict[str, int]:
        result = subprocess.run(
            ["xdotool", "getmouselocation", "--shell"],
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        )
        values: dict[str, int] = {}
        for line in result.stdout.splitlines():
            name, separator, raw_value = line.partition("=")
            if separator and name in self.FIELDS:
                values[self.FIELDS[name]] = int(raw_value)
        if set(values) != set(self.FIELDS.values()):
            raise RuntimeError("xdotool returned an incomplete cursor position")
        return values


class DesktopDrawn:
    """Whether the first picture of the desktop is there.

    The screen exists about a second before its panel, and the wallpaper comes last,
    later on a busy computer. An agent that looks in between sees a black screen.
    """

    WINDOWS = ("xfdesktop", "xfce4-panel")
    # An almost black screen makes a very small PNG file. A person may have chosen
    # a plain background, so the wait for more has an end.
    PICTURE_BYTES = 100_000
    LONGEST_WAIT_SECONDS = 5.0

    def __init__(
        self, capture: Callable[[], bytes], clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._capture = capture
        self._clock = clock
        self._since: float | None = None
        self._ready = False

    def ready(self) -> bool:
        if self._ready:
            return True
        if self._since is None:
            if not all(map(self._visible, self.WINDOWS)):
                return False
            self._since = self._clock()
        self._ready = (
            self._clock() - self._since >= self.LONGEST_WAIT_SECONDS or self._has_picture()
        )
        return self._ready

    def _has_picture(self) -> bool:
        try:
            return len(self._capture()) >= self.PICTURE_BYTES
        except (OSError, subprocess.SubprocessError):
            return False

    @staticmethod
    def _visible(name: str) -> bool:
        try:
            found = subprocess.run(
                ["xdotool", "search", "--onlyvisible", "--class", name],
                capture_output=True, timeout=1, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return bool(found.stdout.strip())


@dataclass(frozen=True)
class Response:
    status: int
    body: bytes = b""
    content_type: str = "application/json; charset=utf-8"
    file_path: str | None = None
    file_name: str | None = None
    headers: tuple[tuple[str, str], ...] = ()


def json_response(status: int, value: object) -> Response:
    return Response(status, json.dumps(value, separators=(",", ":")).encode("utf-8"))


RAW_RECORDING_NAME = re.compile(r"^\.virdes-\d{8}-\d{6}\.source\.mp4$")
UI_REF_PATTERN = re.compile(r"^s\d{1,9}e\d{1,5}$")
SCREENSHOT_DIR = Path(
    os.environ.get("VIRDES_SCREENSHOT_DIR", "/home/desktop/Downloads/screenshots")
)
# Mirrors maxResponseBytes in computer-mcp/internal/virdes/client.go: the whole
# JSON envelope — including base64's 4/3 inflation of the saved PNG — must fit
# inside it, or the client drops the response after the file was written.
MAX_RESPONSE_BYTES = 8 * 1024 * 1024

# Browser states the session adapter can legitimately report through
# browser_status; anything else means the response was malformed.
BROWSER_HEALTH_STATES = frozenset({"unknown", "ready", "failed"})


def file_response(path: Path, content_type: str = "video/mp4") -> Response:
    """Serve a media file as a streamed download response."""
    return Response(
        status=200,
        content_type=content_type,
        file_path=str(path),
        file_name=path.name,
    )


class ControlApplication:
    def __init__(
        self,
        *,
        token: str,
        human_token: str,
        lease: ControlLease,
        input_controller: InputController,
        broker: Broker,
        screenshotter: ScreenshotSource,
        accessibility: AccessibilitySource,
        cursor: CursorSource,
        width: int,
        height: int,
        events: EventLog | None = None,
        metrics: MetricsRegistry | None = None,
        recorder: ScreenRecorder | None = None,
        terminals: TerminalBackend | None = None,
        launcher: LauncherSource | None = None,
        storage: SocketStorage | None = None,
        evidence: EvidenceStore | None = None,
        files: FileTransfer | None = None,
        previews: Previews | None = None,
        is_drawn: Callable[[], bool] = lambda: True,
        profile: str = DEFAULT_PROFILE,
        takeover: str = TAKEOVER_MODES[0],
        embed_origins: Sequence[str] = (),
        embed_tickets: EmbedTickets | None = None,
    ) -> None:
        if len(token) < 12:
            raise ValueError("operator token must have at least 12 characters")
        if len(human_token) < 8:
            raise ValueError("human control token must have at least 8 characters")
        self.token = token
        self.human_token = human_token
        self.lease = lease
        self.idle_limit_seconds = idle_limit_seconds(os.environ)
        self.input = input_controller
        self.broker = broker
        self.screenshotter = screenshotter
        self.accessibility = accessibility
        self.cursor = cursor
        self.width = width
        self.height = height
        self.events = events or EventLog()
        self.metrics = metrics or MetricsRegistry()
        self.recorder = recorder or ScreenRecorder(width=width, height=height)
        try:
            self.recorder.on_render_finished = self._recording_render_finished
        except AttributeError:
            pass
        self.terminals = terminals or SocketTerminals("/run/virdes-access/a11y.sock")
        self.launcher = launcher or SocketLauncher("/run/virdes-access/a11y.sock")
        self.storage = storage or SocketStorage("/run/virdes-access/a11y.sock")
        self.evidence = evidence or EvidenceStore(
            Path(getattr(self.recorder, "output_dir", None) or ScreenRecorder.OUTPUT_DIR),
            SCREENSHOT_DIR,
            max_bytes=limit_bytes(os.environ),
        )
        self.files = files or FileTransfer("/run/virdes-access/a11y.sock")
        self.upload_limit = upload_limit(os.environ)
        self.previews = previews or Previews(None)
        self._is_drawn = is_drawn
        self._takeover_lock = threading.Lock()
        self._mode_lock = threading.Lock()
        self._display_lock = threading.Lock()
        self._display_revision = 0
        self._clipboard_lock = threading.Lock()
        self._clipboard_watched = False
        self.handoff = HandoffRequest(lease)
        self.idle = IdleClock(stop_after_seconds(os.environ), self._idle_busy)
        self.embed_origins = list(embed_origins)
        self.embed_tickets = embed_tickets or EmbedTickets()
        self.profile = PROFILES[profile]
        self.takeover = takeover
        self.input.pace = self.pace
        self.showcase = ShowcaseCamera(
            width=width, height=height, active_zoom=self.profile.observer_zoom
        )
        self.showcase.subscribe(self._showcase_changed)
        set_pointer_observer = getattr(self.input, "set_pointer_observer", None)
        if callable(set_pointer_observer):
            set_pointer_observer(self._showcase_pointer_activity)
        set_action_observer = getattr(self.input, "set_action_observer", None)
        if callable(set_action_observer):
            set_action_observer(self.recorder.log_action)

    def pace(self) -> Pace:
        """How fast agent input runs now.

        A recording always shows the demo pace: a viewer cannot follow input
        that is meant to save time, and nobody has to switch before a take.
        """
        if self.recorder.state().active:
            return PROFILES["demo"].pace
        return self.profile.pace

    def _idle_busy(self) -> bool:
        """Work in flight counts as use even when nobody sends requests."""
        if self.lease.state().get("owner") != "none":
            return True
        recording = self.recorder.state().as_dict()
        if recording.get("active"):
            return True
        render = recording.get("render")
        if isinstance(render, dict) and render.get("status") == "rendering":
            return True
        return self.handoff.state().get("status") == "pending"

    def _profile_state(self) -> dict[str, object]:
        return {
            "profile": self.profile.name,
            "profiles": list(PROFILES),
            "pace": self.pace().as_dict(),
        }

    def _switch_profile(self, name: object) -> dict[str, object]:
        if not isinstance(name, str) or name not in PROFILES:
            raise ValidationError(f"profile must be one of {', '.join(PROFILES)}")
        if name != self.profile.name:
            self.profile = PROFILES[name]
            self.showcase.set_active_zoom(self.profile.observer_zoom)
            try:
                with self._display_lock:
                    self.launcher.place_browser(
                        self.profile.browser_rect(self.width, self.height)
                    )
            except Exception as error:
                # The next open_url places the window.
                print(f"control-api: browser window not moved: {error}", flush=True)
            self._emit("profile.changed", f"Switched to the {name} profile", {"profile": name})
        return self._profile_state()

    def _switch_takeover(self, mode: object) -> dict[str, object]:
        if mode not in TAKEOVER_MODES:
            raise ValidationError(f"takeover must be one of {', '.join(TAKEOVER_MODES)}")
        with self._mode_lock:
            changed = mode != self.takeover
            self.takeover = str(mode)
            if mode == "locked":
                lease = self.lease.state()
                if lease["owner"] == "human":
                    self._human_control("release", {"sessionId": lease["ownerId"]})
        if changed:
            self._emit("takeover.changed", f"Taking control: {mode}", {"takeover": mode})
        return {"takeover": self.takeover}

    def _display_state(self) -> dict[str, object]:
        return {
            "width": self.width,
            "height": self.height,
            "orientation": display.orientation(self.width, self.height),
            "revision": self._display_revision,
        }

    def _recording_busy(self) -> bool:
        state = self.recorder.state().as_dict()
        if state.get("active"):
            return True
        render = state.get("render")
        return isinstance(render, dict) and render.get("status") == "rendering"

    def _screen_is(self, width: int, height: int) -> bool:
        """The X display already shows this size, whatever the caller saw."""
        try:
            return display.current_size(os.environ) == (width, height)
        except Exception:
            return False

    def _rotate_display(self, headers: object, body: dict[object, object]) -> Response:
        """POST /api/v1/display: rotate the screen between orientations."""
        orientation = body.get("orientation")
        if orientation not in ("portrait", "landscape"):
            raise ValidationError("orientation must be portrait or landscape")
        # The lease decision and the mode change share one lock: a claim or an
        # input that lands mid-rotate waits for the new size, and a rotate
        # never slips into a turn that just started.
        with self._display_lock:
            if self._human_request(headers):
                session_id = body.get("sessionId")
                if not isinstance(session_id, str) or not session_id:
                    raise ValidationError("sessionId is required")
                lease = self.lease.state()
                if lease["owner"] == "agent":
                    return self._error(
                        409,
                        "AGENT_ACTIVE",
                        "the agent is working; try again in a moment, or take control first",
                    )
                if lease["owner"] == "human" and lease["ownerId"] != session_id:
                    return self._error(409, "CONTROL_HELD", "another person has control")
            elif self._authorized(headers):
                agent_id = self._identifier(body.get("agentId"), "agentId")
                self.lease.claim_agent(agent_id)
            else:
                return self._unauthorized()

            if self._recording_busy():
                return self._error(
                    409,
                    "RECORDING_ACTIVE",
                    "stop the recording before you rotate the screen",
                )
            if orientation == display.orientation(self.width, self.height):
                return json_response(200, self._display_state())
            target_width, target_height = self.height, self.width
            if os.environ.get("VIRDES_NATIVE") == "1":
                return self._error(
                    503, "DEPENDENCY_UNAVAILABLE", "this display cannot rotate"
                )
            try:
                self.launcher.set_display(target_width, target_height)
            except Exception as error:
                print(f"control-api: display rotate failed: {error}", flush=True)
                # A slow or dropped adapter call can still have turned the
                # screen; only a display that did not reach the target is a
                # failure, so API state and the screen never disagree.
                if not self._screen_is(target_width, target_height):
                    return self._error(
                        503, "DEPENDENCY_UNAVAILABLE", "this display cannot rotate"
                    )
            self.width = target_width
            self.height = target_height
            self.input.width = target_width
            self.input.height = target_height
            self.recorder.resize(target_width, target_height)
            self.showcase.resize(target_width, target_height)
            try:
                self.launcher.place_browser(
                    self.profile.browser_rect(target_width, target_height)
                )
            except Exception as error:
                # The next open_url places the window.
                print(f"control-api: browser window not moved: {error}", flush=True)
            self._display_revision += 1
            state = self._display_state()
            self._emit("display.changed", "Display rotated", state)
            return json_response(200, state)

    def _refresh_storage_metrics(self) -> None:
        """Publish storage free/total gauges; never scans the filesystem."""
        health = self._storage_health()
        free = health.get("freeBytes")
        total = health.get("totalBytes")
        if (
            isinstance(free, bool)
            or isinstance(total, bool)
            or not isinstance(free, int)
            or not isinstance(total, int)
        ):
            self.metrics.unset("virdes_storage_free_bytes")
            self.metrics.unset("virdes_storage_total_bytes")
            return
        self.metrics.set("virdes_storage_free_bytes", free)
        self.metrics.set("virdes_storage_total_bytes", total)

    def _browser_status(self) -> dict[str, object]:
        """Last observed browser launch state for the public health document.

        Last-observed, not a live probe: the session adapter reports the
        outcome of the most recent validated open_url. Any socket, timeout,
        or malformed-response failure degrades to unavailable so the rest of
        health stays useful while the adapter is busy or down.
        """
        try:
            status = self.launcher.browser_status()
        except Exception:
            return {"status": "unavailable"}
        value = status.get("status") if isinstance(status, dict) else None
        if not isinstance(value, str) or value not in BROWSER_HEALTH_STATES:
            return {"status": "unavailable"}
        return {"status": value}

    def _storage_health(self) -> dict[str, object]:
        """Last storage summary for the public health document.

        Same degrade contract as _browser_status: any socket, timeout, or
        malformed-response failure reports unavailable instead of stalling
        health. The adapter only ever answers with its cheap cached summary.
        """
        try:
            summary = self.storage.summary()
        except Exception:
            return {"status": "unavailable"}
        if not isinstance(summary, dict):
            return {"status": "unavailable"}
        free = summary.get("freeBytes")
        total = summary.get("totalBytes")
        if (
            isinstance(free, bool)
            or isinstance(total, bool)
            or not isinstance(free, int)
            or not isinstance(total, int)
            or free < 0
            or total < 0
        ):
            return {"status": "unavailable"}
        warnings = summary.get("warnings")
        return {
            "freeBytes": free,
            "totalBytes": total,
            "warnings": [str(w) for w in warnings] if isinstance(warnings, list) else [],
        }

    def _emit(self, kind: str, title: str, detail: dict[str, object] | None = None) -> None:
        self.events.emit(kind, title, detail)

    def handle(
        self, method: str, path: str, headers: object, body: object | None
    ) -> Response:
        try:
            self._touch_idle(headers)
            return self._dispatch(method, urlsplit(path).path, headers, body)
        except ValidationError as error:
            return self._error(422, "VALIDATION_ERROR", str(error))
        except FileError as error:
            return self._file_error(error)
        except UIRefError as error:
            return self._error(410, "OBSERVE_AGAIN", str(error))
        except ObservationPausedError as error:
            return self._error(409, "OBSERVATION_PAUSED", str(error))
        except ControlLockedError as error:
            return self._error(409, "CONTROL_LOCKED", str(error))
        except ConflictError as error:
            self.metrics.inc("virdes_control_conflicts_total")
            return self._error(409, "CONTROL_CONFLICT", str(error))
        except RecordingConflictError as error:
            self.metrics.inc("virdes_control_conflicts_total")
            return self._error(409, "CONTROL_CONFLICT", str(error))
        except RecordingNotFoundError as error:
            return self._error(404, "NOT_FOUND", str(error))
        except TerminalValidationError as error:
            return self._error(422, "VALIDATION_ERROR", str(error))
        except TerminalNotFoundError as error:
            return self._error(404, "NOT_FOUND", str(error))
        except StorageBusyError as error:
            return self._error(409, "STORAGE_BUSY", str(error))
        except (RecordingError, TerminalError, SessionAdapterError) as error:
            return self._error(503, "DEPENDENCY_UNAVAILABLE", str(error))
        except (subprocess.SubprocessError, OSError, json.JSONDecodeError) as error:
            print(f"control-api: dependency failure: {error}", flush=True)
            return self._error(503, "DEPENDENCY_UNAVAILABLE", "desktop dependency failed")
        except Exception:
            traceback.print_exc()
            return self._error(500, "INTERNAL_ERROR", "control service failed")

    def _dispatch(
        self, method: str, path: str, headers: object, body: object | None
    ) -> Response:
        if method == "GET" and path == "/api/v1/health":
            return json_response(
                200,
                {
                    "status": "ok",
                    "version": os.environ.get("VIRDES_VERSION") or "dev",
                    "revision": os.environ.get("VIRDES_REVISION") or None,
                    "uptimeMs": self.events.uptime_ms(),
                    "display": {
                        "width": self.width,
                        "height": self.height,
                        "orientation": display.orientation(self.width, self.height),
                        "revision": self._display_revision,
                        "ready": self._is_drawn(),
                    },
                    "control": self.lease.state(),
                    "handoff": {
                        "idleLimitSeconds": self.idle_limit_seconds,
                        "request": self.handoff.state()["status"],
                    },
                    "idle": self.idle.state(),
                    "recording": self.recorder.state().as_dict(),
                    "streaming": {"backend": "vnc"},
                    "browser": self._browser_status(),
                    "storage": self._storage_health(),
                    "showcase": self.showcase.state(),
                    "profile": self.profile.name,
                    "takeover": self.takeover,
                },
            )
        if method == "GET" and path == "/api/v1/embed":
            return json_response(
                200, {"version": PROTOCOL_VERSION, "origins": self.embed_origins}
            )
        if method == "GET" and path == "/api/v1/profile":
            return json_response(200, self._profile_state())
        if method == "GET" and path == "/metrics":
            self._refresh_storage_metrics()
            return Response(200, self.metrics.prometheus().encode("utf-8"), "text/plain; version=0.0.4; charset=utf-8")
        if method == "GET" and path == "/api/v1/events":
            return json_response(200, {"events": self.events.list(50)})
        if method == "GET" and path == "/api/v1/control":
            return json_response(200, self.lease.state())
        if method == "GET" and path == "/api/v1/screenshot":
            if not self._authorized(headers):
                return self._unauthorized()
            return Response(200, self.lease.observe(self.screenshotter.capture), "image/png")
        if method == "GET" and path == "/api/v1/accessibility":
            if not self._authorized(headers):
                return self._unauthorized()
            return json_response(200, self.lease.observe(self.accessibility.snapshot))
        if method == "GET" and path == "/api/v1/cursor":
            if not self._authorized(headers):
                return self._unauthorized()
            return json_response(200, self.lease.observe(self.cursor.position))

        if method == "GET" and path == "/api/v1/recording":
            if not self._authorized(headers):
                return self._unauthorized()
            return json_response(200, self.recorder.state().as_dict())

        if method == "GET" and path == "/api/v1/recording/recovery":
            if not self._operator_request(headers):
                return self._unauthorized()
            return json_response(200, self.recorder.recovery_info())

        if method == "GET" and path.startswith("/api/v1/recordings/") and not path.endswith("/"):
            if not self._operator_request(headers):
                return self._unauthorized()
            name = path[len("/api/v1/recordings/"):]
            if not (RECORDING_NAME.fullmatch(name) or RAW_RECORDING_NAME.fullmatch(name)):
                return self._error(
                    422,
                    "VALIDATION_ERROR",
                    "recording name must match virdes-YYYYMMDD-HHMMSS.mp4 or .virdes-YYYYMMDD-HHMMSS.source.mp4",
                )
            directory = Path(getattr(self.recorder, "output_dir", None) or self.recorder.OUTPUT_DIR)
            target = (directory / name).resolve()
            if target.parent != directory.resolve() or not target.is_file():
                return self._error(404, "NOT_FOUND", "recording not found")
            return file_response(target)

        if method == "GET" and path.startswith("/api/v1/screenshots/") and not path.endswith("/"):
            if not self._operator_request(headers):
                return self._unauthorized()
            name = path[len("/api/v1/screenshots/"):]
            if not SCREENSHOT_NAME.fullmatch(name):
                return self._error(
                    422,
                    "VALIDATION_ERROR",
                    "screenshot name must be a single .png file name",
                )
            target = (SCREENSHOT_DIR / name).resolve()
            if target.parent != SCREENSHOT_DIR.resolve() or not target.is_file():
                return self._error(404, "NOT_FOUND", "screenshot not found")
            return file_response(target, content_type="image/png")

        if method == "GET" and path == "/api/v1/handoff":
            if not self._operator_request(headers):
                return self._unauthorized()
            return json_response(200, self.handoff.state())

        if method == "GET" and path == "/api/v1/evidence":
            if not self._operator_request(headers):
                return self._unauthorized()
            listing = self.evidence.list(busy=self._rendering_name())
            render = self.recorder.state().as_dict().get("render")
            if isinstance(render, dict):
                listing["render"] = {
                    key: render[key] for key in ("status", "error") if key in render
                }
            return json_response(200, listing)

        if method == "GET" and path.startswith("/api/v1/evidence/files/"):
            # The ticket in the path is the permission; see EvidenceStore.ticket.
            found = self.evidence.redeem(path.rsplit("/", 1)[1])
            if found is None:
                return self._error(404, "NOT_FOUND", "this link has expired")
            return file_response(*found)

        if method == "GET" and path == "/api/v1/previews":
            if not self._human_request(headers):
                return self._error(403, "HUMAN_AUTH_REQUIRED", "valid human capability required")
            try:
                self.previews.apps()
            except PreviewError as error:
                return self._error(error.status, error.code, str(error))
            return json_response(200, self.launcher.web_ports())
        if method == "GET" and path.startswith("/internal/preview/"):
            return self._preview(path, headers)
        if method == "GET" and path == "/api/v1/terminals":
            if not self._authorized(headers):
                return self._unauthorized()
            return json_response(200, {"sessions": self.terminals.list_sessions()})

        if method == "GET" and path.startswith("/api/v1/terminals/") and path.endswith("/capture"):
            if not self._authorized(headers):
                return self._unauthorized()
            name = path.split("/")[4]
            return json_response(200, self.lease.observe(lambda: self.terminals.capture(name)))

        if method == "GET" and path == "/api/v1/storage":
            if not self._operator_request(headers):
                return self._unauthorized()
            return json_response(200, self.storage.status())

        if method != "POST":
            return self._error(404, "NOT_FOUND", "route not found")
        if not isinstance(body, dict):
            raise ValidationError("request body must be a JSON object")

        if path.startswith("/api/v1/control/human/"):
            if not self._human_request(headers):
                return self._error(403, "HUMAN_AUTH_REQUIRED", "valid human capability required")
            return json_response(200, self._human_control(path.rsplit("/", 1)[-1], body))

        if path in ("/api/v1/clipboard/read", "/api/v1/clipboard/write"):
            if not self._human_request(headers):
                return self._error(403, "HUMAN_AUTH_REQUIRED", "valid human capability required")
            self.lease.assert_owner(
                "human", self._identifier(body.get("sessionId"), "sessionId")
            )
            if path.endswith("/read"):
                return json_response(200, self.launcher.read_clipboard())
            try:
                return json_response(200, self.launcher.write_clipboard(body.get("text")))
            finally:
                self._watch_clipboard()

        if path in ("/api/v1/files/list", "/api/v1/files/link"):
            if not self._human_request(headers):
                return self._error(403, "HUMAN_AUTH_REQUIRED", "valid human capability required")
            if path.endswith("/list"):
                listing = self.files.list(body.get("folder"))
                return json_response(200, {**listing, "maxUploadBytes": self.upload_limit})
            url = f"/api/v1/files/download/{self.files.link(body.get('path'))}"
            return json_response(200, {"url": url, "expiresInSeconds": LINK_SECONDS})

        if path == "/api/v1/previews/open":
            if not self._human_request(headers):
                return self._error(403, "HUMAN_AUTH_REQUIRED", "valid human capability required")
            try:
                return json_response(200, self.previews.open(body.get("port")))
            except PreviewError as error:
                return self._error(error.status, error.code, str(error))

        if path == "/api/v1/handoff/decline":
            if not self._human_request(headers):
                return self._error(403, "HUMAN_AUTH_REQUIRED", "valid human capability required")
            state = self.handoff.decline(body.get("id"))
            self._emit("handoff.declined", "Request to take over declined")
            return json_response(200, state)

        if path == "/api/v1/embed/tickets":
            # Not for the operator token: a ticket is worth the human capability.
            if not self._human_request(headers):
                return self._error(403, "HUMAN_AUTH_REQUIRED", "valid human capability required")
            return json_response(
                200,
                {"ticket": self.embed_tickets.issue(), "expiresInSeconds": EMBED_TICKET_SECONDS},
            )
        if path == "/api/v1/embed/session":
            if not self.embed_tickets.redeem(body.get("ticket")):
                return self._error(
                    403, "TICKET_REFUSED", "the ticket was used before or has expired"
                )
            return json_response(200, {"humanToken": self.human_token})

        if path == "/api/v1/profile":
            if not self._human_request(headers):
                return self._error(403, "HUMAN_AUTH_REQUIRED", "valid human capability required")
            return json_response(200, self._switch_profile(body.get("profile")))

        if path == "/api/v1/takeover":
            # Not for the operator token: an agent must not lock the person out.
            if not self._human_request(headers):
                return self._error(403, "HUMAN_AUTH_REQUIRED", "valid human capability required")
            return json_response(200, self._switch_takeover(body.get("takeover")))

        if path == "/api/v1/display":
            return self._rotate_display(headers, body)

        if path == "/api/v1/recording/start":
            if not self._operator_request(headers):
                return self._unauthorized()
            if not self._human_request(headers):
                self.lease.observe(lambda: None)
            with self._display_lock:
                state = self.recorder.start(
                    through_takeover=self.lease.state()["owner"] == "human"
                )
            self.metrics.inc("virdes_recording_actions_total")
            self._emit("recording.started", "Screen recording started", state.as_dict())
            return json_response(200, state.as_dict())
        if path == "/api/v1/recording/stop":
            if not self._operator_request(headers):
                return self._unauthorized()
            keep_pauses = self._keep_pauses(body)
            result = self.recorder.stop(save=True, keep_pauses=keep_pauses)
            self.metrics.inc("virdes_recording_actions_total")
            if result.get("status") == "rendering":
                self._emit(
                    "recording.rendering",
                    "Showcase render running",
                    result,
                )
            return json_response(200, result)
        if path == "/api/v1/recording/render":
            if not self._operator_request(headers):
                return self._unauthorized()
            keep_pauses = self._keep_pauses(body)
            result = self.recorder.render_again(
                self._recording_name(body), keep_pauses=keep_pauses
            )
            self.metrics.inc("virdes_recording_actions_total")
            if result.get("status") == "rendering":
                self._emit(
                    "recording.rendering",
                    "Showcase render running",
                    result,
                )
            return json_response(200, result)
        if path == "/api/v1/recording/review":
            if not self._operator_request(headers):
                return self._unauthorized()
            sheet = self.recorder.contact_sheet(self._recording_name(body))
            return Response(200, sheet, "image/jpeg")
        if path == "/api/v1/recording/activity":
            if not self._authorized(headers):
                return self._unauthorized()
            now = time.monotonic()
            self.recorder.log_action("note", now, now)
            return Response(204)
        if path == "/api/v1/recording/discard":
            if not self._operator_request(headers):
                return self._unauthorized()
            result = self.recorder.stop(save=False)
            self.metrics.inc("virdes_recording_actions_total")
            self._emit("recording.discarded", "Screen recording discarded", result)
            return json_response(200, result)
        if path == "/api/v1/recording/recovery":
            if not self._operator_request(headers):
                return self._unauthorized()
            return json_response(200, self.recorder.recovery_info())
        if path == "/api/v1/screenshot/save":
            if not self._operator_request(headers):
                return self._unauthorized()
            return self._save_screenshot(body, by_human=self._human_request(headers))

        if path == "/api/v1/evidence/link":
            if not self._operator_request(headers):
                return self._unauthorized()
            name = body.get("name")
            ticket = self.evidence.ticket(name) if isinstance(name, str) else None
            if ticket is None:
                return self._error(404, "NOT_FOUND", "no saved file with this name")
            return json_response(
                200,
                {"url": f"/api/v1/evidence/files/{ticket}", "expiresInSeconds": TICKET_SECONDS},
            )

        if path == "/api/v1/ui/observe":
            if not self._authorized(headers):
                return self._unauthorized()
            window = body.get("window", "")
            if not isinstance(window, str) or len(window) > 200:
                raise ValidationError("window must be a string of at most 200 characters")
            return json_response(200, self.lease.observe(lambda: self.accessibility.observe(window)))
        if path == "/api/v1/ui/resolve":
            if not self._authorized(headers):
                return self._unauthorized()
            ref = body.get("ref")
            if not isinstance(ref, str) or not UI_REF_PATTERN.fullmatch(ref):
                raise ValidationError("ref must match s<snapshot>e<index>")
            return json_response(200, self.lease.observe(lambda: self.accessibility.resolve(ref)))

        if path == "/api/v1/storage":
            if not self._operator_request(headers):
                return self._unauthorized()
            action = body.get("action")
            if action == "preview" or action == "run":
                job = self.storage.cleanup(action)
                return json_response(202, job)
            raise ValidationError("action must be preview or run")

        if not self._authorized(headers):
            return self._unauthorized()

        if path == "/api/v1/apps/open":
            self.lease.assert_no_human()
            url = body.get("url")
            if not isinstance(url, str) or not url:
                raise ValidationError("url is required")
            started = time.monotonic()
            with self._display_lock:
                result = self.launcher.open_url(
                    url, self.profile.browser_rect(self.width, self.height)
                )
            self.recorder.log_action("other", started, time.monotonic())
            self.metrics.inc("virdes_app_launches_total")
            self._emit("app.opened", "Desktop application window opened", result)
            return json_response(200, result)
        if path == "/api/v1/handoff":
            agent_id = self._identifier(body.get("agentId"), "agentId")
            before = self.handoff.state().get("id")
            state = self.handoff.ask(body.get("reason"))
            if state["id"] != before:
                lease = self.lease.state()
                if lease["owner"] == "agent" and lease["ownerId"] == agent_id:
                    self._agent_control("release", body)
                # The event log is public, so the reason stays out of it.
                self._emit("handoff.requested", "The agent asks a person to take over")
            return json_response(200, state)
        if path.startswith("/api/v1/control/agent/"):
            return json_response(200, self._agent_control(path.rsplit("/", 1)[-1], body))
        if path == "/api/v1/input":
            agent_id = self._identifier(body.get("agentId"), "agentId")
            revision = body.get("displayRevision")
            if revision is not None:
                if isinstance(revision, bool) or not isinstance(revision, int):
                    raise ValidationError("displayRevision must be an integer")
                # The compare shares the rotate lock so it cannot read a
                # revision mid-turn; the lock is let go before the input runs.
                with self._display_lock:
                    stale = revision != self._display_revision
                if stale:
                    return self._error(
                        409,
                        "DISPLAY_CHANGED",
                        f"the screen is now {self.width}x{self.height}; "
                        "take a new screenshot before using coordinates",
                    )
            self.input.apply(agent_id, body.get("actions"))
            self.metrics.inc("virdes_input_batches_total")
            return Response(204)
        if path == "/api/v1/terminals":
            self.lease.assert_no_human()
            name = self._identifier(body.get("name"), "name")
            cwd = body.get("cwd")
            if cwd is not None and not isinstance(cwd, str):
                raise ValidationError("cwd must be a string")
            result = self.terminals.create(
                name,
                cwd=cwd if isinstance(cwd, str) else None,
            )
            self.metrics.inc("virdes_terminal_commands_total")
            self._emit("terminal.created", f"Terminal session {name} created", result)
            return json_response(201, result)
        if path.startswith("/api/v1/terminals/") and path.endswith("/input"):
            self.lease.assert_no_human()
            name = path.split("/")[4]
            text = body.get("text")
            if not isinstance(text, str):
                raise ValidationError("text is required")
            enter = body.get("enter", True)
            if not isinstance(enter, bool):
                raise ValidationError("enter must be a boolean")
            started = time.monotonic()
            result = self.terminals.send(name, text, enter=enter)
            self.recorder.log_action("other", started, time.monotonic())
            self.metrics.inc("virdes_terminal_commands_total")
            return json_response(200, result)
        if path.startswith("/api/v1/terminals/") and path.endswith("/destroy"):
            name = path.split("/")[4]
            result = self.terminals.destroy(name)
            self.metrics.inc("virdes_terminal_commands_total")
            self._emit("terminal.destroyed", f"Terminal session {name} destroyed", result)
            return json_response(200, result)
        if path == "/api/v1/installs":
            if not self._operator_request(headers):
                return self._unauthorized()
            result = self.broker.request(
                {
                    "action": "install",
                    "plan": body.get("plan"),
                }
            )
            return json_response(200, result)
        return self._error(404, "NOT_FOUND", "route not found")

    def _save_screenshot(self, body: dict[object, object], *, by_human: bool) -> Response:
        include_image = body.get("includeImage", False)
        if not isinstance(include_image, bool):
            raise ValidationError("includeImage must be a boolean")
        target = body.get("path")
        if not isinstance(target, str) or not target:
            raise ValidationError("path is required and must be a string")
        name = Path(target)
        if name.suffix.lower() != ".png":
            raise ValidationError("path must end with .png")
        if name.is_absolute():
            resolved = name.resolve()
            recording_root = getattr(self.recorder, "output_dir", None)
            if recording_root is None:
                recording_root = getattr(
                    self.recorder, "OUTPUT_DIR", "/home/desktop/Downloads/recordings"
                )
            allowed_roots = [
                SCREENSHOT_DIR.resolve(),
                Path("/home/desktop").resolve(),
                Path("/tmp").resolve(),
                Path("/var/lib/virdes").resolve(),
                Path(str(recording_root)).resolve(),
            ]
            if not any(resolved.is_relative_to(root) for root in allowed_roots):
                raise ValidationError(
                    "path must live under the VirDes screenshots, downloads, "
                    "/tmp, /home/desktop, or /var/lib/virdes directories"
                )
            path = resolved
        else:
            if ".." in name.parts:
                raise ValidationError("path must not contain '..'")
            path = (SCREENSHOT_DIR / name).resolve()
            if path.parent != SCREENSHOT_DIR.resolve():
                raise ValidationError("path must not escape the screenshots directory")
            if not SCREENSHOT_NAME.fullmatch(path.name):
                raise ValidationError(
                    "a screenshot file name may hold letters, digits, dots, dashes, and "
                    "underscores, and ends with .png"
                )
        capture = self.screenshotter.capture
        data = capture() if by_human else self.lease.observe(capture)
        result = {
            "path": str(path),
            "sizeBytes": len(data),
            "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "location": "container",
        }
        if path.parent == SCREENSHOT_DIR.resolve() and SCREENSHOT_NAME.fullmatch(path.name):
            result["downloadPath"] = f"/api/v1/screenshots/{path.name}"
        if include_image:
            # Echo the exact bytes written so the caller's observation can never
            # drift from the persisted frame the way a second capture could.
            # The echoed payload must fit the client's JSON envelope bound, so
            # a capture too large to inline fails before the file is written.
            result["pngBase64"] = base64.b64encode(data).decode("ascii")
            envelope = json.dumps(result, separators=(",", ":")).encode("utf-8")
            if len(envelope) > MAX_RESPONSE_BYTES:
                return self._error(
                    413,
                    "PAYLOAD_TOO_LARGE",
                    "captured PNG does not fit the 8 MiB response envelope once "
                    "base64-encoded; retry without includeImage or fetch it "
                    "via downloadPath",
                )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        self.metrics.inc("virdes_screenshot_saves_total")
        if "downloadPath" in result:
            self._emit("screenshot.saved", f"Screenshot {path.name} saved")
            self._prune_evidence()
        return json_response(200, result)

    def _rendering_name(self) -> str | None:
        """File name of a recording whose video is still being written."""
        render = self.recorder.state().as_dict().get("render")
        if isinstance(render, dict) and render.get("status") == "rendering":
            return Path(str(render.get("path", ""))).name
        return None

    def _prune_evidence(self) -> None:
        removed = self.evidence.prune(busy=self._rendering_name())
        if removed:
            self._emit(
                "evidence.pruned",
                f"Removed {len(removed)} old recordings or screenshots to stay under the size limit",
                {"files": removed[:20]},
            )

    def _showcase_pointer_activity(self, x: int | None, y: int | None) -> None:
        if x is None or y is None:
            position = self.cursor.position()
            x = self._cursor_coordinate(position, "x")
            y = self._cursor_coordinate(position, "y")
        self.showcase.follow(x, y)

    @staticmethod
    def _keep_pauses(body: dict[object, object]) -> bool:
        value = body.get("keepPauses", False)
        if not isinstance(value, bool):
            raise ValidationError("keepPauses must be a boolean")
        return value

    @staticmethod
    def _recording_name(body: dict[object, object]) -> str | None:
        name = body.get("name")
        if name is None:
            return None
        if not isinstance(name, str) or not RECORDING_NAME.fullmatch(name):
            raise ValidationError("name must match virdes-YYYYMMDD-HHMMSS.mp4")
        return name

    def _recording_render_finished(self, result: dict[str, object]) -> None:
        """Emit the terminal event for a background showcase render."""
        self.metrics.inc("virdes_recording_renders_total")
        if result.get("status") == "saved":
            self._prune_evidence()
            self._emit("recording.saved", "Screen recording saved", result)
        else:
            self._emit("recording.failed", "Screen recording render failed", result)

    def _showcase_changed(self, state: dict[str, object]) -> None:
        self._emit(
            "showcase.camera",
            "Showcase camera followed the AI pointer",
            state,
        )
        self.metrics.inc("virdes_showcase_camera_updates_total")

    @staticmethod
    def _cursor_coordinate(position: dict[str, object], name: str) -> int:
        value = position.get(name)
        if isinstance(value, bool) or not isinstance(value, int):
            raise RuntimeError("cursor returned an invalid coordinate")
        return value

    def _pause_recording(self) -> None:
        """Record nothing while a person has control."""
        with self._takeover_lock:
            if not self.recorder.pause():
                return
        self._emit("recording.paused", "Recording paused while a person has control")
        threading.Thread(
            target=self._resume_recording, name="virdes-recording-pause", daemon=True
        ).start()

    def _resume_recording(self) -> None:
        # A lease can also end by itself, so this watches it instead of the release.
        while True:
            with self._takeover_lock:
                if self.lease.state()["owner"] != "human":
                    resumed = self.recorder.resume()
                    break
            time.sleep(0.1)
        if resumed:
            self._emit("recording.resumed", "Recording resumed")

    def _watch_clipboard(self) -> None:
        """Take pasted text away again once the person has no control."""
        with self._clipboard_lock:
            if self._clipboard_watched:
                return
            self._clipboard_watched = True
        threading.Thread(
            target=self._forget_clipboard, name="virdes-clipboard", daemon=True
        ).start()

    def _forget_clipboard(self) -> None:
        while self.lease.state()["owner"] == "human":
            time.sleep(0.1)
        with self._clipboard_lock:
            self._clipboard_watched = False
            try:
                self.launcher.forget_clipboard()
            except Exception as error:
                print(f"control-api: clipboard not emptied: {error}", flush=True)

    def _human_control(self, action: str, body: dict[object, object]) -> dict[str, object]:
        owner_id = self._identifier(body.get("sessionId"), "sessionId")
        if action == "claim":
            with self._mode_lock:
                if self.takeover == "locked":
                    raise ControlLockedError()
                previous = self.lease.state()
                state = self.lease.claim_human(owner_id)
            self.input.preempt(release_all=previous.get("owner") != "human")
            self._pause_recording()
            self.handoff.taken()
            if previous.get("owner") == "agent":
                self._emit(
                    "control.preempted",
                    "Human preempted the agent",
                    {"previousOwnerId": previous.get("ownerId")},
                )
            self._emit("control.claimed", "Human claimed control", {"ownerId": owner_id})
            self.metrics.inc("virdes_lease_transitions_total")
            return state
        if action == "heartbeat":
            return self.lease.heartbeat("human", owner_id)
        if action == "release":
            note = body.get("note")
            if note is not None and (not isinstance(note, str) or len(note) > NOTE_LIMIT):
                raise ValidationError(f"note must be a string of at most {NOTE_LIMIT} characters")
            state = self.lease.release("human", owner_id)
            self.handoff.released(note)
            self._emit("control.released", "Human released control", {"ownerId": owner_id})
            self.metrics.inc("virdes_lease_transitions_total")
            return state
        raise ValidationError("unsupported human control action")

    def _agent_control(self, action: str, body: dict[object, object]) -> dict[str, object]:
        owner_id = self._identifier(body.get("agentId"), "agentId")
        if action == "claim":
            # Claiming inside the display lock makes a claim that arrives
            # during a rotate wait for the new size instead of slipping in.
            with self._display_lock:
                state = self.lease.claim_agent(owner_id)
            self._emit("control.claimed", "Agent claimed control", {"ownerId": owner_id})
            self.metrics.inc("virdes_lease_transitions_total")
            return state
        if action == "heartbeat":
            return self.lease.heartbeat("agent", owner_id)
        if action == "release":
            state = self.lease.release("agent", owner_id)
            self.input.preempt()
            self._emit("control.released", "Agent released control", {"ownerId": owner_id})
            self.metrics.inc("virdes_lease_transitions_total")
            return state
        raise ValidationError("unsupported agent control action")

    @staticmethod
    def _identifier(value: object, name: str) -> str:
        if not isinstance(value, str) or not 1 <= len(value) <= 128:
            raise ValidationError(f"{name} must contain 1 to 128 characters")
        return value

    def _touch_idle(self, headers: object) -> None:
        """A request that proves an operator or human credential is use."""
        try:
            if self._operator_request(headers):
                self.idle.touch()
        except Exception:
            pass

    def _authorized(self, headers: object) -> bool:
        supplied = headers.get("Authorization", "")  # type: ignore[attr-defined]
        return secrets_match(supplied, f"Bearer {self.token}")

    def _human_request(self, headers: object) -> bool:
        supplied = headers.get("X-Human-Control-Token", "")  # type: ignore[attr-defined]
        return secrets_match(supplied, self.human_token)

    def _operator_request(self, headers: object) -> bool:
        return self._authorized(headers) or self._human_request(headers)

    def _preview(self, path: str, headers: object) -> Response:
        """Questions of nginx about an address like 5173.localhost; not reachable from outside."""
        port = headers.get("X-VirDes-Preview-Port")  # type: ignore[attr-defined]
        if path == "/internal/preview/check":
            cookies = headers.get("Cookie")  # type: ignore[attr-defined]
            status, app = self.previews.allowed_app(port, cookies)
            if status < 400:
                self.idle.touch()
            return Response(status, headers=(("X-VirDes-App", app),) if app else ())
        cookie = self.previews.redeem(path.rsplit("/", 1)[1], port)
        if cookie is None:
            return Response(401)
        return Response(302, headers=(("Location", "/"), ("Set-Cookie", cookie)))

    def receive_upload(self, headers: object, stream: BinaryIO) -> Response:
        """Save the request body as a file in Downloads.

        Runs before the body is read, unlike every other route. The name comes
        in a header, so that it is in no log and no page of another origin can
        send it.
        """
        if not self._human_request(headers):
            return self._error(403, "HUMAN_AUTH_REQUIRED", "valid human capability required")
        self.idle.touch()
        try:
            length = headers.get("Content-Length", "")  # type: ignore[attr-defined]
            if not (length.isascii() and length.isdigit()):
                return self._error(400, "BAD_REQUEST", "the upload needs a Content-Length")
            if int(length) > self.upload_limit:
                return self._error(
                    413, "PAYLOAD_TOO_LARGE", f"the limit is {self.upload_limit // 1024**2} MiB"
                )
            try:
                name = unquote(headers.get("X-File-Name", ""), errors="strict")  # type: ignore[attr-defined]
                saved = self.files.upload(name, int(length), stream)
            except UnicodeDecodeError:
                return self._error(422, "VALIDATION_ERROR", "X-File-Name must be percent-encoded UTF-8")
            except FileError as error:
                return self._file_error(error)
            except OSError as error:
                print(f"control-api: upload failed: {error}", flush=True)
                return self._error(503, "DEPENDENCY_UNAVAILABLE", "desktop dependency failed")
            # Events are public, so they do not name the file.
            self._emit("file.uploaded", "A file was added to Downloads", {"sizeBytes": saved["sizeBytes"]})
            return json_response(201, saved)
        finally:
            self.idle.touch()

    @classmethod
    def _file_error(cls, error: FileError) -> Response:
        status, code = {
            "VALIDATION": (422, "VALIDATION_ERROR"),
            "NOT_FOUND": (404, "NOT_FOUND"),
            "DISK_FULL": (507, "DISK_FULL"),
            "UPLOAD_INCOMPLETE": (400, "UPLOAD_INCOMPLETE"),
        }.get(error.code, (503, "DEPENDENCY_UNAVAILABLE"))
        return cls._error(status, code, str(error))

    @staticmethod
    def _error(status: int, code: str, message: str) -> Response:
        return json_response(status, {"error": {"code": code, "message": message}})

    def _unauthorized(self) -> Response:
        return self._error(401, "UNAUTHORIZED", "valid operator bearer token required")


class ControlRequestHandler(BaseHTTPRequestHandler):
    server_version = "VirDesControl/1"

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/api/v1/events/stream":
            self._stream_events()
            return
        if path.startswith("/api/v1/files/download/"):
            self._download(path.rsplit("/", 1)[1])
            return
        self._serve("GET")

    def _download(self, ticket: str) -> None:
        """The ticket in the path is the permission; see FileTransfer.link."""
        try:
            download = self.server.application.files.redeem(ticket)  # type: ignore[attr-defined]
        except FileError as error:
            self._write(ControlApplication._file_error(error))
            return
        except OSError:
            self._write(ControlApplication._error(503, "DEPENDENCY_UNAVAILABLE", "desktop dependency failed"))
            return
        with download:
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(download.size))
            self.send_header("Content-Disposition", download.disposition)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            try:
                complete = download.copy_to(self.wfile)
            except OSError:
                complete = False  # the browser or the adapter went away
            if not complete:
                self.close_connection = True

    def _stream_events(self) -> None:
        application = self.server.application  # type: ignore[attr-defined]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        try:
            for event in application.events.subscribe():
                payload = json.dumps(event, separators=(",", ":"))
                self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self) -> None:
        if urlsplit(self.path).path == "/api/v1/files/upload":
            self._upload()
            return
        self._serve("POST")

    def _upload(self) -> None:
        self.close_connection = True
        response = self.server.application.receive_upload(self.headers, self.rfile)  # type: ignore[attr-defined]
        try:
            self._write(response)
            if response.status == 201:
                return
            # A sender only reads the answer after it could send. Closing right
            # away would reset the connection, and the reason would be lost.
            self.connection.shutdown(socket.SHUT_WR)
            self.connection.settimeout(1)
            end = time.monotonic() + 5
            while time.monotonic() < end and self.rfile.read1(65536):
                pass
        except OSError:
            pass  # the sender is gone

    def _serve(self, method: str) -> None:
        body: object | None = None
        if method == "POST":
            raw_length = self.headers.get("Content-Length", "")
            try:
                length = int(raw_length)
            except ValueError:
                self._write(ControlApplication._error(400, "BAD_REQUEST", "invalid content length"))
                return
            if not 0 < length <= 65536:
                self._write(ControlApplication._error(413, "PAYLOAD_TOO_LARGE", "body limit is 64 KiB"))
                return
            try:
                body = json.loads(self.rfile.read(length))
            except json.JSONDecodeError:
                self._write(ControlApplication._error(400, "BAD_JSON", "body must be valid JSON"))
                return
        response = self.server.application.handle(  # type: ignore[attr-defined]
            method, self.path, self.headers, body
        )
        self._write(response)

    def _write(self, response: Response) -> None:
        if response.file_path is not None and response.file_name:
            self._write_file(response)
            return
        self.send_response(response.status)
        self.send_header("Content-Type", response.content_type)
        self.send_header("Content-Length", str(len(response.body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "no-referrer")
        for name, value in response.headers:
            self.send_header(name, value)
        self.end_headers()
        if response.body:
            self.wfile.write(response.body)

    def _write_file(self, response: Response) -> None:
        """Stream a file, or the one byte range that a player asked for."""
        assert response.file_path is not None
        try:
            media = open(response.file_path, "rb")
        except OSError:
            self._write(ControlApplication._error(404, "NOT_FOUND", "file not found"))
            return
        with media:
            size = os.fstat(media.fileno()).st_size
            try:
                wanted = byte_range(self.headers.get("Range"), size)
            except ValueError:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            start, end = wanted or (0, size - 1)
            self.send_response(206 if wanted else 200)
            self.send_header("Content-Type", response.content_type)
            self.send_header("Content-Length", str(end - start + 1))
            if wanted:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Disposition", f'attachment; filename="{response.file_name}"')
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            media.seek(start)
            left = end - start + 1
            try:
                while left > 0 and (chunk := media.read(min(left, 256 * 1024))):
                    self.wfile.write(chunk)
                    left -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                # Players drop a connection to seek; that is not a failure.
                self.close_connection = True

    def log_message(self, message: str, *args: object) -> None:
        if self.path == "/internal/preview/check":
            return  # one for every file of a previewed app
        print(f"control-api: {message % args}", flush=True)


class ControlHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], application: ControlApplication) -> None:
        self.application = application
        super().__init__(address, ControlRequestHandler)


def select_terminals(socket_path: str) -> TmuxBridge | SocketTerminals:
    """Pick the terminal backend for this process.

    VIRDES_NATIVE=1 runs on the same host user with no session adapter, so it
    keeps the local TmuxBridge. The container control API runs as virdesapi
    and must reach tmux through the desktop-user adapter instead; there is
    no local fallback when the adapter is unavailable.
    """
    if os.environ.get("VIRDES_NATIVE") == "1":
        bridge = TmuxBridge()
        bridge.ensure_server()
        return bridge
    return SocketTerminals(socket_path)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    boot_width, boot_height = display.current_size(os.environ)
    parser.add_argument("--width", type=int, default=boot_width)
    parser.add_argument("--height", type=int, default=boot_height)
    parser.add_argument("--token-file", default="/run/ai-desktop/operator-token")
    parser.add_argument("--human-token-file", default="/run/ai-desktop/human-token")
    parser.add_argument("--broker-socket", default="/run/virdes-install/installer.sock")
    parser.add_argument("--accessibility-socket", default="/run/virdes-access/a11y.sock")
    args = parser.parse_args()
    token = Path(args.token_file).read_text(encoding="utf-8").strip()
    human_token = Path(args.human_token_file).read_text(encoding="utf-8").strip()
    events = EventLog()
    metrics = MetricsRegistry()
    terminals = select_terminals(args.accessibility_socket)
    lease = ControlLease()
    input_controller = InputController(
        width=args.width,
        height=args.height,
        runner=SubprocessRunner(),
        lease=lease,
    )
    # Without a container VirDes and the apps share one user, so nothing tells them apart.
    previews = None
    if os.environ.get("VIRDES_NATIVE") != "1":
        desktop_uid = pwd.getpwnam("desktop").pw_uid
        previews = Previews(lambda: listening(desktop_uid))
    screenshotter = ScrotScreenshot()
    app = ControlApplication(
        token=token,
        human_token=human_token,
        lease=lease,
        input_controller=input_controller,
        broker=BrokerClient(args.broker_socket),
        screenshotter=screenshotter,
        accessibility=SocketAccessibility(args.accessibility_socket),
        cursor=XdotoolCursor(),
        width=args.width,
        height=args.height,
        events=events,
        metrics=metrics,
        terminals=terminals,
        launcher=SocketLauncher(args.accessibility_socket),
        previews=previews,
        # Without a container there is no XFCE to wait for.
        is_drawn=(lambda: True) if os.environ.get("VIRDES_NATIVE") == "1" else DesktopDrawn(screenshotter.capture).ready,
        storage=SocketStorage(args.accessibility_socket),
        profile=startup_profile(os.environ).name,
        takeover=os.environ.get("VIRDES_TAKEOVER") or TAKEOVER_MODES[0],
        embed_origins=allowed_origins(os.environ),
    )
    if os.environ.get("VIRDES_NATIVE") != "1":
        install_feed.start(args.broker_socket, events)
    ControlHTTPServer((args.host, args.port), app).serve_forever()


if __name__ == "__main__":
    main()
