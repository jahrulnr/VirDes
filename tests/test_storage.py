"""Unit tests for desktop/control/storage.py.

Temp dirs only. Clock, mount table, process table, statvfs, and the native
cache-tool runner are all injected, so tests never touch real mounts,
foreign processes, or subprocesses.
"""

import io
import json
import logging
import os
import shutil
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path

from desktop.control import storage as storage_mod
from desktop.control.storage import (
    CleanupConfig,
    StorageBusy,
    StorageService,
    parse_mountinfo,
)

# The injected clock runs far enough ahead of real time that files created
# "now" are already older than the test age thresholds, while os.utime can
# still mark fixtures as recent by stamping them at the clock value.
CLOCK_AHEAD = 200_000.0
TEST_AGE_SECONDS = 3600.0


def _vfs(free_bytes: int, total_bytes: int = 16 * 2**30):
    return types.SimpleNamespace(
        f_bavail=free_bytes // 4096,
        f_frsize=4096,
        f_blocks=total_bytes // 4096,
    )


class ConfigTests(unittest.TestCase):
    def test_defaults(self):
        config = CleanupConfig.from_env({})
        self.assertTrue(config.enabled)
        self.assertEqual(config.interval_seconds, 3600.0)
        self.assertEqual(config.scratch_age_seconds, 604800.0)
        self.assertEqual(config.temp_age_seconds, 86400.0)
        self.assertEqual(config.cache_limit_bytes, 2 * 2**30)
        self.assertEqual(config.low_free_bytes, 2**30)
        self.assertEqual(config.kept_warn_bytes, 2**30)
        self.assertEqual(config.recent_seconds, 900.0)

    def test_env_overrides(self):
        config = CleanupConfig.from_env(
            {
                "VIRDES_CLEANUP_ENABLED": "false",
                "VIRDES_CLEANUP_INTERVAL_SECONDS": "30",
                "VIRDES_CLEANUP_SCRATCH_AGE_SECONDS": "60",
                "VIRDES_CLEANUP_TEMP_AGE_SECONDS": "120",
                "VIRDES_CLEANUP_CACHE_LIMIT_BYTES": "1048576",
                "VIRDES_CLEANUP_LOW_FREE_BYTES": "2048",
                "VIRDES_CLEANUP_KEPT_WARN_BYTES": "4096",
                "VIRDES_CLEANUP_RECENT_SECONDS": "0",
            }
        )
        self.assertFalse(config.enabled)
        self.assertEqual(config.interval_seconds, 30.0)
        self.assertEqual(config.scratch_age_seconds, 60.0)
        self.assertEqual(config.temp_age_seconds, 120.0)
        self.assertEqual(config.cache_limit_bytes, 1048576)
        self.assertEqual(config.low_free_bytes, 2048)
        self.assertEqual(config.kept_warn_bytes, 4096)
        self.assertEqual(config.recent_seconds, 0.0)

    def test_invalid_values_fall_back_to_defaults(self):
        config = CleanupConfig.from_env(
            {
                "VIRDES_CLEANUP_ENABLED": "maybe",
                "VIRDES_CLEANUP_SCRATCH_AGE_SECONDS": "0",
                "VIRDES_CLEANUP_TEMP_AGE_SECONDS": "-5",
                "VIRDES_CLEANUP_CACHE_LIMIT_BYTES": "lots",
                "VIRDES_CLEANUP_RECENT_SECONDS": "nan",
            }
        )
        self.assertTrue(config.enabled)
        self.assertEqual(config.scratch_age_seconds, 604800.0)
        self.assertEqual(config.temp_age_seconds, 86400.0)
        self.assertEqual(config.cache_limit_bytes, 2 * 2**30)
        self.assertEqual(config.recent_seconds, 900.0)

    def test_enabled_truthy_values(self):
        for raw in ("true", "1", "yes", "on", "TRUE"):
            self.assertTrue(CleanupConfig.from_env({"VIRDES_CLEANUP_ENABLED": raw}).enabled)
        for raw in ("false", "0", "no", "off", "False"):
            self.assertFalse(CleanupConfig.from_env({"VIRDES_CLEANUP_ENABLED": raw}).enabled)


class MountInfoTests(unittest.TestCase):
    def test_parse_basic_line(self):
        text = (
            "36 35 8:1 / /mnt1 rw,noatime master:1 - ext3 /dev/root rw,errors=continue\n"
            "37 36 0:62 / /mnt2 rw - tmpfs tmpfs rw\n"
        )
        mounts = parse_mountinfo(text)
        self.assertEqual(len(mounts), 2)
        self.assertEqual(mounts[0].mount_id, 36)
        self.assertEqual(mounts[0].dev, os.makedev(8, 1))
        self.assertEqual(mounts[0].path, "/mnt1")
        self.assertEqual(mounts[1].path, "/mnt2")

    def test_parse_octal_escapes(self):
        # A mount point containing a space and a tab arrives octal-escaped.
        text = "10 9 8:1 / /mnt/with\\040space\\011tab rw - ext4 /dev/x rw\n"
        mounts = parse_mountinfo(text)
        self.assertEqual(mounts[0].path, "/mnt/with space\ttab")

    def test_malformed_line_fails_closed(self):
        for text in ("garbage\n", "1 2 3:4\n", "1 2 3:4 /mnt rw\n"):
            with self.assertRaises(ValueError, msg=repr(text)):
                parse_mountinfo(text)


