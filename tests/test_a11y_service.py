import contextlib
import grp
import io
import json
import os
import socket
import socketserver
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from desktop.control import a11y_service
from desktop.control.tmux_bridge import (
    TerminalError,
    TerminalNotFoundError,
    TerminalValidationError,
    TmuxBridge,
)


WINDOW = [20, 40, 1400, 840]


class ValidateUrlTests(unittest.TestCase):
    def test_rejects_missing_and_blank_url(self):
        for request in ({}, {"url": ""}, {"url": "   "}, {"url": 42}):
            with self.assertRaises(ValueError):
                a11y_service._validate_url(request)

    def test_rejects_non_http_schemes(self):
        for url in ("file:///etc/passwd", "javascript:alert(1)", "chrome://flags", "about:blank"):
            with self.assertRaises(ValueError):
                a11y_service._validate_url({"url": url})

    def test_rejects_embedded_credentials(self):
        with self.assertRaises(ValueError):
            a11y_service._validate_url({"url": "http://user:secret@127.0.0.1:8077"})

    def test_rejects_overlong_url(self):
        with self.assertRaises(ValueError):
            a11y_service._validate_url({"url": "http://127.0.0.1/" + "a" * 3000})

    def test_accepts_http_and_https(self):
        self.assertEqual(
            a11y_service._validate_url({"url": " http://127.0.0.1:8077/library "}),
            "http://127.0.0.1:8077/library",
        )
        self.assertEqual(
            a11y_service._validate_url({"url": "https://example.com"}),
            "https://example.com",
        )


