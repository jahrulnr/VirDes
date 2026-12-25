#!/usr/bin/env python3
"""Age-based storage cleanup and usage reporting for the desktop user.

Runs inside the UID-1000 session adapter process. The mutating allowlist is
exactly ``~/scratch``, ``~/.cache/tmp`` and the four native cache stores under
``~/.cache``; every other location is measured and reported but never
deleted. Deletion is age-based, prunes mountpoints (including same-device
binds), skips busy/recent entries, and revalidates each candidate
fd-relative immediately before unlink/rmdir.
"""

from __future__ import annotations

import configparser
import contextlib
import datetime
import errno
import itertools
import json
import logging
import os
import re
import stat
import subprocess
import sys
import threading
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import urlsplit


LOG_DIR = Path("/var/log/virdes-storage")
LOG_NAME = "cleanup.log"
LOG_MAX_BYTES = 1 << 20
LOG_BACKUPS = 3

# Traversal budgets keep a runaway tree from pinning the adapter. Hitting one
# marks the affected root incomplete; incomplete roots never produce
# deletion candidates (fail closed).
MAX_SCAN_ENTRIES = 250_000
MAX_SCAN_SECONDS = 120.0
BUDGET_CHECK_EVERY = 512

# Candidate lists and job documents stay far below the Unix-socket response
# cap used by the control API even with long Unicode paths.
MAX_CANDIDATES = 200
MAX_RESULT_BYTES = 512 * 1024

NATIVE_TIMEOUT_SECONDS = 30
PRESSURE_COOLDOWN_SECONDS = 300.0
TICK_SECONDS = 60.0
SUMMARY_CACHE_SECONDS = 2.0

# Fixed PATH for cache-tool subprocesses: the image ships node/npm under
# /usr/local and python under /usr/bin; mise shims go last so `go clean`
# works once Go is installed while npm still resolves to the image's own.
CLEAN_PATH = "/usr/local/bin:/usr/bin:/bin:/home/desktop/.local/share/mise/shims"
CLEAN_ENV_BASE = {
    "LANG": "C.UTF-8",
    "PATH": CLEAN_PATH,
    "GOENV": "off",
    "GOTOOLCHAIN": "local",
}

AGE_ROOTS = (
    ("scratch", ("scratch",), "scratch_age_seconds"),
    ("temp", (".cache", "tmp"), "temp_age_seconds"),
)
_AGE_ROOT_PARTS = {rel for _, rel, _ in AGE_ROOTS}
_AGE_ROOT_REL = {key: rel for key, rel, _ in AGE_ROOTS}

# key, path relative to home, tool kind
NATIVE_STORES = (
    ("npm", (".cache", "npm"), "npm"),
    ("pip", (".cache", "pip"), "pip"),
    ("go-build", (".cache", "go-build"), "go-cache"),
    ("go-mod", (".cache", "go-mod"), "go-mod"),
)
_STORE_REL = {key: rel for key, rel, _ in NATIVE_STORES}
_STORE_KIND = {key: kind for key, _, kind in NATIVE_STORES}

# Report-only kept roots; bytes are measured, never deleted.
_REPORT_ROOTS = (
    ("downloads", ("Downloads",)),
    ("artifacts", ("artifacts",)),
)

# Report-only toolchain roots measured into the "toolchains" category. They
# are never deletion candidates and never count toward the kept-data warning:
# one Rust toolchain alone is ~1.5 GB, so including them would make the
# warning fire on every healthy desktop.
_TOOLCHAIN_ROOTS = (
    (".local", "share", "mise"),
    (".rustup",),
    (".cargo",),
)

_DUP_SUFFIX = re.compile(r"(?:-(?:copy|backup|v\d+))+$", re.IGNORECASE)
_MAX_DUPLICATE_GROUPS = 10
_MAX_DUPLICATE_PATHS = 10
_MAX_PROJECT_DIRS = 5000
_MAX_GIT_CONFIG_BYTES = 64 * 1024


class StorageBusy(Exception):
    """A cleanup job is already running."""


class _BudgetExceeded(Exception):
    pass


class _WalkFailed(Exception):
    """os.fwalk reported an unreadable directory; traversal fails closed."""


class _PreflightViolation(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class CleanupConfig:
    enabled: bool = True
    interval_seconds: float = 3600.0
    scratch_age_seconds: float = 604800.0
    temp_age_seconds: float = 86400.0
    cache_limit_bytes: int = 2 * 2**30
    low_free_bytes: int = 2**30
    kept_warn_bytes: int = 2**30
    recent_seconds: float = 900.0

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "CleanupConfig":
        env = os.environ if env is None else env
        invalid: list[str] = []

        def number(
            name: str, default: float, *, minimum: float, integer: bool = False
        ) -> float:
            raw = env.get(name)
            if raw is None or raw == "":
                return default
            try:
                value = int(raw) if integer else float(raw)
            except ValueError:
                invalid.append(name)
                return default
            if (
                isinstance(value, bool)
                or value != value
                or value in (float("inf"), float("-inf"))
                or value < minimum
            ):
                invalid.append(name)
                return default
            return value

        enabled = True
        enabled_raw = env.get("VIRDES_CLEANUP_ENABLED")
        if enabled_raw is not None and enabled_raw != "":
            normalized = enabled_raw.strip().lower()
            if normalized in {"true", "1", "yes", "on"}:
                enabled = True
            elif normalized in {"false", "0", "no", "off"}:
                enabled = False
            else:
                invalid.append("VIRDES_CLEANUP_ENABLED")

        config = cls(
            enabled=enabled,
            interval_seconds=number(
                "VIRDES_CLEANUP_INTERVAL_SECONDS", 3600.0, minimum=0.001
            ),
            scratch_age_seconds=number(
                "VIRDES_CLEANUP_SCRATCH_AGE_SECONDS", 604800.0, minimum=0.001
            ),
            temp_age_seconds=number(
                "VIRDES_CLEANUP_TEMP_AGE_SECONDS", 86400.0, minimum=0.001
            ),
            cache_limit_bytes=int(
                number(
                    "VIRDES_CLEANUP_CACHE_LIMIT_BYTES",
                    2 * 2**30,
                    minimum=0,
                    integer=True,
                )
            ),
            low_free_bytes=int(
                number("VIRDES_CLEANUP_LOW_FREE_BYTES", 2**30, minimum=0, integer=True)
            ),
            kept_warn_bytes=int(
                number(
                    "VIRDES_CLEANUP_KEPT_WARN_BYTES", 2**30, minimum=0, integer=True
                )
            ),
            recent_seconds=number(
                "VIRDES_CLEANUP_RECENT_SECONDS", 900.0, minimum=0.0
            ),
        )
        if invalid:
            logging.getLogger("virdes.storage").warning(
                "invalid cleanup environment values, using defaults: %s",
                ", ".join(sorted(invalid)),
            )
        return config


class _StorageFileHandler(RotatingFileHandler):
    """Rotating handler that never spills per-record tracebacks to stderr.

    A full disk (ENOSPC) or rotated-away log must not turn every cleanup
    record into stderr noise; the NullHandler fallback already covers a
    missing log directory.
    """

    def handleError(self, record: logging.LogRecord) -> None:
        pass


def storage_logger(
    log_dir: Path = LOG_DIR, log_name: str = LOG_NAME
) -> logging.Logger:
    """Rotating file logger for cleanup activity.

    Falls back to a NullHandler when the log directory is unavailable so a
    read-only or absent /var/log/virdes-storage never breaks the adapter or
    spams stdout on ENOSPC.
    """
    logger = logging.getLogger("virdes.storage")
    if logger.handlers:
        return logger
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        handler: logging.Handler = _StorageFileHandler(
            log_dir / log_name,
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUPS,
            delay=True,
        )
    except OSError:
        handler = logging.NullHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return logger


@dataclass(frozen=True)
class _Mount:
    mount_id: int
    dev: int
    path: str


def _unescape_mount_path(raw: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), raw)


def parse_mountinfo(text: str) -> list[_Mount]:
    """Parse /proc/self/mountinfo; any malformed line fails closed."""
    mounts: list[_Mount] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 6:
            raise ValueError("malformed mountinfo line")
        try:
            major, minor = parts[2].split(":", 1)
            mounts.append(
                _Mount(
                    mount_id=int(parts[0]),
                    dev=os.makedev(int(major), int(minor)),
                    path=os.path.normpath(_unescape_mount_path(parts[4])),
                )
            )
        except (ValueError, IndexError) as error:
            raise ValueError("malformed mountinfo line") from error
    return mounts


class _MountTable:
    def __init__(self, mounts: list[_Mount]) -> None:
        self.mounts = mounts
        self.paths = frozenset(m.path for m in mounts)

    def is_mountpoint(self, path: str, dev: int, parent_dev: int) -> bool:
        # Path membership catches same-device bind mounts; the device compare
        # catches mounts missing from (or mis-parsed in) mountinfo.
        return os.path.normpath(path) in self.paths or dev != parent_dev


def _kind_of(mode: int) -> str:
    if stat.S_ISDIR(mode):
        return "dir"
    if stat.S_ISREG(mode):
        return "file"
    if stat.S_ISLNK(mode):
        return "symlink"
    return "other"


def _allocated(st: os.stat_result) -> int:
    return max(0, int(st.st_blocks)) * 512


def _dir_last_use_ns(st: os.stat_result) -> int:
    # Directories ignore atime: scanning reads them, which would otherwise
    # keep bumping atime and reset age eligibility on every pass.
    return max(int(st.st_mtime_ns), int(st.st_ctime_ns))


def _file_last_use_ns(st: os.stat_result) -> int:
    return max(int(st.st_atime_ns), int(st.st_mtime_ns), int(st.st_ctime_ns))


