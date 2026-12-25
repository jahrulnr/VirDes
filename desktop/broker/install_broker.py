#!/usr/bin/env python3
"""Root broker for agent-requested package and toolchain installs."""

from __future__ import annotations

import argparse
import datetime
import difflib
import grp
import hashlib
import json
import os
import queue
import re
import socketserver
import subprocess
import threading
import time
from pathlib import Path


class BrokerError(Exception):
    pass


class ValidationError(BrokerError):
    pass


class InstallError(BrokerError):
    pass


class UnknownPackageError(BrokerError):
    def __init__(self, unknown: list[dict[str, object]]) -> None:
        self.unknown = unknown
        parts: list[str] = []
        for entry in unknown:
            name = str(entry.get("name", ""))
            suggestions = [str(item) for item in entry.get("suggestions", [])]
            part = f'no package named "{name}"'
            if suggestions:
                part += "; close matches: " + ", ".join(suggestions)
            parts.append(part)
        super().__init__("; ".join(parts))


PACKAGE_PATTERN = re.compile(r"^[a-z0-9][a-z0-9+.-]{0,127}(?::[a-z0-9]+)?$")
REPO_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.+-]{0,63}$")
REPORT_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+/:@-]{0,127}$")

UPDATE_INTERVAL_SECONDS = 3600.0
LOG_LIMIT_BYTES = 5 * 1024 * 1024
EXT_REPO_ATTEMPTS = 4
EXT_REPO_TIMEOUT_SECONDS = 20
MAX_SUGGESTIONS = 5


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def normalize_plan(plan: object, home: Path) -> dict[str, object]:
    if not isinstance(plan, dict):
        raise ValidationError("plan must be an object")
    if plan.get("kind") == "apt":
        packages = plan.get("packages")
        if not isinstance(packages, list) or not 1 <= len(packages) <= 20:
            raise ValidationError("packages must contain between 1 and 20 names")
        if not all(isinstance(name, str) and PACKAGE_PATTERN.fullmatch(name) for name in packages):
            raise ValidationError("a package name is invalid")
        return {"kind": "apt", "packages": sorted(set(packages))}
    if plan.get("kind") == "deb":
        # Its scripts run as root. With containers in the desktop, root in the
        # desktop could take over the user's computer; see README.md.
        if os.environ.get("VIRDES_CONTAINERS") == "true":
            raise ValidationError(
                "local .deb files are refused in a desktop with containers turned on"
                " (VIRDES_CONTAINERS); use a Debian package or repo:NAME instead"
            )
        raw_path = plan.get("path")
        if not isinstance(raw_path, str):
            raise ValidationError("path must be a string")
        try:
            root = Path(home).resolve(strict=True)
            package = Path(raw_path).resolve(strict=True)
            package.relative_to(root)
        except (FileNotFoundError, RuntimeError, ValueError):
            raise ValidationError("deb must be a file inside the desktop home") from None
        if (
            not package.is_file()
            or package.suffix.lower() != ".deb"
            or not 0 < package.stat().st_size <= 2 * 1024 * 1024 * 1024
        ):
            raise ValidationError("deb must be a regular .deb file inside the desktop home")
        return {"kind": "deb", "path": str(package), "sha256": sha256_file(package)}
    if plan.get("kind") == "repo":
        name = plan.get("name")
        if not isinstance(name, str) or not REPO_PATTERN.fullmatch(name):
            raise ValidationError("repo name is invalid")
        return {"kind": "repo", "name": name}
    raise ValidationError("kind must be apt, deb, or repo")


class InstallManifest:
    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> list[dict[str, object]]:
        if not self.path.exists():
            return []
        try:
            document = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as error:
            raise BrokerError("install manifest is unreadable") from error
        plans = document.get("plans", []) if isinstance(document, dict) else []
        return plans if isinstance(plans, list) else []

    def record(self, plan: dict[str, object]) -> None:
        plans = self.load()
        if plan.get("kind") == "deb":
            # A rebuilt .deb at the same path supersedes earlier digests;
            # keeping them would make replay fail on a stale sha256.
            plans = [
                saved
                for saved in plans
                if not (
                    isinstance(saved, dict)
                    and saved.get("kind") == "deb"
                    and saved.get("path") == plan.get("path")
                )
            ]
        if plan in plans:
            return
        plans.append(plan)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps({"version": 1, "plans": plans}, indent=2) + "\n",
            encoding="utf-8",
        )
        os.chmod(temporary, 0o644)
        temporary.replace(self.path)


