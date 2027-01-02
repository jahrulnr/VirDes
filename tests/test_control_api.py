import base64
import datetime
import io
import json
import os
import socket
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from desktop.control import api as control_api
from desktop.control.api import ControlApplication, ControlHTTPServer
from desktop.control.domain import ControlLease
from desktop.control.idle import IdleClock
from desktop.control.recording import (
    RecordingConflictError,
    RecordingNotFoundError,
    RecordingState,
)
from desktop.control.tmux_bridge import (
    TerminalError,
    TerminalNotFoundError,
    TerminalValidationError,
)


class FakeInput:
    def __init__(self):
        self.calls = []
        self.preemptions = 0
        self.pointer_observer = None
        self.action_observer = None

    def set_pointer_observer(self, observer):
        self.pointer_observer = observer

    def set_action_observer(self, observer):
        self.action_observer = observer

    def apply(self, owner_id, actions):
        self.calls.append((owner_id, actions))
        if self.pointer_observer is None:
            return
        for action in actions:
            if action.get("type") == "move":
                self.pointer_observer(action["x"], action["y"])
            elif action.get("type") in {"click", "button"}:
                self.pointer_observer(None, None)
            elif action.get("type") == "drag":
                self.pointer_observer(action["toX"], action["toY"])

    def preempt(self, release_all=True):
        self.preemptions += 1
        self.released_all = release_all


def stop_listener(listener, thread):
    """Close a listening socket and end the thread that accepts on it.

    close() alone leaves the thread inside accept(). It could then take a
    connection meant for a later test that got the same file descriptor.
    """
    listener.shutdown(socket.SHUT_RDWR)
    thread.join(5)
    listener.close()


class FakeBroker:
    def __init__(self):
        self.requests = []

    def request(self, document):
        self.requests.append(document)
        return {"status": "installed", "versions": {"jq": "1.6-2.1"}}


class FakeScreenshot:
    def capture(self):
        return b"\x89PNG\r\n\x1a\n"


class FakeAccessibility:
    def __init__(self):
        self.observed_windows = []
        self.resolved_refs = []
        self.observe_error = None
        self.resolve_error = None

    def snapshot(self):
        return {"role": "desktop frame", "name": "VirDes desktop", "children": []}

    def observe(self, window):
        self.observed_windows.append(window)
        if self.observe_error is not None:
            raise self.observe_error
        return {"snapshot": 412, "windows": [], "truncated": False}

    def resolve(self, ref):
        self.resolved_refs.append(ref)
        if self.resolve_error is not None:
            raise self.resolve_error
        return {
            "ref": ref,
            "role": "push button",
            "name": "Save",
            "x": 420,
            "y": 310,
            "bounds": {"x": 400, "y": 290, "width": 40, "height": 40},
            "moved": False,
        }


class FakeLauncher:
    def __init__(self):
        self.urls = []
        self.windows = []
        self.placed = []
        self.browser = {"status": "unknown"}
        self.browser_error = None
        self.clipboard = ""

    def read_clipboard(self):
        return {"text": self.clipboard, "tooLong": False, "version": "v1"}

    def write_clipboard(self, text):
        self.clipboard = text
        return {"version": "v2"}

    def forget_clipboard(self):
        self.clipboard = ""
        return {"cleared": True}

    def open_url(self, url, window):
        self.urls.append(url)
        self.windows.append(tuple(window))
        return {"url": url, "windowId": 77, "title": "Stub", "focused": True}

    def place_browser(self, window):
        self.placed.append(tuple(window))
        return {"moved": True}

    def browser_status(self):
        if self.browser_error is not None:
            raise self.browser_error
        return dict(self.browser)


class FakeCursor:
    def position(self):
        return {"x": 321, "y": 123, "screen": 0, "window": 456}


class FakeRecorder:
    def __init__(self):
        self.active = False
        self.actions = []
        self.keep_pauses_seen = []
        self.render_again_calls = []
        self.paused = False
        self.through_takeover = False

    def pause(self) -> bool:
        if not self.active or self.paused or self.through_takeover:
            return False
        self.paused = True
        return True

    def resume(self) -> bool:
        was, self.paused = self.paused, False
        return was

    def state(self) -> RecordingState:
        return RecordingState(active=self.active, paused=self.paused)

    def start(self, *, through_takeover: bool = False) -> RecordingState:
        if self.active:
            raise RecordingConflictError("a recording is already active")
        self.active = True
        self.through_takeover = through_takeover
        return self.state()

    def stop(self, *, save: bool, keep_pauses: bool = False) -> dict[str, object]:
        if not self.active:
            raise RecordingConflictError("no recording is active")
        self.active = False
        self.keep_pauses_seen.append(keep_pauses)
        if save:
            return {
                "status": "saved",
                "path": "/home/desktop/Downloads/recordings/virdes-test.mp4",
                "sizeBytes": 128,
                "durationMs": 1000,
                "videoDurationMs": 900,
                "skippedMs": 100,
            }
        return {"status": "discarded"}

    def contact_sheet(self, name=None) -> bytes:
        if name == "virdes-19990101-000000.mp4":
            raise RecordingNotFoundError("recording not found")
        return b"\xff\xd8jpeg"

    def render_again(self, name=None, *, keep_pauses: bool = False) -> dict[str, object]:
        self.render_again_calls.append((name, keep_pauses))
        if name == "virdes-19990101-000000.mp4":
            raise RecordingNotFoundError("the source of this recording is no longer kept")
        return {
            "status": "saved",
            "path": f"/home/desktop/Downloads/recordings/{name or 'virdes-test.mp4'}",
            "sizeBytes": 128,
            "durationMs": 1000,
        }

    def log_action(self, kind, start, end, x=None, y=None):
        self.actions.append((kind, start, end, x, y))

    def recovery_info(self) -> dict[str, object]:
        active = self.active
        return {
            "rawPath": "/home/desktop/Downloads/recordings/.virdes-20260908-123456.source.mp4"
            if active
            else None,
            "exists": active,
            "sizeBytes": 0,
            "recordingActive": active,
            "downloadPath": "/api/v1/recordings/.virdes-20260908-123456.source.mp4"
            if active
            else None,
        }


class FakeDownloadRecorder(FakeRecorder):
    """Recorder stub that serves files from a temporary directory."""

    def __init__(self, directory):
        super().__init__()
        self.output_dir = directory


class SizedScreenshot:
    """Screenshot stub that returns PNG magic followed by filler bytes."""

    def __init__(self, size):
        self.data = b"\x89PNG\r\n\x1a\n" + b"\x00" * (size - 8)
        self.calls = 0

    def capture(self):
        self.calls += 1
        return self.data


class FakeTerminals:
    def list_sessions(self):
        return [{"name": "demo", "createdAt": 0, "lastActivityAt": 0}]

    def create(self, name, *, cwd=None):
        if name == "bad name!":
            raise TerminalValidationError("session name must be 1-32 alphanumeric, dash, or underscore")
        return {"name": name, "cwd": cwd or "/home/desktop"}

    def capture(self, name):
        if name == "gone":
            raise TerminalNotFoundError("can't find session: =gone")
        return {"name": name, "output": "hello\n", "truncated": False}

    def send(self, name, text, *, enter=True):
        return {"name": name, "bytesSent": len(text.encode("utf-8")), "enter": enter}

    def destroy(self, name):
        return {"name": name, "status": "destroyed"}


class ControlAPITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.lease = ControlLease()
        cls.input = FakeInput()
        cls.recorder = FakeRecorder()
        cls.terminals = FakeTerminals()
        cls.launcher = FakeLauncher()
        app = ControlApplication(
            token="test-operator-token",
            human_token="test-human-control-token",
            lease=cls.lease,
            input_controller=cls.input,
            broker=FakeBroker(),
            screenshotter=FakeScreenshot(),
            accessibility=FakeAccessibility(),
            cursor=FakeCursor(),
            width=1280,
            height=720,
            recorder=cls.recorder,
            terminals=cls.terminals,
            launcher=cls.launcher,
            profile="demo",
        )
        cls.server = ControlHTTPServer(("127.0.0.1", 0), app)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def request(self, method, path, body=None, *, token=None, human=False):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if human:
            headers["X-Human-Control-Token"] = "test-human-control-token"
        request = urllib.request.Request(
            self.base + path, data=data, headers=headers, method=method
        )
        try:
            response = urllib.request.urlopen(request)
            payload = response.read()
            return response.status, response.headers, json.loads(payload) if payload else None
        except urllib.error.HTTPError as error:
            return error.code, error.headers, json.loads(error.read())

    def setUp(self):
        self.server.application.showcase.follow(720, 450)

    def tearDown(self):
        state = self.lease.state()
        if state["owner"] != "none":
            self.lease.release(str(state["owner"]), str(state["ownerId"]))
        self.recorder.active = False
        self.launcher.browser = {"status": "unknown"}
        self.launcher.browser_error = None

    def test_health_and_state_contract(self):
        status, headers, body = self.request("GET", "/api/v1/health")

        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")
        self.assertEqual(
            body["display"],
            {
                "width": 1280,
                "height": 720,
                "orientation": "landscape",
                "revision": 0,
                "ready": True,
            },
        )
        self.assertEqual(body["showcase"], {
            "zoom": 2.0,
            "pivot": {"x": 720, "y": 450},
            "display": {"width": 1280, "height": 720},
        })
        self.assertIn("uptimeMs", body)
        self.assertEqual((body["version"], body["revision"]), ("dev", None))
        self.assertIn("recording", body)
        self.assertEqual(body["recording"]["active"], False)
        self.assertIn("streaming", body)
        self.assertEqual(body["streaming"], {"backend": "vnc"})
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")

    def test_health_tells_the_viewer_how_long_idle_control_lasts(self):
        _, _, body = self.request("GET", "/api/v1/health")

        self.assertEqual(body["handoff"]["idleLimitSeconds"], 300)

    def test_idle_limit_setting(self):
        for raw, expected in {
            "": 300, "0": 0, "10": 10, "900": 900, "5": 300, "-1": 300, "5m": 300,
        }.items():
            with self.subTest(raw=raw):
                env = {"VIRDES_CONTROL_IDLE_SECONDS": raw}
                self.assertEqual(control_api.idle_limit_seconds(env), expected)

    def test_health_reports_last_observed_browser_state(self):
        for status in ("unknown", "ready", "failed"):
            self.launcher.browser = {"status": status}
            http_status, _, body = self.request("GET", "/api/v1/health")
            self.assertEqual(http_status, 200)
            self.assertEqual(body["browser"], {"status": status})

    def test_health_browser_unavailable_on_adapter_error(self):
        self.launcher.browser_error = OSError("adapter socket gone")
        status, _, body = self.request("GET", "/api/v1/health")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["browser"], {"status": "unavailable"})

    def test_health_browser_unavailable_on_malformed_status(self):
        # Any JSON type that is not one of the known string states —
        # including unhashable list and object values — degrades to
        # unavailable instead of raising inside the health handler.
        for status in ("bogus", ["ready"], {"status": "ready"}, 42, True, None):
            self.launcher.browser = {"status": status}
            _, _, body = self.request("GET", "/api/v1/health")
            self.assertEqual(body["browser"], {"status": "unavailable"})

    def test_health_browser_unavailable_when_adapter_never_answers(self):
        # A listener that accepts but never replies exercises the real 0.5 s
        # socket timeout in SocketLauncher.browser_status.
        with tempfile.TemporaryDirectory() as directory:
            socket_path = Path(directory) / "a11y.sock"
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(str(socket_path))
            listener.listen(4)
            held_connections = []

            def accept_silently():
                while True:
                    try:
                        connection, _ = listener.accept()
                        held_connections.append(connection)
                    except OSError:
                        return

            thread = threading.Thread(target=accept_silently, daemon=True)
            thread.start()
            try:
                app = ControlApplication(
                    token="test-operator-token",
                    human_token="test-human-control-token",
                    lease=ControlLease(),
                    input_controller=FakeInput(),
                    broker=FakeBroker(),
                    screenshotter=FakeScreenshot(),
                    accessibility=FakeAccessibility(),
                    cursor=FakeCursor(),
                    width=1280,
                    height=720,
                    recorder=FakeRecorder(),
                    terminals=FakeTerminals(),
                    launcher=control_api.SocketLauncher(str(socket_path)),
                )
                started = time.monotonic()
                response = app.handle("GET", "/api/v1/health", None, None)
                elapsed = time.monotonic() - started
            finally:
                stop_listener(listener, thread)

        self.assertLess(elapsed, 5)
        self.assertGreaterEqual(elapsed, 0.4)
        self.assertEqual(response.status, 200)
        body = json.loads(response.body)
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["browser"], {"status": "unavailable"})

    def test_metrics_endpoint_exposes_prometheus_counters(self):
        self.request(
            "POST",
            "/api/v1/control/agent/claim",
            {"agentId": "metrics-agent"},
            token="test-operator-token",
        )
        request = urllib.request.Request(self.base + "/metrics")
        with urllib.request.urlopen(request) as response:
            body = response.read().decode("utf-8")
        self.assertIn("virdes_lease_transitions_total", body)
        self.assertIn("virdes_info", body)

    def test_recording_routes_accept_human_or_bearer_token(self):
        started, _, body = self.request(
            "POST", "/api/v1/recording/start", {}, human=True
        )
        self.assertEqual(started, 200)
        self.assertTrue(body["active"])

        saved, _, body = self.request("POST", "/api/v1/recording/stop", {}, human=True)
        self.assertEqual(saved, 200)
        self.assertEqual(body["status"], "saved")
        self.assertIn("videoDurationMs", body)
        self.assertIn("skippedMs", body)

        conflict, _, body = self.request("POST", "/api/v1/recording/stop", {}, human=True)
        self.assertEqual(conflict, 409)
        self.assertEqual(body["error"]["code"], "CONTROL_CONFLICT")

    def test_recording_stop_validates_keep_pauses(self):
        self.request("POST", "/api/v1/recording/start", {}, token="test-operator-token")
        status, _, body = self.request(
            "POST",
            "/api/v1/recording/stop",
            {"keepPauses": "yes"},
            token="test-operator-token",
        )
        self.assertEqual(status, 422)
        self.assertIn("keepPauses", body["error"]["message"])

        status, _, body = self.request(
            "POST",
            "/api/v1/recording/stop",
            {"keepPauses": True},
            token="test-operator-token",
        )
        self.assertEqual(status, 200)
        self.assertEqual(self.recorder.keep_pauses_seen[-1], True)

    def test_recording_render_route(self):
        status, _, body = self.request(
            "POST",
            "/api/v1/recording/render",
            {"name": "virdes-20200101-000000.mp4", "keepPauses": True},
            token="test-operator-token",
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "saved")
        self.assertEqual(
            self.recorder.render_again_calls[-1],
            ("virdes-20200101-000000.mp4", True),
        )

        # A bad name is a validation error, not a lookup.
        status, _, body = self.request(
            "POST",
            "/api/v1/recording/render",
            {"name": "not-a-recording.mp4"},
            token="test-operator-token",
        )
        self.assertEqual(status, 422)
        self.assertEqual(body["error"]["code"], "VALIDATION_ERROR")

        status, _, body = self.request(
            "POST",
            "/api/v1/recording/render",
            {"keepPauses": 1},
            token="test-operator-token",
        )
        self.assertEqual(status, 422)

        # A missing kept source maps to 404.
        status, _, body = self.request(
            "POST",
            "/api/v1/recording/render",
            {"name": "virdes-19990101-000000.mp4"},
            token="test-operator-token",
        )
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["code"], "NOT_FOUND")

        # Same authorization as stop: human token works too.
        status, _, _ = self.request(
            "POST", "/api/v1/recording/render", {}, human=True
        )
        self.assertEqual(status, 200)

    def test_recording_review_returns_a_picture(self):
        path = "/api/v1/recording/review"
        token = "test-operator-token"
        request = urllib.request.Request(
            self.base + path, data=b"{}", method="POST",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request) as response:
            self.assertEqual(response.headers["Content-Type"], "image/jpeg")
            self.assertTrue(response.read().startswith(b"\xff\xd8"))
        status, _, _ = self.request("POST", path, {})
        self.assertEqual(status, 401)
        status, _, _ = self.request("POST", path, {"name": "../x.mp4"}, token=token)
        self.assertEqual(status, 422)
        status, _, _ = self.request(
            "POST", path, {"name": "virdes-19990101-000000.mp4"}, token=token
        )
        self.assertEqual(status, 404)

    def test_recording_activity_logs_a_note_and_needs_bearer_token(self):
        status, _, _ = self.request(
            "POST", "/api/v1/recording/activity", {}, token="test-operator-token"
        )
        self.assertEqual(status, 204)
        self.assertEqual(self.recorder.actions[-1][0], "note")

        # Unlike the other recording routes it is bearer-only, like /input.
        status, _, _ = self.request("POST", "/api/v1/recording/activity", {}, human=True)
        self.assertEqual(status, 401)
        status, _, _ = self.request("POST", "/api/v1/recording/activity", {})
        self.assertEqual(status, 401)

    def test_apps_open_and_terminal_input_log_other_actions(self):
        status, _, _ = self.request(
            "POST",
            "/api/v1/apps/open",
            {"url": "https://example.com"},
            token="test-operator-token",
        )
        self.assertEqual(status, 200)
        self.assertEqual(self.recorder.actions[-1][0], "other")
        # Shared class fakes: leave no opened URL behind for later tests.
        self.launcher.urls.clear()

        self.request(
            "POST",
            "/api/v1/terminals",
            {"name": "log-check"},
            token="test-operator-token",
        )
        self.recorder.actions.clear()
        status, _, _ = self.request(
            "POST",
            "/api/v1/terminals/log-check/input",
            {"text": "ls", "enter": True},
            token="test-operator-token",
        )
        self.assertEqual(status, 200)
        self.assertEqual(self.recorder.actions[-1][0], "other")

    def test_input_action_observer_is_wired_to_the_recorder(self):
        self.assertEqual(self.input.action_observer, self.recorder.log_action)

    def test_terminal_routes_require_bearer_token(self):
        rejected, _, body = self.request("GET", "/api/v1/terminals")
        self.assertEqual(rejected, 401)
        self.assertEqual(body["error"]["code"], "UNAUTHORIZED")

        accepted, _, body = self.request(
            "GET", "/api/v1/terminals", token="test-operator-token"
        )
        self.assertEqual(accepted, 200)
        self.assertEqual(body["sessions"][0]["name"], "demo")

        created, _, body = self.request(
            "POST",
            "/api/v1/terminals",
            {"name": "agent-shell", "cwd": "/home/desktop"},
            token="test-operator-token",
        )
        self.assertEqual(created, 201)
        self.assertEqual(body["name"], "agent-shell")

    def test_terminal_validation_errors_are_422_not_503(self):
        status, _, body = self.request(
            "POST",
            "/api/v1/terminals",
            {"name": "bad name!", "cwd": "/home/desktop"},
            token="test-operator-token",
        )
        self.assertEqual(status, 422)
        self.assertEqual(body["error"]["code"], "VALIDATION_ERROR")

    def test_missing_terminal_session_is_404_not_503(self):
        status, _, body = self.request(
            "GET", "/api/v1/terminals/gone/capture", token="test-operator-token"
        )
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["code"], "NOT_FOUND")

    def test_apps_open_requires_bearer_token(self):
        status, _, body = self.request(
            "POST", "/api/v1/apps/open", {"url": "http://127.0.0.1:8077"}
        )
        self.assertEqual(status, 401)
        self.assertEqual(body["error"]["code"], "UNAUTHORIZED")
        self.assertEqual(self.launcher.urls, [])

    def test_apps_open_validates_url_presence(self):
        for request_body in ({}, {"url": 42}, {"url": ""}):
            status, _, payload = self.request(
                "POST", "/api/v1/apps/open", request_body, token="test-operator-token"
            )
            self.assertEqual(status, 422, request_body)
            self.assertEqual(payload["error"]["code"], "VALIDATION_ERROR")

    def test_apps_open_returns_window_details(self):
        status, _, body = self.request(
            "POST",
            "/api/v1/apps/open",
            {"url": "http://127.0.0.1:8077"},
            token="test-operator-token",
        )
        self.assertEqual(status, 200)
        self.assertEqual(self.launcher.urls, ["http://127.0.0.1:8077"])
        self.assertEqual(body["windowId"], 77)
        self.assertTrue(body["focused"])

    def test_events_stream_returns_server_sent_events(self):
        self.server.application.events.emit("test.stream", "Stream check", {"ok": True})
        host, port = self.server.server_address
        sock = socket.create_connection((host, port), timeout=2)
        try:
            sock.sendall(
                f"GET /api/v1/events/stream HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode()
            )
            sock.settimeout(2)
            chunks = bytearray()
            while len(chunks) < 8192:
                try:
                    piece = sock.recv(4096)
                except socket.timeout:
                    break
                if not piece:
                    break
                chunks.extend(piece)
                if b"test.stream" in chunks:
                    break
        finally:
            sock.close()
        body = chunks.decode("utf-8", errors="ignore")
        self.assertIn("data:", body)
        self.assertIn("test.stream", body)
        self.assertIn("Stream check", body)

    def test_events_endpoint_returns_recent_activity(self):
        self.request(
            "POST",
            "/api/v1/control/agent/claim",
            {"agentId": "agent-events"},
            token="test-operator-token",
        )
        status, _, body = self.request("GET", "/api/v1/events")
        self.assertEqual(status, 200)
        self.assertTrue(body["events"])
        self.assertEqual(body["events"][-1]["kind"], "control.claimed")

    def test_agent_routes_require_bearer_token(self):
        status, _, body = self.request(
            "POST", "/api/v1/control/agent/claim", {"agentId": "agent-1"}
        )

        self.assertEqual(status, 401)
        self.assertEqual(body["error"]["code"], "UNAUTHORIZED")

    def test_wrong_length_operator_token_is_unauthorized_not_server_error(self):
        status, _, body = self.request(
            "POST",
            "/api/v1/control/agent/claim",
            {"agentId": "agent-1"},
            token="short",
        )

        self.assertEqual(status, 401)
        self.assertEqual(body["error"]["code"], "UNAUTHORIZED")

    def test_human_claim_requires_capability_and_preempts_agent(self):
        before = self.input.preemptions
        self.request(
            "POST",
            "/api/v1/control/agent/claim",
            {"agentId": "agent-1"},
            token="test-operator-token",
        )

        rejected, _, _ = self.request(
            "POST", "/api/v1/control/human/claim", {"sessionId": "browser-1"}
        )
        accepted, _, body = self.request(
            "POST",
            "/api/v1/control/human/claim",
            {"sessionId": "browser-1"},
            human=True,
        )

        self.assertEqual(rejected, 403)
        self.assertEqual(accepted, 200)
        self.assertEqual(body["owner"], "human")
        self.assertEqual(self.input.preemptions, before + 1)
        self.assertTrue(self.input.released_all)

        # A second claim while a human has control must not release the keys
        # that human is pressing.
        self.request(
            "POST",
            "/api/v1/control/human/claim",
            {"sessionId": "browser-1"},
            human=True,
        )
        self.assertFalse(self.input.released_all)

    def test_approvals_route_is_gone(self):
        for method in ("GET", "POST"):
            status, _, _ = self.request(
                method,
                "/api/v1/approvals",
                {"plan": {"kind": "apt", "packages": ["jq"]}} if method == "POST" else None,
                token="test-operator-token",
            )
            self.assertEqual(status, 404, method)

    def test_installs_need_no_approval_but_need_operator_token(self):
        plan = {"kind": "apt", "packages": ["jq"]}
        rejected, _, body = self.request(
            "POST", "/api/v1/installs", {"plan": plan}
        )
        self.assertEqual(rejected, 401)
        self.assertEqual(body["error"]["code"], "UNAUTHORIZED")

        accepted, _, body = self.request(
            "POST", "/api/v1/installs", {"plan": plan}, token="test-operator-token"
        )
        self.assertEqual(accepted, 200)
        self.assertEqual(body["status"], "installed")
        self.assertEqual(body["versions"], {"jq": "1.6-2.1"})

    def test_agent_input_is_forwarded_only_with_lease(self):
        self.request(
            "POST",
            "/api/v1/control/agent/claim",
            {"agentId": "agent-7"},
            token="test-operator-token",
        )
        status, _, body = self.request(
            "POST",
            "/api/v1/input",
            {"agentId": "agent-7", "actions": [{"type": "click"}]},
            token="test-operator-token",
        )

        self.assertEqual(status, 204)
        self.assertIsNone(body)
        self.assertEqual(self.input.calls[-1][0], "agent-7")

    def test_screenshot_is_png_and_accessibility_is_json(self):
        request = urllib.request.Request(
            self.base + "/api/v1/screenshot",
            headers={"Authorization": "Bearer test-operator-token"},
        )
        with urllib.request.urlopen(request) as response:
            self.assertEqual(response.headers["Content-Type"], "image/png")
            self.assertTrue(response.read().startswith(b"\x89PNG"))

        status, _, body = self.request(
            "GET", "/api/v1/accessibility", token="test-operator-token"
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["role"], "desktop frame")

    def test_ui_observe_returns_outline_and_records_window(self):
        accessibility = self.server.application.accessibility
        accessibility.observed_windows.clear()

        status, _, body = self.request(
            "POST", "/api/v1/ui/observe", {"window": "mousepad"}, token="test-operator-token"
        )

        self.assertEqual(status, 200)
        self.assertEqual(body["snapshot"], 412)
        self.assertEqual(accessibility.observed_windows, ["mousepad"])

        status, _, body = self.request(
            "POST", "/api/v1/ui/observe", {}, token="test-operator-token"
        )
        self.assertEqual(status, 200)
        self.assertEqual(accessibility.observed_windows[-1], "")

    def test_ui_observe_requires_operator_token(self):
        rejected, _, body = self.request("POST", "/api/v1/ui/observe", {})
        self.assertEqual(rejected, 401)
        self.assertEqual(body["error"]["code"], "UNAUTHORIZED")

    def test_ui_observe_rejects_oversized_window(self):
        status, _, body = self.request(
            "POST", "/api/v1/ui/observe", {"window": "x" * 201}, token="test-operator-token"
        )
        self.assertEqual(status, 422)
        self.assertEqual(body["error"]["code"], "VALIDATION_ERROR")

    def test_ui_observe_maps_adapter_value_error_to_422(self):
        # SocketAccessibility turns the adapter's VALIDATION error into
        # ValidationError; the fake raises the same thing directly.
        accessibility = self.server.application.accessibility
        accessibility.observe_error = control_api.ValidationError(
            'no window matches "zzz"; open windows: "Alpha"'
        )
        try:
            status, _, body = self.request(
                "POST", "/api/v1/ui/observe", {"window": "zzz"}, token="test-operator-token"
            )
        finally:
            accessibility.observe_error = None
        self.assertEqual(status, 422)
        self.assertIn('no window matches "zzz"', body["error"]["message"])

    def test_ui_resolve_returns_element_point(self):
        accessibility = self.server.application.accessibility
        accessibility.resolved_refs.clear()

        status, _, body = self.request(
            "POST", "/api/v1/ui/resolve", {"ref": "s412e7"}, token="test-operator-token"
        )

        self.assertEqual(status, 200)
        self.assertEqual(body["x"], 420)
        self.assertEqual(body["y"], 310)
        self.assertEqual(accessibility.resolved_refs, ["s412e7"])

    def test_ui_resolve_rejects_malformed_ref(self):
        for ref in ("bogus", "s412", "s412e", "", 42, None):
            status, _, body = self.request(
                "POST", "/api/v1/ui/resolve", {"ref": ref}, token="test-operator-token"
            )
            self.assertEqual(status, 422, ref)
            self.assertEqual(body["error"]["code"], "VALIDATION_ERROR")

    def test_ui_resolve_requires_operator_token(self):
        rejected, _, body = self.request("POST", "/api/v1/ui/resolve", {"ref": "s412e1"})
        self.assertEqual(rejected, 401)
        self.assertEqual(body["error"]["code"], "UNAUTHORIZED")

    def test_ui_resolve_maps_ref_error_to_410(self):
        accessibility = self.server.application.accessibility
        accessibility.resolve_error = control_api.UIRefError(
            'push button "Save" is no longer there. Call ui_inspect again.'
        )
        try:
            status, _, body = self.request(
                "POST", "/api/v1/ui/resolve", {"ref": "s412e1"}, token="test-operator-token"
            )
        finally:
            accessibility.resolve_error = None
        self.assertEqual(status, 410)
        self.assertEqual(body["error"]["code"], "OBSERVE_AGAIN")
        self.assertIn("no longer there", body["error"]["message"])

    def test_cursor_position_requires_operator_token(self):
        rejected, _, body = self.request("GET", "/api/v1/cursor")
        accepted, _, position = self.request(
            "GET", "/api/v1/cursor", token="test-operator-token"
        )

        self.assertEqual(rejected, 401)
        self.assertEqual(body["error"]["code"], "UNAUTHORIZED")
        self.assertEqual(accepted, 200)
        self.assertEqual(position, {"x": 321, "y": 123, "screen": 0, "window": 456})

    def test_showcase_camera_follows_pointer_implicitly_without_an_agent_tool(self):
        self.request(
            "POST",
            "/api/v1/control/agent/claim",
            {"agentId": "agent-camera"},
            token="test-operator-token",
        )

        accepted, _, body = self.request(
            "POST",
            "/api/v1/input",
            {
                "agentId": "agent-camera",
                "actions": [{"type": "move", "x": 900, "y": 420}],
            },
            token="test-operator-token",
        )

        self.assertEqual(accepted, 204)
        self.assertIsNone(body)

        status, _, health = self.request("GET", "/api/v1/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["showcase"]["zoom"], 2.0)
        self.assertEqual(health["showcase"]["pivot"], {"x": 900, "y": 420})
        self.assertEqual(
            self.server.application.events.list()[-1]["kind"],
            "showcase.camera",
        )

        removed, _, removed_body = self.request(
            "POST",
            "/api/v1/showcase/zoom",
            {"agentId": "agent-camera", "direction": "in"},
            token="test-operator-token",
        )
        self.assertEqual(removed, 404)
        self.assertEqual(removed_body["error"]["code"], "NOT_FOUND")

    def test_scroll_does_not_move_or_wake_the_showcase_camera(self):
        self.request(
            "POST",
            "/api/v1/control/agent/claim",
            {"agentId": "agent-camera"},
            token="test-operator-token",
        )
        seen = {event["id"] for event in self.server.application.events.list()}

        accepted, _, _ = self.request(
            "POST",
            "/api/v1/input",
            {
                "agentId": "agent-camera",
                "actions": [{"type": "scroll", "direction": "down", "delta": -2}],
            },
            token="test-operator-token",
        )

        self.assertEqual(accepted, 204)
        status, _, health = self.request("GET", "/api/v1/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["showcase"]["pivot"], {"x": 720, "y": 450})
        new_kinds = [
            event["kind"]
            for event in self.server.application.events.list()
            if event["id"] not in seen
        ]
        self.assertNotIn("showcase.camera", new_kinds)


class RecordingDownloadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.recordings = Path(cls.directory.name)
        cls.media = cls.recordings / "virdes-20260829-074638.mp4"
        cls.media.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)
        cls.raw_media = cls.recordings / ".virdes-20260829-074638.source.mp4"
        cls.raw_media.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x01" * 64)
        cls.lease = ControlLease()
        app = ControlApplication(
            token="test-operator-token",
            human_token="test-human-control-token",
            lease=cls.lease,
            input_controller=FakeInput(),
            broker=FakeBroker(),
            screenshotter=FakeScreenshot(),
            accessibility=FakeAccessibility(),
            cursor=FakeCursor(),
            width=1280,
            height=720,
            recorder=FakeDownloadRecorder(cls.recordings),
            terminals=FakeTerminals(),
        )
        cls.server = ControlHTTPServer(("127.0.0.1", 0), app)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.directory.cleanup()

    def request(self, method, path, body=None, *, token=None, human=False):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if human:
            headers["X-Human-Control-Token"] = "test-human-control-token"
        request = urllib.request.Request(
            self.base + path, data=data, headers=headers, method=method
        )
        try:
            response = urllib.request.urlopen(request)
            payload = response.read()
            return response.status, response.headers, payload
        except urllib.error.HTTPError as error:
            payload = error.read()
            try:
                return error.code, error.headers, json.loads(payload)
            except json.JSONDecodeError:
                return error.code, error.headers, payload

    def test_download_serves_recording_with_operator_token(self):
        request = urllib.request.Request(
            self.base + "/api/v1/recordings/virdes-20260829-074638.mp4",
            headers={"Authorization": "Bearer test-operator-token"},
        )
        with urllib.request.urlopen(request) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers["Content-Type"], "video/mp4")
            self.assertEqual(
                response.headers["Content-Disposition"],
                'attachment; filename="virdes-20260829-074638.mp4"',
            )
            body = response.read()
        self.assertEqual(body, self.media.read_bytes())

    def test_download_accepts_human_capability(self):
        request = urllib.request.Request(
            self.base + "/api/v1/recordings/virdes-20260829-074638.mp4",
            headers={"X-Human-Control-Token": "test-human-control-token"},
        )
        with urllib.request.urlopen(request) as response:
            self.assertEqual(response.status, 200)
            self.assertTrue(response.read())

    def test_download_requires_authentication(self):
        status, _, body = self.request("GET", "/api/v1/recordings/virdes-20260829-074638.mp4")
        self.assertEqual(status, 401)
        self.assertEqual(body["error"]["code"], "UNAUTHORIZED")

    def test_download_rejects_invalid_names(self):
        for bad in (
            "virdes-test.mp4",
            "../../etc/passwd",
            "virdes-20260829-074638.mp4%00",
            "virdes.mp4",
            "xvirdes-20260829-074638.mp4",
        ):
            status, _, body = self.request(
                "GET", f"/api/v1/recordings/{bad}", token="test-operator-token"
            )
            self.assertEqual(status, 422, msg=bad)
            self.assertEqual(body["error"]["code"], "VALIDATION_ERROR")

    def test_download_returns_404_for_missing_recording(self):
        status, _, body = self.request(
            "GET",
            "/api/v1/recordings/virdes-19990101-000000.mp4",
            token="test-operator-token",
        )
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["code"], "NOT_FOUND")

    def test_download_serves_raw_source_capture(self):
        request = urllib.request.Request(
            self.base + "/api/v1/recordings/.virdes-20260829-074638.source.mp4",
            headers={"Authorization": "Bearer test-operator-token"},
        )
        with urllib.request.urlopen(request) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers["Content-Type"], "video/mp4")
            self.assertEqual(
                response.headers["Content-Disposition"],
                'attachment; filename=".virdes-20260829-074638.source.mp4"',
            )
            body = response.read()
        self.assertEqual(body, self.raw_media.read_bytes())

    def test_download_rejects_invalid_raw_names(self):
        for bad in (
            ".virdes-test.source.mp4",
            ".virdes-20260829-074638.mp4",
            ".virdes-20260829-074638.source",
            "virdes-20260829-074638.source.mp4",
            "..virdes-20260829-074638.source.mp4",
        ):
            status, _, body = self.request(
                "GET", f"/api/v1/recordings/{bad}", token="test-operator-token"
            )
            self.assertEqual(status, 422, msg=bad)
            self.assertEqual(body["error"]["code"], "VALIDATION_ERROR")


class ScreenshotSaveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.screenshots = Path(cls.directory.name)
        cls.lease = ControlLease()
        app = ControlApplication(
            token="test-operator-token",
            human_token="test-human-control-token",
            lease=cls.lease,
            input_controller=FakeInput(),
            broker=FakeBroker(),
            screenshotter=FakeScreenshot(),
            accessibility=FakeAccessibility(),
            cursor=FakeCursor(),
            width=1280,
            height=720,
            recorder=FakeDownloadRecorder(cls.screenshots),
            terminals=FakeTerminals(),
        )
        cls.server = ControlHTTPServer(("127.0.0.1", 0), app)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.directory.cleanup()

    def request(self, method, path, body=None, *, token=None, human=False):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if human:
            headers["X-Human-Control-Token"] = "test-human-control-token"
        request = urllib.request.Request(
            self.base + path, data=data, headers=headers, method=method
        )
        try:
            response = urllib.request.urlopen(request)
            payload = response.read()
            return response.status, response.headers, json.loads(payload) if payload else None
        except urllib.error.HTTPError as error:
            return error.code, error.headers, json.loads(error.read())

    def test_screenshot_save_writes_absolute_png_inside_allowed_root(self):
        target = self.screenshots / "snapshot.png"
        status, _, body = self.request(
            "POST",
            "/api/v1/screenshot/save",
            {"path": str(target)},
            token="test-operator-token",
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["path"], str(target))
        self.assertEqual(body["location"], "container")
        self.assertEqual(body["sizeBytes"], len(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(target.read_bytes(), b"\x89PNG\r\n\x1a\n")

    def test_screenshot_save_accepts_bare_filename_into_screenshots_dir(self):
        with patch("desktop.control.api.SCREENSHOT_DIR", self.screenshots):
            status, _, body = self.request(
                "POST",
                "/api/v1/screenshot/save",
                {"path": "step-1.png"},
                token="test-operator-token",
            )
        self.assertEqual(status, 200)
        self.assertEqual(body["path"], str(self.screenshots / "step-1.png"))
        self.assertTrue((self.screenshots / "step-1.png").exists())

    def test_screenshot_save_reports_download_path_for_fetchable_png(self):
        with patch("desktop.control.api.SCREENSHOT_DIR", self.screenshots):
            status, _, body = self.request(
                "POST",
                "/api/v1/screenshot/save",
                {"path": "fetchable.png"},
                token="test-operator-token",
            )
            self.assertEqual(status, 200)
            self.assertEqual(
                body["downloadPath"], "/api/v1/screenshots/fetchable.png"
            )

    def test_screenshot_download_serves_saved_png(self):
        (self.screenshots / "frame.png").write_bytes(b"\x89PNG\r\n\x1a\nframe")
        with patch("desktop.control.api.SCREENSHOT_DIR", self.screenshots):
            request = urllib.request.Request(
                self.base + "/api/v1/screenshots/frame.png",
                headers={"Authorization": "Bearer test-operator-token"},
            )
            with urllib.request.urlopen(request) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers["Content-Type"], "image/png")
                self.assertEqual(response.read(), b"\x89PNG\r\n\x1a\nframe")

    def test_screenshot_download_auth_validation_and_404(self):
        with patch("desktop.control.api.SCREENSHOT_DIR", self.screenshots):
            status, _, body = self.request("GET", "/api/v1/screenshots/frame.png")
            self.assertEqual(status, 401)
            self.assertEqual(body["error"]["code"], "UNAUTHORIZED")
            for bad in ("frame.jpg", "../escape.png", "a/b.png", "noext"):
                status, _, body = self.request(
                    "GET",
                    f"/api/v1/screenshots/{bad}",
                    token="test-operator-token",
                )
                self.assertEqual(status, 422, msg=bad)
            status, _, body = self.request(
                "GET",
                "/api/v1/screenshots/missing.png",
                token="test-operator-token",
            )
            self.assertEqual(status, 404)
            self.assertEqual(body["error"]["code"], "NOT_FOUND")

    def test_screenshot_save_rejects_invalid_paths(self):
        with patch("desktop.control.api.SCREENSHOT_DIR", self.screenshots):
            for bad, reason in (
                (123, "non-string"),
                ("snapshot.jpg", "wrong suffix"),
                ("", "empty"),
                ("../escape.png", "relative traversal"),
                ("/etc/virdes-escape.png", "outside allowed roots"),
            ):
                status, _, body = self.request(
                    "POST",
                    "/api/v1/screenshot/save",
                    {"path": bad},
                    token="test-operator-token",
                )
                self.assertEqual(status, 422, msg=reason)
                self.assertEqual(body["error"]["code"], "VALIDATION_ERROR")

    def test_screenshot_save_requires_authentication(self):
        status, _, body = self.request(
            "POST", "/api/v1/screenshot/save", {"path": "/tmp/x.png"}
        )
        self.assertEqual(status, 401)
        self.assertEqual(body["error"]["code"], "UNAUTHORIZED")

    def test_screenshot_save_include_image_returns_the_written_frame(self):
        frames = [b"\x89PNG\r\n\x1a\nfirst", b"\x89PNG\r\n\x1a\nsecond"]
        captured = []

        class AlternatingScreenshot:
            def capture(self):
                frame = frames[len(captured)]
                captured.append(frame)
                return frame

        original = self.server.application.screenshotter
        self.server.application.screenshotter = AlternatingScreenshot()
        try:
            with patch("desktop.control.api.SCREENSHOT_DIR", self.screenshots):
                status, _, body = self.request(
                    "POST",
                    "/api/v1/screenshot/save",
                    {"path": "exact.png", "includeImage": True},
                    token="test-operator-token",
                )
        finally:
            self.server.application.screenshotter = original
        self.assertEqual(status, 200)
        self.assertEqual(len(captured), 1)
        saved = (self.screenshots / "exact.png").read_bytes()
        self.assertEqual(saved, frames[0])
        self.assertEqual(base64.b64decode(body["pngBase64"]), saved)
        self.assertEqual(body["sizeBytes"], len(saved))
        self.assertEqual(body["location"], "container")

    @staticmethod
    def _frozen_datetime():
        fixed = datetime.datetime(
            2026, 10, 4, 12, 0, 0, 123456, tzinfo=datetime.timezone.utc
        )
        return types.SimpleNamespace(
            datetime=types.SimpleNamespace(now=lambda tz=None: fixed),
            timezone=datetime.timezone,
        )

    @staticmethod
    def _envelope_size(path, raw_len):
        """Serialized size of the save response for a raw_len-byte PNG."""
        result = {
            "path": str(path),
            "sizeBytes": raw_len,
            "timestamp": "2026-10-04T12:00:00.123456+00:00",
            "location": "container",
            "downloadPath": f"/api/v1/screenshots/{path.name}",
            "pngBase64": "A" * (4 * -(-raw_len // 3)),
        }
        return len(json.dumps(result, separators=(",", ":")).encode("utf-8"))

    def _include_image_boundary(self, name):
        """Return (fits, overflows) raw PNG sizes straddling the response cap."""
        path = (self.screenshots / name).resolve()
        cap = control_api.MAX_RESPONSE_BYTES
        probe = cap * 3 // 4  # same sizeBytes digit count as the boundary size
        overhead = self._envelope_size(path, probe) - 4 * -(-probe // 3)
        fits = 3 * ((cap - overhead) // 4)
        self.assertLessEqual(self._envelope_size(path, fits), cap)
        self.assertGreater(self._envelope_size(path, fits + 1), cap)
        return fits, fits + 1

    def test_screenshot_save_include_image_at_envelope_limit_succeeds(self):
        fits, _ = self._include_image_boundary("inline-cap.png")
        path = (self.screenshots / "inline-cap.png").resolve()
        stub = SizedScreenshot(fits)
        original = self.server.application.screenshotter
        self.server.application.screenshotter = stub
        try:
            with (
                patch("desktop.control.api.datetime", self._frozen_datetime()),
                patch("desktop.control.api.SCREENSHOT_DIR", self.screenshots),
            ):
                status, _, body = self.request(
                    "POST",
                    "/api/v1/screenshot/save",
                    {"path": "inline-cap.png", "includeImage": True},
                    token="test-operator-token",
                )
        finally:
            self.server.application.screenshotter = original
        self.assertEqual(status, 200, body)
        self.assertEqual(body["sizeBytes"], fits)
        self.assertEqual(base64.b64decode(body["pngBase64"]), stub.data)
        self.assertEqual(path.read_bytes(), stub.data)

    def test_screenshot_save_include_image_over_envelope_limit_fails_before_write(self):
        _, overflows = self._include_image_boundary("inline-over.png")
        path = (self.screenshots / "inline-over.png").resolve()
        stub = SizedScreenshot(overflows)
        original = self.server.application.screenshotter
        self.server.application.screenshotter = stub
        try:
            with (
                patch("desktop.control.api.datetime", self._frozen_datetime()),
                patch("desktop.control.api.SCREENSHOT_DIR", self.screenshots),
            ):
                status, _, body = self.request(
                    "POST",
                    "/api/v1/screenshot/save",
                    {"path": "inline-over.png", "includeImage": True},
                    token="test-operator-token",
                )
        finally:
            self.server.application.screenshotter = original
        self.assertEqual(status, 413, body)
        self.assertEqual(body["error"]["code"], "PAYLOAD_TOO_LARGE")
        self.assertEqual(stub.calls, 1)
        self.assertFalse(path.exists())

    def test_screenshot_save_without_include_image_keeps_oversized_captures(self):
        _, overflows = self._include_image_boundary("raw-only.png")
        path = (self.screenshots / "raw-only.png").resolve()
        stub = SizedScreenshot(overflows)
        original = self.server.application.screenshotter
        self.server.application.screenshotter = stub
        try:
            with (
                patch("desktop.control.api.datetime", self._frozen_datetime()),
                patch("desktop.control.api.SCREENSHOT_DIR", self.screenshots),
            ):
                status, _, body = self.request(
                    "POST",
                    "/api/v1/screenshot/save",
                    {"path": "raw-only.png"},
                    token="test-operator-token",
                )
        finally:
            self.server.application.screenshotter = original
        self.assertEqual(status, 200, body)
        self.assertNotIn("pngBase64", body)
        self.assertEqual(path.read_bytes(), stub.data)

    def test_screenshot_save_omits_image_unless_requested(self):
        with patch("desktop.control.api.SCREENSHOT_DIR", self.screenshots):
            status, _, body = self.request(
                "POST",
                "/api/v1/screenshot/save",
                {"path": "meta-only.png"},
                token="test-operator-token",
            )
        self.assertEqual(status, 200)
        self.assertNotIn("pngBase64", body)

    def test_screenshot_save_rejects_non_bool_include_image(self):
        status, _, body = self.request(
            "POST",
            "/api/v1/screenshot/save",
            {"path": "typed.png", "includeImage": "yes"},
            token="test-operator-token",
        )
        self.assertEqual(status, 422)
        self.assertEqual(body["error"]["code"], "VALIDATION_ERROR")


class RecoveryEndpointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.lease = ControlLease()
        cls.recorder = FakeRecorder()
        app = ControlApplication(
            token="test-operator-token",
            human_token="test-human-control-token",
            lease=cls.lease,
            input_controller=FakeInput(),
            broker=FakeBroker(),
            screenshotter=FakeScreenshot(),
            accessibility=FakeAccessibility(),
            cursor=FakeCursor(),
            width=1280,
            height=720,
            recorder=cls.recorder,
            terminals=FakeTerminals(),
        )
        cls.server = ControlHTTPServer(("127.0.0.1", 0), app)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def request(self, method, path, body=None, *, token=None, human=False):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if human:
            headers["X-Human-Control-Token"] = "test-human-control-token"
        request = urllib.request.Request(
            self.base + path, data=data, headers=headers, method=method
        )
        try:
            response = urllib.request.urlopen(request)
            payload = response.read()
            return response.status, response.headers, json.loads(payload) if payload else None
        except urllib.error.HTTPError as error:
            return error.code, error.headers, json.loads(error.read())

    def test_recovery_reports_raw_state_and_download_path(self):
        self.recorder.active = False
        status, _, body = self.request(
            "POST",
            "/api/v1/recording/recovery",
            {},
            token="test-operator-token",
        )
        self.assertEqual(status, 200)
        self.assertFalse(body["exists"])
        self.assertIsNone(body["rawPath"])
        self.assertIsNone(body["downloadPath"])

        self.recorder.active = True
        status, _, body = self.request(
            "POST",
            "/api/v1/recording/recovery",
            {},
            token="test-operator-token",
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["exists"])
        self.assertTrue(body["recordingActive"])
        self.assertEqual(
            body["downloadPath"],
            "/api/v1/recordings/.virdes-20260908-123456.source.mp4",
        )

    def test_recovery_does_not_disturb_an_active_recording(self):
        self.recorder.active = True
        status, _, _ = self.request(
            "POST",
            "/api/v1/recording/recovery",
            {},
            token="test-operator-token",
        )
        self.assertEqual(status, 200)
        self.assertTrue(self.recorder.active)

    def test_recovery_requires_authentication(self):
        status, _, body = self.request("POST", "/api/v1/recording/recovery", {})
        self.assertEqual(status, 401)
        self.assertEqual(body["error"]["code"], "UNAUTHORIZED")

    def test_recovery_is_also_available_as_get(self):
        self.recorder.active = False
        status, _, body = self.request(
            "GET", "/api/v1/recording/recovery", token="test-operator-token"
        )
        self.assertEqual(status, 200)
        self.assertFalse(body["exists"])

        status, _, body = self.request(
            "GET", "/api/v1/recording/recovery", human=True
        )
        self.assertEqual(status, 200)
        self.assertFalse(body["exists"])

    def test_recovery_get_requires_authentication(self):
        status, _, body = self.request("GET", "/api/v1/recording/recovery")
        self.assertEqual(status, 401)
        self.assertEqual(body["error"]["code"], "UNAUTHORIZED")


class SocketTerminalsTests(unittest.TestCase):
    """SocketTerminals validates with the shared TmuxBridge rules before
    dispatch, speaks the adapter wire contract, and maps replies onto the
    existing terminal exceptions — never falling back to local tmux."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name) / "desktop"
        self.socket_path = str(Path(self._tmp.name) / "a11y.sock")
        self.received = []
        self.responder = None
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(self.socket_path)
        listener.listen(8)
        thread = threading.Thread(target=self._accept_loop, args=(listener,), daemon=True)
        thread.start()
        self.addCleanup(stop_listener, listener, thread)

    def _accept_loop(self, listener):
        while True:
            try:
                connection, _ = listener.accept()
            except OSError:
                return
            threading.Thread(
                target=self._serve, args=(connection,), daemon=True
            ).start()

    def _serve(self, connection):
        with connection:
            line = connection.makefile("rb").readline()
            try:
                request = json.loads(line)
            except json.JSONDecodeError:
                request = None
            self.received.append(request)
            responder = self.responder or (
                lambda _request: {"ok": True, "data": {}}
            )
            try:
                reply = responder(request)
            except Exception as error:
                reply = {
                    "ok": False,
                    "error": {"code": "TEST", "message": str(error)},
                }
            if isinstance(reply, bytes):
                connection.sendall(reply)
            else:
                connection.sendall(json.dumps(reply).encode() + b"\n")

    def client(self):
        return control_api.SocketTerminals(self.socket_path, home=self.home)

    def respond_data(self, data):
        self.responder = lambda _request: {"ok": True, "data": data}

    def test_terminal_list_dispatches_and_returns_sessions(self):
        sessions = [{"name": "demo", "createdAt": 1, "lastActivityAt": 2}]
        self.respond_data({"sessions": sessions})
        result = self.client().list_sessions()
        self.assertEqual(result, sessions)
        self.assertEqual(self.received, [{"op": "terminal_list"}])

    def test_terminal_create_sends_resolved_cwd(self):
        self.respond_data({"name": "s1", "cwd": "/home/desktop"})
        child = self.home / "child"
        result = self.client().create("s1", cwd=str(child))
        self.assertEqual(result["name"], "s1")
        request = self.received[0]
        self.assertEqual(request["op"], "terminal_create")
        self.assertEqual(request["name"], "s1")
        self.assertEqual(request["cwd"], str(child.resolve()))

    def test_terminal_create_defaults_cwd_to_resolved_home(self):
        self.respond_data({"name": "s1", "cwd": str(self.home.resolve())})
        self.client().create("s1")
        self.assertEqual(
            self.received[0]["cwd"], str(self.home.resolve())
        )

    def test_terminal_destroy_capture_send_dispatch(self):
        self.respond_data({"name": "s1", "status": "destroyed"})
        self.client().destroy("s1")
        self.respond_data({"name": "s1", "output": "hi\n", "truncated": False})
        self.client().capture("s1", lines=50)
        self.respond_data({"name": "s1", "bytesSent": 2, "enter": False})
        self.client().send("s1", "ls", enter=False)
        self.assertEqual(
            self.received,
            [
                {"op": "terminal_destroy", "name": "s1"},
                {"op": "terminal_capture", "name": "s1", "lines": 50},
                {
                    "op": "terminal_send",
                    "name": "s1",
                    "text": "ls",
                    "enter": False,
                },
            ],
        )

    def test_validation_rejected_before_any_socket_call(self):
        client = self.client()
        child = self.home / "child"
        cases = [
            lambda: client.create("bad name!"),
            lambda: client.create("s1", cwd="relative/path"),
            lambda: client.create("s1", cwd="/etc"),
            lambda: client.create("s1", cwd=str(self.home.parent / "desktop-evil")),
            lambda: client.create("s1", cwd=str(child / ".." / ".." / "escape")),
            lambda: client.destroy("bad name!"),
            lambda: client.capture("s1", lines=0),
            lambda: client.capture("s1", lines=201),
            lambda: client.capture("s1", lines="fifty"),
            lambda: client.send("s1", "", enter=False),
            lambda: client.send("s1", "x" * 4097),
            lambda: client.send("s1", "x" * 4096 + "é"),
            lambda: client.send("s1", 123),
            lambda: client.send("s1", "ls", enter="yes"),
        ]
        for call in cases:
            with self.assertRaises(TerminalValidationError):
                call()
        self.assertEqual(self.received, [])

    def test_adapter_error_codes_map_to_terminal_exceptions(self):
        cases = [
            ("TERMINAL_VALIDATION", TerminalValidationError),
            ("TERMINAL_NOT_FOUND", TerminalNotFoundError),
            ("TERMINAL_FAILED", TerminalError),
            ("SOMETHING_ELSE", TerminalError),
        ]
        for code, expected in cases:
            self.responder = lambda _request, code=code: {
                "ok": False,
                "error": {"code": code, "message": "adapter said no"},
            }
            with self.assertRaises(expected):
                self.client().list_sessions()

    def test_malformed_and_oversized_replies_become_terminal_error(self):
        client = self.client()
        self.responder = lambda _request: b"not json\n"
        with self.assertRaises(TerminalError):
            client.list_sessions()
        self.responder = lambda _request: {"ok": True, "data": "nope"}
        with self.assertRaises(TerminalError):
            client.list_sessions()
        self.responder = lambda _request: {"ok": True}
        with self.assertRaises(TerminalError):
            client.list_sessions()
        self.responder = lambda _request: {
            "ok": True,
            "data": {"sessions": [], "blob": "x" * (1100 * 1024)},
        }
        with self.assertRaises(TerminalError):
            client.list_sessions()

    def test_missing_socket_becomes_terminal_error(self):
        client = control_api.SocketTerminals(
            str(Path(self._tmp.name) / "missing" / "a11y.sock"),
            home=self.home,
        )
        with self.assertRaises(TerminalError):
            client.list_sessions()

    def test_max_size_utf8_payload_and_large_capture_work(self):
        self.respond_data({"name": "s1", "bytesSent": 4096, "enter": True})
        text = "🎉" * 1024  # exactly 4096 UTF-8 bytes
        self.client().send("s1", text)
        self.assertEqual(self.received[0]["text"], text)
        output = "x" * (64 * 1024)
        self.respond_data(
            {"name": "s1", "output": output, "truncated": False}
        )
        result = self.client().capture("s1", lines=200)
        self.assertEqual(result["output"], output)

    def test_terminal_routes_return_503_when_adapter_unavailable(self):
        app = ControlApplication(
            token="test-operator-token",
            human_token="test-human-control-token",
            lease=ControlLease(),
            input_controller=FakeInput(),
            broker=FakeBroker(),
            screenshotter=FakeScreenshot(),
            accessibility=FakeAccessibility(),
            cursor=FakeCursor(),
            width=1280,
            height=720,
            recorder=FakeRecorder(),
            terminals=control_api.SocketTerminals(
                str(Path(self._tmp.name) / "missing" / "a11y.sock")
            ),
        )
        headers = {"Authorization": "Bearer test-operator-token"}
        for method, path, body in (
            ("GET", "/api/v1/terminals", None),
            ("GET", "/api/v1/terminals/s1/capture", None),
            ("POST", "/api/v1/terminals", {"name": "s1"}),
            ("POST", "/api/v1/terminals/s1/input", {"text": "ls"}),
            ("POST", "/api/v1/terminals/s1/destroy", {}),
        ):
            response = app.handle(method, path, headers, body)
            self.assertEqual(response.status, 503, (method, path))
            payload = json.loads(response.body)
            self.assertEqual(payload["error"]["code"], "DEPENDENCY_UNAVAILABLE")


class SelectTerminalsTests(unittest.TestCase):
    def test_native_mode_keeps_local_tmux_bridge(self):
        with (
            patch.dict(os.environ, {"VIRDES_NATIVE": "1"}),
            patch.object(control_api, "TmuxBridge") as bridge_class,
        ):
            result = control_api.select_terminals("/run/virdes-access/a11y.sock")
        self.assertIs(result, bridge_class.return_value)
        bridge_class.return_value.ensure_server.assert_called_once_with()

    def test_container_mode_uses_socket_client(self):
        with patch.dict(os.environ, {"VIRDES_NATIVE": "0"}):
            result = control_api.select_terminals("/run/virdes-access/a11y.sock")
        self.assertIsInstance(result, control_api.SocketTerminals)
        self.assertEqual(result.path, "/run/virdes-access/a11y.sock")


class SocketAccessibilityTests(unittest.TestCase):
    def test_ui_call_maps_adapter_error_codes(self):
        accessibility = control_api.SocketAccessibility("/nonexistent")
        replies = iter(
            [
                {"ok": True, "data": {"snapshot": 1}},
                {"ok": False, "error": {"code": "UI_REF", "message": "ref is gone"}},
                {"ok": False, "error": {"code": "VALIDATION", "message": "bad window"}},
                {"ok": False, "error": {"code": "LAUNCH_FAILED", "message": "boom"}},
            ]
        )
        with patch.object(
            control_api.SocketAccessibility, "_call", side_effect=lambda document: next(replies)
        ):
            self.assertEqual(accessibility.observe(""), {"snapshot": 1})
            with self.assertRaises(control_api.UIRefError):
                accessibility.resolve("s1e1")
            with self.assertRaises(control_api.ValidationError):
                accessibility.observe("x")
            with self.assertRaises(control_api.SessionAdapterError):
                accessibility.resolve("s1e1")


class FakePreviews:
    def __init__(self, status=204, app="web"):
        self.status = status
        self.app = app
        self.calls = []

    def allowed_app(self, port, cookies):
        self.calls.append((port, cookies))
        return self.status, self.app


class FakeFiles:
    def __init__(self):
        self.on_upload = None

    def upload(self, name, length, stream):
        if self.on_upload is not None:
            self.on_upload()
        return {"name": name, "sizeBytes": length}


class IdleControlTests(unittest.TestCase):
    def setUp(self):
        self.lease = ControlLease()
        self.recorder = FakeRecorder()
        self.files = FakeFiles()
        self.previews = FakePreviews()
        self.now = 0.0
        self.app = ControlApplication(
            token="test-operator-token",
            human_token="test-human-control-token",
            lease=self.lease,
            input_controller=FakeInput(),
            broker=FakeBroker(),
            screenshotter=FakeScreenshot(),
            accessibility=FakeAccessibility(),
            cursor=FakeCursor(),
            width=1280,
            height=720,
            recorder=self.recorder,
            terminals=FakeTerminals(),
            launcher=FakeLauncher(),
            files=self.files,
            previews=self.previews,
        )
        self.app.idle = IdleClock(60, self.app._idle_busy, clock=lambda: self.now)

    def advance(self, seconds):
        self.now += seconds

    def health_idle(self):
        response = self.app.handle("GET", "/api/v1/health", {}, None)
        self.assertEqual(response.status, 200)
        return json.loads(response.body)["idle"]

    def test_untokened_health_does_not_reset_idle(self):
        self.advance(30)
        # headers=None must not break the token check or count as use.
        response = self.app.handle("GET", "/api/v1/health", None, None)
        self.assertEqual(json.loads(response.body)["idle"]["seconds"], 30)
        self.advance(15)
        self.assertEqual(self.health_idle()["seconds"], 45)

    def test_authorized_request_resets_idle(self):
        self.advance(30)
        response = self.app.handle(
            "GET",
            "/api/v1/cursor",
            {"Authorization": "Bearer test-operator-token"},
            None,
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(self.health_idle()["seconds"], 0)

    def test_health_with_token_counts_as_use(self):
        self.advance(30)
        response = self.app.handle(
            "GET",
            "/api/v1/health",
            {"Authorization": "Bearer test-operator-token"},
            None,
        )
        self.assertEqual(json.loads(response.body)["idle"]["seconds"], 0)

    def test_human_token_request_counts_as_use(self):
        self.advance(30)
        response = self.app.handle(
            "POST",
            "/api/v1/embed/tickets",
            {"X-Human-Control-Token": "test-human-control-token"},
            {},
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(self.health_idle()["seconds"], 0)

    def test_wrong_token_does_not_reset(self):
        self.advance(30)
        self.app.handle(
            "GET",
            "/api/v1/cursor",
            {"Authorization": "Bearer wrong-operator-token"},
            None,
        )
        self.assertEqual(self.health_idle()["seconds"], 30)

    def test_agent_lease_keeps_idle_at_zero(self):
        self.lease.claim_agent("agent-1")
        self.advance(120)
        self.assertEqual(self.health_idle()["seconds"], 0)
        self.lease.release("agent", "agent-1")
        self.advance(10)
        self.assertEqual(self.health_idle()["seconds"], 10)

    def test_pending_handoff_keeps_idle_at_zero(self):
        self.app.handoff.ask("please look")
        self.advance(120)
        self.assertEqual(self.health_idle()["seconds"], 0)

    def test_active_recording_keeps_idle_at_zero(self):
        self.recorder.active = True
        self.advance(120)
        self.assertEqual(self.health_idle()["seconds"], 0)
        self.recorder.active = False
        self.advance(10)
        self.assertEqual(self.health_idle()["seconds"], 10)

    def test_rendering_recording_keeps_idle_at_zero(self):
        rendering = RecordingState(
            active=False, render={"status": "rendering", "path": "/x.mp4"}
        )
        with patch.object(self.recorder, "state", return_value=rendering):
            self.advance(120)
            self.assertEqual(self.health_idle()["seconds"], 0)

    def test_allowed_preview_check_resets_and_refused_does_not(self):
        headers = {"X-VirDes-Preview-Port": "5173", "Cookie": "virdes-preview=x"}
        self.advance(30)
        self.previews.status = 403
        self.app.handle("GET", "/internal/preview/check", headers, None)
        self.assertEqual(self.health_idle()["seconds"], 30)
        self.previews.status = 204
        self.app.handle("GET", "/internal/preview/check", headers, None)
        self.assertEqual(self.health_idle()["seconds"], 0)
        self.advance(30)
        self.assertEqual(self.health_idle()["seconds"], 30)

    def test_finished_upload_counts_until_the_end(self):
        self.files.on_upload = lambda: self.advance(10)
        response = self.app.receive_upload(
            {
                "X-Human-Control-Token": "test-human-control-token",
                "Content-Length": "4",
                "X-File-Name": "a.txt",
            },
            io.BytesIO(b"data"),
        )
        self.assertEqual(response.status, 201)
        self.assertEqual(self.health_idle()["seconds"], 0)

    def test_refused_upload_still_counts(self):
        self.advance(30)
        response = self.app.receive_upload(
            {"X-Human-Control-Token": "test-human-control-token"}, io.BytesIO(b"")
        )
        self.assertEqual(response.status, 400)
        self.assertEqual(self.health_idle()["seconds"], 0)

    def test_upload_without_human_token_does_not_count(self):
        self.advance(30)
        response = self.app.receive_upload({}, io.BytesIO(b""))
        self.assertEqual(response.status, 403)
        self.assertEqual(self.health_idle()["seconds"], 30)


class DesktopDrawnTests(unittest.TestCase):
    def setUp(self):
        self.now, self.visible, self.picture = 10.0, set(), b"small"
        self.drawn = control_api.DesktopDrawn(lambda: self.picture, clock=lambda: self.now)
        self.drawn._visible = lambda name: name in self.visible

    def test_ready_when_the_wallpaper_is_on_the_screen(self):
        self.picture = bytes(200_000)
        self.assertFalse(self.drawn.ready())
        self.visible.add("xfdesktop")
        self.assertFalse(self.drawn.ready())
        self.visible.add("xfce4-panel")
        self.picture = b"small"
        self.assertFalse(self.drawn.ready())
        self.picture = bytes(200_000)
        self.assertTrue(self.drawn.ready())
        # Once drawn it stays ready; a person may close the panel.
        self.visible.clear()
        self.picture = b"small"
        self.assertTrue(self.drawn.ready())

    def test_a_plain_background_only_waits_a_while(self):
        self.visible.update(control_api.DesktopDrawn.WINDOWS)
        self.assertFalse(self.drawn.ready())
        self.now += 5
        self.assertTrue(self.drawn.ready())

    def test_a_failing_search_is_not_ready(self):
        with patch.object(control_api.subprocess, "run", side_effect=OSError):
            self.assertFalse(control_api.DesktopDrawn(lambda: b"").ready())


if __name__ == "__main__":
    unittest.main()
