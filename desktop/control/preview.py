"""Web apps of the desktop user, opened in the browser of the person.

An app on port 5173 gets the address http://5173.localhost:<port of VirDes>. nginx asks
allowed_app() before every request to such an address, so VirDes's own services stay
closed no matter what the list in the page shows.
"""

from __future__ import annotations

import ipaddress
import os
import re
import secrets
import threading
import time
from collections.abc import Callable
from pathlib import Path

# Every port that VirDes itself listens on. Some of these services run as the desktop user.
# The container smoke test fails when a new one is missing here.
VIRDES_PORTS = frozenset({
    5900,  # VNC
    6080,  # VNC over WebSocket
    8000,  # control API
    8080,  # nginx
    8090, 8091,  # MCP
    8931,  # Playwright MCP
    9222,  # DevTools of the shared Chromium
})
COOKIE = "virdes_preview"
TICKET_SECONDS = 60
MAX_KEPT = 100
LISTENING = "0A"


class PreviewError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def _address(text: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """The kernel prints each group of four bytes in reverse on our platforms."""
    raw = bytes.fromhex(text)
    raw = b"".join(raw[start:start + 4][::-1] for start in range(0, len(raw), 4))
    address = ipaddress.ip_address(raw)
    return getattr(address, "ipv4_mapped", None) or address


def listening(uid: int, net: Path = Path("/proc/net")) -> dict[int, tuple[str, str]]:
    """Ports of this user that answer on loopback: {port: (address for nginx, socket inode)}."""
    found: dict[int, tuple[str, str]] = {}
    for table in ("tcp", "tcp6"):
        try:
            lines = (net / table).read_text().splitlines()[1:]
        except OSError:
            continue  # no IPv6
        for fields in map(str.split, lines):
            if fields[3] != LISTENING or int(fields[7]) != uid:
                continue
            host, port = fields[1].split(":")
            address = _address(host)
            number = int(port, 16)
            if number in VIRDES_PORTS or not (address.is_loopback or address.is_unspecified):
                continue
            name = "127.0.0.1" if address.version == 4 else "[::1]"
            found.setdefault(number, (f"{name}:{number}", fields[9]))
    return found


def web_ports() -> dict[str, object]:
    """For the session adapter: only the desktop user can see which program has a port."""
    ports = listening(os.getuid())
    wanted = {f"socket:[{inode}]": port for port, (_, inode) in ports.items()}
    programs: dict[int, str] = {}
    for link in Path("/proc").glob("[0-9]*/fd/*"):
        try:
            port = wanted.get(os.readlink(link))
            if port is not None:
                programs.setdefault(port, (link.parents[1] / "comm").read_text().strip())
        except OSError:
            continue  # the process ended, or belongs to somebody else
    return {"ports": [{"port": port, "program": programs.get(port, "")} for port in sorted(ports)]}


class Previews:
    """Which browser may see which port."""

    def __init__(
        self,
        ports: Callable[[], dict[int, tuple[str, str]]] | None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ports = ports
        self._clock = clock
        self._lock = threading.Lock()
        self._tickets: dict[str, tuple[int, float]] = {}
        self._browsers: dict[str, int] = {}

    def apps(self) -> dict[int, tuple[str, str]]:
        if self._ports is None:
            raise PreviewError(404, "NOT_FOUND", "without a container the app is already on this computer")
        return self._ports()

    def open(self, port: object) -> dict[str, object]:
        """A one-time address that lets one browser in."""
        if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
            raise PreviewError(422, "VALIDATION_ERROR", "port must be a number from 1 to 65535")
        if port in VIRDES_PORTS:
            raise PreviewError(403, "PORT_RESERVED", f"port {port} belongs to VirDes")
        if port not in self.apps():
            raise PreviewError(404, "NOT_FOUND", f"no app of the desktop user listens on port {port}")
        ticket = secrets.token_urlsafe(24)
        with self._lock:
            self._keep(self._tickets, ticket, (port, self._clock() + TICKET_SECONDS))
        return {
            "host": f"{port}.localhost",
            "path": f"/.virdes-preview/open/{ticket}",
            "expiresInSeconds": TICKET_SECONDS,
        }

    def redeem(self, ticket: str, port: str | None) -> str | None:
        """The Set-Cookie value for a ticket that was made for this port."""
        with self._lock:
            number, end = self._tickets.pop(ticket, (0, 0.0))
            if end <= self._clock() or str(number) != port:
                return None
            browser = secrets.token_urlsafe(24)
            self._keep(self._browsers, browser, number)
        return f"{COOKIE}={browser}; Path=/; HttpOnly; SameSite=Lax"

    def allowed_app(self, port: str | None, cookies: str | None) -> tuple[int, str]:
        """(204, address of the app), 401 for an unknown browser, or 403 without an app."""
        with self._lock:
            number = self._browsers.get(self._browser(cookies), 0)
        if not number or str(number) != port or self._ports is None:
            return 401, ""
        app = self._ports().get(number)
        return (204, app[0]) if app else (403, "")

    @staticmethod
    def _browser(cookies: str | None) -> str:
        # Not SimpleCookie: the app has cookies here too, and an odd one stops its parser.
        found = re.search(rf"(?:^|;)\s*{COOKIE}=([\w-]+)", cookies or "")
        return found[1] if found else ""

    @staticmethod
    def _keep(store: dict, key: str, value: object) -> None:
        while len(store) >= MAX_KEPT:
            del store[next(iter(store))]
        store[key] = value
