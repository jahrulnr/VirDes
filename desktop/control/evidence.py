"""Saved recordings and screenshots: listing, download tickets, size limit."""

from __future__ import annotations

import datetime
import re
import secrets
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path

RECORDING_NAME = re.compile(r"^virdes-\d{8}-\d{6}\.mp4$")
SCREENSHOT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.png$")

MAX_LISTED = 50
TICKET_SECONDS = 15 * 60
MAX_TICKETS = 200
DEFAULT_LIMIT_MB = 4096


def limit_bytes(env: Mapping[str, str]) -> int:
    """Size limit for saved evidence; 0 means no limit."""
    raw = env.get("VIRDES_EVIDENCE_MAX_MB", "").strip()
    if raw and raw.isascii() and raw.isdigit():
        return int(raw) * 1024 * 1024
    if raw:
        print(
            "control-api: VIRDES_EVIDENCE_MAX_MB must be a whole number of MiB; "
            f"using {DEFAULT_LIMIT_MB}",
            flush=True,
        )
    return DEFAULT_LIMIT_MB * 1024 * 1024


def byte_range(header: str | None, size: int) -> tuple[int, int] | None:
    """First and last byte of a single-range request, or None for the whole file.

    Raises ValueError when the range lies outside the file. Lists of ranges and
    unknown units are ignored, which HTTP allows.
    """
    match = re.fullmatch(r"bytes=(\d{0,15})-(\d{0,15})", (header or "").strip())
    if match is None or match.groups() == ("", ""):
        return None
    first, last = match.groups()
    if first and last and int(last) < int(first):
        return None
    if first:
        start, end = int(first), min(int(last), size - 1) if last else size - 1
    else:
        start, end = max(0, size - int(last)), size - 1
    if start >= size or (not first and int(last) == 0):
        raise ValueError("range is outside the file")
    return start, end


class EvidenceStore:
    """Finished recordings and saved screenshots, each in one flat folder.

    Raw captures start with a dot, so they never match: they are neither listed
    nor removed here. The recorder owns them.
    """

    def __init__(
        self,
        recordings: Path,
        screenshots: Path,
        *,
        max_bytes: int = 0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._folders = (
            (Path(recordings), RECORDING_NAME, "video/mp4", "/api/v1/recordings/"),
            (Path(screenshots), SCREENSHOT_NAME, "image/png", "/api/v1/screenshots/"),
        )
        self._max_bytes = max_bytes
        self._clock = clock
        self._lock = threading.Lock()
        self._tickets: dict[str, tuple[Path, str, float]] = {}

    def _files(self) -> list[tuple[float, int, Path, str, str]]:
        """(modified, size, path, type, download path), newest first."""
        found = []
        for folder, pattern, kind, route in self._folders:
            try:
                entries = list(folder.iterdir())
            except OSError:
                continue
            for path in entries:
                try:
                    if not pattern.fullmatch(path.name) or path.is_symlink() or not path.is_file():
                        continue
                    status = path.stat()
                except OSError:
                    continue
                found.append((status.st_mtime, status.st_size, path, kind, route + path.name))
        found.sort(key=lambda entry: (entry[0], entry[2].name), reverse=True)
        return found

    def list(self, *, busy: str | None = None) -> dict[str, object]:
        """The newest files. ``busy`` is a recording that is still rendering."""
        files = [entry for entry in self._files() if entry[2].name != busy]
        return {
            "files": [
                {
                    "name": path.name,
                    "type": kind,
                    "sizeBytes": size,
                    "createdAt": datetime.datetime.fromtimestamp(
                        modified, datetime.timezone.utc
                    ).isoformat(timespec="seconds"),
                    "downloadPath": route,
                }
                for modified, size, path, kind, route in files[:MAX_LISTED]
            ],
            "total": len(files),
            "totalBytes": sum(entry[1] for entry in files),
            "limitBytes": self._max_bytes,
        }

    def prune(self, *, busy: str | None = None) -> list[str]:
        """Remove the oldest files until the rest fits the limit.

        The newest recording, the newest screenshot, and a recording that is
        still rendering always stay.
        """
        if self._max_bytes <= 0:
            return []
        removed: list[str] = []
        with self._lock:
            files = self._files()
            total = sum(entry[1] for entry in files)
            newest = {kind: path for _, _, path, kind, _ in reversed(files)}
            for _, size, path, kind, _ in reversed(files):
                if total <= self._max_bytes:
                    break
                if path.name == busy or path == newest[kind]:
                    continue
                try:
                    path.unlink()
                except OSError:
                    continue
                total -= size
                removed.append(path.name)
        return removed

    def ticket(self, name: str) -> str | None:
        """A short-lived secret for one file.

        A browser cannot send the sign-in header for a video element or a
        download link, and a password does not belong in a URL.
        """
        for folder, pattern, kind, _ in self._folders:
            path = folder / name
            if pattern.fullmatch(name) and path.is_file() and not path.is_symlink():
                break
        else:
            return None
        now = self._clock()
        with self._lock:
            self._tickets = {
                key: value for key, value in self._tickets.items() if value[2] > now
            }
            while len(self._tickets) >= MAX_TICKETS:
                del self._tickets[next(iter(self._tickets))]
            token = secrets.token_urlsafe(24)
            self._tickets[token] = (path, kind, now + TICKET_SECONDS)
        return token

    def redeem(self, token: str) -> tuple[Path, str] | None:
        with self._lock:
            entry = self._tickets.get(token)
        if entry is None or entry[2] <= self._clock() or not entry[0].is_file():
            return None
        return entry[0], entry[1]
