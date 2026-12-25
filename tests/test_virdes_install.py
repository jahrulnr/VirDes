import contextlib
import io
import json
import os
import socketserver
import stat
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from desktop.broker import virdes_install


FAKE_MISE = r"""#!/usr/bin/env bash
# Fake mise: logs "cwd|args", serves ls/registry/use from $FAKE_MISE_DATA.
log="$FAKE_MISE_LOG"
data="$FAKE_MISE_DATA"
printf '%s|%s\n' "$PWD" "$*" >> "$log"
if [ -n "$FAKE_MISE_FAIL" ]; then
  echo "mise by @jdx – installing 1 tool"
  echo "some progress noise"
  echo "mise ERROR tool install failed: no such tool"
  exit 1
fi
case "$1" in
  ls)
    out="{"
    first=1
    for f in "$data"/*.json; do
      [ -e "$f" ] || continue
      tool="$(basename "$f" .json)"
      [ "$first" = 0 ] && out="$out,"
      out="$out\"$tool\":$(cat "$f")"
      first=0
    done
    echo "$out}"
    ;;
  registry)
    if [ $# -ge 2 ]; then
      grep -qx "$2" "$FAKE_MISE_REGISTRY" && exit 0 || exit 1
    fi
    cat "$FAKE_MISE_REGISTRY"
    ;;
  use)
    spec="${!#}"
    tool="${spec%%@*}"
    version="${spec#*@}"
    [ "$version" = "$spec" ] && version="latest"
    case "$tool" in
      golang) tool=go ;;
      nodejs) tool=node ;;
      jdk|openjdk) tool=java ;;
    esac
    for arg in "$@"; do
      if [ "$prev" = "--path" ]; then
        printf '[tools]\n%s = "%s"\n' "$tool" "$version" > "$arg"
      fi
      prev="$arg"
    done
    printf '[{"version":"%s","installed":true,"active":true,"install_path":"%s/installs/%s/%s"}]' \
      "$version" "$data" "$tool" "$version" > "$data/$tool.json"
    ;;
esac
exit 0
"""


