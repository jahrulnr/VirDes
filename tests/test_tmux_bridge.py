import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from desktop.control.tmux_bridge import (
    TerminalNotFoundError,
    TerminalValidationError,
    TmuxBridge,
)


class TmuxBridgeTests(unittest.TestCase):
    def test_create_rejects_invalid_names(self):
        bridge = TmuxBridge()
        with self.assertRaises(TerminalValidationError):
            bridge.create("bad name!")

    @patch.object(TmuxBridge, "_run")
    def test_list_sessions_parses_pipe_delimited_tmux_output(self, run_mock):
        run_mock.return_value.stdout = "native-smoke|1786961606|1786961606\n"
        run_mock.return_value.returncode = 0
        sessions = TmuxBridge().list_sessions()
        self.assertEqual(sessions[0]["name"], "native-smoke")
        self.assertEqual(sessions[0]["createdAt"], 1786961606)

    @patch.object(TmuxBridge, "_run")
    def test_send_requires_text_or_enter(self, run_mock):
        bridge = TmuxBridge()
        with self.assertRaises(TerminalValidationError):
            bridge.send("agent-1", "", enter=False)
        run_mock.assert_not_called()

    @patch.object(TmuxBridge, "_run")
    def test_send_allows_empty_text_to_press_enter(self, run_mock):
        bridge = TmuxBridge()
        bridge.send("agent-1", "", enter=True)
        run_mock.assert_called_once()
        command = run_mock.call_args[0][0]
        self.assertEqual(command[-1], "Enter")
        self.assertNotIn("-l", command)

    @patch("desktop.control.tmux_bridge.subprocess.run")
    def test_missing_session_raises_not_found(self, run_mock):
        run_mock.return_value.returncode = 1
        run_mock.return_value.stdout = ""
        bridge = TmuxBridge()
        for detail in ("can't find session: =gone", "no server running on /tmp/x"):
            run_mock.return_value.stderr = detail
            with self.assertRaises(TerminalNotFoundError):
                bridge.capture("gone")


class CreateCwdTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.home = root / "home"
        self.home.mkdir()
        self.outside = root / "outside"
        self.outside.mkdir()
        self.home_resolved = self.home.resolve()
        self.bridge = TmuxBridge(home=self.home, socket_dir=root / "tmux")

    def tmux_cwd(self, run_mock):
        command = run_mock.call_args[0][0]
        return command[command.index("-c") + 1]

    @patch.object(TmuxBridge, "_run")
    def test_create_defaults_to_resolved_home(self, run_mock):
        result = self.bridge.create("sess")
        self.assertEqual(self.tmux_cwd(run_mock), str(self.home_resolved))
        self.assertEqual(result["cwd"], str(self.home_resolved))

    @patch.object(TmuxBridge, "_run")
    def test_create_accepts_home_and_child(self, run_mock):
        for cwd in (str(self.home), str(self.home / "child")):
            result = self.bridge.create("sess", cwd=cwd)
            self.assertEqual(result["cwd"], str(Path(cwd).resolve()))
        self.assertEqual(run_mock.call_count, 2)

    @patch.object(TmuxBridge, "_run")
    def test_create_accepts_dotdot_normalized_inside_home(self, run_mock):
        child = self.home / "child"
        child.mkdir()
        result = self.bridge.create("sess", cwd=str(child / ".." / "child"))
        self.assertEqual(result["cwd"], str(child.resolve()))
        self.assertEqual(self.tmux_cwd(run_mock), str(child.resolve()))

    @patch.object(TmuxBridge, "_run")
    def test_create_rejects_cwd_outside_or_not_absolute(self, run_mock):
        bad = [
            # Sibling sharing the home prefix must not pass a string check.
            str(self.home.parent / (self.home.name + "-evil")),
            str(self.home / ".." / "outside"),
            "relative/child",
        ]
        for cwd in bad:
            with self.assertRaises(TerminalValidationError) as ctx:
                self.bridge.create("sess", cwd=cwd)
            self.assertIn(
                "cwd must stay inside the desktop home directory", str(ctx.exception)
            )
        run_mock.assert_not_called()

    @patch.object(TmuxBridge, "_run")
    def test_create_rejects_symlink_escaping_home(self, run_mock):
        link = self.home / "escape"
        link.symlink_to(self.outside)
        with self.assertRaises(TerminalValidationError):
            self.bridge.create("sess", cwd=str(link))
        run_mock.assert_not_called()

    @patch.object(TmuxBridge, "_run")
    def test_create_accepts_symlink_staying_inside_home(self, run_mock):
        inner = self.home / "inner"
        inner.mkdir()
        link = self.home / "inner-link"
        link.symlink_to(inner)
        result = self.bridge.create("sess", cwd=str(link))
        self.assertEqual(result["cwd"], str(inner.resolve()))
        self.assertEqual(self.tmux_cwd(run_mock), str(inner.resolve()))

    @patch.object(TmuxBridge, "_run")
    def test_create_rejects_unresolvable_cwd(self, run_mock):
        with self.assertRaises(TerminalValidationError) as ctx:
            self.bridge.create("sess", cwd=str(self.home) + "/\x00bad")
        self.assertIn(
            "cwd must stay inside the desktop home directory", str(ctx.exception)
        )
        run_mock.assert_not_called()

    @patch.object(TmuxBridge, "_run")
    def test_create_makes_socket_dir_for_on_demand_server(self, run_mock):
        socket_dir = Path(self._tmp.name) / "tmux"
        self.assertFalse(socket_dir.exists())
        self.bridge.create("sess")
        self.assertTrue(socket_dir.is_dir())


