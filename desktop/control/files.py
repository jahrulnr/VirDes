"""Files that a person sends into the desktop or takes out of it.

The desktop files belong to the desktop user, so the session adapter reads and
writes them (DesktopFiles). The control API only passes the bytes along
(FileTransfer), without keeping a whole file in memory or in a second place.
"""

from __future__ import annotations

import errno
import json
import os
import re
import secrets
import shutil
import socket
import stat
import tempfile
import threading
import time
import unicodedata
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import BinaryIO
from urllib.parse import quote

ROOTS = ("Downloads", "artifacts", "workspace")
UPLOAD_FOLDER = "Downloads"
PART_PREFIX = ".virdes-upload-"
MAX_NAME_BYTES = 200
MAX_LISTED = 500
# An upload must not take the last space that the desktop itself needs.
RESERVE_BYTES = 256 * 1024 * 1024
DEFAULT_LIMIT_MB = 2048
CHUNK = 256 * 1024
STALL_SECONDS = 90
LINK_SECONDS = 60
MAX_LINKS = 100


class FileError(Exception):
    """A refused or failed transfer, with a stable code for the caller."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def upload_limit(environ: Mapping[str, str]) -> int:
    """Largest file in bytes, from VIRDES_UPLOAD_MAX_MB."""
    raw = environ.get("VIRDES_UPLOAD_MAX_MB", "").strip()
    if raw.isascii() and raw.isdigit() and int(raw) > 0:
        return int(raw) * 1024 * 1024
    if raw:
        print(
            "control-api: VIRDES_UPLOAD_MAX_MB must be a whole number of MiB above 0; "
            f"using {DEFAULT_LIMIT_MB}",
            flush=True,
        )
    return DEFAULT_LIMIT_MB * 1024 * 1024


def safe_name(name: object) -> str:
    """The name to save under. A name that points to another folder is refused."""
    if not isinstance(name, str):
        raise FileError("VALIDATION", "a file name is required")
    name = unicodedata.normalize("NFC", name)
    if "/" in name or "\\" in name or "\0" in name or name.strip() in ("", ".", ".."):
        raise FileError("VALIDATION", "this is not a plain file name")
    name = "".join(
        "_" if unicodedata.category(character) in ("Cc", "Cs") else character
        for character in name.strip()
    )
    if name.startswith("."):
        name = f"_{name}"  # it would be invisible in the file manager
    stem, extension = os.path.splitext(name)
    if len(extension.encode()) > 20:
        stem, extension = name, ""
    room = MAX_NAME_BYTES - len(extension.encode())
    return stem.encode()[:room].decode("utf-8", "ignore") + extension


class DesktopFiles:
    """The desktop user's side: list, receive, and read files."""

    def __init__(self, home: Path) -> None:
        self.home = home

    def remove_leftovers(self) -> None:
        """Parts of uploads that a stopped adapter could not finish."""
        for part in (self.home / UPLOAD_FOLDER).glob(f"{PART_PREFIX}*"):
            part.unlink(missing_ok=True)

    def list(self, folder: object) -> dict[str, object]:
        if folder in (None, ""):
            entries = [
                {"name": name, "path": name, "type": "folder"}
                for name in ROOTS
                if (self.home / name).is_dir()
            ]
            return {"folder": "", "entries": entries, "truncated": False}
        directory = self._resolve(folder)
        entries = []
        try:
            with os.scandir(directory) as found:
                for item in found:
                    if item.name.startswith("."):
                        continue
                    try:
                        info = item.stat()
                        item.name.encode()
                    except (OSError, UnicodeEncodeError):
                        continue  # a broken link, or a name that JSON cannot carry
                    entry = {"name": item.name, "path": f"{folder}/{item.name}"}
                    if stat.S_ISDIR(info.st_mode):
                        entries.append({**entry, "type": "folder"})
                    elif stat.S_ISREG(info.st_mode):
                        entries.append({
                            **entry,
                            "type": "file",
                            "sizeBytes": info.st_size,
                            "modifiedAt": int(info.st_mtime * 1000),
                        })
        except OSError as error:
            raise FileError("NOT_FOUND", "this folder cannot be opened") from error
        entries.sort(key=lambda entry: (entry["type"] == "file", -entry.get("modifiedAt", 0),
                                        str(entry["name"]).casefold()))
        return {
            "folder": folder,
            "entries": entries[:MAX_LISTED],
            "truncated": len(entries) > MAX_LISTED,
        }

    def open(self, path: object) -> tuple[BinaryIO, dict[str, object]]:
        target = self._resolve(path)
        try:
            # Opening a pipe would wait for its other end.
            handle = os.fdopen(os.open(target, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC), "rb")
        except OSError as error:
            raise FileError("NOT_FOUND", "this file cannot be opened") from error
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            handle.close()
            raise FileError("NOT_FOUND", "this is not a file")
        return handle, {"name": str(path).rsplit("/", 1)[1], "sizeBytes": info.st_size}

    def receive(
        self, name: object, size: object, stream: BinaryIO, ready: Callable[[], None]
    ) -> dict[str, object]:
        """Save exactly `size` bytes, or nothing."""
        wanted = safe_name(name)
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise FileError("VALIDATION", "the size must be a whole number")
        folder = self.home / UPLOAD_FOLDER
        folder.mkdir(exist_ok=True)
        if shutil.disk_usage(folder).free < size + RESERVE_BYTES:
            raise FileError("DISK_FULL", "the desktop does not have enough free disk space")
        descriptor, part = tempfile.mkstemp(prefix=PART_PREFIX, dir=folder)
        try:
            with os.fdopen(descriptor, "wb") as output:
                ready()
                left = size
                while left:
                    chunk = stream.read(min(left, CHUNK))
                    if not chunk:
                        raise FileError("UPLOAD_INCOMPLETE", "the upload stopped early")
                    output.write(chunk)
                    left -= len(chunk)
                os.fchmod(output.fileno(), 0o644)
            target = self._publish(part, folder, wanted)
        except TimeoutError as error:
            raise FileError("UPLOAD_INCOMPLETE", "the upload stopped early") from error
        except OSError as error:
            if error.errno in (errno.ENOSPC, errno.EDQUOT):
                raise FileError("DISK_FULL", "the disk of the desktop is full") from error
            raise
        finally:
            os.unlink(part)
        return {"name": target.name, "path": str(target), "sizeBytes": size}

    @staticmethod
    def _publish(part: str, folder: Path, name: str) -> Path:
        """Give the finished file a free name. A link never replaces a file."""
        stem, extension = os.path.splitext(name)
        for number in range(1000):
            target = folder / (f"{stem} ({number}){extension}" if number else name)
            try:
                os.link(part, target)
            except FileExistsError:
                continue
            return target
        raise FileError("VALIDATION", "too many files have this name")

    def _resolve(self, path: object) -> Path:
        parts = path.split("/") if isinstance(path, str) else []
        if not parts or parts[0] not in ROOTS or any(
            part in ("", ".", "..") or "\0" in part for part in parts
        ):
            raise FileError("VALIDATION", f"the path must start with {' or '.join(ROOTS)}")
        try:
            root = (self.home / parts[0]).resolve(strict=True)
            target = self.home.joinpath(*parts).resolve(strict=True)
        except (OSError, RuntimeError) as error:
            raise FileError("NOT_FOUND", "there is no such file") from error
        if target != root and root not in target.parents:
            raise FileError("NOT_FOUND", "this link leads out of the folder")
        return target


