#!/usr/bin/env python3
"""Single-origin HTTP contract for human handoff and AI desktop control."""

from __future__ import annotations

import argparse
import base64
import datetime
import json
import os
import re
import socket
import subprocess
import tempfile
import threading
import time
import traceback
from collections.abc import Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

from .auth import secrets_match
from .domain import ConflictError, ControlLease, ValidationError
from .events import EventLog
from . import install_feed
from .input_controller import InputController, SubprocessRunner
from .metrics import MetricsRegistry
from .recording import (
    RecordingConflictError,
    RecordingError,
    RecordingNotFoundError,
    ScreenRecorder,
)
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


class LauncherSource(Protocol):
    def open_url(self, url: str) -> dict[str, object]: ...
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
    raw = env.get("RELAY_CONTROL_IDLE_SECONDS", "").strip()
    if not raw:
        return DEFAULT_IDLE_LIMIT_SECONDS
    if raw.isascii() and raw.isdigit() and (int(raw) == 0 or int(raw) >= 10):
        return int(raw)
    print(
        "control-api: RELAY_CONTROL_IDLE_SECONDS must be 0 or at least 10; "
        f"using {DEFAULT_IDLE_LIMIT_SECONDS}",
        flush=True,
    )
    return DEFAULT_IDLE_LIMIT_SECONDS


class ScrotScreenshot:
    def capture(self) -> bytes:
        descriptor, raw_path = tempfile.mkstemp(prefix="relay-shot-", suffix=".png")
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

    def snapshot(self) -> dict[str, object]:
        request = json.dumps({"maxNodes": 1000}).encode("utf-8") + b"\n"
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
        document = json.loads(response)
        if not document.get("ok"):
            raise RuntimeError("accessibility adapter failed")
        return document["data"]


class SocketLauncher:
    """Client for the UID-1000 session adapter's bounded open_url op."""

    def __init__(self, path: str) -> None:
        self.path = path

    def open_url(self, url: str) -> dict[str, object]:
        request = json.dumps({"op": "open_url", "url": url}).encode("utf-8") + b"\n"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(20)
            client.connect(self.path)
            client.sendall(request)
            response = bytearray()
            while not response.endswith(b"\n") and len(response) <= 65536:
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

    def browser_status(self) -> dict[str, object]:
        """Last observed browser launch state from the session adapter.

        Bounded tightly: health calls this on every request, so a stuck
        adapter must degrade to unavailable rather than stall the endpoint.
        """
        request = json.dumps({"op": "browser_status"}).encode("utf-8") + b"\n"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(0.5)
            client.connect(self.path)
            client.sendall(request)
            response = bytearray()
            while not response.endswith(b"\n") and len(response) <= 65536:
                chunk = client.recv(65536)
                if not chunk:
                    break
                response.extend(chunk)
        document = json.loads(response)
        if not document.get("ok"):
            raise SessionAdapterError("session adapter rejected the request")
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
        self.home = home or Path(os.environ.get("RELAY_DESKTOP_HOME", "/home/desktop"))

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


@dataclass(frozen=True)
class Response:
    status: int
    body: bytes = b""
    content_type: str = "application/json; charset=utf-8"
    file_path: str | None = None
    file_name: str | None = None


def json_response(status: int, value: object) -> Response:
    return Response(status, json.dumps(value, separators=(",", ":")).encode("utf-8"))