class RunEnvTests(unittest.TestCase):
    """tmux children inherit only the named graphical and desktop-storage
    variables, never arbitrary environment such as tokens."""

    @patch.dict(
        os.environ,
        {
            "DISPLAY": ":0",
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
            "XDG_RUNTIME_DIR": "/run/user/1000",
            "XDG_CACHE_HOME": "/home/desktop/.cache",
            "TMPDIR": "/home/desktop/.cache/tmp",
            "npm_config_cache": "/home/desktop/.cache/npm",
            "PIP_CACHE_DIR": "/home/desktop/.cache/pip",
            "GOCACHE": "/home/desktop/.cache/go-build",
            "GOMODCACHE": "/home/desktop/.cache/go-mod",
            "PLAYWRIGHT_BROWSERS_PATH": "/home/desktop/.cache/ms-playwright",
            "VIRDES_MCP_TOKEN": "secret-token",
            "CONTROL_TOKEN": "secret-control",
        },
    )
    @patch("desktop.control.tmux_bridge.subprocess.run")
    def test_run_passes_graphical_and_storage_vars_but_not_secrets(self, run_mock):
        run_mock.return_value.returncode = 0
        run_mock.return_value.stdout = ""
        run_mock.return_value.stderr = ""
        TmuxBridge()._run(["tmux", "list-sessions"], check=False)
        env = run_mock.call_args.kwargs["env"]
        self.assertEqual(env["DISPLAY"], ":0")
        self.assertEqual(
            env["DBUS_SESSION_BUS_ADDRESS"], "unix:path=/run/user/1000/bus"
        )
        self.assertEqual(env["XDG_RUNTIME_DIR"], "/run/user/1000")
        for variable, value in {
            "XDG_CACHE_HOME": "/home/desktop/.cache",
            "TMPDIR": "/home/desktop/.cache/tmp",
            "npm_config_cache": "/home/desktop/.cache/npm",
            "PIP_CACHE_DIR": "/home/desktop/.cache/pip",
            "GOCACHE": "/home/desktop/.cache/go-build",
            "GOMODCACHE": "/home/desktop/.cache/go-mod",
            "PLAYWRIGHT_BROWSERS_PATH": "/home/desktop/.cache/ms-playwright",
        }.items():
            self.assertEqual(env[variable], value)
        self.assertNotIn("VIRDES_MCP_TOKEN", env)
        self.assertNotIn("CONTROL_TOKEN", env)
        self.assertEqual(env["HOME"], "/home/desktop")
        self.assertEqual(env["USER"], "desktop")
        self.assertIn("PATH", env)

    @patch.dict(os.environ, {}, clear=True)
    @patch("desktop.control.tmux_bridge.subprocess.run")
    def test_run_omits_passthrough_vars_when_unset(self, run_mock):
        run_mock.return_value.returncode = 0
        run_mock.return_value.stdout = ""
        run_mock.return_value.stderr = ""
        TmuxBridge()._run(["tmux", "list-sessions"], check=False)
        env = run_mock.call_args.kwargs["env"]
        for variable in (
            "DISPLAY",
            "DBUS_SESSION_BUS_ADDRESS",
            "XDG_RUNTIME_DIR",
            "XDG_CACHE_HOME",
            "TMPDIR",
            "npm_config_cache",
            "PIP_CACHE_DIR",
            "GOCACHE",
            "GOMODCACHE",
            "PLAYWRIGHT_BROWSERS_PATH",
        ):
            self.assertNotIn(variable, env)


if __name__ == "__main__":
    unittest.main()
