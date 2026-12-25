"""Bounded tmux terminal bridge for agent shell sessions."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path


class TerminalError(Exception):
    """Base class for terminal bridge failures."""


class TerminalValidationError(TerminalError):
    """Input failed validation."""


class TerminalNotFoundError(TerminalError):
    """The named session does not exist (destroyed, or the tmux server stopped)."""


_NOT_FOUND_MARKERS = (
    "can't find session",
    "can't find pane",
    "can't find window",
    "no server running",
)


SESSION_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
MAX_CAPTURE_LINES = 200
MAX_CAPTURE_BYTES = 64 * 1024
MAX_INPUT_BYTES = 4096

SESSION_NAME_ERROR = "session name must be 1-32 alphanumeric, dash, or underscore"
CWD_CONTAINMENT_ERROR = "cwd must stay inside the desktop home directory"


def validate_session_name(name: object) -> str:
    """Shared session-name rule for the bridge and the socket client."""
    if not isinstance(name, str) or not SESSION_PATTERN.fullmatch(name):
        raise TerminalValidationError(SESSION_NAME_ERROR)
    return name


def validate_capture_lines(lines: object) -> int:
    if (
        isinstance(lines, bool)
        or not isinstance(lines, int)
        or not 1 <= lines <= MAX_CAPTURE_LINES
    ):
        raise TerminalValidationError(
            f"lines must be between 1 and {MAX_CAPTURE_LINES}"
        )
    return lines


def validate_terminal_input(text: object, enter: object) -> None:
    if not isinstance(text, str):
        raise TerminalValidationError("text must be a string")
    if not isinstance(enter, bool):
        raise TerminalValidationError("enter must be a boolean")
    if not text and not enter:
        raise TerminalValidationError("send requires text or enter")
    if len(text.encode("utf-8")) > MAX_INPUT_BYTES:
        raise TerminalValidationError(
            f"text must contain at most {MAX_INPUT_BYTES} bytes"
        )


def resolve_terminal_cwd(home: Path, cwd: str | None) -> Path:
    """Resolve ``cwd`` and confine it to the resolved desktop home.

    Shared by the bridge and the socket client so both reject the same
    inputs before any tmux call; the adapter validates again independently.
    """
    try:
        resolved_home = home.resolve()
    except (OSError, RuntimeError, ValueError) as error:
        raise TerminalValidationError(CWD_CONTAINMENT_ERROR) from error
    if cwd is None:
        workdir = resolved_home
    else:
        if not isinstance(cwd, str):
            raise TerminalValidationError(CWD_CONTAINMENT_ERROR)
        candidate = Path(cwd)
        if not candidate.is_absolute():
            raise TerminalValidationError(CWD_CONTAINMENT_ERROR)
        try:
            workdir = candidate.resolve()
        except (OSError, RuntimeError, ValueError) as error:
            raise TerminalValidationError(CWD_CONTAINMENT_ERROR) from error
    if not workdir.is_relative_to(resolved_home):
        raise TerminalValidationError(CWD_CONTAINMENT_ERROR)
    return workdir


class TmuxBridge:
    def __init__(
        self,
        *,
        user: str | None = None,
        home: Path | None = None,
        socket_dir: Path | None = None,
    ) -> None:
        self.user = user or os.environ.get("VIRDES_DESKTOP_USER", "desktop")
        self.home = Path(home or os.environ.get("VIRDES_DESKTOP_HOME", "/home/desktop"))
        runtime = os.environ.get("XDG_RUNTIME_DIR", "/run/user/1000")
        self.socket_dir = Path(socket_dir or os.environ.get("VIRDES_TMUX_SOCKET_DIR", f"{runtime}/virdes-tmux"))
        self.socket_path = self.socket_dir / "virdes.sock"

    def _run(self, command: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
        env = {
            "HOME": str(self.home),
            "USER": self.user,
            "LOGNAME": self.user,
            "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        }
        # Graphical session variables let terminal shells open desktop apps,
        # and the shared storage variables keep caches and temp files under
        # the desktop home; only these named variables pass through, never
        # tokens or arbitrary environment.
        for variable in (
            "DISPLAY",
            "DBUS_SESSION_BUS_ADDRESS",
            "XDG_RUNTIME_DIR",
            "XDG_CACHE_HOME",
            "TMPDIR",
            "npm_config_cache",
            "PIP_CACHE_DIR",
            "GOCACHE",
            "GOMODCACHE",
            "PLAYWRIGHT_BROWSERS_PATH",
        ):
            value = os.environ.get(variable)
            if value:
                env[variable] = value
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=20,
            env=env,
        )
        if check and result.returncode != 0:
            detail = (result.stderr or result.stdout or "tmux command failed").strip()
            if any(marker in detail for marker in _NOT_FOUND_MARKERS):
                raise TerminalNotFoundError(detail[:240])
            raise TerminalError(detail[:240])
        return result

    def ensure_server(self) -> None:
        self.socket_dir.mkdir(parents=True, exist_ok=True)
        self._run(
            [
                "tmux",
                "-S",
                str(self.socket_path),
                "new-session",
                "-d",
                "-s",
                "virdes-bootstrap",
                "-c",
                str(self.home),
                "bash",
                "-lc",
                "sleep infinity",
            ],
            check=False,
        )
        self._run(
            ["tmux", "-S", str(self.socket_path), "kill-session", "-t", "virdes-bootstrap"],
            check=False,
        )

    def list_sessions(self) -> list[dict[str, object]]:
        result = self._run(
            [
                "tmux",
                "-S",
                str(self.socket_path),
                "list-sessions",
                "-F",
                "#{session_name}|#{session_created}|#{session_activity}",
            ],
            check=False,
        )
        sessions: list[dict[str, object]] = []
        for line in result.stdout.splitlines():
            name, created, activity = (line.split("|") + ["", "", ""])[:3]
            if not SESSION_PATTERN.fullmatch(name):
                continue
            sessions.append(
                {
                    "name": name,
                    "createdAt": int(created) if created.isdigit() else 0,
                    "lastActivityAt": int(activity) if activity.isdigit() else 0,
                }
            )
        return sessions

    def create(self, name: str, *, cwd: str | None = None) -> dict[str, object]:
        name = validate_session_name(name)
        workdir = resolve_terminal_cwd(self.home, cwd)
        # new-session starts the tmux server on demand; the socket directory
        # must exist first (ensure_server is not called on this path).
        self.socket_dir.mkdir(parents=True, exist_ok=True)
        self._run(
            [
                "tmux",
                "-S",
                str(self.socket_path),
                "new-session",
                "-d",
                "-s",
                name,
                "-c",
                str(workdir),
                "bash",
                "-l",
            ]
        )
        return {"name": name, "cwd": str(workdir)}

    def destroy(self, name: str) -> dict[str, object]:
        name = validate_session_name(name)
        self._run(["tmux", "-S", str(self.socket_path), "kill-session", "-t", name])
        return {"name": name, "status": "destroyed"}

    def capture(self, name: str, lines: int = 100) -> dict[str, object]:
        name = validate_session_name(name)
        lines = validate_capture_lines(lines)
        result = self._run(
            [
                "tmux",
                "-S",
                str(self.socket_path),
                "capture-pane",
                "-p",
                "-t",
                name,
                "-S",
                f"-{lines}",
            ]
        )
        output = result.stdout
        if len(output.encode("utf-8")) > MAX_CAPTURE_BYTES:
            output = output.encode("utf-8")[:MAX_CAPTURE_BYTES].decode("utf-8", errors="ignore")
        return {"name": name, "output": output, "truncated": len(result.stdout.encode("utf-8")) > MAX_CAPTURE_BYTES}

    def send(self, name: str, text: str, *, enter: bool = True) -> dict[str, object]:
        name = validate_session_name(name)
        validate_terminal_input(text, enter)
        if text:
            self._run(
                [
                    "tmux",
                    "-S",
                    str(self.socket_path),
                    "send-keys",
                    "-t",
                    name,
                    "-l",
                    text,
                ]
            )
        if enter:
            self._run(["tmux", "-S", str(self.socket_path), "send-keys", "-t", name, "Enter"])
        return {"name": name, "bytesSent": len(text.encode("utf-8")), "enter": enter}
