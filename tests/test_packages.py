"""Unit tests for tools/build_packages.py. No Go build needed."""

import base64
import hashlib
import io
import json
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import build_packages as bp  # noqa: E402


class ParseVersionTests(unittest.TestCase):
    def test_release(self):
        self.assertEqual(bp.parse_version("1.2.3"), ("1.2.3", "1.2.3"))

    def test_prerelease(self):
        self.assertEqual(
            bp.parse_version("1.2.3-rc.4"), ("1.2.3-rc.4", "1.2.3rc4")
        )

    def test_refuses_other_shapes(self):
        for bad in ("v1.2.3", "1.2", "1.2.3.4", "abc", "1.2.3-rc",
                    "1.2.3-beta.1", "", "1.2.3-rc.4.5"):
            with self.assertRaises(ValueError, msg=bad):
                bp.parse_version(bad)


class MachOTests(unittest.TestCase):
    def macho(self, minos_packed):
        # mach_header_64 + one LC_BUILD_VERSION load command
        header = struct.pack("<8I", 0xFEEDFACF, 0x01000007, 3, 2, 1, 72, 0, 0)
        command = struct.pack("<6I", 0x32, 24, 1, minos_packed, 0, 0)
        return header + command

    def test_reads_build_version(self):
        # minos 13.0.0 packed as major<<16 | minor<<8 | patch
        data = self.macho((13 << 16) | (0 << 8))
        self.assertEqual(bp.mach_o_minos(data), (13, 0))

    def test_reads_minor(self):
        data = self.macho((11 << 16) | (2 << 8) | 1)
        self.assertEqual(bp.mach_o_minos(data), (11, 2))

    def test_not_macho(self):
        self.assertIsNone(bp.mach_o_minos(b"#!/bin/sh\n"))
        self.assertIsNone(bp.mach_o_minos(b""))


class WheelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.program = self.tmp / "prog"
        self.program.write_bytes(b"\x7fELF fake program")
        self.licenses = "fake licenses\n"

    def build(self, goos="linux", goarch="amd64", arch="x86_64", minos=None):
        target = self.tmp / "out"
        target.mkdir(exist_ok=True)
        self.wheel_name = bp.write_wheel(
            target / "w.whl", "1.2.3rc4", goos, goarch, arch, minos,
            self.program, "readme text\n", self.licenses,
        )
        return target / "w.whl"

    def test_layout_modes_and_record(self):
        wheel = self.build()
        self.assertTrue(self.wheel_name.endswith(
            "py3-none-manylinux_2_17_x86_64.manylinux2014_x86_64"
            ".musllinux_1_1_x86_64.whl"))
        with zipfile.ZipFile(wheel) as zf:
            infos = {i.filename: i for i in zf.infolist()}
            script = "virdes-1.2.3rc4.data/scripts/virdes"
            self.assertEqual(infos[script].external_attr >> 16, 0o100755)
            self.assertEqual(zf.read(script), b"\x7fELF fake program")
            metadata = zf.read("virdes-1.2.3rc4.dist-info/METADATA").decode()
            self.assertIn("Metadata-Version: 2.4", metadata)
            self.assertIn("Version: 1.2.3rc4", metadata)
            self.assertIn("License-Expression: MIT", metadata)
            self.assertIn("License-File: LICENSE\n", metadata)
            self.assertIn("Description-Content-Type: text/markdown", metadata)
            wheel_meta = zf.read("virdes-1.2.3rc4.dist-info/WHEEL").decode()
            self.assertIn("Tag: py3-none-manylinux_2_17_x86_64", wheel_meta)
            self.assertIn("Tag: py3-none-manylinux2014_x86_64", wheel_meta)
            self.assertIn("Tag: py3-none-musllinux_1_1_x86_64", wheel_meta)
            # RECORD hashes must verify
            record = zf.read("virdes-1.2.3rc4.dist-info/RECORD").decode()
            rows = [line.split(",") for line in record.strip().splitlines()]
            self.assertEqual(rows[-1], ["virdes-1.2.3rc4.dist-info/RECORD", "", ""])
            for name, hash_field, size in rows[:-1]:
                data = zf.read(name)
                self.assertEqual(int(size), len(data), name)
                digest = base64.urlsafe_b64encode(
                    hashlib.sha256(data).digest()).rstrip(b"=").decode()
                self.assertEqual(hash_field, f"sha256={digest}", name)

    def test_windows_and_darwin_tags(self):
        win = self.build(goos="windows", goarch="amd64", arch="amd64")
        self.assertIn("win_amd64.whl", self.wheel_name)
        mac = self.build(goos="darwin", goarch="arm64", arch="arm64",
                         minos=(13, 0))
        self.assertIn("macosx_13_0_arm64.whl", self.wheel_name)
        with zipfile.ZipFile(mac) as zf:
            names = zf.namelist()
            self.assertTrue(any(n.endswith("scripts/virdes") for n in names))

    def test_reproducible(self):
        first = self.build()
        second_dir = self.tmp / "second"
        second_dir.mkdir()
        second = second_dir / "w.whl"
        bp.write_wheel(
            second, "1.2.3rc4", "linux", "amd64", "x86_64", None,
            self.program, "readme text\n", self.licenses,
        )
        self.assertEqual(first.read_bytes(), second.read_bytes())


class NpmTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.programs = {}
        for goos, goarch, suffix, _ in bp.TARGETS:
            name = bp.program_name(goos, goarch, suffix)
            path = self.tmp / name
            path.write_bytes(b"program-" + name.encode())
            self.programs[name] = path

    def test_tarball_layout(self):
        out = self.tmp / "virdes-1.2.3.tgz"
        bp.write_npm_tgz(out, "1.2.3", self.programs, "readme v1.2.3\n",
                         "licences\n")
        with tarfile.open(out, "r:gz") as tar:
            names = tar.getnames()
            for program in self.programs:
                self.assertIn(f"package/bin/{program}", names)
            self.assertIn("package/bin/virdes.js", names)
            self.assertIn("package/package.json", names)
            self.assertIn("package/README.md", names)
            self.assertIn("package/LICENSE", names)
            self.assertIn("package/THIRD_PARTY_LICENSES.txt", names)
            info = tar.getmember("package/bin/virdes-linux-amd64")
            self.assertEqual(info.mode, 0o755)
            self.assertEqual(info.mtime, 0)
            meta = json.loads(tar.extractfile("package/package.json").read())
            self.assertEqual(meta["name"], "virdes")
            self.assertEqual(meta["version"], "1.2.3")
            self.assertEqual(meta["bin"], {"virdes": "bin/virdes.js"})
            self.assertNotIn("dependencies", meta)
            self.assertNotIn("optionalDependencies", meta)
            self.assertNotIn("scripts", meta)

    def test_reproducible(self):
        first = self.tmp / "a.tgz"
        second = self.tmp / "b.tgz"
        bp.write_npm_tgz(first, "1.2.3", self.programs, "r\n", "l\n")
        bp.write_npm_tgz(second, "1.2.3", self.programs, "r\n", "l\n")
        self.assertEqual(first.read_bytes(), second.read_bytes())


class Sha256SumsTests(unittest.TestCase):
    def test_format(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / "a").write_bytes(b"aaa")
            text = bp.sha256sums_text(["a"], path)
            digest = hashlib.sha256(b"aaa").hexdigest()
            self.assertEqual(text, f"{digest}  a\n")


class LicenseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.goroot = self.tmp / "goroot"
        self.goroot.mkdir()
        (self.goroot / "LICENSE").write_text("Go license\n")

    def test_missing_licence_fails(self):
        module = self.tmp / "mod"
        module.mkdir()
        with self.assertRaises(SystemExit):
            bp.license_texts({"example.com/mod": module}, self.goroot)

    def test_collects_licences(self):
        module = self.tmp / "mod"
        module.mkdir()
        (module / "LICENSE").write_text("MIT text\n")
        text = bp.license_texts({"example.com/mod": module}, self.goroot)
        self.assertIn("Go toolchain", text)
        self.assertIn("example.com/mod (LICENSE)", text)
        self.assertIn("MIT text", text)


class StarterTests(unittest.TestCase):
    def test_unsupported_platform(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        script = (
            "Object.defineProperty(process,'platform',{value:'aix'});"
            f"require({str(bp.NPM_STARTER)!r});"
        )
        done = subprocess.run(
            [node, "-e", script], capture_output=True, text=True, timeout=30
        )
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(done.stdout, "")
        self.assertIn("no program for aix", done.stderr)


if __name__ == "__main__":
    unittest.main()
