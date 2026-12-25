#!/usr/bin/env python3
"""Showing the desktop inside another application: who may, and how it signs in.

VIRDES_EMBED_ORIGINS lists the origins whose pages may frame /embed. nginx gets
them from the command line of this file, the page from GET /api/v1/embed.
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import sys
import threading
import time
from collections.abc import Callable, Mapping

PROTOCOL_VERSION = 1
TICKET_SECONDS = 60
MAX_TICKETS = 100
MAX_ORIGINS = 20

# The values end up in nginx configuration, so nothing else gets through.
ORIGIN = re.compile(
    r"(https?)://([a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?|\[[0-9a-f:]{2,45}\])(?::([1-9][0-9]{0,4}))?"
)
DEFAULT_PORTS = {"http": "80", "https": "443"}


def allowed_origins(environ: Mapping[str, str]) -> tuple[str, ...]:
    """The configured origins, written the way a browser reports them."""
    origins: list[str] = []
    for value in re.split(r"[\s,]+", environ.get("VIRDES_EMBED_ORIGINS", "").strip()):
        if not value:
            continue
        match = ORIGIN.fullmatch(value.lower())
        if match is None or int(match.group(3) or 1) > 65535:
            raise ValueError(
                f"VIRDES_EMBED_ORIGINS has {value!r}; use exact origins such as "
                "https://app.example.com or http://127.0.0.1:5173, without a path or wildcard"
            )
        scheme, host, port = match.groups()
        origin = f"{scheme}://{host}"
        if port and port != DEFAULT_PORTS[scheme]:
            origin += f":{port}"
        if origin not in origins:
            origins.append(origin)
    if len(origins) > MAX_ORIGINS:
        raise ValueError(f"VIRDES_EMBED_ORIGINS accepts at most {MAX_ORIGINS} origins")
    return tuple(origins)


class EmbedTickets:
    """Random tickets that each sign one embedded page in, once, within a minute."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._expiry: dict[bytes, float] = {}

    def issue(self) -> str:
        ticket = secrets.token_urlsafe(32)
        with self._lock:
            now = self._clock()
            self._expiry = {key: end for key, end in self._expiry.items() if end > now}
            while len(self._expiry) >= MAX_TICKETS:
                del self._expiry[next(iter(self._expiry))]
            self._expiry[self._key(ticket)] = now + TICKET_SECONDS
        return ticket

    def redeem(self, ticket: object) -> bool:
        if not isinstance(ticket, str) or len(ticket) > 128:
            return False
        with self._lock:
            end = self._expiry.pop(self._key(ticket), None)
        return end is not None and self._clock() < end

    @staticmethod
    def _key(ticket: str) -> bytes:
        return hashlib.sha256(ticket.encode("utf-8", "surrogatepass")).digest()


def nginx_maps(origins: tuple[str, ...]) -> str:
    """Two variables for the security headers. Only /embed can differ."""
    page = r'"~^/embed(?:\?|$)"'
    ancestors = f'\n  {page} "{" ".join((chr(39) + "self" + chr(39), *origins))}";' if origins else ""
    options = f'\n  {page} "";' if origins else ""
    return (
        f"map $request_uri $virdes_frame_ancestors {{\n  default \"'self'\";{ancestors}\n}}\n"
        # X-Frame-Options cannot list origins. nginx leaves out an empty header.
        f"map $request_uri $virdes_frame_options {{\n  default SAMEORIGIN;{options}\n}}\n"
    )


def main(arguments: list[str]) -> int:
    try:
        origins = allowed_origins(os.environ)
    except ValueError as error:
        print(f"configuration error: {error}", file=sys.stderr)
        return 64
    if arguments == ["nginx-maps"]:
        print(nginx_maps(origins), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