class FakeBroker:
    """Minimal unix-socket broker: one JSON line request, one reply."""

    def __init__(self, responder=None):
        self.requests = []
        self.responder = responder or self._default
        self._tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self._tmp.name) / "installer.sock")
        outer = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                line = self.rfile.readline()
                if not line:
                    return
                document = json.loads(line)
                outer.requests.append(document)
                reply = outer.responder(document)
                self.wfile.write(json.dumps(reply).encode() + b"\n")
                self.wfile.flush()

        self.server = socketserver.ThreadingUnixStreamServer(self.path, Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self.thread.start()

    @staticmethod
    def _default(document):
        if document.get("action") == "report":
            return {"ok": True, "data": {"status": "ok"}}
        plan = document.get("plan") or {}
        kind = plan.get("kind")
        if kind == "apt":
            versions = {name: "1.0" for name in plan.get("packages", [])}
            disk = "12.3 MB"
        elif kind == "deb":
            versions = {"mypkg": "1.2.3"}
            disk = "4.5 MB"
        else:
            versions = {}
            disk = None
        return {
            "ok": True,
            "data": {
                "status": "installed",
                "plan": plan,
                "versions": versions,
                "diskUsed": disk,
                "seconds": 0.5,
                "log": "/var/log/virdes-install/apt.log",
            },
        }

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.project = self.root / "project"
        self.project.mkdir()

        bindir = self.root / "bin"
        bindir.mkdir()
        mise = bindir / "mise"
        mise.write_text(FAKE_MISE)
        mise.chmod(mise.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        self.mise_data = self.root / "mise-data"
        self.mise_data.mkdir()
        self.mise_log = self.root / "mise.log"
        self.registry = self.root / "registry.txt"
        self.registry.write_text("go\nnode\njq\npostgresql\n")

        self.broker = FakeBroker()
        self.addCleanup(self.broker.close)

        self.env = {
            "PATH": f"{bindir}:{os.environ['PATH']}",
            "VIRDES_INSTALL_SOCKET": self.broker.path,
            "VIRDES_INSTALL_LOG_DIR": str(self.root / "install-logs"),
            "FAKE_MISE_LOG": str(self.mise_log),
            "FAKE_MISE_DATA": str(self.mise_data),
            "FAKE_MISE_REGISTRY": str(self.registry),
        }

    def run_cli(self, argv, *, cwd=None, env_extra=None, home=None, mountinfo=None):
        out, err = io.StringIO(), io.StringIO()
        env = dict(self.env)
        env.update(env_extra or {})
        kwargs = {}
        if mountinfo is not None:
            kwargs["mountinfo"] = mountinfo
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(
            out
        ), contextlib.redirect_stderr(err):
            if cwd is not None:
                with mock.patch.object(Path, "cwd", return_value=Path(cwd)):
                    code = virdes_install.run(argv, home=home or self.home, **kwargs)
            else:
                code = virdes_install.run(argv, home=home or self.home, **kwargs)
        return code, out.getvalue(), err.getvalue()

    def mountinfo_file(self, *mount_points):
        lines = []
        for index, point in enumerate(mount_points):
            escaped = (
                point.replace("\\", "\\134")
                .replace(" ", "\\040")
                .replace("\t", "\\011")
                .replace("\n", "\\012")
            )
            lines.append(
                f"{36 + index} {35 + index} 0:46 / {escaped} rw,relatime - tmpfs tmpfs rw"
            )
        path = self.root / f"mountinfo-{len(list(self.root.glob('mountinfo-*')))}"
        path.write_text("\n".join(lines) + "\n")
        return path

    def mise_calls(self):
        if not self.mise_log.exists():
            return []
        calls = []
        for line in self.mise_log.read_text().splitlines():
            cwd, _, args = line.partition("|")
            calls.append({"args": args.split(), "cwd": cwd})
        return calls

    def broker_kinds(self):
        return [
            (r.get("action"), (r.get("plan") or {}).get("kind"))
            for r in self.broker.requests
            if r.get("action") == "install"
        ]

    # -- routing ---------------------------------------------------------

    def test_language_names_route_to_mise_with_defaults(self):
        code, out, _ = self.run_cli(["node", "java", "rust"])
        self.assertEqual(code, 0)
        specs = [c["args"][-1] for c in self.mise_calls() if c["args"][0] == "use"]
        self.assertEqual(specs, ["node@lts", "java@temurin-25", "rust@stable"])
        for call in self.mise_calls():
            if call["args"][0] == "use":
                self.assertEqual(call["args"][:2], ["use", "-g"])
        self.assertEqual(self.broker_kinds(), [])

    def test_explicit_version_and_aliases(self):
        code, _, _ = self.run_cli(["java@21", "golang", "go@1.27.5"])
        self.assertEqual(code, 0)
        specs = [c["args"][-1] for c in self.mise_calls() if c["args"][0] == "use"]
        self.assertEqual(specs, ["java@temurin-21", "go@latest", "go@1.27.5"])

    def test_apt_and_deb_and_repo_routing(self):
        deb = self.home / "tool.deb"
        deb.write_bytes(b"deb")
        code, out, _ = self.run_cli(
            ["repo:postgresql", "jq", "tree", "apt:forcedpkg", str(deb)],
            cwd=self.home,
        )
        self.assertEqual(code, 0)
        kinds = self.broker_kinds()
        self.assertEqual(
            kinds,
            [("install", "repo"), ("install", "apt"), ("install", "deb")],
        )
        apt_plan = self.broker.requests[1]["plan"]
        self.assertEqual(apt_plan["packages"], ["jq", "tree", "forcedpkg"])
        deb_plan = self.broker.requests[2]["plan"]
        self.assertEqual(deb_plan["kind"], "deb")
        self.assertTrue(deb_plan["path"].endswith("tool.deb"))

    def test_order_is_repo_apt_deb_tools(self):
        deb = self.home / "x.deb"
        deb.write_bytes(b"deb")
        code, _, _ = self.run_cli(
            ["go", "repo:pg", "jq", str(deb)], cwd=self.home
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            self.broker_kinds(),
            [("install", "repo"), ("install", "apt"), ("install", "deb")],
        )
        # mise ran last, after all broker plans
        self.assertTrue(self.mise_calls())

    def test_mise_prefix_forces_tool_route(self):
        code, _, _ = self.run_cli(["mise:postgresql-client"])
        self.assertEqual(code, 0)
        specs = [c["args"][-1] for c in self.mise_calls() if c["args"][0] == "use"]
        self.assertEqual(specs, ["postgresql-client@latest"])
        self.assertEqual(self.broker_kinds(), [])

    # -- apt fallback ------------------------------------------------------

    def _unknown_responder(self, names):
        def respond(document):
            if document.get("action") == "report":
                return {"ok": True, "data": {"status": "ok"}}
            return {
                "ok": False,
                "error": {
                    "code": "UnknownPackageError",
                    "message": "no package named",
                    "unknown": [{"name": n, "suggestions": []} for n in names],
                },
            }
        return respond

    def test_forced_apt_name_never_moves_to_mise(self):
        broker = FakeBroker(self._unknown_responder(["weirdtool"]))
        self.addCleanup(broker.close)
        code, out, err = self.run_cli(
            ["apt:weirdtool"], env_extra={"VIRDES_INSTALL_SOCKET": broker.path}
        )
        self.assertEqual(code, 1)
        self.assertIn('no package, language, or tool named "weirdtool"', err)
        self.assertFalse(any(c["args"][0] == "use" for c in self.mise_calls()))

    def test_unknown_apt_name_moves_to_mise_when_in_registry(self):
        # 'jq' is not a language, so it routes to apt; the broker claims it is
        # unknown, but the mise registry knows 'jq', so it moves to mise.
        broker = FakeBroker(self._unknown_responder(["jq"]))
        self.addCleanup(broker.close)
        code, out, err = self.run_cli(
            ["jq"], env_extra={"VIRDES_INSTALL_SOCKET": broker.path}
        )
        self.assertEqual(code, 0, err)
        specs = [c["args"][-1] for c in self.mise_calls() if c["args"][0] == "use"]
        self.assertEqual(specs, ["jq@latest"])

    def test_unknown_name_prints_close_matches(self):
        def respond(document):
            if document.get("action") == "report":
                return {"ok": True, "data": {"status": "ok"}}
            return {
                "ok": False,
                "error": {
                    "code": "UnknownPackageError",
                    "message": "no package named",
                    "unknown": [{"name": "postgresql-client-16", "suggestions": ["postgresql-client"]}],
                },
            }

        broker = FakeBroker(respond)
        self.addCleanup(broker.close)
        code, out, err = self.run_cli(
            ["postgresql-client-16"], env_extra={"VIRDES_INSTALL_SOCKET": broker.path}
        )
        self.assertEqual(code, 1)
        self.assertIn('no package, language, or tool named "postgresql-client-16"', err)
        self.assertIn("close matches", err)

    # -- project mode -------------------------------------------------------

    def test_project_mode_uses_mise_toml(self):
        code, _, _ = self.run_cli(["--project", "go"], cwd=self.project)
        self.assertEqual(code, 0)
        use = [c for c in self.mise_calls() if c["args"][0] == "use"]
        self.assertEqual(len(use), 1)
        self.assertEqual(
            use[0]["args"],
            ["use", "--pin", "--path", "./mise.toml", "--", "go@latest"],
        )
        self.assertTrue((self.project / "mise.toml").exists())

    def test_host_project_refusal(self):
        host_project = self.home / "workspace" / "host-project" / "sub"
        host_project.mkdir(parents=True)
        mountinfo = self.mountinfo_file(
            "/", "/somewhere/else", str((self.home / "workspace" / "host-project").resolve())
        )
        code, _, err = self.run_cli(
            ["--project", "go"], cwd=host_project, mountinfo=mountinfo
        )
        self.assertEqual(code, 2)
        self.assertIn("mounted host project", err)
        self.assertEqual(self.broker_kinds(), [])
        self.assertFalse((host_project / "mise.toml").exists())

    def test_host_project_allows_without_mount_line(self):
        host_project = self.home / "workspace" / "host-project"
        host_project.mkdir(parents=True)
        mountinfo = self.mountinfo_file("/", "/somewhere/else")
        code, _, err = self.run_cli(
            ["--project", "go"], cwd=host_project, mountinfo=mountinfo
        )
        self.assertEqual(code, 0, err)
        self.assertTrue((host_project / "mise.toml").exists())

    def test_host_project_mountinfo_escaped_space(self):
        spaced_home = self.root / "my home"
        host_project = spaced_home / "workspace" / "host-project"
        host_project.mkdir(parents=True)
        mountinfo = self.mountinfo_file(
            str((spaced_home / "workspace" / "host-project").resolve())
        )
        code, _, err = self.run_cli(
            ["--project", "go"], cwd=host_project, home=spaced_home,
            mountinfo=mountinfo,
        )
        self.assertEqual(code, 2)
        self.assertIn("mounted host project", err)

    def test_host_project_unreadable_mountinfo_refuses(self):
        host_project = self.home / "workspace" / "host-project"
        host_project.mkdir(parents=True)
        code, _, err = self.run_cli(
            ["--project", "go"],
            cwd=host_project,
            mountinfo=self.root / "does-not-exist",
        )
        self.assertEqual(code, 2)
        self.assertIn("mounted host project", err)

    def test_no_project_flag_is_never_refused(self):
        host_project = self.home / "workspace" / "host-project"
        host_project.mkdir(parents=True)
        mountinfo = self.mountinfo_file(
            str((self.home / "workspace" / "host-project").resolve())
        )
        code, out, err = self.run_cli(
            ["go"], cwd=host_project, mountinfo=mountinfo
        )
        self.assertEqual(code, 0, err)
        self.assertIn("installed  go", out)

    # -- output and failures -------------------------------------------------

    def test_output_lines(self):
        code, out, _ = self.run_cli(["jq", "repo:postgresql"])
        self.assertEqual(code, 0)
        lines = out.strip().splitlines()
        self.assertTrue(
            any(l.startswith("installed  jq 1.0  apt") for l in lines), lines
        )
        self.assertTrue(
            any(l.startswith("enabled  repository postgresql") for l in lines), lines
        )

    def test_unchanged_lines(self):
        def respond(document):
            if document.get("action") == "report":
                return {"ok": True, "data": {"status": "ok"}}
            plan = document.get("plan") or {}
            return {
                "ok": True,
                "data": {
                    "status": "unchanged",
                    "plan": plan,
                    "versions": {"jq": "1.6-2.1"},
                    "diskUsed": None,
                    "seconds": 0.1,
                    "log": "/x",
                },
            }

        broker = FakeBroker(respond)
        self.addCleanup(broker.close)
        code, out, _ = self.run_cli(
            ["jq"], env_extra={"VIRDES_INSTALL_SOCKET": broker.path}
        )
        self.assertEqual(code, 0)
        self.assertIn("unchanged  jq 1.6-2.1", out)

    def test_missing_socket_reports_unavailable(self):
        code, out, err = self.run_cli(
            ["jq"], env_extra={"VIRDES_INSTALL_SOCKET": "/nonexistent/installer.sock"}
        )
        self.assertEqual(code, 1)
        self.assertIn("install service is not running", err)

    def test_install_failure_prints_reason_and_log(self):
        def respond(document):
            if document.get("action") == "report":
                return {"ok": True, "data": {"status": "ok"}}
            return {
                "ok": False,
                "error": {"code": "InstallError", "message": "E: boom (log: /x)"},
            }

        broker = FakeBroker(respond)
        self.addCleanup(broker.close)
        code, out, err = self.run_cli(
            ["jq"], env_extra={"VIRDES_INSTALL_SOCKET": broker.path}
        )
        self.assertEqual(code, 1)
        self.assertIn("E: boom", err)
        self.assertIn("log:", err)

    def test_usage_and_help(self):
        code, _, err = self.run_cli([])
        self.assertEqual(code, 2)
        self.assertIn("usage:", err)

    def test_mise_failure_fails_step(self):
        code, out, err = self.run_cli(["go"], env_extra={"FAKE_MISE_FAIL": "1"})
        self.assertEqual(code, 1)
        self.assertIn("go@latest failed: tool install failed: no such tool", err)
        self.assertIn("mise.log", err)

    def test_failed_tool_sends_failed_report(self):
        code, _, _ = self.run_cli(["go"], env_extra={"FAKE_MISE_FAIL": "1"})
        self.assertEqual(code, 1)
        reports = [r for r in self.broker.requests if r.get("action") == "report"]
        self.assertEqual(len(reports), 1)
        report = reports[0]
        self.assertEqual(report["tool"], "go")
        self.assertIsNone(report["version"])
        self.assertEqual(report["status"], "failed")
        self.assertIn("message", report)
        self.assertIn("no such tool", report["message"])

    def test_parallel_installs_of_same_tool_report_unchanged(self):
        out = io.StringIO()
        err = io.StringIO()

        def worker():
            virdes_install.run(["go"], home=self.home)

        with mock.patch.dict(os.environ, self.env), contextlib.redirect_stdout(
            out
        ), contextlib.redirect_stderr(err):
            threads = [threading.Thread(target=worker) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        text = out.getvalue()
        self.assertIn("installed  go", text)
        self.assertIn("unchanged  go", text)

    def test_help_anywhere_and_bad_flags(self):
        code, out, _ = self.run_cli(["go", "--help"])
        self.assertEqual(code, 0)
        self.assertIn("usage:", out)
        code, _, err = self.run_cli(["-h"])
        self.assertEqual(code, 0)
        code, _, err = self.run_cli(["--bogus"])
        self.assertEqual(code, 2)
        self.assertIn("usage:", err)
        code, _, err = self.run_cli(["go", "--version"])
        self.assertEqual(code, 2)

    def test_null_disk_used_omits_column(self):
        def respond(document):
            if document.get("action") == "report":
                return {"ok": True, "data": {"status": "ok"}}
            plan = document.get("plan") or {}
            return {
                "ok": True,
                "data": {
                    "status": "installed",
                    "plan": plan,
                    "versions": {"jq": "1.6-2.1"},
                    "diskUsed": None,
                    "seconds": 0.5,
                    "log": "/x",
                },
            }

        broker = FakeBroker(respond)
        self.addCleanup(broker.close)
        code, out, _ = self.run_cli(
            ["jq"], env_extra={"VIRDES_INSTALL_SOCKET": broker.path}
        )
        self.assertEqual(code, 0)
        self.assertIn("installed  jq 1.6-2.1  apt  0.5s", out)
        self.assertNotIn("unknown", out)

    def test_mise_ls_and_registry_are_not_logged(self):
        broker = FakeBroker(self._unknown_responder(["jq"]))
        self.addCleanup(broker.close)
        code, _, _ = self.run_cli(
            ["jq"], env_extra={"VIRDES_INSTALL_SOCKET": broker.path}
        )
        self.assertEqual(code, 0)
        log = Path(self.env["VIRDES_INSTALL_LOG_DIR"]) / "mise" / "mise.log"
        text = log.read_text()
        self.assertIn("use", text)
        self.assertNotIn("ls --json", text)
        self.assertNotIn("registry", text)


if __name__ == "__main__":
    unittest.main()
