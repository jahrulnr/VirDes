#!/usr/bin/env python3
"""Build the virdes packages: six programs, one npm tarball, six wheels.

Usage: python3 tools/build_packages.py VERSION [--out dist/packages]
VERSION is X.Y.Z or X.Y.Z-rc.N. Everything is reproducible: two runs give
identical files.
"""

import argparse
import base64
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODULE = ROOT / "computer-mcp"
MARKER = ".virdes-packages"
VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:-rc\.(\d+))?$")

# goos, goarch, binary suffix, wheel arch tag parts
TARGETS = [
    ("linux", "amd64", "", "x86_64"),
    ("linux", "arm64", "", "aarch64"),
    ("darwin", "amd64", "", "x86_64"),
    ("darwin", "arm64", "", "arm64"),
    ("windows", "amd64", ".exe", "amd64"),
    ("windows", "arm64", ".exe", "arm64"),
]

REPOSITORY = "https://github.com/jahrulnr/virdes"


def parse_version(text):
    """Return (semver, pep440). Refuses anything but X.Y.Z or X.Y.Z-rc.N."""
    match = VERSION_RE.match(text)
    if not match:
        raise ValueError(
            f"version must be X.Y.Z or X.Y.Z-rc.N, got {text!r}"
        )
    major, minor, patch, rc = match.groups()
    pep440 = f"{major}.{minor}.{patch}" + (f"rc{rc}" if rc else "")
    return text, pep440


def program_name(goos, goarch, suffix):
    return f"virdes-{goos}-{goarch}{suffix}"


def run(args, env=None, cwd=None):
    return subprocess.run(
        args, env=env, cwd=cwd, check=True, capture_output=True, text=True
    )


def build_programs(semver, workdir):
    """Cross-compile the six programs into workdir. Returns name -> Path."""
    built = {}

    def one(target):
        goos, goarch, suffix, _ = target
        name = program_name(goos, goarch, suffix)
        out = Path(workdir) / name
        env = dict(os.environ, GOOS=goos, GOARCH=goarch, CGO_ENABLED="0")
        run(
            [
                "go", "build", "-trimpath",
                "-ldflags", f"-s -w -X main.version={semver}",
                "-o", str(out), "./cmd/virdes",
            ],
            env=env, cwd=MODULE,
        )
        out.chmod(0o755)
        return name, out

    with ThreadPoolExecutor(max_workers=3) as pool:
        for name, out in pool.map(one, TARGETS):
            built[name] = out
    return built


def module_dirs(goos, goarch):
    """Module path -> directory for every module deps() links on this target."""
    env = dict(os.environ, GOOS=goos, GOARCH=goarch, CGO_ENABLED="0")
    found = run(
        ["go", "list", "-deps", "-f", "{{with .Module}}{{.Path}}|{{.Dir}}{{end}}",
         "./cmd/virdes"],
        env=env, cwd=MODULE,
    ).stdout
    dirs = {}
    for line in found.splitlines():
        path, sep, directory = line.partition("|")
        if sep and directory:
            dirs[path] = Path(directory)
    return dirs


def license_files(directory):
    """The licence of a module, and its NOTICE, which Apache-2.0 wants passed on."""
    found = []
    for stems in (("LICENSE", "LICENCE", "COPYING"), ("NOTICE",)):
        candidates = [directory / (stem + end) for stem in stems for end in ("", ".txt", ".md")]
        found.append(next((path for path in candidates if path.is_file()), None))
    licence, notice = found
    if licence is None:
        return []
    return [licence, notice] if notice else [licence]


def license_texts(modules, goroot):
    """Licence texts for module path -> directory, plus the Go toolchain."""
    goroot = Path(goroot)
    parts = []
    for path in sorted(modules):
        directory = Path(modules[path])
        if path == "std" or directory == goroot or not directory.is_dir():
            files = [goroot / "LICENSE"]
        elif directory == MODULE:
            files = [ROOT / "LICENSE"]
        else:
            files = license_files(directory)
        if not files:
            raise SystemExit(
                f"no licence file found for module {path} ({directory})"
            )
        for file in files:
            parts.append(
                f"{'=' * 80}\n{path} ({file.name})\n{'=' * 80}\n\n"
                + file.read_text(encoding="utf-8", errors="replace")
            )
    parts.insert(
        0,
        f"{'=' * 80}\nGo toolchain\n{'=' * 80}\n\n"
        + (goroot / "LICENSE").read_text(encoding="utf-8", errors="replace"),
    )
    return "\n".join(parts) + "\n"


