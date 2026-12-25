"""Clipboard text of the desktop session, through xclip.

Runs inside the session adapter, as the desktop user. Text never goes to a log
or an event: a person may paste a password.
"""

from __future__ import annotations

import hashlib
import subprocess
import threading
import time

# The control API accepts no larger request body either.
MAX_CLIPBOARD_BYTES = 64 * 1024
CLIPBOARD_SECONDS = 2
SETTLE_SECONDS = 1.0

_XCLIP = ["xclip", "-selection", "clipboard"]


class ClipboardError(Exception):
    """The desktop clipboard did not take the text."""


def _get(target: str) -> bytes | None:
    """One form of the clipboard, or None when its owner does not offer that.

    The program that copied delivers the data, so a frozen one may never answer.
    """
    with subprocess.Popen(
        ["timeout", str(CLIPBOARD_SECONDS), *_XCLIP, "-out", "-target", target],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as process:
        assert process.stdout is not None
        data = process.stdout.read(MAX_CLIPBOARD_BYTES + 1)
        if len(data) > MAX_CLIPBOARD_BYTES:
            process.terminate()
            return data
    return data if process.returncode == 0 else None


class Clipboard:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        # xclip serves the text for as long as nobody else copies something.
        self._holder: subprocess.Popen[bytes] | None = None

    def read(self) -> dict[str, object]:
        """The text, and a version that changes with every copy.

        The version also tells apart two copies of the same text, because
        programs report when they copied.
        """
        data = _get("UTF8_STRING")
        too_long = data is not None and len(data) > MAX_CLIPBOARD_BYTES
        version = hashlib.sha256((_get("TIMESTAMP") or b"") + b"\0" + (data or b""))
        return {
            "text": None if data is None or too_long else data.decode("utf-8", "replace"),
            "tooLong": too_long,
            "version": version.hexdigest()[:16],
        }

    def write(self, text: object) -> dict[str, object]:
        if not isinstance(text, str) or not text:
            raise ValueError("text must be a non-empty string")
        try:
            data = text.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("text must be valid Unicode") from None
        if len(data) > MAX_CLIPBOARD_BYTES:
            raise ValueError(f"text must be at most {MAX_CLIPBOARD_BYTES} bytes")
        with self._lock:
            self._drop()
            # -quiet keeps it in the foreground, so that forget() can end it.
            holder = subprocess.Popen(
                [*_XCLIP, "-in", "-quiet"],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self._holder = holder
            assert holder.stdin is not None
            holder.stdin.write(data)
            holder.stdin.close()
            deadline = time.monotonic() + SETTLE_SECONDS
            while _get("UTF8_STRING") != data:
                if time.monotonic() > deadline:
                    self._drop()
                    raise ClipboardError("the desktop clipboard did not take the text")
                time.sleep(0.01)
        return {"version": self.read()["version"]}

    def forget(self) -> dict[str, object]:
        """Empty the clipboard if it still holds what write() put there."""
        with self._lock:
            return {"cleared": self._drop()}

    def _drop(self) -> bool:
        holder, self._holder = self._holder, None
        if holder is None:
            return False
        held = holder.poll() is None
        if held:
            holder.terminate()
        holder.wait()
        return held
