#!/usr/bin/env python3
"""Install languages, developer tools, and system packages.

Runs as the desktop user. Package work is delegated to the root install
broker over a Unix socket; language tools go through mise. No sudo, no
approval step.
"""

from __future__ import annotations

import contextlib
import datetime
import difflib
import fcntl
import json
import os
import re
import socket
import subprocess
import sys
from pathlib import Path

HELP = """usage: virdes-install [--project] NAME [NAME ...]

Install languages, developer tools, and system packages. No sudo, no approval.

  go  java@21  node@22     language or tool, optionally with a version (mise)
  postgresql-client        Debian package
  ./tool.deb               local package file inside your home directory
  repo:postgresql          extra signed apt repository, enabled before packages
  apt:NAME  mise:NAME      force one route when a name exists in both

  --project   record the exact language versions in ./mise.toml, so that
              `mise install` restores them in a clean desktop
"""

DEFAULT_SOCKET = "/run/virdes-install/installer.sock"
LOG_LIMIT_BYTES = 5 * 1024 * 1024
REPORT_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+/:@-]{0,127}$")

LANGUAGES = {"bun", "deno", "go", "java", "node", "python", "ruby", "rust"}
ALIASES = {"golang": "go", "nodejs": "node", "jdk": "java", "openjdk": "java"}
DEFAULT_VERSIONS = {"node": "lts", "java": "temurin-25", "rust": "stable"}


