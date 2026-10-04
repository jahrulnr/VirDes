import unittest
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


if __name__ == "__main__":
    unittest.main()
