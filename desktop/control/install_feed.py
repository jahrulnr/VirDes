"""Forward broker install events into the control API event log.

A daemon thread holds one ``watch`` connection to the install broker and
emits ``install.completed`` / ``install.failed`` events into the shared
EventLog, so ``GET /api/v1/events`` and the SSE stream see installs without
the broker knowing about HTTP. Heartbeats and malformed lines are ignored;
the connection is re-established after a short backoff.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from typing import Callable

EVENT_KINDS = frozenset({"install.completed", "install.failed"})
RECONNECT_SECONDS = 5.0

Emit = Callable[[str, str, dict[str, object]], object]


def stream(socket_path: str, emit: Emit) -> None:
    """Run one watch session; returns when the broker closes the connection."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.connect(socket_path)
        client.sendall(json.dumps({"action": "watch"}).encode("utf-8") + b"\n")
        lines = client.makefile("rb")
        hello = lines.readline()
        if not hello:
            return
        try:
            document = json.loads(hello)
        except json.JSONDecodeError:
            return
        if not isinstance(document, dict) or document.get("ok") is not True:
            return
        while True:
            line = lines.readline()
            if not line:
                return
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get("kind")
            if kind not in EVENT_KINDS:
                continue
            detail = event.get("detail")
            emit(
                str(kind),
                str(event.get("title") or kind),
                detail if isinstance(detail, dict) else {},
            )


def run(
    socket_path: str,
    events,
    *,
    reconnect_seconds: float = RECONNECT_SECONDS,
    sleep: Callable[[float], object] = time.sleep,
) -> None:
    """Reconnect forever; each iteration is one watch session."""
    while True:
        try:
            stream(socket_path, events.emit)
        except OSError:
            pass
        sleep(reconnect_seconds)


def start(socket_path: str, events, **kwargs) -> threading.Thread:
    thread = threading.Thread(
        target=run,
        args=(socket_path, events),
        kwargs=kwargs,
        name="virdes-install-feed",
        daemon=True,
    )
    thread.start()
    return thread