@dataclass
class _Candidate:
    parts: tuple[str, ...]
    name: str
    parent_parts: tuple[str, ...]
    kind: str
    origin: str  # "age" or "store"
    reason: str
    path: str
    depth: int
    dev: int = 0
    ino: int = 0
    allocated: int = 0
    mtime_ns: int = 0
    ctime_ns: int = 0
    atime_ns: int = 0
    mode: int = 0

    def as_dict(self) -> dict[str, object]:
        return {"path": self.path, "bytes": self.allocated, "reason": self.reason}


@dataclass
class _RootScan:
    bytes: int = 0
    complete: bool = True
    entries: int = 0
    fail_reason: str | None = None
    candidates: list[_Candidate] = field(default_factory=list)
    skipped: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    children: dict[str, int] = field(default_factory=dict)


@dataclass
class _DirMeta:
    dev: int
    rel: tuple[str, ...]
    recent: bool
    contents_open: bool


def _normalize_origin(url: str) -> str | None:
    url = url.strip()
    if not url:
        return None
    if "://" in url:
        try:
            parts = urlsplit(url)
        except ValueError:
            return None
        host = (parts.hostname or "").lower()
        path = parts.path.strip("/")
    else:
        # scp-like syntax: git@host:path
        match = re.match(r"^[^@/]+@([^:]+):(.+)$", url)
        if not match:
            return None
        host = match.group(1).lower()
        path = match.group(2).strip("/")
    path = re.sub(r"\.git$", "", path, flags=re.IGNORECASE)
    if not host or not path:
        return None
    return f"{host}/{path}".lower()