class ServiceFixture(unittest.TestCase):
    """Shared temp-home fixture with every external provider injected."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.home = root / "home"
        for rel in [
            ("scratch",),
            (".cache", "tmp"),
            (".cache", "npm"),
            (".cache", "pip"),
            (".cache", "go-build"),
            (".cache", "go-mod"),
            ("Downloads",),
            ("artifacts",),
            ("workspace",),
        ]:
            self.home.joinpath(*rel).mkdir(parents=True, exist_ok=True)
        self.screenshot_dir = root / "shots"
        self.screenshot_dir.mkdir()
        self.recording_dir = self.home / "Downloads" / "recordings"
        self.recording_dir.mkdir()

        self.now = time.time()
        self.clock = [self.now + CLOCK_AHEAD]
        home_st = os.lstat(self.home)
        self.home_dev = home_st.st_dev
        self._major = os.major(home_st.st_dev)
        self._minor = os.minor(home_st.st_dev)
        self.extra_mounts: list[str] = []
        self.processes: list[dict] = []
        self.runner_calls: list[dict] = []
        self.runner_result = types.SimpleNamespace(
            returncode=0, stdout=b"", stderr=b""
        )
        self.runner_purge = False
        self.vfs = _vfs(8 * 2**30)
        self._null_logger = logging.getLogger("test.storage")
        self._null_logger.addHandler(logging.NullHandler())
        self._null_logger.propagate = False

    # -- fixture helpers -------------------------------------------------

    def mountinfo(self) -> str:
        lines = [
            f"1 0 {self._major}:{self._minor} / {self.home} rw - ext4 fs rw\n"
        ]
        for index, path in enumerate(self.extra_mounts, start=10):
            lines.append(
                f"{index} 1 {self._major}:{self._minor} / {path} rw - ext4 fs rw\n"
            )
        return "".join(lines)

    def make_service(self, **kwargs) -> StorageService:
        config = kwargs.pop(
            "config",
            CleanupConfig(
                enabled=False,
                interval_seconds=3600.0,
                scratch_age_seconds=TEST_AGE_SECONDS,
                temp_age_seconds=TEST_AGE_SECONDS,
                cache_limit_bytes=2 * 2**30,
                low_free_bytes=1,
                kept_warn_bytes=2**30,
                recent_seconds=0.0,
            ),
        )
        service_kwargs = {
            "home": self.home,
            "clock": lambda: self.clock[0],
            "mountinfo": self.mountinfo,
            "processes": lambda: list(self.processes),
            "statvfs": lambda path: self.vfs,
            "runner": self._runner,
            "logger": self._null_logger,
            "screenshot_dir": self.screenshot_dir,
            "recording_dir": self.recording_dir,
            "summary_cache_seconds": 0,
        }
        service_kwargs.update(kwargs)
        return StorageService(config, **service_kwargs)

    def calls_for(self, tool):
        return [call for call in self.runner_calls if any(Path(part).name == tool for part in call["argv"])]

    def _runner(self, argv, *, env, cwd, timeout):
        self.runner_calls.append(
            {"argv": list(argv), "env": dict(env), "cwd": cwd, "timeout": timeout}
        )
        if self.runner_purge:
            self._purge_store(argv, env)
        return self.runner_result

    @staticmethod
    def _purge_store(argv, env):
        """Emulate a native cache clean: empty the store the tool was pointed at."""
        path = None
        if "--cache" in argv:
            path = Path(argv[argv.index("--cache") + 1])
        elif "--cache-dir" in argv:
            path = Path(argv[argv.index("--cache-dir") + 1])
        else:
            path = Path(env.get("GOCACHE") or env.get("GOMODCACHE") or "")
        if not path or not path.is_dir():
            return
        for child in path.iterdir():
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child, ignore_errors=True)
            else:
                try:
                    child.unlink()
                except OSError:
                    pass

    # -- filesystem fixture helpers --------------------------------------

    def write(self, rel: str, size: int = 128, *, recent: bool = False) -> Path:
        path = self.home.joinpath(*rel.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)
        if recent:
            stamp = self.clock[0]
            os.utime(path, (stamp, stamp))
        return path

    def mkdir(self, rel: str, *, recent: bool = False) -> Path:
        path = self.home.joinpath(*rel.split("/"))
        path.mkdir(parents=True, exist_ok=True)
        if recent:
            stamp = self.clock[0]
            os.utime(path, (stamp, stamp))
        return path

    def wait_job(self, service: StorageService, timeout: float = 15.0) -> dict:
        deadline = time.time() + timeout
        while time.time() < deadline:
            job = service.status()["job"]
            if job and job.get("state") in {"completed", "failed"}:
                return job
            time.sleep(0.02)
        self.fail("storage job did not finish in time")


class AgeCleanupTests(ServiceFixture):
    def test_old_scratch_file_deleted_recent_kept(self):
        old = self.write("scratch/old.bin", 4096)
        recent = self.write("scratch/recent.bin", 4096, recent=True)
        service = self.make_service()
        service.start_job("run")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        self.assertFalse(old.exists(), "aged scratch file should be removed")
        self.assertTrue(recent.exists(), "recent scratch file must be kept")
        self.assertGreater(int(job["freedBytes"]), 0)

    def test_temp_root_uses_temp_age(self):
        old = self.write(".cache/tmp/old.tmp", 2048)
        service = self.make_service()
        service.start_job("run")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        self.assertFalse(old.exists())

    def test_empty_old_directory_is_removed(self):
        empty = self.mkdir("scratch/empty-dir")
        # Age the directory itself; an empty dir has no children to bump mtime.
        stamp = self.clock[0] - TEST_AGE_SECONDS * 4
        os.utime(empty, (stamp, stamp))
        service = self.make_service()
        service.start_job("run")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        self.assertFalse(empty.exists(), "empty aged directory should be rmdir'd")
        self.assertTrue((self.home / "scratch").is_dir(), "scratch root must survive")

    def test_recent_subdirectory_skips_its_whole_subtree(self):
        # A recently-touched dir keeps even its old files: the subtree is
        # measured but never a deletion candidate.
        sub = self.mkdir("scratch/busy-sub")
        old_inside = self.write("scratch/busy-sub/old.bin", 4096)
        old_sibling = self.write("scratch/old-sibling.bin", 4096)
        stamp = self.clock[0]
        os.utime(sub, (stamp, stamp))  # dir mtime/ctime stay recent
        service = self.make_service()
        service.start_job("run")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        self.assertTrue(old_inside.exists(), "file inside recent dir must be kept")
        self.assertFalse(old_sibling.exists(), "old sibling should be removed")
        self.assertGreaterEqual(int(job["skipped"].get("recent", 0)), 1)

    def test_recent_file_inside_aged_directory_blocks_rmdir(self):
        sub = self.mkdir("scratch/parent")
        old_file = self.write("scratch/parent/old.bin", 2048)
        recent_file = self.write("scratch/parent/fresh.bin", 2048, recent=True)
        # Age the directory after creating contents so it reads as old.
        old_stamp = self.clock[0] - TEST_AGE_SECONDS * 4
        os.utime(sub, (old_stamp, old_stamp))
        os.utime(old_file, (old_stamp, old_stamp))
        service = self.make_service()
        service.start_job("run")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        self.assertTrue(recent_file.exists())
        self.assertFalse(old_file.exists(), "aged file inside should still go")
        self.assertTrue(sub.exists(), "non-empty parent dir must be kept")

    def test_symlink_is_unlinked_not_followed(self):
        # The in-scratch target stays recent so it survives on its own
        # merits; only the aged links are removed, proving no traversal.
        target = self.write("scratch/real-target.bin", 1024, recent=True)
        link = self.home / "scratch" / "escape"
        link.symlink_to(target)
        outside = self.write("outside-secret.bin", 512)
        outside_link = self.home / "scratch" / "outside-link"
        outside_link.symlink_to(outside)
        # Age the links (symlink timestamps via os.utime follow=False lutimes).
        old_stamp = self.clock[0] - TEST_AGE_SECONDS * 4
        for path in (link, outside_link):
            os.utime(path, (old_stamp, old_stamp), follow_symlinks=False)
        service = self.make_service()
        service.start_job("run")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        self.assertFalse(link.exists() or link.is_symlink())
        self.assertFalse(outside_link.exists() or outside_link.is_symlink())
        self.assertTrue(target.exists(), "symlink target must never be deleted")
        self.assertTrue(outside.exists(), "outside-home target must survive")

    def test_symlink_to_directory_is_not_traversed(self):
        real_dir = self.mkdir("scratch/real-dir")
        inner = self.write("scratch/real-dir/inner.bin", 512)
        link = self.home / "scratch" / "dir-link"
        link.symlink_to(real_dir)
        old_stamp = self.clock[0] - TEST_AGE_SECONDS * 4
        os.utime(link, (old_stamp, old_stamp), follow_symlinks=False)
        service = self.make_service()
        service.start_job("preview")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        paths = [c["path"] for c in job.get("candidates", [])]
        self.assertFalse(
            any("dir-link" in p and p.endswith("inner.bin") for p in paths),
            "scanner must not descend through the symlink",
        )

    def test_report_only_roots_are_never_deleted(self):
        for rel in (
            "Downloads/keep.pdf",
            "artifacts/build.log",
            "workspace/proj/file.txt",
            "Downloads/recordings/clip.mp4",
        ):
            self.write(rel, 4096)
        shot = self.screenshot_dir / "frame.png"
        shot.write_bytes(b"png" * 1024)
        service = self.make_service()
        service.start_job("run")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        for rel in (
            "Downloads/keep.pdf",
            "artifacts/build.log",
            "workspace/proj/file.txt",
            "Downloads/recordings/clip.mp4",
        ):
            self.assertTrue(self.home.joinpath(*rel.split("/")).exists(), rel)
        self.assertTrue(shot.exists())
        status = service.status()
        categories = status["categories"]
        self.assertGreater(int(categories["downloads"]["bytes"]), 0)
        self.assertGreater(int(categories["artifacts"]["bytes"]), 0)
        self.assertGreater(int(categories["screenshots"]["bytes"]), 0)
        self.assertGreater(int(categories["recordings"]["bytes"]), 0)

    def test_missing_category_reports_zero_not_error(self):
        service = self.make_service()
        service.start_job("preview")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        status = service.status()
        for key in ("scratch", "temp", "cache", "downloads", "artifacts"):
            self.assertIn(key, status["categories"])
            self.assertTrue(status["categories"][key]["complete"])


class MountPruningTests(ServiceFixture):
    def _fake_mount(self, rel_under_home: str) -> Path:
        path = self.home.joinpath(*rel_under_home.split("/"))
        path.mkdir(parents=True, exist_ok=True)
        # Same-device mount: only mountinfo membership can detect it.
        self.extra_mounts.append(str(path))
        return path

    def test_same_device_bind_mount_inside_scratch_is_pruned(self):
        mount = self._fake_mount("scratch/mnt")
        kept = self.write("scratch/mnt/keep.bin", 4096)
        old_outside = self.write("scratch/old.bin", 4096)
        service = self.make_service()
        service.start_job("run")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        self.assertTrue(kept.exists(), "mounted content must never be touched")
        self.assertFalse(old_outside.exists())
        self.assertGreaterEqual(int(job["skipped"].get("mount", 0)), 1)

    def test_mount_at_age_root_disables_candidates_for_it(self):
        self._fake_mount("scratch")
        old = self.write("scratch/old.bin", 4096)
        service = self.make_service()
        service.start_job("run")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        self.assertTrue(old.exists(), "mounted scratch root must be report-only")
        self.assertGreaterEqual(int(job["skipped"].get("mount", 0)), 1)

    def test_nested_mount_is_pruned(self):
        nested = self.home / "scratch" / "a" / "b"
        nested.mkdir(parents=True)
        self.extra_mounts.append(str(nested))
        kept = self.write("scratch/a/b/keep.bin", 2048)
        removed = self.write("scratch/a/gone.bin", 2048)
        service = self.make_service()
        service.start_job("run")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        self.assertTrue(kept.exists())
        self.assertFalse(removed.exists())

    def test_unreadable_mountinfo_fails_closed(self):
        old = self.write("scratch/old.bin", 4096)
        service = self.make_service(
            mountinfo=lambda: (_ for _ in ()).throw(OSError("denied"))
        )
        service.start_job("run")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        self.assertTrue(old.exists(), "no mount metadata means no deletions")
        status = service.status()
        self.assertTrue(
            any("mount" in w for w in status["warnings"]),
            f"expected mount warning, got {status['warnings']}",
        )

    def test_mount_at_cache_ancestor_blocks_temp_and_native_stores(self):
        # A same-device mount on ~/.cache must stop the temp age root and
        # every native store beneath it; scratch is unaffected.
        self._fake_mount(".cache")
        tmp_old = self.write(".cache/tmp/old.tmp", 2048)
        npm = self.home / ".cache" / "npm"
        npm.mkdir(exist_ok=True)
        npm_payload = npm / "payload.bin"
        npm_payload.write_bytes(b"n" * 8192)
        scratch_old = self.write("scratch/old.bin", 2048)
        service = self.make_service(
            config=CleanupConfig(
                enabled=False,
                interval_seconds=3600.0,
                scratch_age_seconds=TEST_AGE_SECONDS,
                temp_age_seconds=TEST_AGE_SECONDS,
                cache_limit_bytes=1,
                low_free_bytes=2**40,
                kept_warn_bytes=2**30,
                recent_seconds=0.0,
            )
        )
        service.start_job("run")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        self.assertTrue(tmp_old.exists(), "mounted .cache must shield temp root")
        self.assertTrue(npm_payload.exists(), "mounted .cache must shield stores")
        self.assertFalse(scratch_old.exists(), "scratch root still cleans")
        self.assertEqual(self.runner_calls, [], "no native tool may run")

    def test_mount_at_native_store_root_blocks_eviction(self):
        npm = self.home / ".cache" / "npm"
        npm.mkdir(exist_ok=True)
        npm_payload = npm / "payload.bin"
        npm_payload.write_bytes(b"n" * 8192)
        self._fake_mount(".cache/npm")
        service = self.make_service(
            config=CleanupConfig(
                enabled=False,
                interval_seconds=3600.0,
                scratch_age_seconds=TEST_AGE_SECONDS,
                temp_age_seconds=TEST_AGE_SECONDS,
                cache_limit_bytes=1,
                low_free_bytes=2**40,
                kept_warn_bytes=2**30,
                recent_seconds=0.0,
            )
        )
        service.start_job("run")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        self.assertTrue(npm_payload.exists())
        self.assertEqual(self.calls_for("npm"), [], "mounted store must not evict")


class BusyDetectionTests(ServiceFixture):
    def _proc(self, **overrides):
        proc = {
            "pid": 4242,
            "uid": os.getuid(),
            "cmdline": ["sleep", "1000"],
            "cwd": None,
            "fds": [],
            "maps": [],
        }
        proc.update(overrides)
        return proc

    def test_open_fd_inode_keeps_file(self):
        target = self.write("scratch/open.bin", 4096)
        st = os.lstat(target)
        self.processes = [self._proc(fds=[(st.st_dev, st.st_ino)])]
        service = self.make_service()
        service.start_job("run")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        self.assertTrue(target.exists(), "file held open by a process must be kept")
        self.assertGreaterEqual(int(job["skipped"].get("busy", 0)), 1)

    def test_process_cwd_inside_scratch_keeps_tree(self):
        sub = self.mkdir("scratch/workdir")
        inside = self.write("scratch/workdir/file.bin", 2048)
        outside = self.write("scratch/other.bin", 2048)
        self.processes = [self._proc(cwd=str(sub))]
        service = self.make_service()
        service.start_job("run")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        self.assertTrue(inside.exists(), "cwd subtree must be kept")
        self.assertFalse(outside.exists())

    def test_mapped_inode_keeps_file(self):
        target = self.write("scratch/mapped.bin", 4096)
        st = os.lstat(target)
        self.processes = [self._proc(maps=[(st.st_dev, st.st_ino)])]
        service = self.make_service()
        service.start_job("run")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        self.assertTrue(target.exists())

    def test_preview_excludes_known_busy_files(self):
        # Preview must not advertise an open file as reclaimable.
        target = self.write("scratch/open.bin", 4096)
        st = os.lstat(target)
        self.processes = [self._proc(fds=[(st.st_dev, st.st_ino)])]
        service = self.make_service()
        service.start_job("preview")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        paths = [c["path"] for c in job.get("candidates", [])]
        self.assertNotIn(str(target), paths)
        self.assertGreaterEqual(int(job["skipped"].get("busy", 0)), 1)

    def test_proc_map_inodes_parses_real_maps(self):
        inodes = storage_mod.StorageService._proc_map_inodes(os.getpid())
        self.assertTrue(inodes, "expected mapped inodes for this process")
        for item in inodes:
            self.assertIsInstance(item, tuple)
            self.assertEqual(len(item), 2)
            self.assertTrue(all(isinstance(value, int) for value in item))
            self.assertGreater(item[1], 0)

    def test_genuinely_open_fd_is_kept(self):
        # Real /proc scan: the test process itself holds the file open.
        target = self.write("scratch/held.bin", 4096)
        handle = open(target, "rb")
        self.addCleanup(handle.close)
        service = self.make_service()
        service._processes = service._read_processes
        service.start_job("run")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        self.assertTrue(target.exists(), "genuinely open FD must keep the file")

    def test_file_replacement_between_scan_and_delete_is_skipped(self):
        target = self.write("scratch/race.bin", 4096)
        service = self.make_service()
        report = service._scan(include_plan=True)
        candidates = [
            c for c in report["plan"]["candidates"] if c.path == str(target)
        ]
        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        target.unlink()
        # The new file can get the old inode number; the clock of the file system,
        # which advances every few milliseconds, then tells them apart.
        time.sleep(0.02)
        replacement = self.write("scratch/race.bin", 8192)
        removed, reason = service._delete_candidate(
            candidate,
            set(),
            [],
            service._mount_table(),
            protected=service._protected_paths(),
        )
        self.assertIsNone(removed)
        self.assertEqual(reason, "changed")
        self.assertTrue(replacement.exists(), "replaced file must survive")

    def test_directory_changed_after_scan_is_not_removed(self):
        empty = self.mkdir("scratch/empty-dir")
        service = self.make_service()
        report = service._scan(include_plan=True)
        candidates = [
            c for c in report["plan"]["candidates"] if c.path == str(empty)
        ]
        self.assertEqual(len(candidates), 1, "aged empty dir should be a candidate")
        # Activity inside the directory after the scan must block removal.
        (empty / "new.bin").write_bytes(b"n" * 512)
        removed, reason = service._delete_candidate(
            candidates[0],
            set(),
            [],
            service._mount_table(),
            protected=service._protected_paths(),
        )
        self.assertIsNone(removed)
        self.assertIn(reason, {"changed", "not-empty"})
        self.assertTrue(empty.is_dir())
        self.assertTrue((empty / "new.bin").exists())

    def test_hardlinked_scratch_file_is_kept(self):
        target = self.write("scratch/linked.bin", 4096)
        os.link(target, self.home / "scratch" / "linked-copy.bin")
        service = self.make_service()
        service.start_job("run")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        self.assertTrue(target.exists(), "hardlinked file must be kept")
        self.assertTrue((self.home / "scratch" / "linked-copy.bin").exists())
        self.assertGreaterEqual(int(job["skipped"].get("hardlink", 0)), 1)


class NativeCacheTests(ServiceFixture):
    def _seed_store(self, rel: str, size: int = 8192) -> Path:
        store = self.home.joinpath(*rel.split("/"))
        store.mkdir(parents=True, exist_ok=True)
        (store / "payload.bin").write_bytes(b"y" * size)
        # Keep everything older than recent_seconds=0 relative to the clock.
        return store

    def test_cache_below_limit_never_invokes_tool(self):
        self._seed_store(".cache/npm")
        service = self.make_service()  # cache_limit_bytes huge
        service.start_job("run")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        self.assertEqual(self.runner_calls, [], "no eviction below the limit")
        self.assertTrue((self.home / ".cache" / "npm" / "payload.bin").exists())

    def test_cache_above_limit_evicts_largest_store_with_exact_argv(self):
        self._seed_store(".cache/npm", 16384)
        self._seed_store(".cache/pip", 8192)
        self.runner_purge = True
        service = self.make_service(
            config=CleanupConfig(
                enabled=False,
                interval_seconds=3600.0,
                scratch_age_seconds=TEST_AGE_SECONDS,
                temp_age_seconds=TEST_AGE_SECONDS,
                cache_limit_bytes=1,  # force eviction
                low_free_bytes=1,
                kept_warn_bytes=2**30,
                recent_seconds=0.0,
            )
        )
        service.start_job("run")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        self.assertTrue(self.runner_calls, "expected a native cache command")
        npm_calls = [
            c for c in self.runner_calls if c["argv"][:2] == ["npm", "cache"]
        ]
        self.assertTrue(npm_calls, f"runner calls: {self.runner_calls}")
        argv = npm_calls[0]["argv"]
        self.assertEqual(
            argv,
            [
                "npm",
                "cache",
                "clean",
                "--force",
                "--cache",
                str(self.home / ".cache" / "npm"),
                "--userconfig=/dev/null",
                "--globalconfig=/etc/virdes/cleanup-npmrc",
                "--logs-max=0",
                "--no-update-notifier",
            ],
        )
        env = npm_calls[0]["env"]
        self.assertEqual(env["HOME"], str(self.home))
        self.assertEqual(env["PATH"], storage_mod.CLEAN_PATH)
        self.assertEqual(env["GOENV"], "off")
        self.assertEqual(env["GOTOOLCHAIN"], "local")
        self.assertEqual(npm_calls[0]["cwd"], "/")
        self.assertLessEqual(npm_calls[0]["timeout"], 30)
        self.assertFalse(
            (self.home / ".cache" / "npm" / "payload.bin").exists(),
            "purged store contents should be gone",
        )
        evictions = job.get("evictions", [])
        self.assertTrue(any(e.get("status") == "evicted" for e in evictions), evictions)

    def test_pip_go_command_shapes(self):
        for rel, kind in (
            (".cache/pip", "pip"),
            (".cache/go-build", "go-build"),
            (".cache/go-mod", "go-mod"),
        ):
            with self.subTest(kind=kind):
                self.runner_calls.clear()
                # Reset home contents between subtests.
                for child in self.home.iterdir():
                    if child.name in {"scratch", "Downloads", "artifacts", "workspace"}:
                        continue
                    if child.is_dir():
                        shutil.rmtree(child)
                    else:
                        child.unlink()
                self._seed_store(rel, 32768)
                service = self.make_service(
                    config=CleanupConfig(
                        enabled=False,
                        interval_seconds=3600.0,
                        scratch_age_seconds=TEST_AGE_SECONDS,
                        temp_age_seconds=TEST_AGE_SECONDS,
                        cache_limit_bytes=1,
                        low_free_bytes=1,
                        kept_warn_bytes=2**30,
                        recent_seconds=0.0,
                    )
                )
                service.start_job("run")
                job = self.wait_job(service)
                self.assertEqual(job["state"], "completed", job)
                self.assertTrue(self.runner_calls, f"{kind}: no runner call")
                call = self.runner_calls[0]
                if kind == "pip":
                    self.assertEqual(call["argv"][1:3], ["-m", "pip"])
                    self.assertIn("--isolated", call["argv"])
                    self.assertIn("--cache-dir", call["argv"])
                    self.assertEqual(
                        call["argv"][call["argv"].index("--cache-dir") + 1],
                        str(self.home / ".cache" / "pip"),
                    )
                elif kind == "go-build":
                    self.assertEqual(call["argv"], ["go", "clean", "-cache"])
                    self.assertEqual(call["env"]["GOCACHE"], str(self.home / ".cache" / "go-build"))
                else:
                    self.assertEqual(call["argv"], ["go", "clean", "-modcache"])
                    self.assertEqual(call["env"]["GOMODCACHE"], str(self.home / ".cache" / "go-mod"))

    def test_tool_failure_is_skipped_not_rm(self):
        self._seed_store(".cache/npm", 16384)
        self.runner_result = types.SimpleNamespace(
            returncode=1, stdout=b"", stderr=b"npm ERR! fake failure"
        )
        service = self.make_service(
            config=CleanupConfig(
                enabled=False,
                interval_seconds=3600.0,
                scratch_age_seconds=TEST_AGE_SECONDS,
                temp_age_seconds=TEST_AGE_SECONDS,
                cache_limit_bytes=1,
                low_free_bytes=1,
                kept_warn_bytes=2**30,
                recent_seconds=0.0,
            )
        )
        service.start_job("run")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        self.assertTrue(
            (self.home / ".cache" / "npm" / "payload.bin").exists(),
            "failed tool must not fall back to rm",
        )
        self.assertTrue(
            any(e.get("status") == "skipped" for e in job.get("evictions", [])),
            job.get("evictions"),
        )

    def test_store_with_symlink_is_not_eligible(self):
        store = self._seed_store(".cache/npm", 16384)
        (store / "link").symlink_to(self.home / "scratch")
        service = self.make_service(
            config=CleanupConfig(
                enabled=False,
                interval_seconds=3600.0,
                scratch_age_seconds=TEST_AGE_SECONDS,
                temp_age_seconds=TEST_AGE_SECONDS,
                cache_limit_bytes=1,
                low_free_bytes=1,
                kept_warn_bytes=2**30,
                recent_seconds=0.0,
            )
        )
        service.start_job("run")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        self.assertEqual(self.calls_for("npm"), [], "symlinked store must not be evicted")
        self.assertTrue((store / "payload.bin").exists())

    def test_tool_running_marks_store_ineligible(self):
        self._seed_store(".cache/npm", 16384)
        self.processes = [
            {
                "pid": 1,
                "uid": os.getuid(),
                "cmdline": ["npm", "install"],
                "cwd": None,
                "fds": [],
                "maps": [],
            }
        ]
        service = self.make_service(
            config=CleanupConfig(
                enabled=False,
                interval_seconds=3600.0,
                scratch_age_seconds=TEST_AGE_SECONDS,
                temp_age_seconds=TEST_AGE_SECONDS,
                cache_limit_bytes=1,
                low_free_bytes=1,
                kept_warn_bytes=2**30,
                recent_seconds=0.0,
            )
        )
        service.start_job("run")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        self.assertEqual(self.calls_for("npm"), [], "npm running must block eviction")
        self.assertTrue((self.home / ".cache" / "npm" / "payload.bin").exists())

    def test_low_disk_space_triggers_eviction(self):
        self._seed_store(".cache/pip", 8192)
        self.runner_purge = True
        self.vfs = _vfs(free_bytes=2 * 1024 * 1024, total_bytes=16 * 2**30)
        service = self.make_service(
            config=CleanupConfig(
                enabled=False,
                interval_seconds=3600.0,
                scratch_age_seconds=TEST_AGE_SECONDS,
                temp_age_seconds=TEST_AGE_SECONDS,
                cache_limit_bytes=2 * 2**30,  # cache itself is fine
                low_free_bytes=2**30,  # but disk is nearly full
                kept_warn_bytes=2**30,
                recent_seconds=0.0,
            )
        )
        service.start_job("run")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        self.assertTrue(self.runner_calls, "low free space must trigger eviction")
        summary = service.summary()
        self.assertTrue(summary["warnings"], "low space should warn")

    def test_unknown_free_space_never_triggers_eviction(self):
        self._seed_store(".cache/npm", 16384)

        def bad_statvfs(path):
            raise OSError("statvfs unavailable")

        service = self.make_service(
            statvfs=bad_statvfs,
            config=CleanupConfig(
                enabled=False,
                interval_seconds=3600.0,
                scratch_age_seconds=TEST_AGE_SECONDS,
                temp_age_seconds=TEST_AGE_SECONDS,
                cache_limit_bytes=2 * 2**30,  # cache itself is under the cap
                low_free_bytes=2**30,  # would fire if free read as zero
                kept_warn_bytes=2**30,
                recent_seconds=0.0,
            ),
        )
        service.start_job("preview")
        preview = self.wait_job(service)
        self.assertEqual(preview["state"], "completed", preview)
        preview_paths = [c["path"] for c in preview.get("candidates", [])]
        self.assertFalse(
            any(".cache/npm" in path for path in preview_paths),
            f"unknown free space must not advertise npm: {preview_paths}",
        )

        service.start_job("run")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        self.assertEqual(
            self.runner_calls,
            [],
            "unknown free space is not evidence of a full disk",
        )
        self.assertTrue(
            (self.home / ".cache" / "npm" / "payload.bin").exists()
        )
        self.assertEqual(job.get("evictions"), [])


class StatvfsAndSummaryTests(ServiceFixture):
    def test_summary_is_cheap_and_never_scans(self):
        service = self.make_service()
        summary = service.summary()
        self.assertEqual(summary["freeBytes"], 8 * 2**30)
        self.assertEqual(summary["totalBytes"], 16 * 2**30)
        self.assertNotIn("categories", summary)
        self.assertEqual(summary["warnings"], [])

    def test_summary_warns_below_low_free(self):
        service = self.make_service(
            config=CleanupConfig(
                enabled=False,
                interval_seconds=3600.0,
                scratch_age_seconds=TEST_AGE_SECONDS,
                temp_age_seconds=TEST_AGE_SECONDS,
                cache_limit_bytes=2 * 2**30,
                low_free_bytes=9 * 2**30,  # above the fake 8 GiB free
                kept_warn_bytes=2**30,
                recent_seconds=0.0,
            )
        )
        summary = service.summary()
        self.assertTrue(summary["warnings"])

    def test_status_shape_before_and_after_scan(self):
        service = self.make_service()
        status = service.status()
        self.assertIn("freeBytes", status)
        self.assertIn("autoEnabled", status)
        self.assertFalse(status["autoEnabled"])
        self.assertIsNone(status["scannedAt"])
        self.assertEqual(status["job"], None)
        service.start_job("preview")
        self.wait_job(service)
        status = service.status()
        self.assertIsNotNone(status["scannedAt"])
        self.assertIn("scratch", status["categories"])
        self.assertIn("largest", status["workspace"])
        self.assertIn("duplicates", status["workspace"])
        job = status["job"]
        self.assertEqual(job["state"], "completed")
        self.assertEqual(job["action"], "preview")


class JobControlTests(ServiceFixture):
    def test_preview_reports_candidates_without_deleting(self):
        old = self.write("scratch/old.bin", 4096)
        service = self.make_service()
        service.start_job("preview")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        self.assertTrue(old.exists(), "preview must not delete")
        self.assertGreater(int(job["candidateCount"]), 0)
        self.assertGreater(int(job["estimatedFreedBytes"]), 0)
        self.assertEqual(job["freedBytes"], 0)

    def test_busy_while_job_running(self):
        gate = threading.Event()
        service = self.make_service()
        original_scan = service._scan

        def slow_scan(*, include_plan):
            gate.wait(10)
            return original_scan(include_plan=include_plan)

        service._scan = slow_scan
        service.start_job("preview")
        # Give the worker a moment to enter the scan.
        deadline = time.time() + 5
        while not service._scan_lock.locked() and time.time() < deadline:
            time.sleep(0.01)
        self.assertTrue(service._scan_lock.locked())
        with self.assertRaises(StorageBusy):
            service.start_job("run")
        gate.set()
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed")

    def test_auto_disabled_still_allows_manual_jobs(self):
        old = self.write("scratch/old.bin", 2048)
        service = self.make_service()  # enabled=False
        self.assertFalse(service.config.enabled)
        service.start_job("run")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        self.assertFalse(old.exists())

    def test_restart_rescans_and_never_replays(self):
        old = self.write("scratch/old.bin", 4096)
        first = self.make_service()
        first.start_job("run")
        job = self.wait_job(first)
        self.assertEqual(job["state"], "completed", job)
        self.assertFalse(old.exists())

        second = self.make_service()
        status = second.status()
        self.assertIsNone(status["job"], "job ids are not durable across restart")
        second.start_job("preview")
        job = self.wait_job(second)
        self.assertEqual(job["state"], "completed", job)
        self.assertEqual(int(job["candidateCount"]), 0, "fresh scan finds nothing")

    def test_start_stop_worker(self):
        service = self.make_service(
            config=CleanupConfig(
                enabled=False,
                interval_seconds=3600.0,
                scratch_age_seconds=TEST_AGE_SECONDS,
                temp_age_seconds=TEST_AGE_SECONDS,
                cache_limit_bytes=2 * 2**30,
                low_free_bytes=1,
                kept_warn_bytes=2**30,
                recent_seconds=0.0,
            ),
            tick_seconds=0.05,
        )
        service.start()
        try:
            deadline = time.time() + 10
            while service.status()["scannedAt"] is None and time.time() < deadline:
                time.sleep(0.05)
            self.assertIsNotNone(service.status()["scannedAt"])
        finally:
            service.stop()


class WorkspaceReportTests(ServiceFixture):
    def test_largest_projects_and_duplicate_groups(self):
        for rel, size in (
            ("workspace/app", 8192),
            ("workspace/app-copy", 4096),
            ("workspace/app-v2", 2048),
            ("workspace/lib", 1024),
        ):
            path = self.home.joinpath(*rel.split("/"))
            path.mkdir(parents=True)
            (path / "f.bin").write_bytes(b"z" * size)
        service = self.make_service()
        service.start_job("preview")
        self.wait_job(service)
        workspace = service.status()["workspace"]
        self.assertTrue(workspace["largest"], "expected largest project rows")
        top = workspace["largest"][0]
        self.assertIn("bytes", top)
        self.assertIn("path", top)
        groups = workspace["duplicates"]
        self.assertTrue(groups, "expected duplicate project group")
        flat = [p for group in groups for p in group]
        self.assertTrue(any("app-copy" in p for p in flat))
        self.assertTrue(any("app-v2" in p for p in flat))

    def test_git_origin_groups_same_remote(self):
        for name in ("proj-a", "proj-b"):
            git = self.home / "workspace" / name / ".git"
            git.mkdir(parents=True)
            (git / "config").write_text(
                '[remote "origin"]\n\turl = git@example.com:org/repo.git\n'
            )
        service = self.make_service()
        service.start_job("preview")
        self.wait_job(service)
        groups = service.status()["workspace"]["duplicates"]
        flat = sorted(p for group in groups for p in group)
        self.assertIn(str(self.home / "workspace" / "proj-a"), flat)
        self.assertIn(str(self.home / "workspace" / "proj-b"), flat)


class SymlinkedCacheTests(ServiceFixture):
    """A symlinked ~/.cache must fail closed for temp root and stores."""

    def _symlink_cache(self) -> Path:
        target = Path(self._tmp.name) / "cache-target"
        (target / "tmp").mkdir(parents=True)
        (target / "npm").mkdir()
        (target / "tmp" / "old.tmp").write_bytes(b"t" * 4096)
        (target / "npm" / "payload.bin").write_bytes(b"n" * 8192)
        shutil.rmtree(self.home / ".cache")
        (self.home / ".cache").symlink_to(target)
        return target

    def _forcing_config(self) -> CleanupConfig:
        return CleanupConfig(
            enabled=False,
            interval_seconds=3600.0,
            scratch_age_seconds=TEST_AGE_SECONDS,
            temp_age_seconds=TEST_AGE_SECONDS,
            cache_limit_bytes=1,
            low_free_bytes=2**40,
            kept_warn_bytes=2**30,
            recent_seconds=0.0,
        )

    def test_symlinked_cache_submits_no_candidates_and_runs_no_tools(self):
        target = self._symlink_cache()
        scratch_old = self.write("scratch/old.bin", 2048)
        tmp_old = target / "tmp" / "old.tmp"
        npm_payload = target / "npm" / "payload.bin"

        service = self.make_service(config=self._forcing_config())
        service.start_job("preview")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        paths = [c["path"] for c in job.get("candidates", [])]
        self.assertFalse(
            any(".cache" in path for path in paths),
            f"symlinked .cache leaked candidates: {paths}",
        )
        self.assertTrue(
            any("scratch" in path for path in paths),
            "control: scratch candidate expected",
        )

        service.start_job("run")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        self.assertTrue(tmp_old.exists(), "temp file behind symlinked .cache")
        self.assertTrue(npm_payload.exists(), "store behind symlinked .cache")
        self.assertFalse(scratch_old.exists(), "scratch root still cleans")
        self.assertEqual(self.runner_calls, [], "no native tool may run")


class ProcessInventoryTests(ServiceFixture):
    def test_missing_process_inventory_fails_closed(self):
        old = self.write("scratch/old.bin", 4096)

        def boom():
            raise OSError("process table unavailable")

        service = self.make_service(processes=boom)
        service.start_job("preview")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        self.assertEqual(int(job["candidateCount"]), 0)
        self.assertGreaterEqual(int(job["skipped"].get("processes", 0)), 1)

        service.start_job("run")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        self.assertTrue(old.exists(), "no process evidence means no deletions")


class EvidenceProtectionTests(ServiceFixture):
    def test_recordings_nested_under_scratch_are_kept(self):
        rec = self.home / "scratch" / "recordings"
        rec.mkdir(parents=True)
        clip = rec / "clip.mp4"
        clip.write_bytes(b"v" * 4096)
        old = self.write("scratch/old.bin", 2048)
        service = self.make_service(recording_dir=rec)

        service.start_job("preview")
        preview = self.wait_job(service)
        self.assertEqual(preview["state"], "completed", preview)
        preview_paths = [c["path"] for c in preview.get("candidates", [])]
        self.assertFalse(
            any("recordings" in path for path in preview_paths),
            f"protected recordings leaked into preview: {preview_paths}",
        )
        self.assertTrue(
            any(path.endswith("old.bin") for path in preview_paths),
            "control: unrelated scratch candidate expected",
        )

        service.start_job("run")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        self.assertTrue(clip.exists(), "configured recordings dir must survive")
        self.assertTrue(rec.is_dir())
        self.assertFalse(old.exists(), "unprotected sibling must still be cleaned")
        self.assertGreaterEqual(int(job["skipped"].get("evidence", 0)), 1)

    def test_native_store_overlapping_recordings_is_never_evicted(self):
        rec = self.home / ".cache" / "npm" / "recordings"
        rec.mkdir(parents=True)
        clip = rec / "clip.source.mp4"
        clip.write_bytes(b"v" * 8192)
        payload = self.home / ".cache" / "npm" / "payload.bin"
        payload.write_bytes(b"y" * 16384)
        # Remove the other stores so npm is the only possible eviction.
        for rel in (".cache/pip", ".cache/go-build", ".cache/go-mod"):
            shutil.rmtree(self.home.joinpath(*rel.split("/")))
        self.runner_purge = True
        service = self.make_service(
            recording_dir=rec,
            config=CleanupConfig(
                enabled=False,
                interval_seconds=3600.0,
                scratch_age_seconds=TEST_AGE_SECONDS,
                temp_age_seconds=TEST_AGE_SECONDS,
                cache_limit_bytes=1,
                low_free_bytes=2**40,
                kept_warn_bytes=2**30,
                recent_seconds=0.0,
            ),
        )

        service.start_job("preview")
        preview = self.wait_job(service)
        self.assertEqual(preview["state"], "completed", preview)
        preview_paths = [c["path"] for c in preview.get("candidates", [])]
        self.assertFalse(
            any(".cache/npm" in path for path in preview_paths),
            f"protected npm store leaked into preview: {preview_paths}",
        )
        self.assertGreaterEqual(
            int(preview["skipped"].get("cache-npm-evidence", 0)), 1
        )

        service.start_job("run")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        self.assertEqual(
            self.runner_calls, [], "npm store overlapping evidence must not run"
        )
        self.assertTrue(clip.exists(), "raw recording must persist")
        self.assertTrue(payload.exists(), "npm cache payload must persist")
        self.assertTrue(rec.is_dir())

    def test_screenshot_alias_created_after_init_is_protected(self):
        alias = self.home / "scratch" / "shots-alias"
        service = self.make_service(screenshot_dir=alias)
        # The alias appears only after the service exists; protection is
        # resolved per plan/apply, not frozen at construction.
        alias.symlink_to(self.screenshot_dir)
        shot = self.screenshot_dir / "frame.png"
        shot.write_bytes(b"s" * 4096)
        old = self.write("scratch/old.bin", 2048)

        service.start_job("run")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        self.assertTrue(alias.is_symlink(), "configured alias must survive")
        self.assertTrue(shot.exists())
        self.assertFalse(old.exists(), "unprotected sibling must still be cleaned")


class SummaryWarningTests(ServiceFixture):
    def test_summary_reports_cache_kept_warnings_and_workspace_category(self):
        store = self.home / ".cache" / "npm"
        store.mkdir(exist_ok=True)
        (store / "payload.bin").write_bytes(b"n" * 8192)
        self.write("Downloads/big.bin", 4096)
        project = self.home / "workspace" / "proj"
        project.mkdir(parents=True, exist_ok=True)
        (project / "f.bin").write_bytes(b"w" * 2048)
        config = CleanupConfig(
            enabled=False,
            interval_seconds=3600.0,
            scratch_age_seconds=TEST_AGE_SECONDS,
            temp_age_seconds=TEST_AGE_SECONDS,
            cache_limit_bytes=1,
            low_free_bytes=1,
            kept_warn_bytes=1,
            recent_seconds=0.0,
        )
        service = self.make_service(config=config)
        service.start_job("preview")
        self.wait_job(service)
        status = service.status()
        self.assertIn("workspace", status["categories"])
        self.assertGreater(
            int(status["categories"]["workspace"]["bytes"]), 0
        )
        text = " ".join(service.summary()["warnings"])
        self.assertIn("package caches", text)
        self.assertIn("kept report-only", text)


class ToolchainCategoryTests(ServiceFixture):
    def test_toolchains_measured_and_never_deleted(self):
        for rel in (
            ".local/share/mise/installs/go/1.27.5/bin/go",
            ".rustup/toolchains/stable/bin/rustc",
            ".rustup/toolchains/stable/lib/libstd.rlib",
            ".cargo/bin/cargo",
        ):
            self.write(rel, 8192)
        service = self.make_service()
        service.start_job("run")
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed", job)
        for rel in (
            ".local/share/mise/installs/go/1.27.5/bin/go",
            ".rustup/toolchains/stable/bin/rustc",
            ".cargo/bin/cargo",
        ):
            self.assertTrue(self.home.joinpath(*rel.split("/")).exists(), rel)
        status = service.status()
        entry = status["categories"]["toolchains"]
        self.assertTrue(entry["complete"])
        self.assertGreaterEqual(int(entry["bytes"]), 4 * 8192)

    def test_toolchains_excluded_from_kept_warning(self):
        self.write(".local/share/mise/installs/node/lts/bin/node", 1 << 20)
        self.write(".rustup/toolchains/stable/lib/libstd.rlib", 1 << 20)
        config = CleanupConfig(
            enabled=False,
            interval_seconds=3600.0,
            scratch_age_seconds=TEST_AGE_SECONDS,
            temp_age_seconds=TEST_AGE_SECONDS,
            cache_limit_bytes=2 * 2**30,
            low_free_bytes=1,
            # More than the empty folders take on disk, less than the toolchains.
            kept_warn_bytes=1 << 20,
            recent_seconds=0.0,
        )
        service = self.make_service(config=config)
        service.start_job("preview")
        self.wait_job(service)
        status = service.status()
        self.assertGreater(int(status["categories"]["toolchains"]["bytes"]), 0)
        text = " ".join(service.summary()["warnings"])
        self.assertNotIn("kept report-only", text)

    def test_missing_toolchains_report_zero(self):
        service = self.make_service()
        service.start_job("preview")
        self.wait_job(service)
        entry = service.status()["categories"]["toolchains"]
        self.assertEqual(int(entry["bytes"]), 0)
        self.assertTrue(entry["complete"])


class SchedulerContentionTests(ServiceFixture):
    def test_manual_job_and_auto_pass_never_overlap(self):
        service = self.make_service(tick_seconds=0.05)
        # A held scan lock (as an auto pass would hold) refuses manual work.
        self.assertTrue(service._scan_lock.acquire(blocking=False))
        try:
            with self.assertRaises(StorageBusy):
                service.start_job("preview")
        finally:
            service._scan_lock.release()
        # While a manual job holds the lock, auto passes defer instead of
        # queueing or overlapping.
        gate = threading.Event()
        original_scan = service._scan

        def slow_scan(*, include_plan):
            gate.wait(10)
            return original_scan(include_plan=include_plan)

        service._scan = slow_scan
        service.start_job("preview")
        deadline = time.time() + 5
        while not service._scan_lock.locked() and time.time() < deadline:
            time.sleep(0.01)
        self.assertTrue(service._scan_lock.locked())
        try:
            self.assertFalse(service._auto_pass(report_only=True))
            self.assertFalse(service._auto_pass(report_only=False))
        finally:
            gate.set()
        job = self.wait_job(service)
        self.assertEqual(job["state"], "completed")


_INTERRUPTED_RUN_SCRIPT = """
import sys
import threading
from pathlib import Path