RECORDING_NAME = re.compile(r"^relay-\d{8}-\d{6}\.mp4$")
RAW_RECORDING_NAME = re.compile(r"^\.relay-\d{8}-\d{6}\.source\.mp4$")
SCREENSHOT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.png$")
SCREENSHOT_DIR = Path(
    os.environ.get("RELAY_SCREENSHOT_DIR", "/tmp/relay-screenshots")
)
# Mirrors maxResponseBytes in computer-mcp/internal/relay/client.go: the whole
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
        self.terminals = terminals or SocketTerminals("/run/relay-access/a11y.sock")
        self.launcher = launcher or SocketLauncher("/run/relay-access/a11y.sock")
        self.storage = storage or SocketStorage("/run/relay-access/a11y.sock")
        self.showcase = ShowcaseCamera(width=width, height=height)
        self.showcase.subscribe(self._showcase_changed)
        set_pointer_observer = getattr(self.input, "set_pointer_observer", None)
        if callable(set_pointer_observer):
            set_pointer_observer(self._showcase_pointer_activity)
        set_action_observer = getattr(self.input, "set_action_observer", None)
        if callable(set_action_observer):
            set_action_observer(self.recorder.log_action)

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
            self.metrics.unset("relay_storage_free_bytes")
            self.metrics.unset("relay_storage_total_bytes")
            return
        self.metrics.set("relay_storage_free_bytes", free)
        self.metrics.set("relay_storage_total_bytes", total)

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
            return self._dispatch(method, urlsplit(path).path, headers, body)
        except ValidationError as error:
            return self._error(422, "VALIDATION_ERROR", str(error))
        except ConflictError as error:
            self.metrics.inc("relay_control_conflicts_total")
            return self._error(409, "CONTROL_CONFLICT", str(error))
        except RecordingConflictError as error:
            self.metrics.inc("relay_control_conflicts_total")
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
            streaming_backend = os.environ.get("RELAY_STREAMING", "vnc")
            return json_response(
                200,
                {
                    "status": "ok",
                    "uptimeMs": self.events.uptime_ms(),
                    "display": {"width": self.width, "height": self.height},
                    "control": self.lease.state(),
                    "handoff": {"idleLimitSeconds": self.idle_limit_seconds},
                    "recording": self.recorder.state().as_dict(),
                    "streaming": {
                        "backend": streaming_backend,
                        "selkiesPath": "/selkies/" if streaming_backend == "selkies" else None,
                    },
                    "browser": self._browser_status(),
                    "storage": self._storage_health(),
                    "showcase": self.showcase.state(),
                },
            )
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
            return Response(200, self.screenshotter.capture(), "image/png")
        if method == "GET" and path == "/api/v1/accessibility":
            if not self._authorized(headers):
                return self._unauthorized()
            return json_response(200, self.accessibility.snapshot())
        if method == "GET" and path == "/api/v1/cursor":
            if not self._authorized(headers):
                return self._unauthorized()
            return json_response(200, self.cursor.position())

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
                    "recording name must match relay-YYYYMMDD-HHMMSS.mp4 or .relay-YYYYMMDD-HHMMSS.source.mp4",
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

        if method == "GET" and path == "/api/v1/terminals":
            if not self._authorized(headers):
                return self._unauthorized()
            return json_response(200, {"sessions": self.terminals.list_sessions()})

        if method == "GET" and path.startswith("/api/v1/terminals/") and path.endswith("/capture"):
            if not self._authorized(headers):
                return self._unauthorized()
            name = path.split("/")[4]
            return json_response(200, self.terminals.capture(name))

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

        if path == "/api/v1/recording/start":
            if not self._operator_request(headers):
                return self._unauthorized()
            state = self.recorder.start()
            self.metrics.inc("relay_recording_actions_total")
            self._emit("recording.started", "Screen recording started", state.as_dict())
            return json_response(200, state.as_dict())
        if path == "/api/v1/recording/stop":
            if not self._operator_request(headers):
                return self._unauthorized()
            keep_pauses = self._keep_pauses(body)
            result = self.recorder.stop(save=True, keep_pauses=keep_pauses)
            self.metrics.inc("relay_recording_actions_total")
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
            self.metrics.inc("relay_recording_actions_total")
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
            self.metrics.inc("relay_recording_actions_total")
            self._emit("recording.discarded", "Screen recording discarded", result)
            return json_response(200, result)
        if path == "/api/v1/recording/recovery":
            if not self._operator_request(headers):
                return self._unauthorized()
            return json_response(200, self.recorder.recovery_info())
        if path == "/api/v1/screenshot/save":
            if not self._operator_request(headers):
                return self._unauthorized()
            return self._save_screenshot(body)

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
            url = body.get("url")
            if not isinstance(url, str) or not url:
                raise ValidationError("url is required")
            started = time.monotonic()
            result = self.launcher.open_url(url)
            self.recorder.log_action("other", started, time.monotonic())
            self.metrics.inc("relay_app_launches_total")
            self._emit("app.opened", "Desktop application window opened", result)
            return json_response(200, result)
        if path.startswith("/api/v1/control/agent/"):
            return json_response(200, self._agent_control(path.rsplit("/", 1)[-1], body))
        if path == "/api/v1/input":
            agent_id = self._identifier(body.get("agentId"), "agentId")
            self.input.apply(agent_id, body.get("actions"))
            self.metrics.inc("relay_input_batches_total")
            return Response(204)
        if path == "/api/v1/terminals":
            name = self._identifier(body.get("name"), "name")
            cwd = body.get("cwd")
            if cwd is not None and not isinstance(cwd, str):
                raise ValidationError("cwd must be a string")
            result = self.terminals.create(
                name,
                cwd=cwd if isinstance(cwd, str) else None,
            )
            self.metrics.inc("relay_terminal_commands_total")
            self._emit("terminal.created", f"Terminal session {name} created", result)
            return json_response(201, result)
        if path.startswith("/api/v1/terminals/") and path.endswith("/input"):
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
            self.metrics.inc("relay_terminal_commands_total")
            return json_response(200, result)
        if path.startswith("/api/v1/terminals/") and path.endswith("/destroy"):
            name = path.split("/")[4]
            result = self.terminals.destroy(name)
            self.metrics.inc("relay_terminal_commands_total")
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

    def _save_screenshot(self, body: dict[object, object]) -> Response:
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
                Path("/var/lib/relay").resolve(),
                Path(str(recording_root)).resolve(),
            ]
            if not any(resolved.is_relative_to(root) for root in allowed_roots):
                raise ValidationError(
                    "path must live under the relay screenshots, downloads, "
                    "/tmp, /home/desktop, or /var/lib/relay directories"
                )
            path = resolved
        else:
            if ".." in name.parts:
                raise ValidationError("path must not contain '..'")
            path = (SCREENSHOT_DIR / name).resolve()
            if path.parent != SCREENSHOT_DIR.resolve():
                raise ValidationError("path must not escape the screenshots directory")
        data = self.screenshotter.capture()
        result = {
            "path": str(path),
            "sizeBytes": len(data),
            "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "location": "container",
        }
        if path.parent == SCREENSHOT_DIR.resolve():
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
        self.metrics.inc("relay_screenshot_saves_total")
        return json_response(200, result)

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
            raise ValidationError("name must match relay-YYYYMMDD-HHMMSS.mp4")
        return name

    def _recording_render_finished(self, result: dict[str, object]) -> None:
        """Emit the terminal event for a background showcase render."""
        self.metrics.inc("relay_recording_renders_total")
        if result.get("status") == "saved":
            self._emit("recording.saved", "Screen recording saved", result)
        else:
            self._emit("recording.failed", "Screen recording render failed", result)

    def _showcase_changed(self, state: dict[str, object]) -> None:
        self._emit(
            "showcase.camera",
            "Showcase camera followed the AI pointer",
            state,
        )
        self.metrics.inc("relay_showcase_camera_updates_total")

    @staticmethod
    def _cursor_coordinate(position: dict[str, object], name: str) -> int:
        value = position.get(name)
        if isinstance(value, bool) or not isinstance(value, int):
            raise RuntimeError("cursor returned an invalid coordinate")
        return value

    def _human_control(self, action: str, body: dict[object, object]) -> dict[str, object]:
        owner_id = self._identifier(body.get("sessionId"), "sessionId")
        if action == "claim":
            previous = self.lease.state()
            state = self.lease.claim_human(owner_id)
            self.input.preempt(release_all=previous.get("owner") != "human")
            if previous.get("owner") == "agent":
                self._emit(
                    "control.preempted",
                    "Human preempted the agent",
                    {"previousOwnerId": previous.get("ownerId")},
                )
            self._emit("control.claimed", "Human claimed control", {"ownerId": owner_id})
            self.metrics.inc("relay_lease_transitions_total")
            return state
        if action == "heartbeat":
            return self.lease.heartbeat("human", owner_id)
        if action == "release":
            state = self.lease.release("human", owner_id)
            self._emit("control.released", "Human released control", {"ownerId": owner_id})
            self.metrics.inc("relay_lease_transitions_total")
            return state
        raise ValidationError("unsupported human control action")

    def _agent_control(self, action: str, body: dict[object, object]) -> dict[str, object]:
        owner_id = self._identifier(body.get("agentId"), "agentId")
        if action == "claim":
            state = self.lease.claim_agent(owner_id)
            self._emit("control.claimed", "Agent claimed control", {"ownerId": owner_id})
            self.metrics.inc("relay_lease_transitions_total")
            return state
        if action == "heartbeat":
            return self.lease.heartbeat("agent", owner_id)
        if action == "release":
            state = self.lease.release("agent", owner_id)
            self.input.preempt()
            self._emit("control.released", "Agent released control", {"ownerId": owner_id})
            self.metrics.inc("relay_lease_transitions_total")
            return state
        raise ValidationError("unsupported agent control action")

    @staticmethod
    def _identifier(value: object, name: str) -> str:
        if not isinstance(value, str) or not 1 <= len(value) <= 128:
            raise ValidationError(f"{name} must contain 1 to 128 characters")
        return value

    def _authorized(self, headers: object) -> bool:
        supplied = headers.get("Authorization", "")  # type: ignore[attr-defined]
        return secrets_match(supplied, f"Bearer {self.token}")

    def _human_request(self, headers: object) -> bool:
        supplied = headers.get("X-Human-Control-Token", "")  # type: ignore[attr-defined]
        return secrets_match(supplied, self.human_token)

    def _operator_request(self, headers: object) -> bool:
        return self._authorized(headers) or self._human_request(headers)

    @staticmethod
    def _error(status: int, code: str, message: str) -> Response:
        return json_response(status, {"error": {"code": code, "message": message}})

    def _unauthorized(self) -> Response:
        return self._error(401, "UNAUTHORIZED", "valid operator bearer token required")


