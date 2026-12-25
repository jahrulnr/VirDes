import json
import os
import queue
import socket
import socketserver
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from desktop.broker import install_broker
from desktop.broker.install_broker import (
    BrokerRequestHandler,
    InstallBrokerCore,
    InstallManifest,
    SystemInstaller,
    UnknownPackageError,
    ValidationError,
    normalize_plan,
)


class FakeClock:
    def __init__(self):
        self.value = 1000.0

    def __call__(self):
        return self.value


class Completed:
    def __init__(self, returncode=0, stdout=""):
        self.returncode = returncode
        self.stdout = stdout


class FakeRunner:
    """Records every argv/env/timeout and delegates to a handler."""

    def __init__(self, handler=None):
        self.handler = handler or (lambda argv, env, timeout: Completed())
        self.calls = []

    def __call__(self, argv, *, env, timeout):
        argv = list(argv)
        self.calls.append({"argv": argv, "env": dict(env), "timeout": timeout})
        return self.handler(argv, env, timeout)

    def invoked(self, *prefix):
        return [
            call for call in self.calls
            if call["argv"][: len(prefix)] == list(prefix)
        ]


SIM_OK = (
    "Reading package lists... Done\n"
    "The following NEW packages will be installed:\n"
    "  jq\n"
    "0 upgraded, 1 newly installed, 0 to remove and 0 not upgraded.\n"
    "After this operation, 100 kB of additional disk space will be used.\n"
)
INSTALL_OK = (
    "Reading package lists... Done\n"
    "0 upgraded, 1 newly installed, 0 to remove and 0 not upgraded.\n"
    "After this operation, 12.3 MB of additional disk space will be used.\n"
)
INSTALL_UNCHANGED = "0 upgraded, 0 newly installed, 0 to remove and 1 not upgraded.\n"


def apt_handler(
    *,
    sim=None,
    install=None,
    pkgnames="postgresql\njq\ntree\n",
    version="1.6-2.1",
    extrepo=None,
    update=None,
):
    def handler(argv, env, timeout):
        head = argv[:2]
        if head == ["apt-get", "update"]:
            return update() if callable(update) else Completed(*(update or (0, "Hit: ok\n")))
        if head == ["apt-get", "install"] and "-s" in argv:
            return Completed(0, sim if sim is not None else SIM_OK)
        if head == ["apt-get", "install"]:
            return Completed(0, install if install is not None else INSTALL_OK)
        if head == ["apt-cache", "pkgnames"]:
            return Completed(0, pkgnames)
        if head == ["dpkg-query", "-W"]:
            fmt = argv[2] if len(argv) > 2 else ""
            if "db:Status-Status" in fmt:
                return Completed(0, "installed")
            return Completed(0, version + "\n")
        if head == ["dpkg-deb", "-W"]:
            return Completed(0, "mypkg\n1.2.3\n")
        if head == ["extrepo", "enable"]:
            if callable(extrepo):
                return extrepo(argv, env, timeout)
            return Completed(0, "enabled\n")
        if head == ["extrepo", "disable"]:
            return Completed(0, "disabled\n")
        return Completed(0, "")

    return handler


def make_broker(tmp, handler=None, clock=None):
    runner = FakeRunner(handler or apt_handler())
    manifest = InstallManifest(Path(tmp) / "manifest.json")
    installer = SystemInstaller(
        manifest,
        log_dir=Path(tmp) / "logs",
        sources_dir=Path(tmp) / "sources",
        runner=runner,
        clock=clock or FakeClock(),
    )
    Path(tmp, "sources").mkdir(parents=True, exist_ok=True)
    core = InstallBrokerCore(
        installer, home=Path(tmp) / "home", log_dir=Path(tmp) / "logs"
    )
    return core, installer, runner, manifest


class NormalizePlanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def test_apt_plan_normalizes_and_sorts(self):
        plan = normalize_plan(
            {"kind": "apt", "packages": ["tree", "jq", "jq"]}, self.home
        )
        self.assertEqual(plan, {"kind": "apt", "packages": ["jq", "tree"]})

    def test_rejects_bad_package_names(self):
        for name in ("jq;id", "$(id)", "--allow-unauthenticated", "../x", "a b"):
            with self.assertRaises(ValidationError, msg=name):
                normalize_plan({"kind": "apt", "packages": [name]}, self.home)

    def test_rejects_zero_and_twenty_one_packages(self):
        with self.assertRaises(ValidationError):
            normalize_plan({"kind": "apt", "packages": []}, self.home)
        with self.assertRaises(ValidationError):
            normalize_plan(
                {"kind": "apt", "packages": [f"p{i}" for i in range(21)]},
                self.home,
            )

    def test_accepts_twenty_packages(self):
        plan = normalize_plan(
            {"kind": "apt", "packages": [f"p{i}" for i in range(20)]}, self.home
        )
        self.assertEqual(len(plan["packages"]), 20)

    def test_deb_must_be_inside_home(self):
        outside = Path(self.tmp.name) / "outside.deb"
        # outside the home dir passed to normalize_plan
        home = self.home / "home"
        home.mkdir()
        outside.write_bytes(b"deb")
        with self.assertRaises(ValidationError):
            normalize_plan({"kind": "deb", "path": str(outside)}, home)

    def test_deb_is_refused_with_containers_in_the_desktop(self):
        with tempfile.TemporaryDirectory() as home:
            package = Path(home) / "tool.deb"
            package.write_bytes(b"package")
            plan = {"kind": "deb", "path": str(package)}
            with patch.dict(os.environ, {"VIRDES_CONTAINERS": "true"}):
                with self.assertRaisesRegex(ValidationError, "VIRDES_CONTAINERS"):
                    normalize_plan(plan, Path(home))
                self.assertEqual(
                    normalize_plan({"kind": "apt", "packages": ["jq"]}, Path(home))["packages"], ["jq"]
                )
            with patch.dict(os.environ, {"VIRDES_CONTAINERS": "false"}):
                self.assertEqual(normalize_plan(plan, Path(home))["kind"], "deb")

    def test_deb_rules(self):
        home = self.home / "home"
        (home / "Downloads").mkdir(parents=True)
        good = home / "Downloads" / "tool.deb"
        good.write_bytes(b"deb")
        plan = normalize_plan({"kind": "deb", "path": str(good)}, home)
        self.assertEqual(plan["kind"], "deb")
        self.assertEqual(plan["path"], str(good.resolve()))
        self.assertRegex(plan["sha256"], r"^[0-9a-f]{64}$")

        for bad in (
            home / "Downloads" / "tool.txt",
            home / "missing.deb",
            home / "Downloads",
        ):
            with self.assertRaises(ValidationError, msg=str(bad)):
                normalize_plan({"kind": "deb", "path": str(bad)}, home)

    def test_deb_anywhere_under_home(self):
        home = self.home / "home"
        nested = home / "deep" / "dir"
        nested.mkdir(parents=True)
        deb = nested / "x.deb"
        deb.write_bytes(b"deb")
        plan = normalize_plan({"kind": "deb", "path": str(deb)}, home)
        self.assertEqual(plan["kind"], "deb")

    def test_repo_name_pattern(self):
        plan = normalize_plan({"kind": "repo", "name": "postgresql-16"}, self.home)
        self.assertEqual(plan["name"], "postgresql-16")
        for bad in ("bad name", "-lead", "", "a" * 65, "semi;colon"):
            with self.assertRaises(ValidationError, msg=bad):
                normalize_plan({"kind": "repo", "name": bad}, self.home)


class InstallManifestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.manifest = InstallManifest(Path(self.tmp.name) / "m.json")

    def test_deb_record_drops_older_same_path(self):
        old = {"kind": "deb", "path": "/home/desktop/x.deb", "sha256": "a" * 64}
        new = {"kind": "deb", "path": "/home/desktop/x.deb", "sha256": "b" * 64}
        other = {"kind": "deb", "path": "/home/desktop/y.deb", "sha256": "c" * 64}
        apt = {"kind": "apt", "packages": ["jq"]}
        self.manifest.record(old)
        self.manifest.record(other)
        self.manifest.record(apt)
        self.manifest.record(new)
        plans = self.manifest.load()
        self.assertIn(new, plans)
        self.assertNotIn(old, plans)
        self.assertIn(other, plans)
        self.assertIn(apt, plans)
        self.assertEqual(len(plans), 3)


class AptInstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_apt_install_flow_and_result(self):
        core, installer, runner, _ = make_broker(self.tmp.name)
        result = core.install({"kind": "apt", "packages": ["jq", "tree"]})

        heads = [" ".join(call["argv"][:2]) for call in runner.calls]
        self.assertEqual(heads[0], "apt-get update")
        self.assertIn("-s", runner.calls[1]["argv"])
        self.assertEqual(result["status"], "installed")
        self.assertEqual(result["versions"], {"jq": "1.6-2.1", "tree": "1.6-2.1"})
        self.assertEqual(result["diskUsed"], "12.3 MB")
        self.assertIn("seconds", result)
        self.assertIn("plan", result)
        self.assertTrue(result["log"].endswith("apt.log"))

        env = runner.calls[0]["env"]
        self.assertEqual(env["LC_ALL"], "C")
        self.assertEqual(env["DEBIAN_FRONTEND"], "noninteractive")
        real_install = [
            c for c in runner.invoked("apt-get", "install") if "-s" not in c["argv"]
        ]
        self.assertIn("DPkg::Lock::Timeout=600", real_install[0]["argv"])

    def test_apt_unchanged_status(self):
        core, _, runner, _ = make_broker(
            self.tmp.name, handler=apt_handler(install=INSTALL_UNCHANGED)
        )
        result = core.install({"kind": "apt", "packages": ["jq"]})
        self.assertEqual(result["status"], "unchanged")

    def test_lists_refresh_once_per_hour(self):
        clock = FakeClock()
        core, _, runner, _ = make_broker(self.tmp.name, clock=clock)
        core.install({"kind": "apt", "packages": ["jq"]})
        core.install({"kind": "apt", "packages": ["tree"]})
        self.assertEqual(len(runner.invoked("apt-get", "update")), 1)
        clock.value += 3601
        core.install({"kind": "apt", "packages": ["jq"]})
        self.assertEqual(len(runner.invoked("apt-get", "update")), 2)

    def test_repo_enable_forces_update_and_marks_lists_fresh(self):
        clock = FakeClock()
        core, _, runner, _ = make_broker(self.tmp.name, clock=clock)
        core.install({"kind": "repo", "name": "postgresql"})
        updates = runner.invoked("apt-get", "update")
        self.assertEqual(len(updates), 1)
        core.install({"kind": "apt", "packages": ["jq"]})
        self.assertEqual(len(runner.invoked("apt-get", "update")), 1)

    def test_unknown_package_suggestions(self):
        sim = "E: Unable to locate package postgrsql\n"
        core, _, _, _ = make_broker(self.tmp.name, handler=apt_handler(sim=sim))
        with self.assertRaises(UnknownPackageError) as ctx:
            core.install({"kind": "apt", "packages": ["postgrsql"]})
        unknown = ctx.exception.unknown
        self.assertEqual(unknown[0]["name"], "postgrsql")
        self.assertIn("postgresql", unknown[0]["suggestions"])
        self.assertIn('no package named "postgrsql"', str(ctx.exception))
        self.assertIn("close matches", str(ctx.exception))

    def test_no_candidate_also_detected(self):
        sim = "E: Package 'postgrsql' has no installation candidate\n"
        core, _, _, _ = make_broker(self.tmp.name, handler=apt_handler(sim=sim))
        with self.assertRaises(UnknownPackageError):
            core.install({"kind": "apt", "packages": ["postgrsql"]})

    def test_virtual_package_providers_are_suggested(self):
        sim = (
            "Package mail-transport-agent is a virtual package provided by:\n"
            "  postfix default-mta sendmail\n"
            "You should explicitly select one to install.\n"
            "E: Package 'mail-transport-agent' has no installation candidate\n"
        )
        core, _, _, _ = make_broker(self.tmp.name, handler=apt_handler(sim=sim))
        with self.assertRaises(UnknownPackageError) as ctx:
            core.install({"kind": "apt", "packages": ["mail-transport-agent"]})
        suggestions = ctx.exception.unknown[0]["suggestions"]
        self.assertIn("postfix", suggestions)

    def test_simulation_failure_raises_install_error(self):
        core, _, _, _ = make_broker(
            self.tmp.name,
            handler=apt_handler(sim="E: some apt failure\n"),
        )
        # rc=0 with E: line but no unknown names still fails at real install?
        # sim rc is 0 here, so install proceeds; make sim fail instead.
        def failing(argv, env, timeout):
            if argv[:2] == ["apt-get", "install"] and "-s" in argv:
                return Completed(100, "E: cannot resolve\n")
            return apt_handler()(argv, env, timeout)

        core2, _, _, _ = make_broker(self.tmp.name + "b", handler=failing)
        with self.assertRaises(install_broker.InstallError) as ctx:
            core2.install({"kind": "apt", "packages": ["jq"]})
        self.assertIn("E: cannot resolve", str(ctx.exception))
        self.assertIn("apt.log", str(ctx.exception))

    def test_install_failure_raises_install_error(self):
        def handler(argv, env, timeout):
            if argv[:2] == ["apt-get", "install"] and "-s" not in argv:
                return Completed(100, "E: dpkg blew up\n")
            return apt_handler()(argv, env, timeout)

        core, _, _, _ = make_broker(self.tmp.name, handler=handler)
        with self.assertRaises(install_broker.InstallError):
            core.install({"kind": "apt", "packages": ["jq"]})

    def test_ten_upgraded_is_not_unchanged(self):
        output = (
            "10 upgraded, 0 newly installed, 0 to remove and 0 not upgraded.\n"
            "After this operation, 1.2 MB of additional disk space will be used.\n"
        )
        core, _, _, _ = make_broker(
            self.tmp.name, handler=apt_handler(install=output)
        )
        result = core.install({"kind": "apt", "packages": ["jq"]})
        self.assertEqual(result["status"], "installed")

    def test_command_timeout_becomes_install_error(self):
        def handler(argv, env, timeout):
            if argv[:2] == ["apt-get", "install"] and "-s" not in argv:
                raise subprocess.TimeoutExpired(argv, timeout)
            return apt_handler()(argv, env, timeout)

        core, _, _, _ = make_broker(self.tmp.name, handler=handler)
        with self.assertRaises(install_broker.InstallError) as ctx:
            core.install({"kind": "apt", "packages": ["jq"]})
        self.assertIn("timed out", str(ctx.exception))
        self.assertIn("apt.log", str(ctx.exception))

    def test_read_only_queries_are_not_logged(self):
        sim = "E: Unable to locate package postgrsql\n"
        core, _, _, _ = make_broker(self.tmp.name, handler=apt_handler(sim=sim))
        with self.assertRaises(UnknownPackageError):
            core.install({"kind": "apt", "packages": ["postgrsql"]})
        log = (Path(self.tmp.name) / "logs" / "apt.log").read_text()
        self.assertNotIn("apt-cache", log)
        self.assertNotIn("dpkg-query", log)
        self.assertIn("apt-get update", log)
        self.assertIn("apt-get install", log)

    def test_package_names_cache_cleared_by_update(self):
        calls = []

        def sim(argv, env, timeout):
            return apt_handler(sim="E: Unable to locate package zzz\n")(argv, env, timeout)

        clock = FakeClock()
        core, _, runner, _ = make_broker(self.tmp.name, handler=sim, clock=clock)
        for _ in range(2):
            with self.assertRaises(UnknownPackageError):
                core.install({"kind": "apt", "packages": ["zzz"]})
        self.assertEqual(len(runner.invoked("apt-cache", "pkgnames")), 1)
        # a repo enable forces apt-get update, which must drop the cache
        core.install({"kind": "repo", "name": "postgresql"})
        with self.assertRaises(UnknownPackageError):
            core.install({"kind": "apt", "packages": ["zzz"]})
        self.assertEqual(len(runner.invoked("apt-cache", "pkgnames")), 2)

    def test_record_and_log_survive_oserror_but_event_broadcasts(self):
        core, _, _, _ = make_broker(self.tmp.name)
        log_dir = Path(self.tmp.name) / "logs"
        watcher = core.subscribe()
        log_dir.mkdir(parents=True, exist_ok=True)
        log_dir.chmod(0o555)
        self.addCleanup(log_dir.chmod, 0o755)
        result = core.install({"kind": "apt", "packages": ["jq"]})
        self.assertEqual(result["status"], "installed")
        event = watcher.get_nowait()
        self.assertEqual(event["kind"], "install.completed")
        self.assertFalse((log_dir / "installs.jsonl").exists())

    def test_no_shell_true_anywhere(self):
        core, _, runner, _ = make_broker(self.tmp.name)
        core.install({"kind": "apt", "packages": ["jq"]})
        for call in runner.calls:
            self.assertIsInstance(call["argv"], list)
            self.assertNotIn("shell", call)


class DebInstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        self.deb = self.home / "tool.deb"
        self.deb.write_bytes(b"deb")

    def _plan(self):
        return normalize_plan({"kind": "deb", "path": str(self.deb)}, self.home)

    def test_deb_install_reports_package_name(self):
        def handler(argv, env, timeout):
            head = argv[:2]
            if head == ["dpkg-deb", "-W"]:
                return Completed(0, "mypkg\n1.2.3\n")
            if head == ["dpkg-query", "-W"]:
                fmt = argv[2]
                if "db:Status-Status" in fmt:
                    return Completed(1, "")
                return Completed(0, "1.2.3\n")
            return apt_handler()(argv, env, timeout)

        core, installer, runner, _ = make_broker(self.tmp.name, handler=handler)
        # point broker home at our temp home
        core.home = self.home
        result = core.install(self._plan())
        self.assertEqual(result["status"], "installed")
        self.assertEqual(result["versions"], {"mypkg": "1.2.3"})
        install_calls = [
            c for c in runner.invoked("apt-get", "install") if "-s" not in c["argv"]
        ]
        argv = install_calls[0]["argv"]
        self.assertEqual(argv[-1], str(self.deb.resolve()))
        self.assertIn("--reinstall", argv)
        self.assertIn("--allow-downgrades", argv)

    def test_deb_same_version_reinstalls_until_plan_recorded(self):
        def handler(argv, env, timeout):
            head = argv[:2]
            if head == ["dpkg-deb", "-W"]:
                return Completed(0, "mypkg\n1.2.3\n")
            if head == ["dpkg-query", "-W"]:
                fmt = argv[2]
                if "db:Status-Status" in fmt:
                    return Completed(0, "installed")
                return Completed(0, "1.2.3\n")
            if head == ["apt-get", "install"] and "-s" not in argv:
                return Completed(0, INSTALL_OK)
            return apt_handler()(argv, env, timeout)

        core, _, runner, _ = make_broker(self.tmp.name, handler=handler)
        core.home = self.home
        plan = self._plan()
        # Same package+version but the plan is not in the manifest yet:
        # a rebuilt .deb must be reinstalled, not reported unchanged.
        first = core.install(plan)
        self.assertEqual(first["status"], "installed")
        installs_after_first = len(
            [c for c in runner.invoked("apt-get", "install") if "-s" not in c["argv"]]
        )
        second = core.install(plan)
        self.assertEqual(second["status"], "unchanged")
        installs_after_second = len(
            [c for c in runner.invoked("apt-get", "install") if "-s" not in c["argv"]]
        )
        self.assertEqual(installs_after_second, installs_after_first)


class RepoInstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_enable_then_update(self):
        core, _, runner, _ = make_broker(self.tmp.name)
        result = core.install({"kind": "repo", "name": "postgresql"})
        self.assertEqual(result["status"], "installed")
        self.assertEqual(result["versions"], {})
        self.assertIsNone(result["diskUsed"])
        self.assertTrue(runner.invoked("extrepo", "enable"))
        self.assertTrue(runner.invoked("apt-get", "update"))

    def test_unchanged_when_sources_file_exists(self):
        core, _, runner, _ = make_broker(self.tmp.name)
        sources = Path(self.tmp.name) / "sources"
        (sources / "extrepo_postgresql.sources").write_text("Types: deb\n")
        result = core.install({"kind": "repo", "name": "postgresql"})
        self.assertEqual(result["status"], "unchanged")
        self.assertFalse(runner.invoked("extrepo", "enable"))

    def test_disabled_repo_is_not_unchanged(self):
        core, _, runner, _ = make_broker(self.tmp.name)
        sources = Path(self.tmp.name) / "sources"
        (sources / "extrepo_postgresql.sources").write_text(
            "Types: deb\nEnabled: no\n"
        )
        result = core.install({"kind": "repo", "name": "postgresql"})
        self.assertEqual(result["status"], "installed")
        self.assertTrue(runner.invoked("extrepo", "enable"))

    def test_repo_enabled_check_case_insensitive(self):
        sources = Path(self.tmp.name) / "sources"
        sources.mkdir(parents=True, exist_ok=True)
        path = sources / "extrepo_pg.sources"
        path.write_text("Enabled: NO\n")
        self.assertFalse(install_broker.SystemInstaller._repo_enabled(path))
        path.write_text("Enabled: yes\n")
        self.assertTrue(install_broker.SystemInstaller._repo_enabled(path))

    def test_unknown_repo_name(self):
        def extrepo(argv, env, timeout):
            return Completed(1, "Repository 'nosuch' does not exist\n")

        core, _, _, _ = make_broker(
            self.tmp.name, handler=apt_handler(extrepo=extrepo)
        )
        with self.assertRaises(ValidationError) as ctx:
            core.install({"kind": "repo", "name": "nosuch"})
        self.assertIn('no extrepo repository named "nosuch"', str(ctx.exception))
        self.assertIn("extrepo search WORD", str(ctx.exception))

    def test_extrepo_timeout_retries_then_succeeds(self):
        attempts = []

        def extrepo(argv, env, timeout):
            attempts.append(timeout)
            if len(attempts) < 3:
                raise subprocess.TimeoutExpired(argv, timeout)
            return Completed(0, "enabled\n")

        core, _, _, _ = make_broker(
            self.tmp.name, handler=apt_handler(extrepo=extrepo)
        )
        result = core.install({"kind": "repo", "name": "postgresql"})
        self.assertEqual(result["status"], "installed")
        self.assertEqual(len(attempts), 3)
        self.assertTrue(all(t == 20 for t in attempts))

    def test_extrepo_timeout_exhausts_attempts(self):
        def extrepo(argv, env, timeout):
            raise subprocess.TimeoutExpired(argv, timeout)

        core, _, _, _ = make_broker(
            self.tmp.name, handler=apt_handler(extrepo=extrepo)
        )
        with self.assertRaises(install_broker.InstallError):
            core.install({"kind": "repo", "name": "postgresql"})

    def test_update_failure_disables_repo(self):
        def update():
            return Completed(100, "E: failed to fetch\n")

        core, _, runner, _ = make_broker(
            self.tmp.name, handler=apt_handler(update=update)
        )
        with self.assertRaises(install_broker.InstallError):
            core.install({"kind": "repo", "name": "postgresql"})
        self.assertTrue(runner.invoked("extrepo", "disable"))


class EventAndWatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_completed_event_written_once(self):
        core, _, _, _ = make_broker(self.tmp.name)
        core.install({"kind": "apt", "packages": ["jq"]})
        lines = (Path(self.tmp.name) / "logs" / "installs.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 1)
        entry = json.loads(lines[0])
        self.assertEqual(entry["kind"], "install.completed")
        self.assertEqual(entry["title"], "Installed jq 1.6-2.1")
        self.assertIn("time", entry)

    def test_unchanged_event_title(self):
        core, _, _, _ = make_broker(
            self.tmp.name, handler=apt_handler(install=INSTALL_UNCHANGED)
        )
        core.install({"kind": "apt", "packages": ["jq"]})
        entry = json.loads(
            (Path(self.tmp.name) / "logs" / "installs.jsonl").read_text().splitlines()[0]
        )
        self.assertEqual(entry["title"], "Already installed: jq 1.6-2.1")

    def test_failed_event_and_jsonl(self):
        def handler(argv, env, timeout):
            if argv[:2] == ["apt-get", "install"] and "-s" not in argv:
                return Completed(100, "E: boom\n")
            return apt_handler()(argv, env, timeout)

        core, _, _, _ = make_broker(self.tmp.name, handler=handler)
        with self.assertRaises(install_broker.InstallError):
            core.install({"kind": "apt", "packages": ["jq"]})
        lines = (Path(self.tmp.name) / "logs" / "installs.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 1)
        entry = json.loads(lines[0])
        self.assertEqual(entry["kind"], "install.failed")
        self.assertTrue(entry["title"].startswith("Install failed:"))

    def test_report_validation_and_event(self):
        core, _, _, _ = make_broker(self.tmp.name)
        with self.assertRaises(ValidationError):
            core.report({"tool": "bad;tool", "version": None, "status": "installed", "seconds": 1})
        with self.assertRaises(ValidationError):
            core.report({"tool": "go", "version": None, "status": "bogus", "seconds": 1})
        with self.assertRaises(ValidationError):
            core.report({"tool": "go", "version": None, "status": "installed", "seconds": -1})
        result = core.report(
            {"tool": "go", "version": "1.27.5", "status": "installed", "seconds": 11.2}
        )
        self.assertEqual(result["status"], "ok")
        entry = json.loads(
            (Path(self.tmp.name) / "logs" / "installs.jsonl").read_text().splitlines()[0]
        )
        self.assertEqual(entry["kind"], "install.completed")
        self.assertEqual(entry["title"], "Installed go 1.27.5 with mise")

    def test_parallel_installs_serialize(self):
        active = {"count": 0, "max": 0}
        guard = threading.Lock()

        base = apt_handler()

        def tracked(argv, env, timeout):
            with guard:
                active["count"] += 1
                active["max"] = max(active["max"], active["count"])
            try:
                time.sleep(0.02)
                return base(argv, env, timeout)
            finally:
                with guard:
                    active["count"] -= 1

        runner = FakeRunner(tracked)
        manifest = InstallManifest(Path(self.tmp.name) / "m.json")
        installer = SystemInstaller(
            manifest,
            log_dir=Path(self.tmp.name) / "logs",
            sources_dir=Path(self.tmp.name) / "sources",
            runner=runner,
            clock=FakeClock(),
        )
        Path(self.tmp.name, "sources").mkdir(exist_ok=True)

        core = InstallBrokerCore(
            installer, home=Path(self.tmp.name), log_dir=Path(self.tmp.name) / "logs"
        )
        threads = [
            threading.Thread(
                target=core.install, args=({"kind": "apt", "packages": [f"p{i}"]},)
            )
            for i in range(4)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(active["max"], 1)

    def test_watch_receives_events_over_socket(self):
        core, _, _, _ = make_broker(self.tmp.name)
        sock_path = str(Path(self.tmp.name) / "broker.sock")
        server = socketserver.ThreadingUnixStreamServer(sock_path, BrokerRequestHandler)
        server.daemon_threads = True
        server.core = core
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(5)
        client.connect(sock_path)
        client.sendall(b'{"action":"watch"}\n')
        lines = client.makefile("rb")
        hello = json.loads(lines.readline())
        self.assertEqual(hello["data"]["status"], "watching")

        core.report({"tool": "go", "version": "1.27.5", "status": "installed", "seconds": 1})
        event = json.loads(lines.readline())
        self.assertEqual(event["kind"], "install.completed")
        self.assertEqual(event["title"], "Installed go 1.27.5 with mise")
        client.close()

    def test_watch_subscribes_before_it_answers(self):
        subscribed = []
        handler = BrokerRequestHandler.__new__(BrokerRequestHandler)
        watcher = queue.Queue()

        class Output:
            def write(self, data):
                self.first = json.loads(data)
                subscribed.append("answer")
                raise OSError("the client left")

        handler.wfile = Output()
        handler.server = SimpleNamespace(core=SimpleNamespace(
            subscribe=lambda: subscribed.append("subscribe") or watcher,
            unsubscribe=lambda gone: subscribed.append("unsubscribe"),
        ))
        handler._watch()
        self.assertEqual(handler.wfile.first["data"]["status"], "watching")
        self.assertEqual(subscribed, ["subscribe", "answer", "unsubscribe"])

    def test_socket_roundtrip_and_error_shape(self):
        core, _, _, _ = make_broker(self.tmp.name)
        sock_path = str(Path(self.tmp.name) / "broker.sock")
        server = socketserver.ThreadingUnixStreamServer(sock_path, BrokerRequestHandler)
        server.daemon_threads = True
        server.core = core
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def exchange(document):
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.settimeout(5)
            client.connect(sock_path)
            client.sendall(json.dumps(document).encode() + b"\n")
            reply = json.loads(client.makefile("rb").readline())
            client.close()
            return reply

        reply = exchange({"action": "health"})
        self.assertTrue(reply["ok"])
        self.assertEqual(reply["data"]["status"], "ok")

        reply = exchange({"action": "install", "plan": {"kind": "apt", "packages": []}})
        self.assertFalse(reply["ok"])
        self.assertEqual(reply["error"]["code"], "ValidationError")

        reply = exchange({"action": "bogus"})
        self.assertFalse(reply["ok"])


if __name__ == "__main__":
    unittest.main()
