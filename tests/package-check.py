#!/usr/bin/env python3
"""Check the packages in DIR without publishing them.

For each way to start virdes — the plain program, npx with the tarball, uvx
with the wheel — this runs `version`, speaks MCP over stdio (initialize,
tools/list, then end of stdin must end the process), and runs `setup` once.
On POSIX it also checks that SIGTERM on the npx way leaves nothing behind.
Stdlib only; runs on Linux, macOS, and Windows.

Usage: python3 tests/package-check.py DIR [--npm] [--uvx] [--program]
"""

import argparse
import json
import os
import platform
import queue
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

REQUIRED_TOOLS = {"computer", "desktop_manage", "browser_navigate"}
PROTOCOL_VERSION = "2025-06-18"

MACHINE_ARCHES = {
    "x86_64": "amd64",
    "amd64": "amd64",
    "arm64": "arm64",
    "aarch64": "arm64",
}


def goarch():
    arch = MACHINE_ARCHES.get(platform.machine().lower())
    if arch is None:
        raise SystemExit(f"unsupported machine architecture {platform.machine()}")
    return arch


def goos():
    if sys.platform.startswith("linux"):
        return "linux"
    if sys.platform == "darwin":
        return "darwin"
    if sys.platform == "win32":
        return "windows"
    raise SystemExit(f"unsupported platform {sys.platform}")


def program_path(directory):
    suffix = ".exe" if goos() == "windows" else ""
    path = Path(directory) / f"virdes-{goos()}-{goarch()}{suffix}"
    if not path.is_file():
        raise SystemExit(f"missing {path}")
    path.chmod(0o755)  # a workflow artifact loses it
    return path


def wheel_path(directory):
    system, arch = goos(), goarch()
    if system == "linux":
        token, suffix = "manylinux", {"amd64": "x86_64", "arm64": "aarch64"}[arch]
    elif system == "darwin":
        token, suffix = "macosx", {"amd64": "x86_64", "arm64": "arm64"}[arch]
    else:
        token, suffix = "win_", arch
    matches = [
        p for p in Path(directory).glob("virdes-*-py3-none-*.whl")
        if token in p.name and p.name.endswith(f"_{suffix}.whl")
    ]
    if len(matches) != 1:
        raise SystemExit(f"expected one wheel for {system}/{arch}, got {matches}")
    return matches[0]


def commands(directory, use_npm, use_uvx):
    """name -> argv prefix that ends in the virdes command."""
    found = {"program": [str(program_path(directory))]}
    if use_npm:
        tgz = sorted(Path(directory).glob("virdes-*.tgz"))
        if len(tgz) != 1:
            raise SystemExit(f"expected one tarball, got {tgz}")
        npm = ["cmd", "/c", "npx"] if goos() == "windows" else ["npx"]
        found["npx"] = npm + ["-y", "--package", str(tgz[0]), "virdes"]
    if use_uvx:
        found["uvx"] = ["uvx", "--from", str(wheel_path(directory)), "virdes"]
    return found


def spawn(argv, **kwargs):
    return subprocess.Popen(
        argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
        **kwargs,
    )