class SystemInstaller:
    """Runs apt/dpkg/extrepo commands as root; the only mutating component."""

    def __init__(
        self,
        manifest: InstallManifest,
        *,
        log_dir: Path = Path("/var/log/virdes-install"),
        sources_dir: Path = Path("/etc/apt/sources.list.d"),
        runner=None,
        clock=time.monotonic,
    ) -> None:
        self.manifest = manifest
        self.log_dir = Path(log_dir)
        self.sources_dir = Path(sources_dir)
        self._runner = runner or self._default_runner
        self._clock = clock
        self._lock = threading.Lock()
        self._last_update: float | None = None
        self._pkg_cache: list[str] | None = None
        self._apt_log = self.log_dir / "apt.log"

    @staticmethod
    def _default_runner(argv: list[str], *, env: dict, timeout: float):
        return subprocess.run(
            argv,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=timeout,
            check=False,
        )

    def _environment(self) -> dict[str, str]:
        environment = os.environ.copy()
        environment["LC_ALL"] = "C"
        environment["DEBIAN_FRONTEND"] = "noninteractive"
        return environment

    def _log(self, text: str) -> None:
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            with self._apt_log.open("a", encoding="utf-8") as handle:
                handle.write(text)
                if not text.endswith("\n"):
                    handle.write("\n")
        except OSError:
            pass

    def _run(
        self, argv: list[str], timeout: float = 900, *, log: bool = True,
        raise_timeout: bool = False,
    ):
        try:
            process = self._runner(list(argv), env=self._environment(), timeout=timeout)
        except subprocess.TimeoutExpired:
            self._log(f"$ {' '.join(argv)}\n[timed out after {timeout} seconds]")
            if raise_timeout:
                raise
            command = " ".join(str(part) for part in argv[:2])
            raise InstallError(
                f"{command} timed out (log: {self._apt_log})"
            ) from None
        output = process.stdout or ""
        if log:
            self._log(f"$ {' '.join(argv)}\n{output}")
        return process

    @staticmethod
    def _output(process) -> str:
        return process.stdout or ""

    def _failure_message(self, label: str, process) -> str:
        detail = label
        for line in self._output(process).splitlines():
            if line.startswith("E:"):
                detail = line.strip()
                break
        return f"{detail} (log: {self._apt_log})"

    def _maybe_update(self, *, force: bool = False) -> None:
        now = self._clock()
        if (
            not force
            and self._last_update is not None
            and now - self._last_update < UPDATE_INTERVAL_SECONDS
        ):
            return
        process = self._run(["apt-get", "update"])
        if process.returncode != 0:
            raise InstallError(self._failure_message("apt-get update", process))
        self._last_update = now
        self._pkg_cache = None

    # -- apt -----------------------------------------------------------------

    _UNABLE_RE = re.compile(r"Unable to locate package (\S+)")
    _NO_CANDIDATE_RE = re.compile(r"Package '([^']+)' has no installation candidate")
    _VIRTUAL_RE = re.compile(r"Package (\S+) is a virtual package provided by:")
    _DISK_RE = re.compile(
        r"After this operation, ([0-9][0-9.,]* [A-Za-z]+) of additional disk space"
    )

    @classmethod
    def _unknown_names(cls, output: str) -> list[str]:
        names: list[str] = []
        for match in cls._UNABLE_RE.finditer(output):
            names.append(match.group(1))
        for match in cls._NO_CANDIDATE_RE.finditer(output):
            names.append(match.group(1))
        return list(dict.fromkeys(names))

    @classmethod
    def _virtual_providers(cls, output: str) -> dict[str, list[str]]:
        providers: dict[str, list[str]] = {}
        lines = output.splitlines()
        for index, line in enumerate(lines):
            match = cls._VIRTUAL_RE.search(line)
            if not match:
                continue
            name = match.group(1).strip("'")
            offered: list[str] = []
            cursor = index + 1
            while cursor < len(lines) and lines[cursor][:1] in {" ", "\t"}:
                offered.extend(lines[cursor].split())
                cursor += 1
            providers[name] = offered
        return providers

    def _apt_cache_names(self) -> list[str]:
        if self._pkg_cache is None:
            process = self._run(["apt-cache", "pkgnames"], timeout=120, log=False)
            if process.returncode != 0:
                self._pkg_cache = []
            else:
                self._pkg_cache = [
                    line.strip()
                    for line in self._output(process).splitlines()
                    if line.strip()
                ]
        return self._pkg_cache

    def _unknown_details(
        self, names: list[str], simulation_output: str
    ) -> list[dict[str, object]]:
        providers = self._virtual_providers(simulation_output)
        pool = self._apt_cache_names()
        details: list[dict[str, object]] = []
        for name in names:
            if name in providers:
                # a virtual package: apt itself lists the providers to pick
                suggestions = providers[name][:MAX_SUGGESTIONS]
            else:
                suggestions = list(
                    dict.fromkeys(
                        difflib.get_close_matches(name, pool, n=MAX_SUGGESTIONS)
                    )
                )[:MAX_SUGGESTIONS]
            details.append({"name": name, "suggestions": suggestions})
        return details

    def _versions(self, packages: list[str]) -> dict[str, str]:
        versions: dict[str, str] = {}
        for name in packages:
            process = self._run(
                ["dpkg-query", "-W", "-f=${Version}", name], log=False
            )
            version = self._output(process).strip()
            if process.returncode == 0 and version:
                versions[name] = version.splitlines()[0]
        return versions

    @staticmethod
    def _disk_used(output: str) -> str | None:
        match = SystemInstaller._DISK_RE.search(output)
        return match.group(1) if match else None

    def _install_apt(self, plan: dict[str, object]) -> dict[str, object]:
        packages = [str(name) for name in plan["packages"]]
        self._maybe_update()
        simulation = self._run(
            [
                "apt-get",
                "install",
                "-s",
                "-y",
                "--no-install-recommends",
                "--",
                *packages,
            ]
        )
        simulation_output = self._output(simulation)
        unknown = self._unknown_names(simulation_output)
        if unknown:
            raise UnknownPackageError(
                self._unknown_details(unknown, simulation_output)
            )
        if simulation.returncode != 0:
            raise InstallError(self._failure_message("apt-get install", simulation))
        process = self._run(
            [
                "apt-get",
                "install",
                "-y",
                "--no-install-recommends",
                "-o",
                "DPkg::Lock::Timeout=600",
                "--",
                *packages,
            ]
        )
        output = self._output(process)
        if process.returncode != 0:
            raise InstallError(self._failure_message("apt-get install", process))
        status = (
            "unchanged"
            if re.search(r"(?m)^0 upgraded, 0 newly installed", output)
            else "installed"
        )
        return {
            "status": status,
            "versions": self._versions(packages),
            "diskUsed": self._disk_used(output) or self._disk_used(simulation_output),
        }

    # -- deb -----------------------------------------------------------------

    def _deb_fields(self, path: str) -> tuple[str, str]:
        process = self._run(
            [
                "dpkg-deb",
                "-W",
                "--showformat=${Package}\n${Version}\n",
                path,
            ],
            log=False,
        )
        fields = [
            line.strip()
            for line in self._output(process).splitlines()
            if line.strip()
        ]
        if process.returncode != 0 or len(fields) < 2:
            raise InstallError(self._failure_message("dpkg-deb", process))
        return fields[0], fields[1]

    def _installed_version(self, name: str) -> str | None:
        process = self._run(
            ["dpkg-query", "-W", "-f=${Version}", name], log=False
        )
        if process.returncode != 0:
            return None
        version = self._output(process).strip()
        return version.splitlines()[0] if version else None

    def _is_installed(self, name: str) -> bool:
        process = self._run(
            ["dpkg-query", "-W", "-f=${db:Status-Status}", name], log=False
        )
        return (
            process.returncode == 0
            and self._output(process).strip() == "installed"
        )

    def _install_deb(self, plan: dict[str, object]) -> dict[str, object]:
        path = str(plan["path"])
        name, deb_version = self._deb_fields(path)
        # Same version alone is not "unchanged": an agent may rebuild the
        # .deb at the same path. Only skip when this exact plan (path and
        # sha256) is already recorded and that version is installed.
        already_recorded = plan in self.manifest.load()
        if (
            already_recorded
            and self._is_installed(name)
            and self._installed_version(name) == deb_version
        ):
            return {
                "status": "unchanged",
                "versions": {name: deb_version},
                "diskUsed": None,
            }
        self._maybe_update()
        process = self._run(
            [
                "apt-get",
                "install",
                "-y",
                "--no-install-recommends",
                "--reinstall",
                "--allow-downgrades",
                "-o",
                "DPkg::Lock::Timeout=600",
                "--",
                path,
            ]
        )
        output = self._output(process)
        if process.returncode != 0:
            raise InstallError(self._failure_message("apt-get install", process))
        installed = self._installed_version(name) or deb_version
        return {
            "status": "installed",
            "versions": {name: installed},
            "diskUsed": self._disk_used(output),
        }

    # -- repo ----------------------------------------------------------------

    def _repo_sources(self, name: str) -> Path:
        return self.sources_dir / f"extrepo_{name}.sources"

    @staticmethod
    def _repo_enabled(path: Path) -> bool:
        # extrepo disable keeps the sources file and only flips "Enabled: no".
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return False
        return not any(
            re.match(r"^Enabled:\s*no\s*$", line, re.IGNORECASE) for line in lines
        )

    def _install_repo(self, plan: dict[str, object]) -> dict[str, object]:
        name = str(plan["name"])
        sources = self._repo_sources(name)
        if sources.exists() and self._repo_enabled(sources):
            return {"status": "unchanged", "versions": {}, "diskUsed": None}
        enabled = False
        for _ in range(EXT_REPO_ATTEMPTS):
            try:
                process = self._run(
                    ["extrepo", "enable", name],
                    timeout=EXT_REPO_TIMEOUT_SECONDS,
                    raise_timeout=True,
                )
            except subprocess.TimeoutExpired:
                continue
            if process.returncode == 0:
                enabled = True
                break
            if "does not exist" in self._output(process):
                raise ValidationError(
                    f'no extrepo repository named "{name}"; '
                    "look for one with: extrepo search WORD"
                )
            raise InstallError(self._failure_message("extrepo enable", process))
        if not enabled:
            raise InstallError(
                f"extrepo enable {name} timed out after "
                f"{EXT_REPO_ATTEMPTS} attempts (log: {self._apt_log})"
            )
        process = self._run(["apt-get", "update"])
        if process.returncode != 0:
            self._run(["extrepo", "disable", name], timeout=60)
            raise InstallError(self._failure_message("apt-get update", process))
        self._last_update = self._clock()
        self._pkg_cache = None
        return {"status": "installed", "versions": {}, "diskUsed": None}

    # -- shared ---------------------------------------------------------------

    def install(self, plan: dict[str, object], *, record: bool = True) -> dict[str, object]:
        with self._lock:
            started = self._clock()
            kind = plan["kind"]
            if kind == "apt":
                data = self._install_apt(plan)
            elif kind == "deb":
                data = self._install_deb(plan)
            else:
                data = self._install_repo(plan)
            data["seconds"] = round(max(0.0, self._clock() - started), 1)
            data["plan"] = plan
            data["log"] = str(self._apt_log)
            if record:
                self.manifest.record(plan)
            return data

    def satisfied(self, plan: dict[str, object]) -> bool:
        """True when a recorded plan needs no network work to be satisfied."""
        kind = plan["kind"]
        try:
            if kind == "apt":
                return all(
                    self._is_installed(str(name))
                    for name in plan["packages"]
                )
            if kind == "repo":
                sources = self._repo_sources(str(plan["name"]))
                return sources.exists() and self._repo_enabled(sources)
            try:
                name, deb_version = self._deb_fields(str(plan["path"]))
            except InstallError:
                return False
            return (
                self._is_installed(name)
                and self._installed_version(name) == deb_version
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return False


class InstallBrokerCore:
    def __init__(
        self,
        installer: SystemInstaller,
        *,
        home: Path = Path("/home/desktop"),
        log_dir: Path = Path("/var/log/virdes-install"),
    ) -> None:
        self.installer = installer
        self.home = Path(home)
        self.log_dir = Path(log_dir)
        self._jsonl = self.log_dir / "installs.jsonl"
        self._watchers: list[queue.Queue] = []
        self._watch_lock = threading.Lock()

    # -- events ---------------------------------------------------------------

    def subscribe(self) -> queue.Queue:
        watcher: queue.Queue = queue.Queue(maxsize=1000)
        with self._watch_lock:
            self._watchers.append(watcher)
        return watcher

    def unsubscribe(self, watcher: queue.Queue) -> None:
        with self._watch_lock:
            if watcher in self._watchers:
                self._watchers.remove(watcher)

    def _broadcast(self, event: dict[str, object]) -> None:
        with self._watch_lock:
            for watcher in self._watchers:
                try:
                    watcher.put_nowait(event)
                except queue.Full:
                    pass

    def _record(self, kind: str, title: str, detail: dict[str, object]) -> None:
        entry = {
            "time": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "kind": kind,
            "title": title,
            "detail": detail,
        }
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            with self._jsonl.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, separators=(",", ":")) + "\n")
        except OSError:
            pass
        self._broadcast({"kind": kind, "title": title, "detail": detail})

    @staticmethod
    def _rotate(path: Path) -> None:
        try:
            if path.stat().st_size > LOG_LIMIT_BYTES:
                path.rename(path.with_name(path.name + ".1"))
        except OSError:
            pass

    def _rotate_logs(self) -> None:
        self._rotate(self.log_dir / "apt.log")
        self._rotate(self._jsonl)

    # -- actions ---------------------------------------------------------------

    @staticmethod
    def _failure_title(plan: dict[str, object]) -> str:
        if plan["kind"] == "apt":
            return "Install failed: " + ", ".join(str(n) for n in plan["packages"])
        if plan["kind"] == "deb":
            return f"Install failed: {plan['path']}"
        return f"Install failed: {plan['name']}"

    @staticmethod
    def _completed_event(
        plan: dict[str, object], result: dict[str, object]
    ) -> tuple[str, str, dict[str, object]]:
        status = str(result.get("status"))
        versions = result.get("versions") or {}
        if plan["kind"] == "repo":
            title = f"Enabled repository {plan['name']}"
        elif plan["kind"] == "deb":
            items = list(versions.items())
            if items and items[0][1]:
                label = f"{items[0][0]} {items[0][1]}"
            elif items:
                label = str(items[0][0])
            else:
                label = str(plan["path"])
            title = (
                f"Already installed: {label}"
                if status == "unchanged"
                else f"Installed {label}"
            )
        else:
            labels = [
                f"{name} {versions[name]}" if name in versions else str(name)
                for name in plan["packages"]
            ]
            joined = ", ".join(labels)
            title = (
                f"Already installed: {joined}"
                if status == "unchanged"
                else f"Installed {joined}"
            )
        detail = {
            "plan": plan,
            "versions": versions,
            "status": status,
            "seconds": result.get("seconds"),
            "diskUsed": result.get("diskUsed"),
        }
        return "install.completed", title, detail

    def install(self, raw_plan: object) -> dict[str, object]:
        plan = normalize_plan(raw_plan, self.home)
        self._rotate_logs()
        started = time.monotonic()
        try:
            result = self.installer.install(plan)
        except Exception as error:
            detail = {
                "plan": plan,
                "status": "failed",
                "message": str(error),
                "seconds": round(max(0.0, time.monotonic() - started), 1),
            }
            self._record("install.failed", self._failure_title(plan), detail)
            raise
        kind, title, detail = self._completed_event(plan, result)
        self._record(kind, title, detail)
        return result

    def report(self, raw: object) -> dict[str, object]:
        if not isinstance(raw, dict):
            raise ValidationError("report must be an object")
        tool = raw.get("tool")
        version = raw.get("version")
        status = raw.get("status")
        seconds = raw.get("seconds")
        if not isinstance(tool, str) or not REPORT_PATTERN.fullmatch(tool):
            raise ValidationError("tool is invalid")
        if version is not None and (
            not isinstance(version, str) or not REPORT_PATTERN.fullmatch(version)
        ):
            raise ValidationError("version is invalid")
        if status not in {"installed", "unchanged", "failed"}:
            raise ValidationError("status must be installed, unchanged, or failed")
        if (
            isinstance(seconds, bool)
            or not isinstance(seconds, (int, float))
            or seconds < 0
        ):
            raise ValidationError("seconds must be a non-negative number")
        message = raw.get("message")
        if status == "installed":
            kind = "install.completed"
            title = (
                f"Installed {tool} {version} with mise"
                if version
                else f"Installed {tool} with mise"
            )
        elif status == "unchanged":
            kind = "install.completed"
            title = (
                f"Already installed: {tool} {version}"
                if version
                else f"Already installed: {tool}"
            )
        else:
            kind = "install.failed"
            title = f"Install failed: {tool}"
        detail: dict[str, object] = {
            "tool": tool,
            "version": version,
            "status": status,
            "seconds": seconds,
        }
        if isinstance(message, str) and message:
            detail["message"] = message
        self._record(kind, title, detail)
        return {"status": "ok"}


class BrokerRequestHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        try:
            raw = self.rfile.readline(65537)
            if not raw or len(raw) > 65536:
                raise ValidationError("request is empty or too large")
            request = json.loads(raw)
            if not isinstance(request, dict):
                raise ValidationError("request must be a JSON object")
            if request.get("action") == "watch":
                self._watch()
                return
            result = self._dispatch(request)
            response = {"ok": True, "data": result}
        except (BrokerError, json.JSONDecodeError) as error:
            error_body: dict[str, object] = {
                "code": type(error).__name__,
                "message": str(error),
            }
            if isinstance(error, UnknownPackageError):
                error_body["unknown"] = error.unknown
            response = {"ok": False, "error": error_body}
        except Exception:
            response = {
                "ok": False,
                "error": {"code": "INTERNAL_ERROR", "message": "install broker failed"},
            }
        self.wfile.write(json.dumps(response).encode("utf-8") + b"\n")

    def _dispatch(self, request: dict[str, object]) -> dict[str, object]:
        action = request.get("action")
        core: InstallBrokerCore = self.server.core  # type: ignore[attr-defined]
        if action == "install":
            return core.install(request.get("plan"))
        if action == "report":
            return core.report(request)
        if action == "health":
            return {"status": "ok"}
        raise ValidationError("unsupported broker action")

    def _watch(self) -> None:
        self.wfile.write(
            json.dumps({"ok": True, "data": {"status": "watching"}}).encode("utf-8")
            + b"\n"
        )
        self.wfile.flush()
        core: InstallBrokerCore = self.server.core  # type: ignore[attr-defined]
        watcher = core.subscribe()
        try:
            while True:
                try:
                    event = watcher.get(timeout=20)
                except queue.Empty:
                    event = {"kind": "heartbeat"}
                try:
                    self.wfile.write(
                        json.dumps(event, separators=(",", ":")).encode("utf-8")
                        + b"\n"
                    )
                    self.wfile.flush()
                except OSError:
                    return
        finally:
            core.unsubscribe(watcher)


class BrokerServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, path: str, core: InstallBrokerCore, group: str = "virdesaccess") -> None:
        Path(path).unlink(missing_ok=True)
        self.core = core
        super().__init__(path, BrokerRequestHandler)
        os.chown(path, 0, grp.getgrnam(group).gr_gid)
        os.chmod(path, 0o660)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--socket", default="/run/virdes-install/installer.sock")
    parser.add_argument("--group", default="virdesaccess")
    parser.add_argument("--manifest", default="/var/lib/virdes/install-manifest.json")
    parser.add_argument("--home", default="/home/desktop")
    parser.add_argument("--log-dir", default="/var/log/virdes-install")
    args = parser.parse_args()
    home = Path(args.home)
    log_dir = Path(args.log_dir)
    manifest = InstallManifest(Path(args.manifest))
    installer = SystemInstaller(manifest, log_dir=log_dir)
    core = InstallBrokerCore(installer, home=home, log_dir=log_dir)
    with BrokerServer(args.socket, core, args.group) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
