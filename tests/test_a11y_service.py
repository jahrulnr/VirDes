import io
import json
import unittest
from unittest.mock import patch

from desktop.control import a11y_service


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


class BrowserArgsTests(unittest.TestCase):
    def test_falls_back_to_defaults_when_config_missing(self):
        with patch.object(a11y_service, "BROWSER_ARGS_CONFIG", a11y_service.Path("/nonexistent.json")):
            self.assertEqual(a11y_service._browser_args(), a11y_service.DEFAULT_BROWSER_ARGS)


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
            result = a11y_service.open_url({"url": "http://127.0.0.1:8077"})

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
            result = a11y_service.open_url({"url": "http://example.com"})
        self.assertEqual(result["windowId"], 8)

    def test_reports_launch_failure_when_no_window_appears(self):
        with (
            patch.object(a11y_service.subprocess, "Popen", side_effect=lambda *a, **k: FakeProcess(a[0])),
            patch.object(a11y_service.subprocess, "run", side_effect=fake_run_factory((set(), {4}, {4}, {4}))),
            patch.object(a11y_service.time, "sleep"),
            patch.object(a11y_service.time, "monotonic", side_effect=[0, 11]),
        ):
            with self.assertRaises(a11y_service.LaunchError):
                a11y_service.open_url({"url": "http://example.com"})

    def assert_presents_window(self, presented, window_id):
        wanted = [
            ["xdotool", "windowmove", str(window_id), str(a11y_service.SHOWCASE_WINDOW_LEFT), str(a11y_service.SHOWCASE_WINDOW_TOP)],
            ["xdotool", "windowsize", str(window_id), str(a11y_service.SHOWCASE_WINDOW_WIDTH), str(a11y_service.SHOWCASE_WINDOW_HEIGHT)],
            ["xdotool", "windowactivate", str(window_id)],
        ]
        for command in wanted:
            self.assertIn(command, presented)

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
            result = a11y_service.open_url({"url": "http://127.0.0.1:8077"})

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
            result = a11y_service.open_url({"url": "http://example.com"})

        command, _kwargs = launched[0]
        self.assertEqual(command, ["chromium", "http://example.com"])
        self.assertEqual(result["windowId"], 10)
        self.assert_presents_window(fake_run.presented, 10)


class SessionHandlerTests(unittest.TestCase):
    """The socket line bound must carry the documented URL limit."""

    def run_handler(self, payload: bytes) -> dict[str, object]:
        handler = a11y_service.SessionHandler.__new__(a11y_service.SessionHandler)
        handler.rfile = io.BytesIO(payload)
        handler.wfile = io.BytesIO()
        handler.handle()
        return json.loads(handler.wfile.getvalue())

    def request_line(self, url: str) -> bytes:
        return (json.dumps({"op": "open_url", "url": url}) + "\n").encode()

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
        self.assertLessEqual(
            handler.rfile.tell(), a11y_service.MAX_REQUEST_BYTES + 1
        )

    def test_empty_and_malformed_requests_are_validation_errors(self):
        for payload in (b"", b"not json\n", b'{"op":"bogus"}\n'):
            response = self.run_handler(payload)
            self.assertFalse(response["ok"], payload)
            self.assertEqual(response["error"]["code"], "VALIDATION")


if __name__ == "__main__":
    unittest.main()