class Download:
    """One open file of the desktop, read through the adapter."""

    def __init__(self, connection: socket.socket, reader: BinaryIO, info: dict[str, object]) -> None:
        self.name = str(info["name"])
        self.size = int(info["sizeBytes"])  # type: ignore[call-overload]
        self._connection = connection
        self._reader = reader

    def __enter__(self) -> Download:
        return self

    def __exit__(self, *_: object) -> None:
        self._reader.close()
        self._connection.close()

    def copy_to(self, output: BinaryIO) -> bool:
        """Whether the whole file went out; it can shrink while it is read."""
        left = self.size
        while left and (chunk := self._reader.read(min(left, CHUNK))):
            output.write(chunk)
            left -= len(chunk)
        return not left

    @property
    def disposition(self) -> str:
        plain = re.sub(r"[^A-Za-z0-9._ ()-]", "_", self.name)
        return f"attachment; filename=\"{plain}\"; filename*=UTF-8''{quote(self.name, safe='')}"


class FileTransfer:
    """The control API's side."""

    def __init__(self, socket_path: str, clock: Callable[[], float] = time.monotonic) -> None:
        self.socket_path = socket_path
        self._clock = clock
        self._lock = threading.Lock()
        self._links: dict[str, tuple[str, float]] = {}

    def list(self, folder: object) -> dict[str, object]:
        connection, reader, data = self._ask({"op": "file_list", "folder": folder})
        reader.close()
        connection.close()
        return data

    def upload(self, name: object, size: int, stream: BinaryIO) -> dict[str, object]:
        connection, reader, _ = self._ask({"op": "file_put", "name": name, "size": size})
        with connection, reader:
            left = size
            try:
                while left:
                    chunk = stream.read(min(left, CHUNK))
                    if not chunk:
                        raise FileError("UPLOAD_INCOMPLETE", "the upload stopped early")
                    connection.sendall(chunk)
                    left -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass  # the adapter gave up and its answer says why
            return self._answer(reader)

    def link(self, path: object) -> str:
        """A short-lived secret for one file, because a link cannot carry a header."""
        self.open(path).__exit__()
        now = self._clock()
        with self._lock:
            self._links = {key: value for key, value in self._links.items() if value[1] > now}
            while len(self._links) >= MAX_LINKS:
                del self._links[next(iter(self._links))]
            token = secrets.token_urlsafe(24)
            self._links[token] = (str(path), now + LINK_SECONDS)
        return token

    def redeem(self, token: str) -> Download:
        with self._lock:
            path, end = self._links.get(token, ("", 0.0))
        if end <= self._clock():
            raise FileError("NOT_FOUND", "this link has expired")
        return self.open(path)

    def open(self, path: object) -> Download:
        return Download(*self._ask({"op": "file_get", "path": path}))

    def _ask(
        self, request: dict[str, object]
    ) -> tuple[socket.socket, BinaryIO, dict[str, object]]:
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            connection.settimeout(STALL_SECONDS)
            connection.connect(self.socket_path)
            connection.sendall(json.dumps(request).encode() + b"\n")
            reader = connection.makefile("rb")
            return connection, reader, self._answer(reader)
        except BaseException:
            connection.close()
            raise

    @staticmethod
    def _answer(reader: BinaryIO) -> dict[str, object]:
        try:
            reply = json.loads(reader.readline(1024 * 1024))
        except ValueError as error:
            raise OSError("the session adapter gave no answer") from error
        if not reply.get("ok"):
            raise FileError(reply["error"]["code"], reply["error"]["message"])
        return reply["data"]