class ChromiumLogTests(unittest.TestCase):
    def setUp(self):
        self._log_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._log_dir.cleanup)
        self.log_path = Path(self._log_dir.name) / "chromium.log"
        patcher = patch.object(a11y_service, "CHROMIUM_LOG_PATH", self.log_path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_log(self, content: bytes) -> int:
        self.log_path.write_bytes(content)
        return self.log_path.stat().st_size

    def test_returns_last_nonempty_line_written_after_offset(self):
        offset = self.write_log(b"old launch noise\n")
        with self.log_path.open("ab") as log:
            log.write(b"first detail\n\nlast useful error\n")
        self.assertEqual(
            a11y_service._last_chromium_log_line(offset), "last useful error"
        )

    def test_lines_before_the_64kib_tail_are_not_read(self):
        # The only nonempty line sits before the last 64 KiB of appended
        # output, so the bounded read never sees it.
        self.write_log(b"only-early-line\n" + b" " * (70 * 1024))
        self.assertEqual(
            a11y_service._last_chromium_log_line(0), "no browser output"
        )

    def test_the_sandbox_hint_is_only_for_hosts_that_need_it(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.assertEqual(a11y_service._sandbox_hint(root), "")
            for path in ("sys/kernel", "self/attr"):
                (root / path).mkdir(parents=True)
            for limited, profile, wanted in (
                ("1", "unconfined", True),
                ("1", "runc (unconfined)", False),
                ("0", "unconfined", False),
            ):
                (root / "sys/kernel/apparmor_restrict_unprivileged_userns").write_text(limited + "\n")
                (root / "self/attr/current").write_text(profile + "\n")
                hint = a11y_service._sandbox_hint(root)
                self.assertEqual("VIRDES_APPARMOR=runc" in hint, wanted, (limited, profile))

    def test_line_inside_the_tail_is_found_despite_verbose_output(self):
        self.write_log(b"y" * (70 * 1024) + b"\nreal-error\n")
        self.assertEqual(a11y_service._last_chromium_log_line(0), "real-error")

    def test_reported_line_is_capped_at_1024_chars(self):
        self.write_log(b"H" * 2000 + b"T" * 1024 + b"\n")
        result = a11y_service._last_chromium_log_line(0)
        self.assertEqual(len(result), 1024)
        self.assertEqual(result, "T" * 1024)


class FakeProcess:
    def __init__(self, command, **_kwargs):
        self.command = command
        self.returncode = None

    def poll(self):
        return self.returncode


class ExitedProcess(FakeProcess):
    """A chromium CLI that delegated to the running instance and exited."""

    def __init__(self, command, **_kwargs):
        super().__init__(command)
        self.returncode = 0


class FailedProcess(FakeProcess):
    """A chromium CLI that exited before any window could appear."""

    def __init__(self, command, returncode=1, **_kwargs):
        super().__init__(command)
        self.returncode = returncode


def fake_run_factory(window_ids=({7},), active_window=7, stacking=()):
    windows_calls = iter(window_ids)
    presented = []

    def fake_run(command, **_kwargs):
        class Result:
            stdout = ""
            returncode = 0

        if command[:3] == ["xdotool", "search", "--onlyvisible"]:
            Result.stdout = "\n".join(str(w) for w in next(windows_calls, set()))
        elif command[:2] == ["xprop", "-root"]:
            Result.stdout = " ".join(stacking)
        elif command[:2] == ["xdotool", "getwindowname"]:
            Result.stdout = "Example Domain - Chromium\n"
        elif command[:2] == ["xdotool", "getactivewindow"]:
            Result.stdout = f"{active_window}\n"
        elif command[:2] in (
            ["xdotool", "windowmove"],
            ["xdotool", "windowsize"],
            ["xdotool", "windowactivate"],
        ):
            presented.append(command)
        return Result()

    fake_run.presented = presented
    return fake_run


class OpenUrlTests(unittest.TestCase):
    def setUp(self):
        self._log_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._log_dir.cleanup)
        self.chromium_log = Path(self._log_dir.name) / "chromium.log"
        patcher = patch.object(a11y_service, "CHROMIUM_LOG_PATH", self.chromium_log)
        patcher.start()
        self.addCleanup(patcher.stop)
        # The computer that runs the tests may be one that needs the hint.
        hint = patch.object(a11y_service, "_sandbox_hint", return_value="")
        hint.start()
        self.addCleanup(hint.stop)

    def test_rejects_bad_url_before_launch(self):
        with self.assertRaises(ValueError), patch.object(
            a11y_service.subprocess, "Popen", side_effect=AssertionError("must not launch")
        ):
            a11y_service.open_url({"url": "file:///etc/passwd"})

    def test_launches_chromium_with_args_and_new_window(self):
        launched = []
        fake_run = fake_run_factory((set(), {4}, {4, 9}), active_window=9)

        def fake_popen(command, **kwargs):
            launched.append((command, kwargs))
            return FakeProcess(command)

        with (
            patch.object(a11y_service.subprocess, "Popen", side_effect=fake_popen),
            patch.object(a11y_service.subprocess, "run", side_effect=fake_run),
            patch.object(a11y_service.time, "sleep"),
        ):
            result = a11y_service.open_url({"url": "http://127.0.0.1:8077", "window": WINDOW})

        command, kwargs = launched[0]
        self.assertEqual(command[0], "chromium")
        self.assertIn("--new-window", command)
        self.assertEqual(command[-1], "http://127.0.0.1:8077")
        self.assertTrue(kwargs["start_new_session"])
        self.assertEqual(result["url"], "http://127.0.0.1:8077")
        self.assertEqual(result["windowId"], 9)
        self.assertTrue(result["focused"])
        self.assert_presents_window(fake_run.presented, 9)

    def test_ignores_windows_that_already_existed(self):
        with (
            patch.object(a11y_service.subprocess, "Popen", side_effect=lambda *a, **k: FakeProcess(a[0])),
            patch.object(a11y_service.subprocess, "run", side_effect=fake_run_factory((set(), {4}, {4, 8}))),
            patch.object(a11y_service.time, "sleep"),
        ):
            result = a11y_service.open_url({"url": "http://example.com", "window": WINDOW})
        self.assertEqual(result["windowId"], 8)

    def test_reports_launch_failure_when_no_window_appears(self):
        with (
            patch.object(a11y_service.subprocess, "Popen", side_effect=lambda *a, **k: FakeProcess(a[0])),
            patch.object(a11y_service.subprocess, "run", side_effect=fake_run_factory((set(), {4}, {4}, {4}))),
            patch.object(a11y_service.time, "sleep"),
            patch.object(a11y_service.time, "monotonic", side_effect=[0, 11]),
        ):
            with self.assertRaises(a11y_service.LaunchError):
                a11y_service.open_url({"url": "http://example.com", "window": WINDOW})

    def test_nonzero_exit_reports_code_and_last_new_log_line(self):
        self.chromium_log.write_bytes(b"noise from an earlier launch\n")

        def fake_popen(command, **_kwargs):
            with self.chromium_log.open("ab") as log:
                log.write(b"browser detail\nlast useful error\n")
            return FailedProcess(command, 1)

        with (
            patch.object(a11y_service.subprocess, "Popen", side_effect=fake_popen),
            patch.object(a11y_service.subprocess, "run", side_effect=fake_run_factory(())),
            patch.object(a11y_service.time, "sleep"),
        ):
            with self.assertRaises(a11y_service.LaunchError) as raised:
                a11y_service.open_url({"url": "http://example.com", "window": WINDOW})

        self.assertEqual(
            str(raised.exception),
            "chromium exited with code 1: last useful error",
        )

    def test_nonzero_exit_without_output_reports_no_browser_output(self):
        def fake_popen(command, **_kwargs):
            return FailedProcess(command, 1)

        with (
            patch.object(a11y_service.subprocess, "Popen", side_effect=fake_popen),
            patch.object(a11y_service.subprocess, "run", side_effect=fake_run_factory(())),
            patch.object(a11y_service.time, "sleep"),
        ):
            with self.assertRaises(a11y_service.LaunchError) as raised:
                a11y_service.open_url({"url": "http://example.com", "window": WINDOW})

        self.assertEqual(
            str(raised.exception), "chromium exited with code 1: no browser output"
        )

    def test_zero_exit_keeps_waiting_for_a_window(self):
        # Exit 0 can be delegation to a running instance; the launch keeps
        # waiting and still returns the window when one appears.
        fake_run = fake_run_factory((set(), set(), {11}))

        def fake_popen(command, **_kwargs):
            return ExitedProcess(command)

        with (
            patch.object(a11y_service.subprocess, "Popen", side_effect=fake_popen),
            patch.object(a11y_service.subprocess, "run", side_effect=fake_run),
            patch.object(a11y_service.time, "sleep"),
        ):
            result = a11y_service.open_url({"url": "http://example.com", "window": WINDOW})

        self.assertEqual(result["windowId"], 11)

    def test_zero_exit_without_window_keeps_timeout_error(self):
        with (
            patch.object(
                a11y_service.subprocess,
                "Popen",
                side_effect=lambda *a, **k: ExitedProcess(a[0]),
            ),
            patch.object(a11y_service.subprocess, "run", side_effect=fake_run_factory(())),
            patch.object(a11y_service.time, "sleep"),
            patch.object(a11y_service.time, "monotonic", side_effect=[0, 11]),
        ):
            with self.assertRaises(a11y_service.LaunchError) as raised:
                a11y_service.open_url({"url": "http://example.com", "window": WINDOW})

        self.assertEqual(str(raised.exception), "chromium window did not appear")

    def assert_presents_window(self, presented, window_id):
        wanted = [
            ["xdotool", "windowmove", str(window_id), "20", "40"],
            ["xdotool", "windowsize", str(window_id), "1400", "840"],
            ["xdotool", "windowactivate", str(window_id)],
        ]
        for command in wanted:
            self.assertIn(command, presented)

    def test_place_browser_moves_the_open_window_without_raising_it(self):
        commands = []
        with (
            patch.object(a11y_service, "_frontmost_chromium_window", side_effect=[9, None]),
            patch.object(
                a11y_service.subprocess, "run", side_effect=lambda c, **k: commands.append(c)
            ),
        ):
            self.assertEqual(a11y_service.place_browser({"window": WINDOW}), {"moved": True})
            self.assertEqual(a11y_service.place_browser({"window": WINDOW}), {"moved": False})
        self.assertEqual(
            commands,
            [
                ["xdotool", "windowmove", "9", "20", "40"],
                ["xdotool", "windowsize", "9", "1400", "840"],
            ],
        )

    def test_a_window_must_be_four_pixel_values(self):
        for window in (None, [1, 2, 3], [0, 0, 10, -1], [0, 0, "10", 10], [0, 0, 10, True], [0, 0, 99999, 9]):
            with self.assertRaises(ValueError):
                a11y_service.place_browser({"window": window})

    def test_reuses_frontmost_window_as_a_tab(self):
        launched = []
        # One visible Chromium window (9) below a non-browser window in the
        # stacking order; it is still the window a coordinate click would hit.
        fake_run = fake_run_factory(({9}, {9}, {9}), active_window=9, stacking=["0x9", "0xdead"])

        def fake_popen(command, **kwargs):
            launched.append((command, kwargs))
            return ExitedProcess(command)

        with (
            patch.object(a11y_service.subprocess, "Popen", side_effect=fake_popen),
            patch.object(a11y_service.subprocess, "run", side_effect=fake_run),
            patch.object(a11y_service.time, "sleep"),
        ):
            result = a11y_service.open_url({"url": "http://127.0.0.1:8077", "window": WINDOW})

        command, _kwargs = launched[0]
        self.assertEqual(command, ["chromium", "http://127.0.0.1:8077"])
        self.assertNotIn("--new-window", command)
        self.assertEqual(result["windowId"], 9)
        self.assert_presents_window(fake_run.presented, 9)

    def test_reuse_picks_topmost_browser_below_other_windows(self):
        # A terminal or second browser may sit above in the stack; the reuse
        # target must be the topmost window that is actually Chromium.
        with patch.object(
            a11y_service.subprocess,
            "run",
            side_effect=fake_run_factory(({5, 9},), stacking=["0x5", "0x9", "0xbeef"]),
        ):
            self.assertEqual(a11y_service._frontmost_chromium_window(), 9)

    def test_reuse_prefers_window_spawned_when_handoff_fails(self):
        launched = []
        fake_run = fake_run_factory(({9}, {9}, {9, 10}), active_window=10, stacking=["0x9"])

        def fake_popen(command, **kwargs):
            launched.append((command, kwargs))
            return FakeProcess(command)

        with (
            patch.object(a11y_service.subprocess, "Popen", side_effect=fake_popen),
            patch.object(a11y_service.subprocess, "run", side_effect=fake_run),
            patch.object(a11y_service.time, "sleep"),
        ):
            result = a11y_service.open_url({"url": "http://example.com", "window": WINDOW})

        command, _kwargs = launched[0]
        self.assertEqual(command, ["chromium", "http://example.com"])
        self.assertEqual(result["windowId"], 10)
        self.assert_presents_window(fake_run.presented, 10)


class BrowserStatusTests(unittest.TestCase):
    def setUp(self):
        self._log_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._log_dir.cleanup)
        patcher = patch.object(
            a11y_service, "CHROMIUM_LOG_PATH", Path(self._log_dir.name) / "chromium.log"
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        state = patch.object(a11y_service, "_browser_state", "unknown")
        state.start()
        self.addCleanup(state.stop)

    def status(self):
        return a11y_service.browser_status()["status"]

    def test_unknown_before_any_launch(self):
        self.assertEqual(self.status(), "unknown")

    def test_validation_error_does_not_change_state(self):
        with patch.object(a11y_service, "_browser_state", "ready"):
            with self.assertRaises(ValueError):
                a11y_service.open_url({"url": "file:///etc/passwd"})
            self.assertEqual(self.status(), "ready")

    def test_failed_launch_marks_failed(self):
        with (
            patch.object(
                a11y_service.subprocess,
                "Popen",
                side_effect=lambda *a, **k: FailedProcess(a[0], 1),
            ),
            patch.object(a11y_service.subprocess, "run", side_effect=fake_run_factory(())),
            patch.object(a11y_service.time, "sleep"),
        ):
            with self.assertRaises(a11y_service.LaunchError):
                a11y_service.open_url({"url": "http://example.com", "window": WINDOW})
        self.assertEqual(self.status(), "failed")

    def test_successful_launch_marks_ready(self):
        with (
            patch.object(
                a11y_service.subprocess,
                "Popen",
                side_effect=lambda *a, **k: FakeProcess(a[0]),
            ),
            patch.object(
                a11y_service.subprocess,
                "run",
                side_effect=fake_run_factory((set(), set(), {21})),
            ),
            patch.object(a11y_service.time, "sleep"),
        ):
            result = a11y_service.open_url({"url": "http://example.com", "window": WINDOW})
        self.assertEqual(result["windowId"], 21)
        self.assertEqual(self.status(), "ready")

    def test_failed_then_successful_launch_recovers_to_ready(self):
        processes = iter(
            [FailedProcess(["chromium"], 1), FakeProcess(["chromium"])]
        )
        with (
            patch.object(
                a11y_service.subprocess, "Popen", side_effect=lambda *a, **k: next(processes)
            ),
            patch.object(
                a11y_service.subprocess,
                "run",
                side_effect=fake_run_factory((set(), set(), set(), set(), {22})),
            ),
            patch.object(a11y_service.time, "sleep"),
        ):
            with self.assertRaises(a11y_service.LaunchError):
                a11y_service.open_url({"url": "http://example.com", "window": WINDOW})
            self.assertEqual(self.status(), "failed")
            result = a11y_service.open_url({"url": "http://example.com", "window": WINDOW})
        self.assertEqual(result["windowId"], 22)
        self.assertEqual(self.status(), "ready")

    def test_adapter_serves_requests_on_worker_threads(self):
        # A slow open_url must not stall browser_status lookups.
        self.assertTrue(
            issubclass(a11y_service.SessionAdapterServer, socketserver.ThreadingMixIn)
        )
        self.assertTrue(
            issubclass(a11y_service.SessionAdapterServer, socketserver.UnixStreamServer)
        )


class SessionHandlerTests(unittest.TestCase):
    """The socket line bound must carry the documented URL limit."""

    def run_handler(self, payload: bytes) -> dict[str, object]:
        handler = a11y_service.SessionHandler.__new__(a11y_service.SessionHandler)
        handler.rfile = io.BytesIO(payload)
        handler.wfile = io.BytesIO()
        handler.handle()
        return json.loads(handler.wfile.getvalue())

    def request_line(self, url: str) -> bytes:
        return (json.dumps({"op": "open_url", "url": url, "window": WINDOW}) + "\n").encode()

    def test_open_url_request_at_the_url_limit_reaches_validation(self):
        url = "http://127.0.0.1/" + "a" * (a11y_service.MAX_URL_LENGTH - 17)
        self.assertEqual(len(url), a11y_service.MAX_URL_LENGTH)
        self.assertGreater(len(self.request_line(url)), 1024)
        with patch.object(
            a11y_service, "open_url", return_value={"url": url, "windowId": 7}
        ) as launch:
            response = self.run_handler(self.request_line(url))
        self.assertTrue(response["ok"], response)
        self.assertEqual(launch.call_args[0][0]["url"], url)

    def test_open_url_over_limit_is_a_url_rejection_not_a_transport_one(self):
        url = "http://127.0.0.1/" + "a" * (a11y_service.MAX_URL_LENGTH - 16)
        self.assertEqual(len(url), a11y_service.MAX_URL_LENGTH + 1)
        with patch.object(
            a11y_service.subprocess,
            "Popen",
            side_effect=AssertionError("must not launch"),
        ):
            response = self.run_handler(self.request_line(url))
        self.assertFalse(response["ok"])
        self.assertEqual(response["error"]["code"], "VALIDATION")
        self.assertIn("too long", response["error"]["message"])

    def test_open_url_unicode_request_at_the_url_limit_reaches_open_url(self):
        # Astral characters serialize as \uXXXX\uXXXX surrogate pairs under
        # ensure_ascii — 12 bytes per URL character — so a full-length
        # Unicode URL expands well past the decoded 2048 characters.
        url = "http://127.0.0.1/" + "🎉" * 1028 + "?q=" + "🎉" * 1000
        self.assertEqual(len(url), a11y_service.MAX_URL_LENGTH)
        line = self.request_line(url)
        self.assertGreater(len(line), 16 * 1024)
        self.assertLessEqual(len(line), a11y_service.MAX_REQUEST_BYTES)
        with patch.object(
            a11y_service, "open_url", return_value={"url": url, "windowId": 7}
        ) as launch:
            response = self.run_handler(line)
        self.assertTrue(response["ok"], response)
        self.assertEqual(launch.call_args[0][0]["url"], url)

    def test_open_url_unicode_over_limit_is_a_url_rejection(self):
        url = "http://127.0.0.1/" + "🎉" * (a11y_service.MAX_URL_LENGTH - 16)
        self.assertEqual(len(url), a11y_service.MAX_URL_LENGTH + 1)
        line = self.request_line(url)
        self.assertLessEqual(len(line), a11y_service.MAX_REQUEST_BYTES)
        with patch.object(
            a11y_service.subprocess,
            "Popen",
            side_effect=AssertionError("must not launch"),
        ):
            response = self.run_handler(line)
        self.assertFalse(response["ok"])
        self.assertEqual(response["error"]["code"], "VALIDATION")
        self.assertIn("too long", response["error"]["message"])

    def test_unbounded_lines_stay_bounded(self):
        handler = a11y_service.SessionHandler.__new__(a11y_service.SessionHandler)
        payload = b'{"op":"open_url","url":"' + b"a" * (64 * 1024) + b'"}'
        handler.rfile = io.BytesIO(payload)
        handler.wfile = io.BytesIO()
        handler.handle()
        response = json.loads(handler.wfile.getvalue())
        self.assertFalse(response["ok"])
        self.assertEqual(response["error"]["code"], "VALIDATION")
        handler.rfile = io.BytesIO(b'{"op":"clipboard_write","text":"' + b"a" * (1024 * 1024))
        handler.handle()
        self.assertLessEqual(
            handler.rfile.tell(), a11y_service.MAX_CLIPBOARD_REQUEST_BYTES + 1
        )

    def test_clipboard_text_may_be_longer_than_other_requests(self):
        text = "\u0001" * a11y_service.MAX_CLIPBOARD_BYTES
        with patch.object(a11y_service, "_clipboard") as clipboard:
            clipboard.write.return_value = {"version": "v"}
            response = self.run_handler(
                json.dumps({"op": "clipboard_write", "text": text}).encode() + b"\n"
            )
        self.assertEqual(response, {"ok": True, "data": {"version": "v"}})
        clipboard.write.assert_called_once_with(text)

    def test_browser_status_op_returns_adapter_state(self):
        with patch.object(a11y_service, "_browser_state", "failed"):
            response = self.run_handler(b'{"op":"browser_status"}\n')
        self.assertTrue(response["ok"], response)
        self.assertEqual(response["data"], {"status": "failed"})

    def test_empty_and_malformed_requests_are_validation_errors(self):
        for payload in (b"", b"not json\n", b'{"op":"bogus"}\n'):
            response = self.run_handler(payload)
            self.assertFalse(response["ok"], payload)
            self.assertEqual(response["error"]["code"], "VALIDATION")


class SetDisplayTests(unittest.TestCase):
    """set_display turns the screen under the launch lock; once the mode is
    set, a window that will not reflow is logged rather than fatal."""

    def test_a_busy_launch_lock_fails_before_touching_the_screen(self):
        with patch.object(a11y_service, "_launch_lock") as lock, patch.object(
            a11y_service, "display_set_mode"
        ) as set_mode:
            lock.acquire.return_value = False
            with self.assertRaises(TimeoutError):
                a11y_service.set_display({"width": 720, "height": 1280})
        set_mode.assert_not_called()

    def test_set_display_sets_the_mode_and_reflows(self):
        with patch.object(a11y_service, "display_set_mode") as set_mode, patch.object(
            a11y_service, "_reflow_windows"
        ) as reflow:
            result = a11y_service.set_display({"width": 720, "height": 1280})
        set_mode.assert_called_once_with(720, 1280)
        reflow.assert_called_once_with(720, 1280)
        self.assertEqual(result, {"width": 720, "height": 1280})

    def test_a_reflow_failure_still_succeeds_once_the_mode_is_set(self):
        with patch.object(a11y_service, "display_set_mode") as set_mode, patch.object(
            a11y_service, "_reflow_windows", side_effect=RuntimeError("xdotool gone")
        ):
            result = a11y_service.set_display({"width": 720, "height": 1280})
        set_mode.assert_called_once_with(720, 1280)
        self.assertEqual(result, {"width": 720, "height": 1280})


class AdapterConcurrencyTests(unittest.TestCase):
    """The threaded adapter keeps the old single-threaded ordering: snapshot
    and open_url never run concurrently, while browser_status stays
    responsive because it never takes the launch lock."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._log_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._log_dir.cleanup)
        patcher = patch.object(
            a11y_service,
            "CHROMIUM_LOG_PATH",
            Path(self._log_dir.name) / "chromium.log",
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        state = patch.object(a11y_service, "_browser_state", "unknown")
        state.start()
        self.addCleanup(state.stop)
        group = grp.getgrgid(os.getegid()).gr_name
        self.socket_path = str(Path(self._tmp.name) / "a11y.sock")
        self.server = a11y_service.SessionAdapterServer(self.socket_path, group)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.server_close)

    def request(self, payload: dict, timeout: float = 10.0) -> dict:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(timeout)
            client.connect(self.socket_path)
            client.sendall(json.dumps(payload).encode() + b"\n")
            response = bytearray()
            while not response.endswith(b"\n"):
                chunk = client.recv(65536)
                if not chunk:
                    break
                response.extend(chunk)
        return json.loads(response)

    def request_async(self, payload: dict) -> tuple[threading.Thread, dict]:
        result: dict = {}

        def call():
            result["response"] = self.request(payload)

        thread = threading.Thread(target=call, daemon=True)
        thread.start()
        return thread, result

    def open_url_success_patches(self, frontmost) -> contextlib.ExitStack:
        """Patches that let a reuse-path open_url complete without a desktop."""
        stack = contextlib.ExitStack()
        stack.enter_context(
            patch.object(a11y_service, "_frontmost_chromium_window", side_effect=frontmost)
        )
        stack.enter_context(
            patch.object(
                a11y_service.subprocess,
                "Popen",
                side_effect=lambda *a, **k: ExitedProcess(a[0]),
            )
        )
        stack.enter_context(
            patch.object(
                a11y_service.subprocess,
                "run",
                side_effect=fake_run_factory((set(),)),
            )
        )
        stack.enter_context(patch.object(a11y_service.time, "sleep"))
        return stack

    def test_snapshot_and_open_url_never_run_concurrently(self):
        snapshot_entered = threading.Event()
        snapshot_release = threading.Event()

        def blocking_snapshot(_request):
            snapshot_entered.set()
            snapshot_release.wait(timeout=10)
            return {"nodes": []}

        open_entered = threading.Event()

        def frontmost():
            open_entered.set()
            return 7

        with (
            patch.object(a11y_service, "snapshot", side_effect=blocking_snapshot),
            self.open_url_success_patches(frontmost),
        ):
            snap_thread, snap_result = self.request_async({"op": "snapshot"})
            self.assertTrue(snapshot_entered.wait(timeout=5))
            open_thread, open_result = self.request_async(
                {"op": "open_url", "url": "http://example.com", "window": WINDOW}
            )
            # The launch must still be queued behind the snapshot.
            self.assertFalse(open_entered.wait(timeout=0.3))
            snapshot_release.set()
            snap_thread.join(timeout=5)
            open_thread.join(timeout=5)

        self.assertTrue(snap_result["response"]["ok"], snap_result)
        self.assertTrue(open_result["response"]["ok"], open_result)

    def test_two_snapshots_do_not_run_concurrently(self):
        calls = []
        first_entered = threading.Event()
        second_entered = threading.Event()
        release = threading.Event()

        def blocking_snapshot(_request):
            index = len(calls)
            calls.append(1)
            (first_entered if index == 0 else second_entered).set()
            release.wait(timeout=10)
            return {"nodes": []}

        with patch.object(a11y_service, "snapshot", side_effect=blocking_snapshot):
            first_thread, first_result = self.request_async({"op": "snapshot"})
            self.assertTrue(first_entered.wait(timeout=5))
            second_thread, second_result = self.request_async({"op": "snapshot"})
            self.assertFalse(second_entered.wait(timeout=0.3))
            release.set()
            first_thread.join(timeout=5)
            second_thread.join(timeout=5)

        self.assertEqual(len(calls), 2)
        self.assertTrue(first_result["response"]["ok"], first_result)
        self.assertTrue(second_result["response"]["ok"], second_result)

    def test_browser_status_responds_while_open_url_is_blocked(self):
        open_entered = threading.Event()
        open_release = threading.Event()

        def frontmost():
            open_entered.set()
            open_release.wait(timeout=10)
            return 7

        with self.open_url_success_patches(frontmost):
            open_thread, open_result = self.request_async(
                {"op": "open_url", "url": "http://example.com", "window": WINDOW}
            )
            self.assertTrue(open_entered.wait(timeout=5))
            status = self.request({"op": "browser_status"}, timeout=5)
            open_release.set()
            open_thread.join(timeout=5)

        self.assertTrue(status["ok"], status)
        self.assertIn("status", status["data"])
        self.assertTrue(open_result["response"]["ok"], open_result)

    def test_two_open_urls_stay_serialized(self):
        calls = []
        first_entered = threading.Event()
        second_entered = threading.Event()
        release = threading.Event()

        def frontmost():
            index = len(calls)
            calls.append(1)
            (first_entered if index == 0 else second_entered).set()
            if index == 0:
                release.wait(timeout=10)
            return 7

        with self.open_url_success_patches(frontmost):
            first_thread, first_result = self.request_async(
                {"op": "open_url", "url": "http://example.com", "window": WINDOW}
            )
            self.assertTrue(first_entered.wait(timeout=5))
            second_thread, second_result = self.request_async(
                {"op": "open_url", "url": "http://example.com/2", "window": WINDOW}
            )
            self.assertFalse(second_entered.wait(timeout=0.3))
            release.set()
            first_thread.join(timeout=5)
            second_thread.join(timeout=5)

        self.assertEqual(len(calls), 2)
        self.assertTrue(first_result["response"]["ok"], first_result)
        self.assertTrue(second_result["response"]["ok"], second_result)

    def test_terminal_ops_serialize_with_each_other(self):
        calls = []
        first_entered = threading.Event()
        second_entered = threading.Event()
        release = threading.Event()

        def hook():
            index = len(calls)
            calls.append(1)
            (first_entered if index == 0 else second_entered).set()
            if index == 0:
                release.wait(timeout=10)

        bridge = FakeTerminalBridge()
        bridge.create_hook = hook
        with patch.object(a11y_service, "_terminal_bridge", bridge):
            first_thread, first_result = self.request_async(
                {"op": "terminal_create", "name": "s1", "cwd": None}
            )
            self.assertTrue(first_entered.wait(timeout=5))
            second_thread, second_result = self.request_async(
                {"op": "terminal_create", "name": "s2", "cwd": None}
            )
            self.assertFalse(second_entered.wait(timeout=0.3))
            release.set()
            first_thread.join(timeout=5)
            second_thread.join(timeout=5)

        self.assertEqual(len(calls), 2)
        self.assertTrue(first_result["response"]["ok"], first_result)
        self.assertTrue(second_result["response"]["ok"], second_result)

    def test_terminal_list_runs_while_snapshot_holds_launch_lock(self):
        snapshot_entered = threading.Event()
        snapshot_release = threading.Event()

        def blocking_snapshot(_request):
            snapshot_entered.set()
            snapshot_release.wait(timeout=10)
            return {"nodes": []}

        with (
            patch.object(a11y_service, "snapshot", side_effect=blocking_snapshot),
            patch.object(a11y_service, "_terminal_bridge", FakeTerminalBridge()),
        ):
            snap_thread, snap_result = self.request_async({"op": "snapshot"})
            self.assertTrue(snapshot_entered.wait(timeout=5))
            status = self.request({"op": "terminal_list"}, timeout=5)
            snapshot_release.set()
            snap_thread.join(timeout=5)

        self.assertTrue(status["ok"], status)
        self.assertEqual(status["data"]["sessions"][0]["name"], "demo")
        self.assertTrue(snap_result["response"]["ok"], snap_result)

    def test_blocked_terminal_op_does_not_block_open_url(self):
        terminal_entered = threading.Event()
        terminal_release = threading.Event()

        def frontmost():
            return 7

        bridge = FakeTerminalBridge()

        def hook():
            terminal_entered.set()
            terminal_release.wait(timeout=10)

        bridge.create_hook = hook
        with (
            patch.object(a11y_service, "_terminal_bridge", bridge),
            self.open_url_success_patches(frontmost),
        ):
            terminal_thread, terminal_result = self.request_async(
                {"op": "terminal_create", "name": "s1", "cwd": None}
            )
            self.assertTrue(terminal_entered.wait(timeout=5))
            opened = self.request(
                {"op": "open_url", "url": "http://example.com", "window": WINDOW}, timeout=5
            )
            terminal_release.set()
            terminal_thread.join(timeout=5)

        self.assertTrue(opened["ok"], opened)
        self.assertTrue(terminal_result["response"]["ok"], terminal_result)


class FakeTerminalBridge:
    """Records terminal ops for adapter dispatch tests; can block or raise."""

    def __init__(self):
        self.calls = []
        self.create_hook = None
        self.raise_error = None

    def _gate(self):
        if self.create_hook is not None:
            self.create_hook()
        if self.raise_error is not None:
            raise self.raise_error

    def list_sessions(self):
        self.calls.append("list")
        return [{"name": "demo", "createdAt": 1, "lastActivityAt": 2}]

    def create(self, name, *, cwd=None):
        self.calls.append(("create", name, cwd))
        self._gate()
        return {"name": name, "cwd": cwd or "/home/desktop"}

    def destroy(self, name):
        self.calls.append(("destroy", name))
        self._gate()
        return {"name": name, "status": "destroyed"}

    def capture(self, name, lines=100):
        self.calls.append(("capture", name, lines))
        self._gate()
        return {"name": name, "output": "hello\n", "truncated": False}

    def send(self, name, text, *, enter=True):
        self.calls.append(("send", name, text, enter))
        self._gate()
        return {
            "name": name,
            "bytesSent": len(text.encode("utf-8")),
            "enter": enter,
        }


class TerminalOpsTests(unittest.TestCase):
    """terminal_* ops dispatch to the desktop-user TmuxBridge and map its
    errors onto the settled wire codes."""

    def setUp(self):
        self.bridge = FakeTerminalBridge()
        patcher = patch.object(
            a11y_service, "_terminals", return_value=self.bridge
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_handler(self, payload: bytes) -> dict[str, object]:
        handler = a11y_service.SessionHandler.__new__(a11y_service.SessionHandler)
        handler.rfile = io.BytesIO(payload)
        handler.wfile = io.BytesIO()
        handler.handle()
        return json.loads(handler.wfile.getvalue())

    def test_terminal_list_returns_sessions(self):
        response = self.run_handler(b'{"op":"terminal_list"}\n')
        self.assertTrue(response["ok"], response)
        self.assertEqual(
            response["data"],
            {"sessions": [{"name": "demo", "createdAt": 1, "lastActivityAt": 2}]},
        )
        self.assertEqual(self.bridge.calls, ["list"])

    def test_terminal_create_forwards_name_and_cwd(self):
        response = self.run_handler(
            b'{"op":"terminal_create","name":"s1","cwd":"/home/desktop/x"}\n'
        )
        self.assertTrue(response["ok"], response)
        self.assertEqual(response["data"]["cwd"], "/home/desktop/x")
        self.assertEqual(self.bridge.calls, [("create", "s1", "/home/desktop/x")])

    def test_terminal_create_defaults_missing_cwd_to_none(self):
        response = self.run_handler(b'{"op":"terminal_create","name":"s1"}\n')
        self.assertTrue(response["ok"], response)
        self.assertEqual(self.bridge.calls, [("create", "s1", None)])

    def test_terminal_destroy_capture_send_forward_arguments(self):
        cases = [
            (
                b'{"op":"terminal_destroy","name":"s1"}\n',
                ("destroy", "s1"),
            ),
            (
                b'{"op":"terminal_capture","name":"s1","lines":50}\n',
                ("capture", "s1", 50),
            ),
            (
                b'{"op":"terminal_send","name":"s1","text":"ls","enter":false}\n',
                ("send", "s1", "ls", False),
            ),
        ]
        for payload, expected in cases:
            response = self.run_handler(payload)
            self.assertTrue(response["ok"], (payload, response))
            self.assertEqual(self.bridge.calls[-1], expected)

    def test_terminal_send_defaults_enter_to_true(self):
        response = self.run_handler(
            b'{"op":"terminal_send","name":"s1","text":"ls"}\n'
        )
        self.assertTrue(response["ok"], response)
        self.assertEqual(self.bridge.calls[-1], ("send", "s1", "ls", True))

    def test_terminal_bridge_errors_map_to_wire_codes(self):
        cases = [
            (TerminalValidationError("bad name"), "TERMINAL_VALIDATION"),
            (TerminalNotFoundError("can't find session"), "TERMINAL_NOT_FOUND"),
            (TerminalError("tmux exploded"), "TERMINAL_FAILED"),
            (RuntimeError("unexpected"), "ADAPTER_FAILED"),
        ]
        for error, code in cases:
            with patch.object(self.bridge, "capture", side_effect=error):
                response = self.run_handler(
                    b'{"op":"terminal_capture","name":"s1"}\n'
                )
            self.assertFalse(response["ok"], (error, response))
            self.assertEqual(response["error"]["code"], code)

    def test_adapter_rejects_bad_input_via_tmux_bridge_validation(self):
        # The adapter validates independently of the control API: a real
        # TmuxBridge rejects an escaping cwd before any tmux call runs.
        with tempfile.TemporaryDirectory() as directory:
            bridge = TmuxBridge(
                home=Path(directory) / "home",
                socket_dir=Path(directory) / "tmux",
            )
            with patch.object(a11y_service, "_terminals", return_value=bridge):
                response = self.run_handler(
                    b'{"op":"terminal_create","name":"s1","cwd":"/etc"}\n'
                )
                bad_name = self.run_handler(
                    b'{"op":"terminal_create","name":"bad name!","cwd":null}\n'
                )
        self.assertFalse(response["ok"])
        self.assertEqual(response["error"]["code"], "TERMINAL_VALIDATION")
        self.assertFalse(bad_name["ok"])
        self.assertEqual(bad_name["error"]["code"], "TERMINAL_VALIDATION")

    def test_max_size_send_payload_reaches_the_bridge(self):
        text = "🎉" * 1024  # exactly 4096 UTF-8 bytes
        payload = (
            json.dumps(
                {"op": "terminal_send", "name": "s1", "text": text, "enter": True}
            )
            + "\n"
        ).encode()
        self.assertLessEqual(len(payload), a11y_service.MAX_REQUEST_BYTES)
        response = self.run_handler(payload)
        self.assertTrue(response["ok"], response)
        self.assertEqual(self.bridge.calls[-1], ("send", "s1", text, True))


if __name__ == "__main__":
    unittest.main()