class ControlRequestHandler(BaseHTTPRequestHandler):
    server_version = "RelayControl/1"

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/api/v1/events/stream":
            self._stream_events()
            return
        self._serve("GET")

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
        self._serve("POST")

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
        self.send_response(response.status)
        self.send_header("Content-Type", response.content_type)
        if response.file_path is not None and response.file_name:
            size = os.path.getsize(response.file_path)
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition", f'attachment; filename="{response.file_name}"')
            self.send_header("Accept-Ranges", "none")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            with open(response.file_path, "rb") as media:
                while chunk := media.read(64 * 1024):
                    self.wfile.write(chunk)
            return
        self.send_header("Content-Length", str(len(response.body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        if response.body:
            self.wfile.write(response.body)

    def log_message(self, message: str, *args: object) -> None:
        print(f"control-api: {message % args}", flush=True)


class ControlHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], application: ControlApplication) -> None:
        self.application = application
        super().__init__(address, ControlRequestHandler)


def select_terminals(socket_path: str) -> TmuxBridge | SocketTerminals:
    """Pick the terminal backend for this process.

    RELAY_NATIVE=1 runs on the same host user with no session adapter, so it
    keeps the local TmuxBridge. The container control API runs as relayapi
    and must reach tmux through the desktop-user adapter instead; there is
    no local fallback when the adapter is unavailable.
    """
    if os.environ.get("RELAY_NATIVE") == "1":
        bridge = TmuxBridge()
        bridge.ensure_server()
        return bridge
    return SocketTerminals(socket_path)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--width", type=int, default=int(os.environ.get("WIDTH", "1440")))
    parser.add_argument("--height", type=int, default=int(os.environ.get("HEIGHT", "900")))
    parser.add_argument("--token-file", default="/run/ai-desktop/operator-token")
    parser.add_argument("--human-token-file", default="/run/ai-desktop/human-token")
    parser.add_argument("--broker-socket", default="/run/relay-install/installer.sock")
    parser.add_argument("--accessibility-socket", default="/run/relay-access/a11y.sock")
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
    app = ControlApplication(
        token=token,
        human_token=human_token,
        lease=lease,
        input_controller=input_controller,
        broker=BrokerClient(args.broker_socket),
        screenshotter=ScrotScreenshot(),
        accessibility=SocketAccessibility(args.accessibility_socket),
        cursor=XdotoolCursor(),
        width=args.width,
        height=args.height,
        events=events,
        metrics=metrics,
        terminals=terminals,
        launcher=SocketLauncher(args.accessibility_socket),
        storage=SocketStorage(args.accessibility_socket),
    )
    if os.environ.get("RELAY_NATIVE") != "1":
        install_feed.start(args.broker_socket, events)
    ControlHTTPServer((args.host, args.port), app).serve_forever()


if __name__ == "__main__":
    main()
