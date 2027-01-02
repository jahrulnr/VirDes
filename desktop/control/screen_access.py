#!/usr/bin/env python3
"""Who may ask the desktop page to sign itself in without a password.

With no VNC_PASSWORD, entrypoint.sh writes /run/virdes-session.conf from this
file before nginx starts. The token arrives on stdin, never in argv or the
environment. nginx hands it to /api/v1/session only to a person at this
computer: only a request from the default gateway, or from Docker Desktop's
192.168.65.1, counts as a person at this computer; every other source is
refused. The request must also name this host and carry no foreign Origin.
See desktop/config/nginx.conf.
"""

from __future__ import annotations

import ipaddress
import re
import sys
from pathlib import Path

# The value ends up inside an nginx string, so nothing else gets through.
TOKEN = re.compile(r"[A-Za-z0-9_-]+")
ROUTE_TABLE = "/proc/net/route"
# Docker Desktop forwards the host's traffic from this address.
DOCKER_DESKTOP_HOST = "192.168.65.1"


def _address(field: str) -> str:
    """The dotted address of a /proc/net/route hex field (little-endian)."""
    return str(ipaddress.IPv4Address(bytes.fromhex(field)[::-1]))


def _prefix(field: str) -> int:
    mask = int.from_bytes(bytes.fromhex(field)[::-1], "big")
    return mask.bit_count()


def _gateways(route_table: str) -> list[str]:
    """The default gateways of a /proc/net/route text, once each."""
    gateways: list[str] = []
    for line in route_table.splitlines()[1:]:  # the first line is the header
        fields = line.split()
        if len(fields) < 8 or fields[0] == "lo":
            continue
        if _address(fields[1]) == "0.0.0.0" and _prefix(fields[7]) == 0:
            gateway = _address(fields[2])
            if gateway != "0.0.0.0" and gateway not in gateways:
                gateways.append(gateway)
    return gateways


def nginx_maps(token: str, route_table: str) -> str:
    """The geo and map blocks for the session endpoint of nginx.conf."""
    if token and not TOKEN.fullmatch(token):
        raise ValueError("the session token must match [A-Za-z0-9_-]+")
    geo = ["geo $virdes_source_inside {", "  default 1;", f"  {DOCKER_DESKTOP_HOST}/32 0;"]
    geo += [f"  {gateway}/32 0;" for gateway in _gateways(route_table) if gateway != DOCKER_DESKTOP_HOST]
    geo.append("}")
    value = f'\'{{"humanToken":"{token}"}}\'' if token else '""'
    return "\n".join(geo) + f'\nmap "" $virdes_session_body {{\n  default {value};\n}}\n'


def main(arguments: list[str]) -> int:
    if arguments != ["nginx-maps"]:
        print("usage: screen_access.py nginx-maps", file=sys.stderr)
        return 64
    token = sys.stdin.readline().rstrip("\n")
    try:
        text = nginx_maps(token, Path(ROUTE_TABLE).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        print(f"configuration error: {error}", file=sys.stderr)
        return 64
    print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