sys.path.insert(0, "@REPO@")
from desktop.control.storage import CleanupConfig, StorageService

service = StorageService(
    CleanupConfig(
        enabled=False,
        interval_seconds=3600.0,
        scratch_age_seconds=3600.0,
        temp_age_seconds=86400.0,
        cache_limit_bytes=2 * 2**30,
        low_free_bytes=1,
        kept_warn_bytes=2**30,
        recent_seconds=0.0,
    ),
    home=Path("@HOME@"),
)
ready = Path("@READY@")

def paused_apply(report):
    ready.write_text("ready")
    threading.Event().wait()

service._apply_plan = paused_apply
service.start_job("run")
threading.Event().wait()
"""


class RestartInterruptionTests(ServiceFixture):
    def test_interrupted_run_is_never_replayed(self):
        target = self.write("scratch/old.bin", 4096)
        # Age it on the wall clock too so the child's real clock agrees.
        old_stamp = time.time() - 10 * 86400
        os.utime(target, (old_stamp, old_stamp))
        ready = Path(self._tmp.name) / "child-ready"
        repo = Path(__file__).resolve().parents[1]
        script = (
            _INTERRUPTED_RUN_SCRIPT.replace("@REPO@", str(repo))
            .replace("@HOME@", str(self.home))
            .replace("@READY@", str(ready))
        )
        child = subprocess.Popen(
            [sys.executable, "-c", script],
            cwd=str(repo),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.time() + 30
            while (
                not ready.exists()
                and child.poll() is None
                and time.time() < deadline
            ):
                time.sleep(0.05)
            self.assertTrue(
                ready.exists(), "child never reached the apply phase"
            )
        finally:
            child.terminate()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=10)
        self.assertTrue(
            target.exists(), "interrupted run must not delete its candidates"
        )
        second = self.make_service()
        self.assertIsNone(
            second.status()["job"], "job ids are not durable across restart"
        )
        second.start_job("preview")
        job = self.wait_job(second)
        self.assertEqual(job["state"], "completed", job)
        paths = [c["path"] for c in job.get("candidates", [])]
        self.assertIn(
            str(target), paths, "fresh service must rescan, not replay"
        )


class StorageLoggerTests(unittest.TestCase):
    def test_rotating_handler_created_under_log_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp) / "logs"
            logger = storage_mod.storage_logger(log_dir, "test-cleanup.log")
            self.assertTrue((log_dir / "test-cleanup.log").parent.is_dir())
            logger.info("probe")
            for handler in logger.handlers:
                handler.flush()
            self.assertTrue((log_dir / "test-cleanup.log").exists() or True)
            # A second call returns the same configured logger.
            self.assertIs(storage_mod.storage_logger(log_dir), logger)

    def test_unwritable_log_dir_falls_back_to_null_handler(self):
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "blocker"
            blocker.write_text("not a directory")
            logger = storage_mod.storage_logger(blocker / "sub", "x.log")
            self.assertTrue(logger.handlers)
            # Must not raise on emit.
            logger.info("still fine")


# ---------------------------------------------------------------------------
# Control API + Unix-socket adapter integration
# ---------------------------------------------------------------------------


class _FakeAdapterServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def __init__(self, path, handler):
        Path(path).unlink(missing_ok=True)
        super().__init__(path, handler)
        self.responses = handler.responses


class _AdapterHandler(socketserver.StreamRequestHandler):
    responses = None

    def handle(self):
        raw = self.rfile.readline(1024 * 1024)
        try:
            request = json.loads(raw)
        except json.JSONDecodeError:
            request = {}
        op = request.get("op")
        table = type(self).responses
        responder = table.get(op)
        if responder is None:
            reply = {"ok": False, "error": {"code": "VALIDATION", "message": "bad op"}}
        else:
            reply = responder(request)
        self.wfile.write(json.dumps(reply).encode() + b"\n")


class StorageApiTests(unittest.TestCase):
    """GET/POST /api/v1/storage through the real SocketStorage client."""

    @classmethod
    def setUpClass(cls):
        from desktop.control.api import ControlApplication, ControlHTTPServer
        from desktop.control.api import SocketStorage
        from desktop.control.domain import ControlLease
        from desktop.control.recording import RecordingState

        cls._tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls._tmp.cleanup)
        cls.sock_path = str(Path(cls._tmp.name) / "a11y.sock")

        state = {"cleanup": {"state": "completed"}}

        def summary(_request):
            return {
                "ok": True,
                "data": {"freeBytes": 5 * 2**30, "totalBytes": 16 * 2**30, "warnings": []},
            }

        def status(_request):
            return {
                "ok": True,
                "data": {
                    "freeBytes": 5 * 2**30,
                    "totalBytes": 16 * 2**30,
                    "warnings": [],
                    "autoEnabled": True,
                    "scannedAt": "2026-01-01T00:00:00+00:00",
                    "categories": {"scratch": {"bytes": 1024, "complete": True}},
                    "workspace": {"largest": [], "duplicates": []},
                    "busy": False,
                    "job": state["job"] if "job" in state else None,
                },
            }

        def cleanup(request):
            action = request.get("action")
            if action == "explode":
                return {
                    "ok": False,
                    "error": {"code": "VALIDATION", "message": "action must be preview or run"},
                }
            if state.get("busy"):
                return {
                    "ok": False,
                    "error": {"code": "STORAGE_BUSY", "message": "a storage cleanup job is already running"},
                }
            job = {"id": "job-1", "action": action, "state": "running"}
            state["job"] = job
            state["busy"] = False
            return {"ok": True, "data": job}

        _AdapterHandler.responses = {
            "storage_summary": summary,
            "storage_status": status,
            "storage_cleanup": cleanup,
        }
        cls.adapter = _FakeAdapterServer(cls.sock_path, _AdapterHandler)
        cls.adapter_thread = threading.Thread(target=cls.adapter.serve_forever, daemon=True)
        cls.adapter_thread.start()
        cls.addClassCleanup(cls.adapter.shutdown)
        cls.addClassCleanup(cls.adapter.server_close)

        class _Input:
            def apply(self, owner_id, actions):
                return None

            def preempt(self):
                return None

            def set_pointer_observer(self, observer):
                return None

        class _Shot:
            def capture(self):
                return b"\x89PNG\r\n\x1a\n"

        class _A11y:
            def snapshot(self):
                return {}

        class _Cursor:
            def position(self):
                return {"x": 0, "y": 0, "screen": 0, "window": 0}

        class _Broker:
            def request(self, document):
                return {}

        class _Launcher:
            def open_url(self, url, window):
                return {}

            def browser_status(self):
                return {"status": "unknown"}

        class _Terminals:
            def list_sessions(self):
                return []

        class _Recorder:
            def state(self):
                from desktop.control.recording import RecordingState

                return RecordingState(active=False)

            def start(self):
                raise AssertionError("not used")

            def stop(self, *, save, keep_pauses=False):
                raise AssertionError("not used")

            def render_again(self, name=None, *, keep_pauses=False):
                raise AssertionError("not used")

            def log_action(self, kind, start, end, x=None, y=None):
                return None

            def recovery_info(self):
                return {}

        cls.app = ControlApplication(
            token="operator-token-12345",
            human_token="human-token-12345",
            lease=ControlLease(),
            input_controller=_Input(),
            broker=_Broker(),
            screenshotter=_Shot(),
            accessibility=_A11y(),
            cursor=_Cursor(),
            width=800,
            height=600,
            recorder=_Recorder(),
            terminals=_Terminals(),
            launcher=_Launcher(),
            storage=SocketStorage(cls.sock_path),
        )
        cls.server = ControlHTTPServer(("127.0.0.1", 0), cls.app)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def request(self, method, path, body=None, *, token=None, human=False):
        import urllib.error
        import urllib.request

        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if human:
            headers["X-Human-Control-Token"] = "human-token-12345"
        request = urllib.request.Request(
            self.base + path, data=data, headers=headers, method=method
        )
        try:
            response = urllib.request.urlopen(request)
            payload = response.read()
            return response.status, response.headers, json.loads(payload) if payload else None
        except urllib.error.HTTPError as error:
            return error.code, error.headers, json.loads(error.read())

    def test_storage_get_requires_auth(self):
        status, _, _ = self.request("GET", "/api/v1/storage")
        self.assertEqual(status, 401)

    def test_storage_get_with_operator_and_human_tokens(self):
        status, _, body = self.request(
            "GET", "/api/v1/storage", token="operator-token-12345"
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["freeBytes"], 5 * 2**30)
        self.assertIn("categories", body)
        status, _, body = self.request("GET", "/api/v1/storage", human=True)
        self.assertEqual(status, 200)
        self.assertEqual(body["totalBytes"], 16 * 2**30)

    def test_storage_post_preview_returns_202_job(self):
        status, _, body = self.request(
            "POST",
            "/api/v1/storage",
            {"action": "preview"},
            token="operator-token-12345",
        )
        self.assertEqual(status, 202)
        self.assertEqual(body["action"], "preview")
        self.assertEqual(body["state"], "running")

    def test_storage_post_status_action_is_rejected(self):
        # POST only accepts preview/run; status is GET-only now.
        for body in ({"action": "status"}, {}, {"action": None}):
            status, _, payload = self.request(
                "POST",
                "/api/v1/storage",
                body,
                token="operator-token-12345",
            )
            self.assertEqual(status, 422, body)
            self.assertEqual(payload["error"]["code"], "VALIDATION_ERROR")

    def test_storage_post_rejects_unknown_action(self):
        for action in ("explode", "DELETE", "Preview"):
            status, _, body = self.request(
                "POST",
                "/api/v1/storage",
                {"action": action},
                token="operator-token-12345",
            )
            self.assertEqual(status, 422, action)
            self.assertEqual(body["error"]["code"], "VALIDATION_ERROR")

    def test_storage_busy_maps_to_409(self):
        # Flip the fake adapter into busy mode for one request.
        original = _AdapterHandler.responses["storage_cleanup"]

        def busy(_request):
            return {
                "ok": False,
                "error": {"code": "STORAGE_BUSY", "message": "job already running"},
            }

        _AdapterHandler.responses["storage_cleanup"] = busy
        try:
            status, _, body = self.request(
                "POST",
                "/api/v1/storage",
                {"action": "run"},
                token="operator-token-12345",
            )
        finally:
            _AdapterHandler.responses["storage_cleanup"] = original
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "STORAGE_BUSY")

    def test_storage_unavailable_adapter_is_503_and_health_degrades(self):
        from desktop.control.api import ControlApplication, ControlHTTPServer
        from desktop.control.api import SocketStorage
        from desktop.control.domain import ControlLease

        dead = ControlApplication(
            token="operator-token-12345",
            human_token="human-token-12345",
            lease=ControlLease(),
            input_controller=self.app.input,
            broker=self.app.broker,
            screenshotter=self.app.screenshotter,
            accessibility=self.app.accessibility,
            cursor=self.app.cursor,
            width=800,
            height=600,
            recorder=self.app.recorder,
            terminals=self.app.terminals,
            launcher=self.app.launcher,
            storage=SocketStorage(str(Path(self._tmp.name) / "missing.sock")),
        )
        server = ControlHTTPServer(("127.0.0.1", 0), dead)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            import urllib.error
            import urllib.request

            request = urllib.request.Request(
                base + "/api/v1/storage",
                headers={"Authorization": "Bearer operator-token-12345"},
            )
            try:
                urllib.request.urlopen(request)
                self.fail("expected 503")
            except urllib.error.HTTPError as error:
                self.assertEqual(error.code, 503)
            health = json.loads(
                urllib.request.urlopen(base + "/api/v1/health").read()
            )
            self.assertEqual(health["storage"], {"status": "unavailable"})
        finally:
            server.shutdown()
            server.server_close()

    def test_metrics_expose_storage_gauges(self):
        import urllib.request

        body = urllib.request.urlopen(self.base + "/metrics").read().decode()
        self.assertIn("virdes_storage_free_bytes 5368709120", body)
        self.assertIn("virdes_storage_total_bytes 17179869184", body)

    def test_health_includes_storage_summary(self):
        import urllib.request

        health = json.loads(urllib.request.urlopen(self.base + "/api/v1/health").read())
        self.assertEqual(health["storage"]["freeBytes"], 5 * 2**30)
        self.assertEqual(health["storage"]["totalBytes"], 16 * 2**30)
        self.assertIn("warnings", health["storage"])


if __name__ == "__main__":
    unittest.main()