class BrokerError(Exception):
    def __init__(self, code: str, message: str, unknown: list | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.unknown = unknown or []


def socket_path() -> str:
    return os.environ.get("VIRDES_INSTALL_SOCKET", DEFAULT_SOCKET)


def install_log_dir() -> Path:
    return Path(os.environ.get("VIRDES_INSTALL_LOG_DIR", "/var/log/virdes-install"))


def broker_log_path() -> Path:
    return install_log_dir() / "apt.log"


def broker_request(document: dict, path: str | None = None) -> dict:
    payload = json.dumps(document).encode("utf-8") + b"\n"
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(None)
            client.connect(path or socket_path())
            client.sendall(payload)
            reply = client.makefile("rb").readline()
    except OSError as error:
        raise BrokerError("UNAVAILABLE", str(error)) from error
    try:
        document = json.loads(reply)
    except json.JSONDecodeError as error:
        raise BrokerError("INTERNAL_ERROR", "install broker returned malformed JSON") from error
    if not isinstance(document, dict):
        raise BrokerError("INTERNAL_ERROR", "install broker returned an invalid response")
    if not document.get("ok"):
        error = document.get("error") or {}
        unknown = error.get("unknown")
        raise BrokerError(
            str(error.get("code", "INTERNAL_ERROR")),
            str(error.get("message", "install broker rejected the request")),
            unknown if isinstance(unknown, list) else [],
        )
    data = document.get("data")
    return data if isinstance(data, dict) else {}


def _rotate_log(path: Path) -> None:
    try:
        if path.stat().st_size > LOG_LIMIT_BYTES:
            path.rename(path.with_name(path.name + ".1"))
    except OSError:
        pass


def _append_log(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _rotate_log(path)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(text)
        if not text.endswith("\n"):
            handle.write("\n")


def mise_log_path(home: Path) -> Path:
    return install_log_dir() / "mise" / "mise.log"


def run_mise(
    args: list[str], *, cwd: Path, home: Path, log: bool = True
) -> subprocess.CompletedProcess:
    command = ["mise", *args]
    process = subprocess.run(
        command,
        cwd=str(cwd),
        env=os.environ.copy(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    if log:
        output = process.stdout or ""
        _append_log(mise_log_path(home), f"$ {' '.join(command)}\n{output}")
    return process


def mise_ls(workdir: Path, home: Path) -> dict:
    process = run_mise(["ls", "--json"], cwd=workdir, home=home, log=False)
    if process.returncode != 0:
        return {}
    try:
        document = json.loads(process.stdout or "{}")
    except json.JSONDecodeError:
        return {}
    return document if isinstance(document, dict) else {}


def mise_registry_names(home: Path) -> list[str]:
    process = run_mise(["registry"], cwd=home, home=home, log=False)
    if process.returncode != 0:
        return []
    names = []
    for line in (process.stdout or "").splitlines():
        parts = line.split()
        if parts:
            names.append(parts[0])
    return names


def mise_registry_has(name: str, home: Path) -> bool:
    process = run_mise(["registry", name], cwd=home, home=home, log=False)
    return process.returncode == 0


@contextlib.contextmanager
def install_lock(home: Path):
    path = home / ".local" / "state" / "virdes-install" / "lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("waiting for another install to finish", file=sys.stderr)
            fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def route(name: str) -> tuple[str, str, bool]:
    """First match wins; returns (kind, value, forced)."""
    if name.startswith("repo:"):
        return "repo", name[len("repo:"):], False
    if name.startswith("apt:"):
        return "apt", name[len("apt:"):], True
    if name.startswith("mise:"):
        return "tool", name[len("mise:"):], False
    if name.endswith(".deb"):
        return "deb", name, False
    if "@" in name:
        return "tool", name, False
    tool = ALIASES.get(name.lower(), name.lower())
    if tool in LANGUAGES:
        return "tool", name, False
    return "apt", name, False


def parse_tool(spec: str) -> tuple[str, str]:
    """Return (canonical tool, requested version)."""
    tool, separator, version = spec.partition("@")
    tool = tool.lower()
    tool = ALIASES.get(tool, tool)
    if not separator or not version:
        version = DEFAULT_VERSIONS.get(tool, "latest")
    elif tool == "java" and version[0].isdigit():
        version = f"temurin-{version}"
    return tool, version


def short_home(path: str, home: Path) -> str:
    try:
        resolved = Path(path)
        if resolved.is_absolute():
            relative = resolved.relative_to(home)
            return "~/" + str(relative)
    except ValueError:
        pass
    return path


def format_seconds(seconds: float) -> str:
    return f"{seconds:.1f}s"


def du_size_mb(path: str, home: Path) -> int | None:
    target = path
    if not path:
        return None
    try:
        process = subprocess.run(
            ["du", "-sm", target],
            env=os.environ.copy(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
    except OSError:
        return None
    if process.returncode != 0:
        return None
    parts = (process.stdout or "").split()
    if not parts or not parts[0].isdigit():
        return None
    return int(parts[0])


def print_install_result(
    result: dict,
    *,
    kind: str,
    label: str,
    home: Path,
) -> None:
    status = str(result.get("status"))
    versions = result.get("versions") or {}
    seconds = float(result.get("seconds") or 0.0)
    if kind == "repo":
        name = str((result.get("plan") or {}).get("name", label))
        if status == "unchanged":
            print(f"unchanged  repository {name}  already installed")
        else:
            print(f"enabled  repository {name}  {format_seconds(seconds)}")
        return
    names = label.split(", ") if ", " in label else [label]
    version_pairs = []
    for name in names:
        version = versions.get(name)
        version_pairs.append(f"{name} {version}" if version else name)
    joined = ", ".join(version_pairs)
    if status == "unchanged":
        print(f"unchanged  {joined}  {kind}  already installed")
        return
    columns = ["installed", joined, kind]
    disk = result.get("diskUsed")
    if disk:
        columns.append(str(disk))
    columns.append(format_seconds(seconds))
    print("  ".join(columns))


def broker_plan_label(plan: dict) -> str:
    if plan.get("kind") == "apt":
        return ", ".join(str(name) for name in plan.get("packages", []))
    if plan.get("kind") == "deb":
        return str(plan.get("path", ""))
    return str(plan.get("name", ""))


def close_matches(entries: list[dict], pool: list[str]) -> list[str]:
    combined: list[str] = []
    for entry in entries:
        for suggestion in entry.get("suggestions", []) or []:
            combined.append(str(suggestion))
    for entry in entries:
        name = str(entry.get("name", ""))
        for match in difflib.get_close_matches(name, pool, n=5):
            combined.append(match)
    seen = set()
    result = []
    for item in combined:
        if item not in seen:
            seen.add(item)
            result.append(item)
        if len(result) >= 5:
            break
    return result


def print_unknown_names(entries: list[dict], home: Path) -> None:
    pool = mise_registry_names(home)
    for entry in entries:
        name = str(entry.get("name", ""))
        print(
            f'virdes-install: no package, language, or tool named "{name}"',
            file=sys.stderr,
        )
        matches = close_matches([entry], pool)
        if matches:
            print(f"  close matches: {', '.join(matches)}", file=sys.stderr)
            print(
                "  next: run virdes-install with one of these, or find an "
                "extra repository with: extrepo search WORD",
                file=sys.stderr,
            )
        else:
            print(
                "  next: find an extra repository with: extrepo search WORD",
                file=sys.stderr,
            )


def fail_step(display: str, reason: str, log: Path) -> int:
    print(f"virdes-install: {display} failed: {reason}", file=sys.stderr)
    print(f"log: {log}", file=sys.stderr)
    return 1


def mise_failure_reason(output: str) -> str:
    lines = [line for line in output.splitlines() if line.strip()]
    for line in lines:
        if "mise ERROR " in line:
            return line.split("mise ERROR ", 1)[1].strip()
    return lines[-1].strip() if lines else "mise use failed"


def install_tool(
    tool: str,
    version: str,
    *,
    project: bool,
    home: Path,
) -> tuple[bool, str | None]:
    """Install one mise tool; returns (ok, failure_reason)."""
    argument = f"{tool}@{version}"
    workdir = Path.cwd() if project else home
    if project:
        argv = ["use", "--pin", "--path", "./mise.toml", "--", argument]
    else:
        argv = ["use", "-g", "--", argument]
    started = datetime.datetime.now().timestamp()
    with install_lock(home):
        # The "installed before" snapshot must sit inside the lock: a second
        # parallel install of the same tool then sees the first one's result
        # and correctly reports "unchanged".
        before = mise_ls(workdir, home).get(tool) or []
        installed_before = {
            str(entry.get("version"))
            for entry in before
            if isinstance(entry, dict) and entry.get("installed")
        }
        process = run_mise(argv, cwd=workdir, home=home)
    seconds = datetime.datetime.now().timestamp() - started
    if process.returncode != 0:
        reason = mise_failure_reason(process.stdout or "")
        report = {
            "action": "report",
            "tool": tool,
            "version": None,
            "status": "failed",
            "seconds": round(seconds, 1),
            "message": reason,
        }
        try:
            broker_request(report)
        except BrokerError:
            pass
        return False, reason
    entries = mise_ls(workdir, home).get(tool) or []
    active = None
    for entry in entries:
        if isinstance(entry, dict) and entry.get("active"):
            active = entry
            break
    if active is None and entries and isinstance(entries[-1], dict):
        active = entries[-1]
    resolved = str(active.get("version")) if active and active.get("version") else None
    install_path = (
        str(active.get("install_path")) if active and active.get("install_path") else ""
    )
    unchanged = resolved is not None and resolved in installed_before
    status = "unchanged" if unchanged else "installed"
    report_version = resolved
    if report_version is not None and not REPORT_PATTERN.fullmatch(report_version):
        report_version = None
    report = {
        "action": "report",
        "tool": tool,
        "version": report_version,
        "status": status,
        "seconds": round(seconds, 1),
    }
    try:
        broker_request(report)
    except BrokerError:
        pass
    label_version = resolved or version
    shown_path = short_home(install_path, home) if install_path else ""
    suffix = "  recorded in ./mise.toml" if project else ""
    if unchanged:
        print(f"unchanged  {tool} {label_version}  {shown_path}  already installed{suffix}")
    else:
        size_target = (
            str(home / ".rustup") if tool == "rust" else install_path
        )
        megabytes = du_size_mb(size_target, home)
        size_text = f"{megabytes} MB" if megabytes is not None else "?"
        print(
            f"installed  {tool} {label_version}  {shown_path}  "
            f"{size_text}  {format_seconds(seconds)}{suffix}"
        )
    return True, None


def _unescape_mount_path(raw: str) -> str:
    out: list[str] = []
    i = 0
    while i < len(raw):
        if raw[i] == "\\" and i + 3 < len(raw) and raw[i + 1 : i + 4].isdigit():
            out.append(chr(int(raw[i + 1 : i + 4], 8)))
            i += 4
        else:
            out.append(raw[i])
            i += 1
    return "".join(out)


def _mount_points(mountinfo: Path) -> set[str] | None:
    try:
        text = mountinfo.read_text()
    except OSError:
        return None
    points: set[str] = set()
    for line in text.splitlines():
        fields = line.split(" ")
        if len(fields) >= 5:
            points.add(_unescape_mount_path(fields[4]))
    return points


DEFAULT_MOUNTINFO = Path("/proc/self/mountinfo")


def host_project_refusal(
    home: Path, mountinfo: Path = DEFAULT_MOUNTINFO
) -> bool:
    host_project = home / "workspace" / "host-project"
    try:
        resolved_host = host_project.resolve()
        cwd = Path.cwd().resolve()
    except OSError:
        return False
    inside = cwd == resolved_host or resolved_host in cwd.parents
    if not inside:
        return False
    points = _mount_points(mountinfo)
    if points is None:
        return True
    return str(resolved_host) in points


def run(
    argv: list[str], *, home: Path | None = None, mountinfo: Path | None = None
) -> int:
    home = Path(home) if home is not None else Path.home()
    if "--help" in argv or "-h" in argv:
        print(HELP)
        return 0
    if any(arg.startswith("-") and arg != "--project" for arg in argv):
        print(HELP, file=sys.stderr)
        return 2
    project = "--project" in argv
    names = [arg for arg in argv if arg != "--project"]
    if not names:
        print(HELP, file=sys.stderr)
        return 2
    if project and host_project_refusal(
        home, mountinfo or DEFAULT_MOUNTINFO
    ):
        print(
            "virdes-install: this is a mounted host project; ask the user "
            "before adding a version file.",
            file=sys.stderr,
        )
        return 2

    repos: list[str] = []
    apt_names: list[str] = []
    apt_forced: set[str] = set()
    debs: list[str] = []
    tools: list[tuple[str, str]] = []
    for name in names:
        kind, value, forced = route(name)
        if kind == "repo":
            repos.append(value)
        elif kind == "apt":
            apt_names.append(value)
            if forced:
                apt_forced.add(value)
        elif kind == "deb":
            debs.append(name)
        else:
            tools.append(parse_tool(value))

    logs_used: list[str] = []

    def note_log(path: str | None) -> None:
        if path and path not in logs_used:
            logs_used.append(path)

    # 1. repositories
    for repo in repos:
        print(f"installing repo:{repo} ...", file=sys.stderr)
        try:
            result = broker_request({"action": "install", "plan": {"kind": "repo", "name": repo}})
        except BrokerError as error:
            if error.code == "UNAVAILABLE":
                print("virdes-install: the install service is not running.", file=sys.stderr)
                return 1
            return fail_step(f"repo:{repo}", error.message, broker_log_path())
        note_log(result.get("log"))
        plan = {"kind": "repo", "name": repo}
        merged = dict(result)
        merged["plan"] = plan
        print_install_result(merged, kind="repo", label=repo, home=home)

    # 2. apt packages in one plan, with mise-registry fallback
    remaining = list(apt_names)
    while remaining:
        print(f"installing {' '.join(remaining)} ...", file=sys.stderr)
        try:
            result = broker_request(
                {"action": "install", "plan": {"kind": "apt", "packages": remaining}}
            )
        except BrokerError as error:
            if error.code == "UNAVAILABLE":
                print("virdes-install: the install service is not running.", file=sys.stderr)
                return 1
            if error.code == "UnknownPackageError" and error.unknown:
                movable: list[str] = []
                stuck: list[dict] = []
                for entry in error.unknown:
                    unknown_name = str(entry.get("name", ""))
                    if unknown_name in apt_forced or not mise_registry_has(unknown_name, home):
                        stuck.append(entry)
                    else:
                        movable.append(unknown_name)
                if stuck:
                    print_unknown_names(stuck, home)
                    return 1
                for unknown_name in movable:
                    tools.append(parse_tool(unknown_name))
                remaining = [name for name in remaining if name not in movable]
                if not remaining:
                    break
                continue
            return fail_step(", ".join(remaining), error.message, broker_log_path())
        note_log(result.get("log"))
        label = ", ".join(str(name) for name in remaining)
        print_install_result(result, kind="apt", label=label, home=home)
        remaining = []

    # 3. each .deb
    for deb in debs:
        path = Path(deb)
        if not path.is_absolute():
            path = Path.cwd() / path
        display = str(path)
        print(f"installing {display} ...", file=sys.stderr)
        try:
            result = broker_request({"action": "install", "plan": {"kind": "deb", "path": display}})
        except BrokerError as error:
            if error.code == "UNAVAILABLE":
                print("virdes-install: the install service is not running.", file=sys.stderr)
                return 1
            return fail_step(display, error.message, broker_log_path())
        note_log(result.get("log"))
        versions = result.get("versions") or {}
        label = next(iter(versions), display)
        merged = dict(result)
        merged["plan"] = {"kind": "deb", "path": display}
        print_install_result(merged, kind="deb", label=label, home=home)

    # 4. each tool through mise
    for tool, version in tools:
        argument = f"{tool}@{version}"
        print(f"installing {argument} ...", file=sys.stderr)
        try:
            ok, reason = install_tool(tool, version, project=project, home=home)
        except OSError as error:
            return fail_step(argument, str(error), mise_log_path(home))
        if not ok:
            return fail_step(argument, reason or "mise use failed", mise_log_path(home))
        note_log(str(mise_log_path(home)))

    for log in logs_used:
        print(f"log: {log}")
    return 0


def main() -> int:
    argv = sys.argv[1:]
    if argv in (["--help"], ["-h"]):
        print(HELP, end="")
        return 0
    try:
        return run(argv)
    except BrokerError as error:
        if error.code == "UNAVAILABLE":
            print("virdes-install: the install service is not running.", file=sys.stderr)
        else:
            print(f"virdes-install: {error.message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
