"""Prometheus-style counters for the control API."""

from __future__ import annotations

import threading
from collections import defaultdict


class MetricsRegistry:
    def __init__(self) -> None:
        self._counters: dict[str, int] = defaultdict(int)
        self._gauges: dict[str, float] = {}
        self._lock = threading.Lock()

    def inc(self, name: str, value: int = 1) -> None:
        if value <= 0:
            return
        with self._lock:
            self._counters[name] += value

    def set(self, name: str, value: float) -> None:
        with self._lock:
            self._gauges[name] = value

    def unset(self, name: str) -> None:
        with self._lock:
            self._gauges.pop(name, None)

    def prometheus(self) -> str:
        with self._lock:
            lines = [
                "# HELP virdes_info Static build metadata for VirDes desktop.",
                "# TYPE virdes_info gauge",
                "virdes_info 1",
            ]
            for key in sorted(self._gauges):
                metric = key.split("{", 1)[0]
                lines.append(f"# TYPE {metric} gauge")
                lines.append(f"{key} {self._gauges[key]}")
            for key in sorted(self._counters):
                metric = key.split("{", 1)[0]
                lines.append(f"# TYPE {metric} counter")
                lines.append(f"{key} {self._counters[key]}")
            return "\n".join(lines) + "\n"