def check_version(name, argv):
    try:
        done = subprocess.run(
            argv + ["version"], capture_output=True, text=True, timeout=120
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        print(f"{name}: version FAILED ({error})")
        return False
    output = done.stdout.strip()
    ok = done.returncode == 0 and output
    print(f"{name}: version -> {output!r} (exit {done.returncode})"
          + ("" if ok else "  FAILED"))
    return ok


def read_stdout(proc, lines):
    try:
        for line in proc.stdout:
            lines.put(line)
    except (OSError, ValueError):
        pass
    finally:
        lines.put(None)


def drain(stream):
    try:
        for _ in stream:
            pass
    except (OSError, ValueError):
        pass


def check_mcp(name, argv):
    """initialize + tools/list, then stdin EOF must end it cleanly."""
    proc = spawn(argv)
    lines = queue.Queue()
    threading.Thread(target=read_stdout, args=(proc, lines), daemon=True).start()
    threading.Thread(target=drain, args=(proc.stderr,), daemon=True).start()
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "package-check", "version": "0"},
        }},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    ok = True
    try:
        for message in messages:
            proc.stdin.write(json.dumps(message) + "\n")
        proc.stdin.flush()
        deadline = time.monotonic() + 60
        tools = None
        while time.monotonic() < deadline:
            try:
                line = lines.get(timeout=deadline - time.monotonic())
            except queue.Empty:
                break
            if line is None:
                break
            try:
                answer = json.loads(line)
            except json.JSONDecodeError:
                ok = False
                print(f"{name}: non-JSON on stdout: {line.strip()[:120]!r}")
                continue
            if answer.get("id") == 2:
                tools = {t["name"] for t in answer.get("result", {}).get("tools", [])}
                break
        missing = REQUIRED_TOOLS - (tools or set())
        if missing:
            ok = False
            print(f"{name}: tools/list missing {sorted(missing)}")
        proc.stdin.close()
        try:
            code = proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            ok = False
            print(f"{name}: did not exit within 10s of stdin EOF")
            code = None
        if code != 0:
            ok = False
            print(f"{name}: exit {code} after stdin EOF")
    except (OSError, BrokenPipeError) as error:
        ok = False
        print(f"{name}: MCP exchange failed: {error}")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        try:
            proc.stdin.close()
        except OSError:
            pass
    print(f"{name}: MCP {'ok' if ok else 'FAILED'}")
    return ok


def check_setup(name, argv):
    """`virdes setup` must run; its exit code is only reported."""
    try:
        done = subprocess.run(
            argv + ["setup"], capture_output=True, text=True, timeout=600
        )
    except subprocess.TimeoutExpired:
        print(f"{name}: setup FAILED (no answer within 600s)")
        return False
    except OSError as error:
        print(f"{name}: setup FAILED ({error})")
        return False
    output = (done.stdout + done.stderr).strip()
    print(f"{name}: setup exit {done.returncode}")
    for line in output.splitlines()[:40]:
        print(f"  {line}")
    if len(output.splitlines()) > 40:
        print("  ...")
    return True


PROGRAM_PATTERN = r"bin/virdes-(linux|darwin|windows)-(amd64|arm64)"


def virdes_leftovers():
    found = subprocess.run(
        ["pgrep", "-f", PROGRAM_PATTERN], capture_output=True, text=True
    )
    return [int(p) for p in found.stdout.split()]


def check_sigterm(name, argv):
    """SIGTERM to the npx tree must leave no virdes program running."""
    if os.name != "posix":
        print(f"{name}: SIGTERM check skipped (POSIX only)")
        return True
    proc = spawn(argv, start_new_session=True)
    threading.Thread(target=drain, args=(proc.stderr,), daemon=True).start()
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and not virdes_leftovers():
            if proc.poll() is not None:
                break
            time.sleep(0.5)
        if not virdes_leftovers():
            print(f"{name}: SIGTERM check FAILED (program never started)")
            return False
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            print(f"{name}: SIGTERM check FAILED (process survived)")
            return False
        time.sleep(1)  # let the last exits land
    finally:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            proc.wait()
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                stream.close()
            except OSError:
                pass
    leftover = virdes_leftovers()
    if leftover:
        print(f"{name}: SIGTERM check FAILED, left: {leftover}")
        return False
    print(f"{name}: SIGTERM check ok")
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--npm", action="store_true")
    parser.add_argument("--uvx", action="store_true")
    parser.add_argument("--program", action="store_true")
    args = parser.parse_args()
    if not (args.npm or args.uvx or args.program):
        args.npm = args.uvx = args.program = True
    try:
        found = commands(args.directory, args.npm, args.uvx)
    except SystemExit as error:
        print(error)
        return 2

    results = {}
    for name, argv in found.items():
        results[name] = (
            check_version(name, argv)
            and check_mcp(name, argv)
            and check_setup(name, argv)
        )
        if name == "npx" and results[name]:
            results["npx-sigterm"] = check_sigterm(name, argv)

    failed = [name for name, ok in results.items() if not ok]
    print()
    if failed:
        print(f"FAILED: {', '.join(failed)}")
        return 1
    print("all package checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