def third_party_text():
    """Licence texts of every module linked into any of the six targets."""
    modules = {}
    for goos, goarch, _, _ in TARGETS:
        modules.update(module_dirs(goos, goarch))
    goroot = run(["go", "env", "GOROOT"]).stdout.strip()
    return license_texts(modules, goroot)


def sha256sums_text(names, directory):
    lines = []
    for name in names:
        digest = hashlib.sha256((directory / name).read_bytes()).hexdigest()
        lines.append(f"{digest}  {name}")
    return "\n".join(lines) + "\n"


def readme_text(semver):
    return (ROOT / "packages" / "README.md").read_text(encoding="utf-8").replace(
        "{version}", semver
    )


NPM_STARTER = ROOT / "packages" / "npm" / "virdes.js"


def npm_package_json(semver):
    return {
        "name": "virdes",
        "version": semver,
        "description": (
            "A virtual desktop where AI agents work and "
            "humans can take over anytime"
        ),
        "license": "MIT",
        "repository": {"type": "git", "url": f"git+{REPOSITORY}.git"},
        "homepage": REPOSITORY,
        "bin": {"virdes": "bin/virdes.js"},
        "engines": {"node": ">=18"},
        "files": ["bin", "README.md", "LICENSE", "THIRD_PARTY_LICENSES.txt"],
    }


def tar_info(name, data, mode):
    info = tarfile.TarInfo(f"package/{name}")
    info.size = len(data)
    info.mode = mode
    info.mtime = 0
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    return info, data


def write_npm_tgz(path, semver, programs, readme, licenses_text):
    """One npm package: the JS starter plus all six programs under bin/."""
    entries = []
    for name, program in sorted(programs.items()):
        entries.append(tar_info(f"bin/{name}", program.read_bytes(), 0o755))
    entries.append(
        tar_info("bin/virdes.js", NPM_STARTER.read_bytes(), 0o755)
    )
    entries.append(
        tar_info("package.json", json.dumps(
            npm_package_json(semver), indent=2
        ).encode() + b"\n", 0o644)
    )
    for name, data in (
        ("README.md", readme.encode()),
        ("LICENSE", (ROOT / "LICENSE").read_bytes()),
        ("THIRD_PARTY_LICENSES.txt", licenses_text.encode()),
    ):
        entries.append(tar_info(name, data, 0o644))
    raw = io.BytesIO()
    with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w") as tar:
            for info, data in entries:
                tar.addfile(info, io.BytesIO(data))
    path.write_bytes(raw.getvalue())


def mach_o_minos(data):
    """(major, minor) from LC_BUILD_VERSION of a Mach-O, or None."""
    if data[:4] != b"\xcf\xfa\xed\xfe":  # MH_MAGIC_64, little-endian
        return None
    ncmds = struct.unpack_from("<I", data, 16)[0]
    offset = 32
    for _ in range(ncmds):
        cmd, cmdsize = struct.unpack_from("<II", data, offset)
        if cmd == 0x32:  # LC_BUILD_VERSION
            minos = struct.unpack_from("<I", data, offset + 12)[0]
            return (minos >> 16, (minos >> 8) & 0xFF)
        offset += cmdsize
    return None


def wheel_tags(goos, goarch, arch, minos):
    """(compressed platform tag, expanded Tag lines for the WHEEL file)."""
    if goos == "linux":
        tags = [
            f"manylinux_2_17_{arch}",
            f"manylinux2014_{arch}",
            f"musllinux_1_1_{arch}",
        ]
    elif goos == "windows":
        tags = [f"win_{arch}"]
    else:
        major, minor = minos or (0, 0)
        tags = [f"macosx_{major}_{minor}_{arch}"]
    return ".".join(tags), [f"Tag: py3-none-{tag}\n" for tag in tags]


