import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "desktop" / "broker"))

import restore_installs
from install_broker import normalize_plan


class FakeInstaller:
    def __init__(self, satisfied=(), fail=()):
        self.satisfied_plans = list(satisfied)
        self.fail_plans = list(fail)
        self.installed = []
        self.satisfied_calls = []

    def satisfied(self, plan):
        self.satisfied_calls.append(plan)
        return any(plan == item for item in self.satisfied_plans)

    def install(self, plan, *, record=True):
        self.installed.append(plan)
        if any(plan == item for item in self.fail_plans):
            raise RuntimeError("boom")
        return {"status": "installed"}


def write_manifest(path, plans):
    path.write_text(json.dumps({"version": 1, "plans": plans}))


class RestoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.manifest_path = self.root / "manifest.json"

    def _run(self, installer):
        return restore_installs.main(
            ["--manifest", str(self.manifest_path), "--home", str(self.home)],
            installer=installer,
        )

    def test_satisfied_plans_run_nothing(self):
        plan_a = {"kind": "apt", "packages": ["jq"]}
        plan_b = {"kind": "repo", "name": "postgresql"}
        write_manifest(self.manifest_path, [plan_a, plan_b])
        installer = FakeInstaller(satisfied=[plan_a, plan_b])
        code = self._run(installer)
        self.assertEqual(code, 0)
        self.assertEqual(installer.installed, [])
        self.assertEqual(len(installer.satisfied_calls), 2)

    def test_missing_deb_does_not_stop_later_plans(self):
        missing = {"kind": "deb", "path": str(self.home / "gone.deb")}
        later = {"kind": "apt", "packages": ["curl"]}
        write_manifest(self.manifest_path, [missing, later])
        installer = FakeInstaller()
        code = self._run(installer)
        self.assertEqual(code, 1)
        self.assertEqual(installer.installed, [later])

    def test_failed_install_continues_and_exits_1(self):
        plan_a = {"kind": "apt", "packages": ["jq"]}
        plan_b = {"kind": "apt", "packages": ["curl"]}
        write_manifest(self.manifest_path, [plan_a, plan_b])
        installer = FakeInstaller(fail=[plan_a])
        code = self._run(installer)
        self.assertEqual(code, 1)
        self.assertEqual(installer.installed, [plan_a, plan_b])

    def test_empty_manifest_exits_0(self):
        write_manifest(self.manifest_path, [])
        installer = FakeInstaller()
        self.assertEqual(self._run(installer), 0)

    def test_deb_plan_with_real_file_is_installed_when_not_satisfied(self):
        deb = self.home / "tool.deb"
        deb.write_bytes(b"deb")
        plan = normalize_plan({"kind": "deb", "path": str(deb)}, self.home)
        write_manifest(self.manifest_path, [plan])
        installer = FakeInstaller()
        code = self._run(installer)
        self.assertEqual(code, 0)
        self.assertEqual(installer.installed, [plan])


if __name__ == "__main__":
    unittest.main()