class StorageService:
    """Storage measurement, age cleanup, and native cache eviction.

    All filesystem providers are injectable so tests run against temp dirs
    with fake clocks, mount tables, process tables, and statvfs data.
    """

    def __init__(
        self,
        config: CleanupConfig | None = None,
        *,
        home: Path | None = None,
        clock=None,
        mountinfo=None,
        processes=None,
        statvfs=None,
        runner=None,
        logger: logging.Logger | None = None,
        screenshot_dir: Path | None = None,
        recording_dir: Path | None = None,
        max_scan_entries: int = MAX_SCAN_ENTRIES,
        max_scan_seconds: float = MAX_SCAN_SECONDS,
        summary_cache_seconds: float = SUMMARY_CACHE_SECONDS,
        tick_seconds: float = TICK_SECONDS,
    ) -> None:
        self.config = config or CleanupConfig()
        self.home = Path(home) if home is not None else Path.home()
        self._clock = clock or time.time
        self._mountinfo = mountinfo or self._default_mountinfo
        self._processes = processes or self._read_processes
        self._statvfs = statvfs or os.statvfs
        self._runner = runner or self._default_runner
        self._logger = logger or logging.getLogger("virdes.storage")
        self.screenshot_dir = (
            Path(screenshot_dir)
            if screenshot_dir is not None
            else Path(
                os.environ.get(
                    "VIRDES_SCREENSHOT_DIR",
                    str(self.home / "Downloads" / "screenshots"),
                )
            )
        )
        self.recording_dir = (
            Path(recording_dir)
            if recording_dir is not None
            else Path(
                os.environ.get(
                    "VIRDES_RECORDING_DIR",
                    str(self.home / "Downloads" / "recordings"),
                )
            )
        )
        # Report-only destinations are protected even when a configured
        # path lands inside a mutating root. The fixed input roots are
        # resolved lazily on each plan/apply so an alias created later is
        # still covered; resolved names are never used as mutation paths.
        self._report_only_paths = (
            self.home / "workspace",
            self.home / "Downloads",
            self.home / "artifacts",
            *(self.home.joinpath(*rel) for rel in _TOOLCHAIN_ROOTS),
            self.screenshot_dir,
            self.recording_dir,
        )
        self.max_scan_entries = max_scan_entries
        self.max_scan_seconds = max_scan_seconds
        self.summary_cache_seconds = summary_cache_seconds
        self.tick_seconds = tick_seconds

        self._job_lock = threading.Lock()
        self._scan_lock = threading.Lock()
        self._report_lock = threading.Lock()
        self._job: dict[str, object] | None = None
        self._report: dict[str, object] | None = None
        self._summary_cache: tuple[float, dict[str, object]] | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._cached_home_dev: int | None = None
        self._home_dev_checked = False

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._worker, name="virdes-storage", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _report_snapshot(self) -> dict[str, object] | None:
        with self._report_lock:
            return dict(self._report) if self._report is not None else None

    def _threshold_warnings(
        self, free: int, categories: dict[str, object]
    ) -> list[str]:
        """Bounded low-space/cache/kept warnings; never contains paths.

        Category bytes are lower bounds when a scan was incomplete, so an
        over-threshold lower bound still warns while an under-threshold one
        only earns an incompleteness note.
        """
        warnings: list[str] = []
        if free < self.config.low_free_bytes:
            warnings.append(
                f"free space {free} bytes is below the "
                f"{self.config.low_free_bytes} byte cleanup threshold"
            )
        cache = categories.get("cache")
        cache_bytes = 0
        cache_complete = True
        if isinstance(cache, dict):
            cache_bytes = int(cache.get("bytes", 0))
            cache_complete = bool(cache.get("complete", True))
        if cache_bytes > self.config.cache_limit_bytes:
            warnings.append(
                f"package caches use {cache_bytes} bytes, above the "
                f"{self.config.cache_limit_bytes} byte limit"
            )
        elif not cache_complete:
            warnings.append("cache usage scan incomplete; budget status unknown")
        kept = 0
        kept_incomplete = False
        for key in ("downloads", "artifacts", "screenshots", "recordings"):
            entry = categories.get(key)
            if not isinstance(entry, dict):
                continue
            if entry.get("complete", True):
                kept += int(entry.get("bytes", 0))
            else:
                kept_incomplete = True
        workspace = categories.get("workspace")
        if isinstance(workspace, dict):
            kept += int(workspace.get("bytes", 0))
            if workspace.get("complete") is False:
                kept_incomplete = True
        if kept > self.config.kept_warn_bytes:
            warnings.append(
                f"kept report-only data is {kept} bytes, above the "
                f"{self.config.kept_warn_bytes} byte warning threshold"
            )
        elif kept_incomplete:
            warnings.append("kept report-only scan incomplete; totals are lower bounds")
        return warnings[:4]

    def summary(self) -> dict[str, object]:
        """Cheap disk summary for health/metrics; never scans."""
        now = self._clock()
        if (
            self.summary_cache_seconds > 0
            and self._summary_cache is not None
            and now - self._summary_cache[0] < self.summary_cache_seconds
        ):
            return dict(self._summary_cache[1])
        free, total = self._disk_usage()
        report = self._report_snapshot()
        categories = (
            report.get("categories", {}) if isinstance(report, dict) else {}
        )
        if not isinstance(categories, dict):
            categories = {}
        warnings = self._threshold_warnings(free, categories)
        result = {"freeBytes": free, "totalBytes": total, "warnings": warnings}
        self._summary_cache = (now, result)
        return dict(result)

    def status(self) -> dict[str, object]:
        report = self._report_snapshot()
        with self._job_lock:
            job = dict(self._job) if self._job is not None else None
        try:
            free, total = self._disk_usage()
        except OSError:
            free = total = 0
        busy = self._scan_lock.locked() or bool(
            job and job.get("state") == "running"
        )
        categories = (
            report.get("categories", {}) if isinstance(report, dict) else {}
        )
        if not isinstance(categories, dict):
            categories = {}
        warnings = list(report.get("warnings", [])) if report else []
        for warning in self._threshold_warnings(free, categories):
            if warning not in warnings:
                warnings.append(warning)
        return {
            "freeBytes": free,
            "totalBytes": total,
            "warnings": warnings,
            "autoEnabled": self.config.enabled,
            "scannedAt": report.get("scannedAt") if report else None,
            "categories": categories,
            "workspace": (
                report.get(
                    "workspace", {"largest": [], "duplicates": []}
                )
                if report
                else {"largest": [], "duplicates": []}
            ),
            "busy": busy,
            "job": job,
        }

    def start_job(self, action: str) -> dict[str, object]:
        if action not in {"preview", "run"}:
            raise ValueError("action must be preview or run")
        # The scan lock is claimed before the job is reserved so a manual
        # request can never overlap an auto pass or another manual job; the
        # worker thread owns the release once started.
        if not self._scan_lock.acquire(blocking=False):
            raise StorageBusy("a storage cleanup job is already running")
        job: dict[str, object] | None = None
        try:
            with self._job_lock:
                if self._job is not None and self._job.get("state") == "running":
                    raise StorageBusy("a storage cleanup job is already running")
                job = {
                    "id": uuid.uuid4().hex,
                    "action": action,
                    "state": "running",
                    "startedAt": self._iso_now(),
                }
                self._job = job
            thread = threading.Thread(
                target=self._job_thread,
                args=(dict(job),),
                name=f"virdes-storage-{action}",
                daemon=True,
            )
            thread.start()
        except Exception:
            self._scan_lock.release()
            if job is not None:
                with self._job_lock:
                    if self._job is job:
                        self._job = None
            raise
        return dict(job)

    # ------------------------------------------------------------------
    # Worker: initial measurement, scheduled runs, disk-pressure sampling
    # ------------------------------------------------------------------

    def _worker(self) -> None:
        # One initial measurement so status is useful before the first
        # scheduled pass; restart always rescans, never replays a job.
        self._auto_pass(report_only=True)
        interval = max(1.0, float(self.config.interval_seconds))
        # Scheduling uses the monotonic clock so an injected wall clock can
        # never stall or fast-forward the cadence.
        next_run = time.monotonic() + interval
        next_report = next_run
        last_pressure = 0.0
        while not self._stop.wait(self.tick_seconds):
            now = time.monotonic()
            ran = False
            if self.config.enabled and now >= next_run:
                ran = self._auto_pass(report_only=False)
                if ran:
                    next_run = now + interval
                    next_report = now + interval
                # A collided pass stays due and retries on the next tick
                # instead of waiting a whole extra interval.
            elif now >= next_report:
                # Periodic report even while automatic actions are disabled.
                ran = self._auto_pass(report_only=True)
                if ran:
                    next_report = now + interval
            if self.config.enabled and not ran:
                try:
                    free, _ = self._disk_usage()
                except OSError:
                    # A failed statvfs is not evidence of a full disk; skip
                    # the pressure tick rather than treating free as zero.
                    free = None
                if (
                    free is not None
                    and free < self.config.low_free_bytes
                    and now - last_pressure >= PRESSURE_COOLDOWN_SECONDS
                ):
                    last_pressure = now
                    self._auto_pass(report_only=False)

    def _auto_pass(self, *, report_only: bool) -> bool:
        """Run one automatic pass; returns True only when it actually ran.

        The non-blocking scan lock is the single overlap guard for both
        scheduled and manual work; a busy lock simply defers to the next
        scheduler tick.
        """
        if not self._scan_lock.acquire(blocking=False):
            return False
        try:
            action = "report" if report_only else "run"
            self._logger.info("storage auto %s started", action)
            skipped: object = None
            try:
                report = self._scan(include_plan=not report_only)
                freed = 0
                if not report_only:
                    outcome = self._apply_plan(report)
                    freed = int(outcome.get("freedBytes", 0))
                    skipped = outcome.get("skipped")
                self._store_report(report)
                self._logger.info(
                    "storage auto %s completed freedBytes=%d", action, freed
                )
            except Exception as error:  # keep the worker alive
                self._logger.warning("storage auto %s failed: %s", action, error)
            self._log_skips(f"auto-{action}", skipped)
            return True
        finally:
            self._scan_lock.release()

    # ------------------------------------------------------------------
    # Jobs
    # ------------------------------------------------------------------

    def _job_thread(self, job: dict[str, object]) -> None:
        # The scan lock was claimed by start_job and is released here; the
        # job document is built locally and published once under _job_lock.
        self._logger.info("storage job %s %s started", job["id"], job["action"])
        result = dict(job)
        try:
            report = self._scan(include_plan=True)
            if str(job["action"]) == "run":
                outcome = self._apply_plan(report)
                self._store_report(report)
                result.update(outcome)
            else:
                self._store_report(report)
                result.update(self._preview_result(report))
            result["state"] = "completed"
        except Exception as error:
            self._logger.warning("storage job %s failed: %s", job["id"], error)
            result["state"] = "failed"
            result["message"] = "storage job failed"
        finally:
            result.setdefault("freedBytes", 0)
            result["finishedAt"] = self._iso_now()
            self._cap_job(result)
            with self._job_lock:
                if self._job is not None and self._job.get("id") == job["id"]:
                    self._job = result
            self._scan_lock.release()
            skipped = result.get("skipped")
            self._logger.info(
                "storage job %s %s finished state=%s",
                job["id"],
                job["action"],
                result.get("state"),
            )
            self._log_skips(f"job-{job['action']}", skipped)

    def _preview_result(self, report: dict[str, object]) -> dict[str, object]:
        plan = report.get("plan") or {}
        raw_candidates = [
            c
            for c in plan.get("candidates", [])[:MAX_CANDIDATES]
            if isinstance(c, _Candidate)
        ]
        candidates = [c.as_dict() for c in raw_candidates]
        estimated = int(plan.get("estimatedFreedBytes", 0))
        count = int(plan.get("candidateCount", len(candidates)))
        return {
            "candidates": candidates[:MAX_CANDIDATES],
            "candidateCount": count,
            "estimatedFreedBytes": estimated,
            "freedBytes": 0,
            "skipped": dict(plan.get("skipped", {})),
            "evictions": [],
            "warnings": list(report.get("warnings", [])),
            "message": (
                f"preview found {count} candidates, "
                f"about {estimated} bytes reclaimable"
            ),
        }

    def _cap_job(self, job: dict[str, object]) -> None:
        """Keep the job document below the socket response cap."""
        candidates = job.get("candidates")
        if isinstance(candidates, list):
            while candidates and len(json.dumps(job, default=str)) > MAX_RESULT_BYTES:
                candidates.pop()

    def _log_skips(self, scope: str, skipped: object) -> None:
        """One bounded line of skip-reason counters per finished pass."""
        if not isinstance(skipped, dict):
            return
        parts = ", ".join(
            f"{reason} {count}"
            for reason, count in sorted(skipped.items())
            if isinstance(count, int) and count > 0
        )
        if parts:
            self._logger.info("storage kept %s: %s", scope, parts)

    def _store_report(self, report: dict[str, object]) -> None:
        document = {
            "categories": report.get("categories", {}),
            "workspace": report.get("workspace", {}),
            "warnings": report.get("warnings", []),
            "scannedAt": report.get("scannedAt"),
        }
        with self._report_lock:
            self._report = document

    # ------------------------------------------------------------------
    # Scan: measurement + plan
    # ------------------------------------------------------------------

    def _now_ns(self) -> int:
        return int(self._clock() * 1_000_000_000)

    def _iso_now(self) -> str:
        return datetime.datetime.fromtimestamp(
            self._clock(), tz=datetime.timezone.utc
        ).isoformat()

    def _disk_usage(self) -> tuple[int, int]:
        st = self._statvfs(self.home)
        free = int(st.f_bavail) * int(st.f_frsize)
        total = int(st.f_blocks) * int(st.f_frsize)
        return free, total

    def _default_mountinfo(self) -> str:
        return Path("/proc/self/mountinfo").read_text(encoding="utf-8")

    def _default_runner(self, argv, *, env, cwd, timeout):
        return subprocess.run(
            argv,
            env=env,
            cwd=cwd,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            capture_output=True,
        )

    def _mount_table(self) -> _MountTable | None:
        try:
            return _MountTable(parse_mountinfo(self._mountinfo()))
        except (OSError, ValueError):
            return None

    def _home_dev(self) -> int | None:
        if not self._home_dev_checked:
            self._home_dev_checked = True
            try:
                self._cached_home_dev = os.lstat(self.home).st_dev
            except OSError:
                self._cached_home_dev = None
        return self._cached_home_dev

    def _process_table(self) -> list[dict[str, object]]:
        # Errors propagate: callers fail closed rather than substituting an
        # empty process list, which would read as "nothing is busy".
        return self._processes()

    def _scan(self, *, include_plan: bool) -> dict[str, object]:
        """One full measurement pass; never mutates anything."""
        budget = {
            "entries": 0,
            "deadline": time.monotonic() + self.max_scan_seconds,
        }
        mounts = self._mount_table()
        warnings: list[str] = []
        if mounts is None:
            warnings.append(
                "mount metadata unavailable; cleanup deletions are disabled"
            )
        categories: dict[str, dict[str, object]] = {}
        plan: dict[str, object] = {
            "candidates": [],
            "candidateCount": 0,
            "skipped": defaultdict(int),
            "estimatedFreedBytes": 0,
            "stores": [],
        }

        home_dev = self._home_dev()
        now_ns = self._now_ns()

        for key, rel, age_field in AGE_ROOTS:
            top = self.home.joinpath(*rel)
            collect = "age" if include_plan else "measure"
            cutoff = (
                now_ns - int(getattr(self.config, age_field) * 1_000_000_000)
                if include_plan
                else None
            )
            result = self._scan_root(
                top,
                budget=budget,
                mounts=mounts,
                home_dev=home_dev,
                age_cutoff_ns=cutoff,
                collect=collect,
            )
            categories[key] = {"bytes": result.bytes, "complete": result.complete}
            if include_plan:
                if result.complete:
                    for candidate in result.candidates:
                        candidate.reason = "age"
                    plan["candidates"].extend(result.candidates)
                    plan["estimatedFreedBytes"] += sum(
                        c.allocated for c in result.candidates
                    )
                    for reason, count in result.skipped.items():
                        plan["skipped"][reason] += count
                else:
                    plan["skipped"]["scan-incomplete"] += 1
                    warnings.append(
                        f"{key} scan incomplete; deletions skipped for it"
                    )

        # Cache category: ~/.cache minus ~/.cache/tmp (temp has its own rule).
        cache_top = self.home / ".cache"
        tmp_top = self.home.joinpath(".cache", "tmp")
        cache_result = self._scan_root(
            cache_top,
            budget=budget,
            mounts=mounts,
            home_dev=home_dev,
            prune_paths={os.path.normpath(str(tmp_top))},
            collect="measure",
        )
        categories["cache"] = {
            "bytes": cache_result.bytes,
            "complete": cache_result.complete,
        }
        if not cache_result.complete:
            warnings.append("cache scan incomplete")
        # Measured bytes are a known lower bound even when the walk was
        # incomplete, matching what apply reports for the cache category.
        cache_bytes = cache_result.bytes

        # Report-only kept roots.
        kept_bytes = 0
        for key, rel in _REPORT_ROOTS:
            top = self.home.joinpath(*rel)
            prune: set[str] = set()
            if key == "downloads":
                rec = os.path.normpath(str(self.recording_dir))
                downloads = os.path.normpath(str(top))
                if rec.startswith(downloads + os.sep):
                    prune.add(rec)
            result = self._scan_root(
                top,
                budget=budget,
                mounts=mounts,
                home_dev=home_dev,
                prune_paths=prune,
                collect="measure",
            )
            categories[key] = {"bytes": result.bytes, "complete": result.complete}
            if result.complete:
                kept_bytes += result.bytes
            else:
                warnings.append(f"{key} scan incomplete")

        # Reported on their own; their size limit lives in evidence.py.
        for key, top in (
            ("screenshots", self.screenshot_dir),
            ("recordings", self.recording_dir),
        ):
            result = self._scan_root(
                top,
                budget=budget,
                mounts=mounts,
                home_dev=home_dev,
                collect="measure",
            )
            categories[key] = {"bytes": result.bytes, "complete": result.complete}
            if result.complete:
                kept_bytes += result.bytes
            else:
                warnings.append(f"{key} scan incomplete")

        # Toolchains: mise/rustup/cargo installs, summed into one category.
        # Report-only like the kept roots but excluded from kept_bytes (see
        # _TOOLCHAIN_ROOTS) so a large Rust toolchain never trips the warning.
        toolchain_bytes = 0
        toolchain_complete = True
        for rel in _TOOLCHAIN_ROOTS:
            result = self._scan_root(
                self.home.joinpath(*rel),
                budget=budget,
                mounts=mounts,
                home_dev=home_dev,
                collect="measure",
            )
            toolchain_bytes += result.bytes
            toolchain_complete = toolchain_complete and result.complete
            if not result.complete:
                warnings.append("toolchain scan incomplete")
        categories["toolchains"] = {
            "bytes": toolchain_bytes,
            "complete": toolchain_complete,
        }

        workspace = self._scan_workspace(budget, mounts)
        workspace_bytes = int(workspace.get("bytes", 0))
        kept_bytes += workspace_bytes
        if not workspace.get("complete", True):
            warnings.append("workspace scan incomplete")
        if kept_bytes > self.config.kept_warn_bytes:
            warnings.append(
                f"kept report-only data is {kept_bytes} bytes, above the "
                f"{self.config.kept_warn_bytes} byte warning threshold"
            )

        try:
            free, total = self._disk_usage()
        except OSError:
            # Unknown free space is not evidence of a full disk: keep the
            # report honest with nulls and never trigger low-space work.
            free = total = None
        over_cache = cache_bytes > self.config.cache_limit_bytes
        low_space = (
            free is not None and free < self.config.low_free_bytes
        )

        # Native store plan: preflight each store (read-only) so preview and
        # run report the same eligibility the spawner re-checks before exec.
        if include_plan:
            protected = self._protected_paths()
            # A missing process inventory fails closed: no age or native
            # candidates are produced without busy-process evidence.
            try:
                processes = self._process_table()
            except Exception as error:
                self._logger.warning("storage process scan failed: %s", error)
                processes = None
                warnings.append(
                    "process scan unavailable; cleanup candidates disabled"
                )
            busy_inodes: set[tuple[int, int]] = set()
            cwd_paths: list[str] = []
            if processes is not None:
                busy_inodes, cwd_paths = self._busy_sets(processes)
                # Preview must not advertise known in-use or protected
                # items as reclaimable; the same predicates guard deletion.
                survivors = []
                for candidate in plan["candidates"]:
                    if self._protected_overlap(candidate.path, protected):
                        plan["skipped"]["evidence"] += 1
                    elif self._path_busy(
                        candidate.path,
                        busy_inodes,
                        cwd_paths,
                        candidate.dev,
                        candidate.ino,
                    ):
                        plan["skipped"]["busy"] += 1
                    else:
                        survivors.append(candidate)
                plan["candidates"] = survivors
                plan["estimatedFreedBytes"] = sum(
                    c.allocated for c in survivors
                )
            else:
                plan["skipped"]["processes"] += len(plan["candidates"])
                plan["candidates"] = []
                plan["estimatedFreedBytes"] = 0
            stores = []
            triggers = []
            if over_cache:
                triggers.append("cache-limit")
            if low_space:
                triggers.append("low-space")
            for key, rel, kind in NATIVE_STORES:
                store_top = self.home.joinpath(*rel)
                preflight = self._preflight_store(
                    rel, mounts, protected=protected
                )
                reason = preflight.get("violation")
                if reason is None and processes is not None:
                    reason = self._store_blocked(
                        kind, preflight["inodes"], str(store_top), processes
                    )
                elif reason is None:
                    reason = "processes"
                eligible = reason is None
                store_info = {
                    "key": key,
                    "path": str(store_top),
                    "bytes": int(preflight.get("bytes", 0)),
                    "complete": bool(preflight.get("complete", True)),
                    "eligible": eligible,
                    "reason": reason,
                }
                stores.append(store_info)
                if triggers and not eligible and reason:
                    self._logger.info(
                        "storage kept cache-%s: %s", key, reason
                    )
                    plan["skipped"][f"cache-{key}-{reason}"] += 1
                if eligible and store_info["bytes"] > 0 and triggers:
                    plan["candidates"].append(
                        _Candidate(
                            parts=rel,
                            name=rel[-1],
                            parent_parts=rel[:-1],
                            kind="dir",
                            origin="store",
                            reason="+".join(triggers),
                            path=str(store_top),
                            depth=len(rel),
                            allocated=int(preflight.get("bytes", 0)),
                        )
                    )
                    plan["estimatedFreedBytes"] += int(preflight.get("bytes", 0))
            plan["stores"] = stores
            plan["candidateCount"] = len(plan["candidates"])

        categories["workspace"] = {
            "bytes": workspace_bytes,
            "complete": bool(workspace.get("complete", True)),
        }
        return {
            "categories": categories,
            "workspace": {
                "largest": workspace.get("largest", []),
                "duplicates": workspace.get("duplicates", []),
            },
            "warnings": warnings,
            "scannedAt": self._iso_now(),
            "freeBytes": free,
            "totalBytes": total,
            "plan": plan,
        }

    # ------------------------------------------------------------------
    # Walker
    # ------------------------------------------------------------------

    def _scan_root(
        self,
        top: Path,
        *,
        budget: dict[str, object],
        mounts: _MountTable | None,
        home_dev: int | None,
        age_cutoff_ns: int | None = None,
        collect: str = "measure",
        prune_paths: frozenset[str] | set[str] = frozenset(),
    ) -> _RootScan:
        result = _RootScan()
        try:
            top_st = os.lstat(top)
        except FileNotFoundError:
            return result
        except OSError:
            result.complete = False
            result.fail_reason = "stat"
            return result
        if not stat.S_ISDIR(top_st.st_mode):
            result.bytes = _allocated(top_st)
            result.entries = 1
            return result

        result.bytes = _allocated(top_st)
        result.entries = 1
        norm_top = os.path.normpath(str(top))
        # Candidate paths are built from the lexical path under home only —
        # never from resolve(), so a symlinked ancestor can never smuggle a
        # mutation target outside the approved roots.
        try:
            base_parts = tuple(top.relative_to(self.home).parts)
        except ValueError:
            base_parts = ()
        age_root = base_parts in _AGE_ROOT_PARTS
        effective_collect = "measure" if mounts is None else collect
        if mounts is None:
            result.complete = False
            result.fail_reason = "mountinfo"

        dir_meta: dict[str, _DirMeta] = {
            norm_top: _DirMeta(
                dev=top_st.st_dev,
                rel=(),
                recent=False,  # the root's own mtime reflects child churn
                contents_open=True,
            )
        }
        dir_children: set[str] = set()

        cleanup_ctx = None
        anchor_mnt: int | None = None
        if age_root:
            # The mutating allowlist is opened through the fd-verified
            # component chain: a symlinked or mounted ancestor (including
            # .cache for the temp root) fails closed before any walk, in
            # measure mode as well as age mode.
            try:
                cleanup_ctx = self._cleanup_directory(base_parts, mounts)
                cleanup_fd = cleanup_ctx.__enter__()
            except _PreflightViolation as violation:
                if violation.reason == "mount":
                    result.skipped["mount"] += 1
                    return result
                result.complete = False
                result.fail_reason = violation.reason
                return result
            anchor_mnt = self._fd_mnt_id(cleanup_fd)
            if anchor_mnt is None:
                cleanup_ctx.__exit__(None, None, None)
                cleanup_ctx = None
                result.complete = False
                result.fail_reason = "mountinfo"
                return result
            walk_top: object = "."
            walk_dir_fd: int | None = cleanup_fd
            top_str = str(top)

            def map_dir(dirpath: str, _top: str = top_str) -> str:
                return os.path.normpath(os.path.join(_top, dirpath))

        else:
            # Report-only roots keep the absolute walk: they are measured
            # but can never produce mutation candidates.
            walk_top = str(top)
            walk_dir_fd = None

            def map_dir(dirpath: str, _top: str = str(top)) -> str:
                return os.path.normpath(dirpath)

        try:
            walk = os.fwalk(
                walk_top,
                topdown=True,
                follow_symlinks=False,
                onerror=self._walk_fail,
                dir_fd=walk_dir_fd,
            )
            try:
                for dirpath, dirnames, filenames, dirfd in walk:
                    self._budget_tick(budget)
                    abs_dirpath = map_dir(dirpath)
                    meta = dir_meta.get(abs_dirpath)
                    if meta is None:
                        meta = _DirMeta(dev=-1, rel=(), recent=False, contents_open=False)
                    current_dev = meta.dev if meta.dev >= 0 else top_st.st_dev
                    if anchor_mnt is not None:
                        mnt = self._fd_mnt_id(dirfd)
                        if mnt is None or mnt != anchor_mnt:
                            # A mount appeared inside the approved root
                            # after the mount table was read, or the fd's
                            # mount id is unreadable: fail the whole root
                            # closed rather than measure or nominate
                            # anything beneath it.
                            result.complete = False
                            result.fail_reason = "mount"
                            result.skipped["mount"] += 1
                            result.candidates.clear()
                            break
                    for name in list(dirnames):
                        child_abs = os.path.normpath(os.path.join(abs_dirpath, name))
                        if child_abs in prune_paths:
                            dirnames.remove(name)
                            continue
                        try:
                            st = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
                        except OSError:
                            result.skipped["stat-error"] += 1
                            dirnames.remove(name)
                            continue
                        self._budget_tick(budget)
                        kind = _kind_of(st.st_mode)
                        if (
                            kind == "dir"
                            and mounts is not None
                            and mounts.is_mountpoint(child_abs, st.st_dev, current_dev)
                        ):
                            # Prune before accounting so a mounted directory's
                            # own inode is never double counted by the root
                            # that also scans it separately (host-project).
                            dirnames.remove(name)
                            result.skipped["mount"] += 1
                            continue
                        result.entries += 1
                        result.bytes += _allocated(st)
                        if kind == "symlink" or kind != "dir":
                            dirnames.remove(name)
                            self._entry_leaf(
                                result, meta, name, st, kind, base_parts,
                                age_cutoff_ns, effective_collect,
                                dir_children,
                            )
                            continue
                        rel = meta.rel + (name,)
                        child_recent = (
                            age_cutoff_ns is not None
                            and _dir_last_use_ns(st) >= age_cutoff_ns
                        )
                        dir_meta[child_abs] = _DirMeta(
                            dev=st.st_dev,
                            rel=rel,
                            recent=child_recent,
                            # A recent directory closes its whole subtree:
                            # its contents are measured but never candidates.
                            contents_open=(
                                meta.contents_open
                                and not meta.recent
                                and not child_recent
                            ),
                        )
                        dir_children.add(name)
                        if effective_collect == "children":
                            result.children.setdefault(name, 0)
                        self._entry_dir(
                            result, meta, name, st, rel, base_parts,
                            age_cutoff_ns, effective_collect, dir_children,
                        )
                    for name in filenames:
                        child_abs = os.path.normpath(os.path.join(abs_dirpath, name))
                        if child_abs in prune_paths:
                            continue
                        try:
                            st = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
                        except OSError:
                            result.skipped["stat-error"] += 1
                            continue
                        self._budget_tick(budget)
                        result.entries += 1
                        result.bytes += _allocated(st)
                        kind = _kind_of(st.st_mode)
                        mounted = (
                            mounts is not None
                            and kind != "symlink"
                            and mounts.is_mountpoint(child_abs, st.st_dev, current_dev)
                        )
                        self._entry_leaf(
                            result, meta, name, st, kind, base_parts,
                            age_cutoff_ns, effective_collect,
                            dir_children, mounted=mounted,
                        )
            finally:
                walk.close()
        except _BudgetExceeded:
            result.complete = False
            result.fail_reason = "budget"
            result.candidates = []
        except _WalkFailed:
            result.complete = False
            result.fail_reason = "error"
            result.candidates = []
        except OSError:
            result.complete = False
            result.fail_reason = "error"
            result.candidates = []
        finally:
            if cleanup_ctx is not None:
                cleanup_ctx.__exit__(None, None, None)
        return result

    def _budget_tick(self, budget: dict[str, object]) -> None:
        entries = int(budget.get("entries", 0)) + 1
        budget["entries"] = entries
        if entries > self.max_scan_entries:
            raise _BudgetExceeded()
        checked = int(budget.get("checked", 0)) + 1
        budget["checked"] = checked
        if (
            checked % BUDGET_CHECK_EVERY == 0
            and time.monotonic() > float(budget["deadline"])
        ):
            raise _BudgetExceeded()

    def _child_bucket(
        self,
        result: _RootScan,
        rel: tuple[str, ...],
        dir_children: set[str],
        allocated: int,
    ) -> None:
        if rel and rel[0] in dir_children:
            result.children[rel[0]] = result.children.get(rel[0], 0) + allocated

    def _entry_leaf(
        self,
        result: _RootScan,
        meta: _DirMeta,
        name: str,
        st: os.stat_result,
        kind: str,
        base_parts: tuple[str, ...],
        age_cutoff_ns: int | None,
        collect: str,
        dir_children: set[str],
        mounted: bool = False,
    ) -> None:
        allocated = _allocated(st)
        entry_rel = meta.rel + (name,)
        self._child_bucket(result, entry_rel, dir_children, allocated)
        if collect != "age" or age_cutoff_ns is None:
            return
        if mounted or not meta.contents_open:
            if mounted:
                result.skipped["mount"] += 1
            return
        if kind not in {"file", "symlink"}:
            result.skipped["special"] += 1
            return
        if kind == "file" and int(st.st_nlink) > 1:
            # A hardlinked file may be referenced outside the cleanup roots;
            # deleting one link would not free its blocks anyway.
            result.skipped["hardlink"] += 1
            return
        if _file_last_use_ns(st) >= age_cutoff_ns:
            result.skipped["recent"] += 1
            return
        parts = base_parts + entry_rel
        result.candidates.append(
            _Candidate(
                parts=parts,
                name=name,
                parent_parts=base_parts + meta.rel,
                kind=kind,
                origin="age",
                reason="",
                path=str(self.home.joinpath(*parts)),
                depth=len(parts),
                dev=st.st_dev,
                ino=st.st_ino,
                allocated=allocated,
                mtime_ns=int(st.st_mtime_ns),
                ctime_ns=int(st.st_ctime_ns),
                atime_ns=int(st.st_atime_ns),
                mode=st.st_mode,
            )
        )

    def _entry_dir(
        self,
        result: _RootScan,
        parent_meta: _DirMeta,
        name: str,
        st: os.stat_result,
        rel: tuple[str, ...],
        base_parts: tuple[str, ...],
        age_cutoff_ns: int | None,
        collect: str,
        dir_children: set[str],
    ) -> None:
        allocated = _allocated(st)
        self._child_bucket(result, rel, dir_children, allocated)
        if collect != "age" or age_cutoff_ns is None:
            return
        contents_open = parent_meta.contents_open and not parent_meta.recent
        if not contents_open:
            return
        if _dir_last_use_ns(st) >= age_cutoff_ns:
            result.skipped["recent"] += 1
            return
        parts = base_parts + rel
        result.candidates.append(
            _Candidate(
                parts=parts,
                name=name,
                parent_parts=base_parts + parent_meta.rel,
                kind="dir",
                origin="age",
                reason="",
                path=str(self.home.joinpath(*parts)),
                depth=len(parts),
                dev=st.st_dev,
                ino=st.st_ino,
                allocated=allocated,
                mtime_ns=int(st.st_mtime_ns),
                ctime_ns=int(st.st_ctime_ns),
                atime_ns=int(st.st_atime_ns),
                mode=st.st_mode,
            )
        )

    # ------------------------------------------------------------------
    # Workspace report (largest folders + likely duplicates)
    # ------------------------------------------------------------------

    def _scan_workspace(self, budget, mounts) -> dict[str, object]:
        workspace = self.home / "workspace"
        host_project = workspace / "host-project"
        roots = [workspace]
        roots_bytes = 0
        complete = True
        largest: list[dict[str, object]] = []
        pool: list[tuple[str, str, str | None]] = []
        try:
            ws_st = os.lstat(workspace)
        except OSError:
            ws_st = None
        if ws_st is not None and stat.S_ISDIR(ws_st.st_mode):
            host_is_mount = False
            try:
                hp_st = os.lstat(host_project)
                host_is_mount = stat.S_ISDIR(hp_st.st_mode) and (
                    mounts is not None
                    and (
                        os.path.normpath(str(host_project)) in mounts.paths
                        or hp_st.st_dev != ws_st.st_dev
                    )
                )
            except OSError:
                host_is_mount = False
            if host_is_mount:
                roots.append(host_project)
            for root in roots:
                scan = self._scan_root(
                    root,
                    budget=budget,
                    mounts=mounts,
                    home_dev=self._home_dev(),
                    collect="children",
                )
                roots_bytes += scan.bytes
                complete = complete and scan.complete
                for name, size in scan.children.items():
                    largest.append({"path": str(root / name), "bytes": size})
                pool.extend(self._project_entries(root, mounts, ws_st))
        largest.sort(key=lambda item: int(item["bytes"]), reverse=True)
        return {
            "bytes": roots_bytes,
            "complete": complete,
            "largest": largest[:5],
            "duplicates": [
                group[:_MAX_DUPLICATE_PATHS]
                for group in self._duplicate_groups(pool)[
                    :_MAX_DUPLICATE_GROUPS
                ]
            ],
        }

    def _project_entries(
        self, root: Path, mounts, parent_st
    ) -> list[tuple[str, str, str | None]]:
        entries: list[tuple[str, str, str | None]] = []
        try:
            with os.scandir(root) as iterator:
                children = list(itertools.islice(iterator, _MAX_PROJECT_DIRS))
        except OSError:
            return entries
        for entry in children:
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
                if entry.name.startswith("."):
                    continue
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            child_path = os.path.normpath(entry.path)
            if mounts is not None and (
                child_path in mounts.paths or st.st_dev != parent_st.st_dev
            ):
                # Mounted projects (e.g. host-project) are a separate
                # inspection boundary, never workspace duplicates.
                continue
            name_key = self._normalize_project_name(entry.name)
            origin = self._git_origin(entry.path)
            entries.append((entry.path, name_key, origin))
        return entries

    @staticmethod
    def _normalize_project_name(name: str) -> str:
        return _DUP_SUFFIX.sub("", name.casefold())

    @staticmethod
    def _git_origin(project: str) -> str | None:
        config = Path(project) / ".git" / "config"
        try:
            st = os.lstat(config)
        except OSError:
            return None
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_GIT_CONFIG_BYTES:
            return None
        parser = configparser.ConfigParser(interpolation=None, strict=False)
        try:
            with open(config, "r", encoding="utf-8", errors="replace") as handle:
                parser.read_file(handle)
        except (OSError, configparser.Error):
            return None
        for section in parser.sections():
            if section.lower() != 'remote "origin"':
                continue
            url = parser.get(section, "url", fallback=None)
            if url:
                return _normalize_origin(str(url).strip())
        return None

    @staticmethod
    def _duplicate_groups(
        pool: list[tuple[str, str, str | None]],
    ) -> list[list[str]]:
        """Group project dirs sharing a normalized name or git origin."""
        parent = list(range(len(pool)))

        def find(i: int) -> int:
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        def union(i: int, j: int) -> None:
            ri, rj = find(i), find(j)
            if ri != rj:
                parent[rj] = ri

        by_name: dict[str, int] = {}
        by_origin: dict[str, int] = {}
        for i, (_path, name_key, origin) in enumerate(pool):
            if name_key:
                if name_key in by_name:
                    union(i, by_name[name_key])
                else:
                    by_name[name_key] = i
            if origin:
                if origin in by_origin:
                    union(i, by_origin[origin])
                else:
                    by_origin[origin] = i
        groups: dict[int, list[str]] = defaultdict(list)
        for i, (path, _name, _origin) in enumerate(pool):
            groups[find(i)].append(path)
        result = [sorted(members) for members in groups.values() if len(members) >= 2]
        result.sort(key=lambda members: members[0])
        return result

    # ------------------------------------------------------------------
    # Apply plan: age deletions + native eviction
    # ------------------------------------------------------------------

    def _apply_plan(self, report: dict[str, object]) -> dict[str, object]:
        plan = report.get("plan") or {}
        all_candidates = [
            c for c in plan.get("candidates", []) if isinstance(c, _Candidate)
        ]
        age_candidates = [c for c in all_candidates if c.origin == "age"]
        store_candidates = [c for c in all_candidates if c.origin == "store"]
        skipped: dict[str, int] = defaultdict(int, plan.get("skipped", {}))
        freed = 0
        freed_by_root: dict[str, int] = defaultdict(int)
        evictions: list[dict[str, object]] = []

        # One mount table for the whole apply pass: path components are
        # verified against it while fdinfo catches mounts introduced later.
        mounts = self._mount_table()
        if mounts is None:
            self._logger.warning(
                "storage apply aborted: mount metadata unavailable"
            )
            return {
                "freedBytes": 0,
                "estimatedFreedBytes": int(plan.get("estimatedFreedBytes", 0)),
                "skipped": dict(skipped),
                "evictions": [],
                "candidateCount": len(all_candidates),
                "candidates": [
                    c.as_dict() for c in all_candidates[:MAX_CANDIDATES]
                ],
                "warnings": list(report.get("warnings", []))
                + ["mount metadata unavailable; cleanup aborted"],
                "message": "cleanup aborted: mount metadata unavailable",
            }

        # A missing process inventory fails closed: without busy evidence no
        # age file or native store is touched.
        try:
            processes = self._process_table()
        except Exception as error:
            self._logger.warning("storage process scan failed: %s", error)
            processes = None
        busy_inodes: set[tuple[int, int]] = set()
        cwd_paths: list[str] = []
        if processes is not None:
            busy_inodes, cwd_paths = self._busy_sets(processes)
        else:
            skipped["processes"] += len(age_candidates)

        # Protected report-only locations are re-resolved once for the whole
        # apply pass; each delete re-checks against this snapshot.
        protected = self._protected_paths()

        # Deepest first so children are removed before parent rmdir attempts.
        for candidate in sorted(age_candidates, key=lambda c: c.depth, reverse=True):
            if processes is None:
                continue
            removed, reason = self._delete_candidate(
                candidate, busy_inodes, cwd_paths, mounts, protected=protected
            )
            if removed is None:
                skipped[reason] += 1
            else:
                freed += removed
                root_key = self._candidate_root(candidate)
                if root_key:
                    freed_by_root[root_key] += removed
                self._logger.info(
                    "storage removed %s (%d bytes)", candidate.path, removed
                )

        # Reflect age deletions in reported categories without a re-walk.
        categories = report.get("categories")
        if isinstance(categories, dict):
            for key, amount in freed_by_root.items():
                entry = categories.get(key)
                if isinstance(entry, dict):
                    entry["bytes"] = max(
                        0, int(entry.get("bytes", 0)) - amount
                    )

        # Native eviction when over budget or low on space.
        stores = {
            str(s.get("key")): s
            for s in plan.get("stores", [])
            if isinstance(s, dict)
        }
        cache_entry = categories.get("cache") if isinstance(categories, dict) else None
        cache_bytes = (
            int(cache_entry.get("bytes", 0))
            if isinstance(cache_entry, dict)
            else 0
        )
        try:
            free_now, _ = self._disk_usage()
        except OSError:
            # Unknown free space must not trigger or extend evictions.
            free_now = None
        eviction_freed = 0
        attempted: set[str] = set()
        while (
            cache_bytes > self.config.cache_limit_bytes
            or (
                free_now is not None
                and free_now < self.config.low_free_bytes
            )
        ):
            eligible = [
                s
                for s in stores.values()
                if s.get("eligible")
                and s.get("key") not in attempted
                and int(s.get("bytes", 0)) > 0
            ]
            if not eligible:
                self._logger.info(
                    "storage eviction exhausted: no eligible cache stores remain"
                )
                break
            store = max(eligible, key=lambda s: int(s.get("bytes", 0)))
            attempted.add(str(store.get("key")))
            eviction = self._evict_store(store)
            evictions.append(eviction)
            if eviction.get("status") == "evicted":
                amount = int(eviction.get("freedBytes", 0))
                freed += amount
                eviction_freed += amount
                cache_bytes = max(0, cache_bytes - amount)
            else:
                reason = str(eviction.get("reason") or "tool-failure")
                skipped[f"cache-{store.get('key')}-{reason}"] += 1
            try:
                free_now, _ = self._disk_usage()
            except OSError:
                free_now = None

        if isinstance(cache_entry, dict) and eviction_freed:
            cache_entry["bytes"] = max(
                0, int(cache_entry.get("bytes", 0)) - eviction_freed
            )

        warnings = list(report.get("warnings", []))
        if (
            cache_bytes > self.config.cache_limit_bytes
            or (
                free_now is not None
                and free_now < self.config.low_free_bytes
            )
        ) and attempted:
            warnings.append(
                "eligible cache stores could not meet the storage budget"
            )

        count = len(age_candidates) + len(store_candidates)
        return {
            "freedBytes": freed,
            "estimatedFreedBytes": int(plan.get("estimatedFreedBytes", 0)),
            "skipped": dict(skipped),
            "evictions": evictions,
            "candidateCount": count,
            "candidates": [
                c.as_dict() for c in all_candidates[:MAX_CANDIDATES]
            ],
            "warnings": warnings,
            "message": (
                f"cleanup finished: {count} candidates, "
                f"{freed} bytes reclaimed"
            ),
        }

    @staticmethod
    def _candidate_root(candidate: _Candidate) -> str | None:
        parts = candidate.parts
        if parts and parts[0] == "scratch":
            return "scratch"
        if len(parts) >= 2 and parts[0] == ".cache" and parts[1] == "tmp":
            return "temp"
        return None

    # ------------------------------------------------------------------
    # fd-relative cleanup directory access
    # ------------------------------------------------------------------

    @contextlib.contextmanager
    def _cleanup_directory(self, parts, mounts):
        """Open an approved cleanup path component-by-component.

        Every component is opened relative to its parent with
        O_RDONLY|O_DIRECTORY|O_NOFOLLOW; each fd's mount id must match the
        home volume's anchor (catches mounts introduced after the mountinfo
        snapshot, including same-device binds) and the pinned path must
        resolve to the expected lexical location. Yields the dir_fd for the
        final directory. Any doubt raises _PreflightViolation.
        """
        if mounts is None:
            raise _PreflightViolation("mountinfo")
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        fd = os.open(self.home, flags)
        try:
            anchor = self._fd_mnt_id(fd)
            if anchor is None:
                raise _PreflightViolation("mountinfo")
            expected = self.home
            for part in parts:
                if part in {"", ".", ".."} or "/" in part:
                    raise _PreflightViolation("outside-root")
                expected = expected / part
                if str(expected) in mounts.paths:
                    raise _PreflightViolation("mount")
                try:
                    child = os.open(part, flags, dir_fd=fd)
                except OSError as error:
                    if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                        raise _PreflightViolation("changed") from error
                    raise _PreflightViolation("error") from error
                os.close(fd)
                fd = child
                if self._fd_mnt_id(fd) != anchor:
                    raise _PreflightViolation("mount")
            resolved = self._fd_path(fd)
            if resolved is None or os.path.normpath(resolved) != os.path.normpath(
                str(expected)
            ):
                raise _PreflightViolation("changed")
            yield fd
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    @staticmethod
    def _path_busy(
        path_str: str,
        busy_inodes: set[tuple[int, int]],
        cwd_paths: list[str],
        dev: int = 0,
        ino: int = 0,
    ) -> bool:
        """True when a process holds the inode or works at/inside the path.

        The cwd check is bidirectional: a candidate inside an active cwd and
        a candidate directory that contains an active cwd are both busy.
        """
        if (dev, ino) in busy_inodes:
            return True
        for cwd in cwd_paths:
            if (
                path_str == cwd
                or path_str.startswith(cwd + os.sep)
                or cwd.startswith(path_str + os.sep)
            ):
                return True
        return False

    def _protected_paths(self) -> frozenset[str] | None:
        """Current protected locations in both lexical and resolved form.

        Re-evaluated on each plan/apply so an alias retargeted after
        startup is still covered. ``None`` means resolution failed and
        every overlap check must fail closed.
        """
        try:
            return frozenset(
                location
                for root in self._report_only_paths
                for location in (
                    os.path.abspath(root),
                    str(root.resolve()),
                )
            )
        except (OSError, RuntimeError):
            return None

    @staticmethod
    def _protected_overlap(
        candidate: str, protected: frozenset[str] | None
    ) -> bool:
        """True when the candidate contains or sits inside a protected path."""
        if protected is None:
            return True
        candidate = os.path.abspath(candidate)
        return any(
            os.path.commonpath((candidate, root)) in (candidate, root)
            for root in protected
        )

    @staticmethod
    def _walk_fail(error: OSError) -> None:
        raise _WalkFailed(str(error))

    # ------------------------------------------------------------------
    # Deletion with fd-relative revalidation
    # ------------------------------------------------------------------

    def _delete_candidate(
        self,
        candidate: _Candidate,
        busy_inodes: set[tuple[int, int]],
        cwd_paths: list[str],
        mounts,
        *,
        protected: frozenset[str] | None,
    ) -> tuple[int | None, str | None]:
        """Delete one candidate.

        Returns ``(allocated_bytes, None)`` on success or ``(None, reason)``
        when skipped. The candidate must belong to an exact age root, have
        consistent parts, sit strictly below that root, and not overlap
        configured evidence dirs — all checked before any fd is opened. The
        parent is then reopened through ``_cleanup_directory`` with the
        apply-time mount table; each fd's mount id must match the home
        anchor, the pinned path must resolve as expected, and the leaf is
        re-stat'ed for inode/type/device/timestamps (plus hardlink count
        for files, mtime/ctime for dirs) before unlink/rmdir. Directory
        atime is not compared: scanning reads directories.
        """
        path_str = candidate.path
        root = self._candidate_root(candidate)
        if root is None:
            return None, "root"
        if candidate.parts != candidate.parent_parts + (candidate.name,):
            return None, "changed"
        root_rel = _AGE_ROOT_REL[root]
        if (
            candidate.parts[: len(root_rel)] != root_rel
            or len(candidate.parts) <= len(root_rel)
        ):
            return None, "root"
        if self._protected_overlap(path_str, protected):
            return None, "evidence"
        if self._path_busy(
            path_str, busy_inodes, cwd_paths, candidate.dev, candidate.ino
        ):
            return None, "busy"
        try:
            with self._cleanup_directory(candidate.parent_parts, mounts) as fd:
                try:
                    st = os.stat(candidate.name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    return None, "changed"
                except OSError:
                    return None, "error"
                if st.st_ino != candidate.ino or st.st_dev != candidate.dev:
                    return None, "changed"
                if _kind_of(st.st_mode) != candidate.kind:
                    return None, "changed"
                if candidate.kind == "file" and int(st.st_nlink) > 1:
                    self._logger.info(
                        "storage kept %s: hardlinked file", path_str
                    )
                    return None, "hardlink"
                if candidate.kind == "dir":
                    if (
                        int(st.st_mtime_ns) != candidate.mtime_ns
                        or int(st.st_ctime_ns) != candidate.ctime_ns
                    ):
                        return None, "changed"
                    os.rmdir(candidate.name, dir_fd=fd)
                else:
                    if (
                        int(st.st_mtime_ns) != candidate.mtime_ns
                        or int(st.st_ctime_ns) != candidate.ctime_ns
                        or int(st.st_atime_ns) != candidate.atime_ns
                    ):
                        return None, "changed"
                    os.unlink(candidate.name, dir_fd=fd)
                return _allocated(st), None
        except _PreflightViolation as violation:
            return None, violation.reason
        except FileNotFoundError:
            return None, "changed"
        except OSError as error:
            if error.errno in (errno.ENOTEMPTY, errno.EEXIST):
                return None, "not-empty"
            if error.errno in (errno.ELOOP, errno.ENOTDIR):
                return None, "changed"
            return None, "error"

    @staticmethod
    def _fd_mnt_id(fd: int) -> int | None:
        try:
            with open(f"/proc/self/fdinfo/{fd}", "r", encoding="utf-8") as handle:
                for line in handle:
                    if line.startswith("mnt_id:"):
                        return int(line.split(":", 1)[1].strip())
        except (OSError, ValueError):
            return None
        return None

    @staticmethod
    def _fd_path(fd: int) -> str | None:
        try:
            return os.readlink(f"/proc/self/fd/{fd}")
        except OSError:
            return None

    # ------------------------------------------------------------------
    # Native cache eviction
    # ------------------------------------------------------------------

    def _preflight_store(
        self,
        rel: tuple[str, ...],
        mounts: _MountTable | None,
        *,
        protected: frozenset[str] | None,
    ) -> dict[str, object]:
        """Read-only full-store check through the fd-verified chain.

        The store is opened with ``_cleanup_directory`` so a symlinked or
        mounted ancestor (including ``.cache`` itself) fails closed before
        any walk. A store whose root overlaps a protected report-only
        location in either direction is wholly ineligible. Returns measured
        ``bytes``, ``complete``, a ``violation`` reason (``None`` when the
        walk was clean), and the collected file ``inodes`` the caller
        checks against its process snapshot. Any doubt fails the store;
        there is no destructive fallback.
        """
        out: dict[str, object] = {
            "bytes": 0,
            "complete": True,
            "violation": None,
            "inodes": set(),
        }
        if self._protected_overlap(str(self.home.joinpath(*rel)), protected):
            out["violation"] = "evidence"
            return out
        try:
            with self._cleanup_directory(rel, mounts) as fd:
                top_st = os.fstat(fd)
                if not stat.S_ISDIR(top_st.st_mode):
                    out["violation"] = "not-a-directory"
                    return out
                out["inodes"].add((top_st.st_dev, top_st.st_ino))
                out["bytes"] = _allocated(top_st)
                cutoff = self._now_ns() - int(
                    self.config.recent_seconds * 1_000_000_000
                )
                if _dir_last_use_ns(top_st) >= cutoff:
                    out["violation"] = "recent"
                    out["complete"] = False
                    return out
                self._preflight_walk(fd, rel, mounts, out)
                # The pinned root must still be the same directory at the
                # same path after the walk.
                try:
                    rest = os.fstat(fd)
                    path_now = self._fd_path(fd)
                except OSError:
                    rest = None
                    path_now = None
                expected = os.path.normpath(str(self.home.joinpath(*rel)))
                if (
                    rest is None
                    or rest.st_dev != top_st.st_dev
                    or rest.st_ino != top_st.st_ino
                    or path_now is None
                    or os.path.normpath(path_now) != expected
                ):
                    if out["violation"] is None:
                        out["violation"] = "changed"
                    out["complete"] = False
                elif out["violation"] is not None:
                    out["complete"] = False
                return out
        except _PreflightViolation as violation:
            out["violation"] = violation.reason
            out["complete"] = False
            return out
        except OSError:
            out["violation"] = "error"
            out["complete"] = False
            return out

    def _store_blocked(
        self,
        kind: str,
        inodes: set[tuple[int, int]],
        store_path: str,
        processes: list[dict[str, object]],
    ) -> str | None:
        """Process-side store guard shared by plan and pre-spawn checks."""
        busy_inodes, cwd_paths = self._busy_sets(processes)
        if inodes & busy_inodes:
            return "busy"
        for cwd in cwd_paths:
            if cwd == store_path or cwd.startswith(store_path + os.sep):
                return "busy"
        if self._tool_running(kind, processes):
            return "tool-busy"
        return None

    def _preflight_walk(
        self,
        fd: int,
        rel: tuple[str, ...],
        mounts: _MountTable | None,
        out: dict[str, object],
    ) -> None:
        """Strict fd-relative store walk; any violation fails the store."""
        cutoff = self._now_ns() - int(self.config.recent_seconds * 1_000_000_000)
        budget = {"entries": 0, "checked": 0,
                  "deadline": time.monotonic() + self.max_scan_seconds}
        anchor_mnt = self._fd_mnt_id(fd)
        top_str = str(self.home.joinpath(*rel))
        try:
            walk = os.fwalk(
                ".",
                topdown=True,
                follow_symlinks=False,
                onerror=self._walk_fail,
                dir_fd=fd,
            )
            try:
                for dirpath, dirnames, filenames, dirfd in walk:
                    abs_dirpath = os.path.normpath(os.path.join(top_str, dirpath))
                    mnt = self._fd_mnt_id(dirfd)
                    if mnt is None:
                        raise _PreflightViolation("mountinfo")
                    if anchor_mnt is not None and mnt != anchor_mnt:
                        raise _PreflightViolation("mount")
                    try:
                        parent_dev = os.fstat(dirfd).st_dev
                    except OSError:
                        raise _PreflightViolation("error")
                    for name in list(dirnames):
                        child_abs = os.path.normpath(
                            os.path.join(abs_dirpath, name)
                        )
                        try:
                            st = os.stat(
                                name, dir_fd=dirfd, follow_symlinks=False
                            )
                        except OSError:
                            raise _PreflightViolation("error")
                        self._budget_tick(budget)
                        kind = _kind_of(st.st_mode)
                        out["inodes"].add((st.st_dev, st.st_ino))
                        out["bytes"] = int(out["bytes"]) + _allocated(st)
                        if kind == "symlink":
                            raise _PreflightViolation("symlink")
                        if kind != "dir":
                            raise _PreflightViolation("special")
                        if mounts is not None and mounts.is_mountpoint(
                            child_abs, st.st_dev, parent_dev
                        ):
                            raise _PreflightViolation("mount")
                        if _dir_last_use_ns(st) >= cutoff:
                            raise _PreflightViolation("recent")
                    for name in filenames:
                        child_abs = os.path.normpath(
                            os.path.join(abs_dirpath, name)
                        )
                        try:
                            st = os.stat(
                                name, dir_fd=dirfd, follow_symlinks=False
                            )
                        except OSError:
                            raise _PreflightViolation("error")
                        self._budget_tick(budget)
                        kind = _kind_of(st.st_mode)
                        out["inodes"].add((st.st_dev, st.st_ino))
                        out["bytes"] = int(out["bytes"]) + _allocated(st)
                        if kind == "symlink":
                            raise _PreflightViolation("symlink")
                        if kind == "dir":
                            raise _PreflightViolation("special")
                        if kind != "file":
                            raise _PreflightViolation("special")
                        if int(st.st_nlink) > 1:
                            raise _PreflightViolation("hardlink")
                        if _file_last_use_ns(st) >= cutoff:
                            raise _PreflightViolation("recent")
                        if mounts is not None and mounts.is_mountpoint(
                            child_abs, st.st_dev, parent_dev
                        ):
                            raise _PreflightViolation("mount")
            finally:
                walk.close()
        except _PreflightViolation as violation:
            out["violation"] = violation.reason
        except _BudgetExceeded:
            out["violation"] = "incomplete"
        except OSError:
            out["violation"] = "error"

    def _tool_running(self, kind: str, processes: list[dict[str, object]]) -> bool:
        for proc in processes:
            argv = proc.get("cmdline") or []
            if not argv:
                continue
            first = str(argv[0]).split()
            base = os.path.basename(first[0]).lower() if first else ""
            args = [str(a).lower() for a in argv[1:]]
            if kind == "npm":
                if base in {"npm", "npx", "npm-cli.js"}:
                    return True
                if base in {"node", "nodejs"} and any("npm" in a for a in args):
                    return True
            elif kind == "pip":
                if base.startswith("pip"):
                    return True
                if base.startswith("python") and any(
                    a == "-m"
                    and i + 1 < len(args)
                    and args[i + 1].startswith("pip")
                    for i, a in enumerate(args)
                ):
                    return True
            elif kind in {"go-cache", "go-mod"}:
                if base == "go":
                    return True
        return False

    def _native_command(self, key: str, path: Path):
        kind = _STORE_KIND[key]
        if kind == "npm":
            argv = [
                "npm",
                "cache",
                "clean",
                "--force",
                "--cache",
                str(path),
                "--userconfig=/dev/null",
                "--globalconfig=/etc/virdes/cleanup-npmrc",
                "--logs-max=0",
                "--no-update-notifier",
            ]
            env_extra: dict[str, str] = {}
        elif kind == "pip":
            argv = [
                sys.executable,
                "-m",
                "pip",
                "--isolated",
                "--disable-pip-version-check",
                "cache",
                "purge",
                "--cache-dir",
                str(path),
            ]
            env_extra = {}
        elif kind == "go-cache":
            argv = ["go", "clean", "-cache"]
            env_extra = {"GOCACHE": str(path)}
        else:  # go-mod
            argv = ["go", "clean", "-modcache"]
            env_extra = {"GOMODCACHE": str(path)}
        env = {"HOME": str(self.home), **CLEAN_ENV_BASE, **env_extra}
        return argv, env

    def _evict_store(self, store: dict[str, object]) -> dict[str, object]:
        key = str(store.get("key"))
        record: dict[str, object] = {
            "key": key,
            "path": "",
            "status": "skipped",
            "freedBytes": 0,
            "reason": None,
        }
        # Only the fixed native store keys may ever reach the spawner.
        if key not in _STORE_REL:
            record["reason"] = "unknown-key"
            return record
        kind = _STORE_KIND[key]
        rel = _STORE_REL[key]
        top = self.home.joinpath(*rel)
        record["path"] = str(top)
        # Fresh mount and protection snapshots for every eviction: the
        # fd-verified strict walk runs first, then a fresh process sample
        # is checked against the inodes it collected, then the shared
        # busy/tool predicates, and protection is re-checked immediately
        # before spawn. A failed process sample fails closed.
        mounts = self._mount_table()
        protected = self._protected_paths()
        preflight = self._preflight_store(rel, mounts, protected=protected)
        reason = preflight.get("violation")
        if reason is None:
            try:
                processes = self._process_table()
            except Exception as error:
                self._logger.warning("storage process scan failed: %s", error)
                processes = None
            if processes is None:
                reason = "processes"
            else:
                reason = self._store_blocked(
                    kind, preflight["inodes"], str(top), processes
                )
        if reason is not None:
            record["reason"] = str(reason)
            record["bytes"] = int(preflight.get("bytes", 0))
            return record
        before = int(preflight.get("bytes", store.get("bytes", 0)))
        # Last protection check right before the tool is spawned: an alias
        # retargeted during the walk must still keep the store.
        if self._protected_overlap(
            str(top), self._protected_paths()
        ):
            record["reason"] = "evidence"
            record["bytes"] = before
            return record
        argv, env = self._native_command(key, top)
        try:
            completed = self._runner(
                argv, env=env, cwd="/", timeout=NATIVE_TIMEOUT_SECONDS
            )
        except FileNotFoundError:
            record["reason"] = "tool-missing"
            record["bytes"] = before
            return record
        except subprocess.TimeoutExpired:
            record["reason"] = "tool-timeout"
            record["bytes"] = before
            return record
        except OSError as error:
            record["reason"] = f"tool-error:{error.__class__.__name__}"
            record["bytes"] = before
            return record
        returncode = getattr(completed, "returncode", 1)
        if returncode != 0:
            stderr = getattr(completed, "stderr", b"") or b""
            if isinstance(stderr, bytes):
                stderr = stderr.decode("utf-8", "replace")
            tail = " ".join(str(stderr).split())[-400:]
            self._logger.warning(
                "storage eviction %s failed rc=%s: %s", key, returncode, tail
            )
            record["reason"] = "tool-failure"
            record["toolError"] = tail or f"exit {returncode}"
            record["bytes"] = before
            return record
        after = self._measure_store(top)
        freed = max(0, before - after) if after is not None else 0
        record["status"] = "evicted"
        record["freedBytes"] = freed
        record["bytes"] = before
        record["afterBytes"] = after
        record["reason"] = None
        self._logger.info(
            "storage evicted %s: %d -> %s bytes (%d freed)",
            key,
            before,
            after if after is not None else "unknown",
            freed,
        )
        return record

    def _measure_store(self, top: Path) -> int | None:
        try:
            result = self._scan_root(
                top,
                budget={
                    "entries": 0,
                    "deadline": time.monotonic() + self.max_scan_seconds,
                },
                mounts=self._mount_table(),
                home_dev=self._home_dev(),
                collect="measure",
            )
            return result.bytes if result.complete else None
        except Exception:
            return None

    # ------------------------------------------------------------------
    # Process / busy detection
    # ------------------------------------------------------------------

    def _read_processes(self) -> list[dict[str, object]]:
        """Same-uid processes with cwd, open-fd, and mapped-file inodes."""
        uid = os.getuid()
        procs: list[dict[str, object]] = []
        try:
            entries = os.listdir("/proc")
        except OSError as error:
            # Top-level enumeration failure fails closed; individual
            # processes exiting mid-scan are still tolerated below.
            raise RuntimeError(f"process enumeration failed: {error}") from error
        for name in entries:
            if not name.isdigit():
                continue
            pid = int(name)
            try:
                status = Path(f"/proc/{pid}/status").read_text(
                    encoding="utf-8", errors="replace"
                )
            except OSError:
                continue
            real_uid = None
            for line in status.splitlines():
                if line.startswith("Uid:"):
                    fields = line.split()
                    if len(fields) >= 2:
                        try:
                            real_uid = int(fields[1])
                        except ValueError:
                            real_uid = None
                    break
            if real_uid != uid:
                continue
            try:
                raw_cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
                cmdline = [
                    part.decode("utf-8", "replace")
                    for part in raw_cmdline.split(b"\x00")
                    if part
                ]
            except OSError:
                cmdline = []
            try:
                cwd = os.readlink(f"/proc/{pid}/cwd")
            except OSError:
                cwd = None
            fds = self._proc_fd_inodes(pid)
            maps = self._proc_map_inodes(pid)
            if cwd is not None:
                try:
                    st = os.stat(cwd)
                    fds.append((st.st_dev, st.st_ino))
                except OSError:
                    pass
            procs.append(
                {
                    "pid": pid,
                    "uid": uid,
                    "cmdline": cmdline,
                    "cwd": cwd,
                    "fds": fds,
                    "maps": maps,
                }
            )
        return procs

    @staticmethod
    def _proc_fd_inodes(pid: int) -> list[tuple[int, int]]:
        inodes: list[tuple[int, int]] = []
        try:
            fds = os.listdir(f"/proc/{pid}/fd")
        except OSError:
            return inodes
        for fd_name in fds[:4096]:
            try:
                st = os.stat(f"/proc/{pid}/fd/{fd_name}")
            except OSError:
                continue
            inodes.append((st.st_dev, st.st_ino))
        return inodes

    @staticmethod
    def _proc_map_inodes(pid: int) -> list[tuple[int, int]]:
        inodes: list[tuple[int, int]] = []
        try:
            with open(
                f"/proc/{pid}/maps", "r", encoding="utf-8", errors="replace"
            ) as handle:
                lines = handle.readlines(20_000_000)
        except OSError:
            return inodes
        for line in lines[:20000]:
            # maps lines carry "dev inode" directly; map_files is not
            # readable for a typical user, so parse the text fields.
            fields = line.split(maxsplit=5)
            if len(fields) < 5:
                continue
            try:
                major, minor = fields[3].split(":")
                inode = int(fields[4])
            except (ValueError, IndexError):
                continue
            if not inode:
                continue
            try:
                dev = os.makedev(int(major, 16), int(minor, 16))
            except (ValueError, OverflowError):
                continue
            inodes.append((dev, inode))
        return inodes

    @staticmethod
    def _busy_sets(
        processes: list[dict[str, object]],
    ) -> tuple[set[tuple[int, int]], list[str]]:
        inodes: set[tuple[int, int]] = set()
        cwds: list[str] = []
        for proc in processes:
            for key in ("fds", "maps"):
                for item in proc.get(key) or []:
                    try:
                        inodes.add((int(item[0]), int(item[1])))
                    except (TypeError, IndexError, ValueError):
                        continue
            cwd = proc.get("cwd")
            if isinstance(cwd, str) and cwd:
                cwds.append(os.path.normpath(cwd))
        return inodes, cwds