def zip_info(name, data, mode, directory=False):
    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = (0o40775 if directory else 0o100000 | mode) << 16
    return info, data


def write_wheel(path, pep440, goos, goarch, arch, minos, program, readme,
                licenses_text):
    """A wheel whose only payload is the program in .data/scripts."""
    dist = f"virdes-{pep440}.dist-info"
    suffix = ".exe" if goos == "windows" else ""
    script = f"virdes{suffix}"
    compressed, tag_lines = wheel_tags(goos, goarch, arch, minos)
    metadata = f"""Metadata-Version: 2.4
Name: virdes
Version: {pep440}
Summary: A virtual desktop where AI agents work and humans can take over anytime.
License-Expression: MIT
License-File: LICENSE
License-File: THIRD_PARTY_LICENSES.txt
Project-URL: Homepage, {REPOSITORY}
Project-URL: Repository, {REPOSITORY}
Project-URL: Download, {REPOSITORY}/releases
Description-Content-Type: text/markdown

{readme}
"""
    wheel = (
        "Wheel-Version: 1.0\n"
        "Generator: virdes-build-packages\n"
        "Root-Is-Purelib: false\n"
        + "".join(tag_lines)
    )
    entries = [
        (f"{dist}/METADATA", metadata.encode(), 0o644),
        (f"{dist}/WHEEL", wheel.encode(), 0o644),
        (f"{dist}/licenses/LICENSE", (ROOT / "LICENSE").read_bytes(), 0o644),
        (f"{dist}/licenses/THIRD_PARTY_LICENSES.txt",
         licenses_text.encode(), 0o644),
        (f"virdes-{pep440}.data/scripts/{script}", program.read_bytes(), 0o755),
    ]
    lines = []
    for name, data, mode in entries:
        digest = hashlib.sha256(data).digest()
        b64 = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
        lines.append(f"{name},sha256={b64},{len(data)}")
    lines.append(f"{dist}/RECORD,,")
    entries.append((f"{dist}/RECORD", ("\n".join(lines) + "\n").encode(), 0o644))
    with zipfile.ZipFile(path, "w") as zf:
        for name, data, mode in entries:
            info, payload = zip_info(name, data, mode)
            zf.writestr(info, payload)
    return f"virdes-{pep440}-py3-none-{compressed}.whl"


def clean_output(out):
    """Empty DIR only when it carries this script's marker."""
    marker = out / MARKER
    if marker.exists():
        for child in out.iterdir():
            if child.is_dir():
                shutil.rmtree(child)
            else:
                child.unlink()
    out.mkdir(parents=True, exist_ok=True)
    marker.touch()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", help="X.Y.Z or X.Y.Z-rc.N")
    parser.add_argument("--out", type=Path, default=ROOT / "dist" / "packages")
    args = parser.parse_args()
    try:
        semver, pep440 = parse_version(args.version)
    except ValueError as error:
        parser.error(str(error))
    out = args.out.resolve()
    clean_output(out)

    with tempfile.TemporaryDirectory(prefix="virdes-pkg-") as work:
        work = Path(work)
        programs = build_programs(semver, work)
        licenses_text = third_party_text()
        names = [program_name(*t[:3]) for t in TARGETS]
        for name in names:
            shutil.copy2(work / name, out / name)
        (out / "SHA256SUMS").write_text(
            sha256sums_text(names, out), encoding="utf-8"
        )
        (out / "THIRD_PARTY_LICENSES.txt").write_text(
            licenses_text, encoding="utf-8"
        )
        readme_semver = readme_text(semver)
        readme_pep440 = readme_text(pep440)
        write_npm_tgz(
            out / f"virdes-{semver}.tgz", semver, programs,
            readme_semver, licenses_text,
        )
        for goos, goarch, suffix, arch in TARGETS:
            name = program_name(goos, goarch, suffix)
            data = (out / name).read_bytes()
            minos = mach_o_minos(data) if goos == "darwin" else None
            wheel_name = write_wheel(
                out / "wheels.tmp", pep440, goos, goarch, arch, minos,
                programs[name], readme_pep440, licenses_text,
            )
            (out / "wheels.tmp").rename(out / wheel_name)
    print(f"packages written to {out}")


if __name__ == "__main__":
    main()
