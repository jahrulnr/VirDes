"""Live display rotation: size state, mode switching, and the control API."""

import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, patch

from desktop.control import display
from desktop.control.api import ControlApplication, ControlHTTPServer
from desktop.control.domain import ControlLease
from desktop.control.input_controller import InputController
from desktop.control.recording import RecordingState, ScreenRecorder, _RenderJob

from tests.test_control_api import (
    FakeAccessibility,
    FakeBroker,
    FakeCursor,
    FakeLauncher,
    FakeScreenshot,
    FakeTerminals,
)


class DisplaySizeTests(unittest.TestCase):
    def test_a_valid_state_file_wins(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "size"
            path.write_text("720x1280\n")
            env = {"VIRDES_DISPLAY_FILE": str(path), "WIDTH": "1280", "HEIGHT": "720"}
            self.assertEqual(display.current_size(env), (720, 1280))

    def test_a_bad_state_file_falls_back_to_env(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "size"
            path.write_text("not-a-size\n")
            env = {"VIRDES_DISPLAY_FILE": str(path), "WIDTH": "1440", "HEIGHT": "900"}
            self.assertEqual(display.current_size(env), (1440, 900))

    def test_no_env_gives_the_default(self):
        with tempfile.TemporaryDirectory() as directory:
            env = {"VIRDES_DISPLAY_FILE": str(Path(directory) / "missing")}
            self.assertEqual(display.current_size(env), (1280, 720))

    def test_orientation_follows_height_over_width(self):
        self.assertEqual(display.orientation(1280, 720), "landscape")
        self.assertEqual(display.orientation(720, 1280), "portrait")
        self.assertEqual(display.orientation(800, 800), "landscape")


class SetModeTests(unittest.TestCase):
    """set_mode drives xrandr and only records a size the geometry confirms."""

    def _completed(self, returncode=0, stdout="", stderr=""):
        result = MagicMock()
        result.returncode = returncode
        result.stdout = stdout
        result.stderr = stderr
        return result

    def _runner(self, geometry="1280 720", query=None, newmode_rc=0):
        calls = []

        def run(command, **kwargs):
            calls.append(command)
            if command[:2] == ["xrandr", "--query"]:
                return self._completed(
                    0,
                    query
                    or "Screen 0: minimum 320 x 200, current 1280 x 720\n"
                    "HDMI-1 connected 1280x720+0+0 410mm x 230mm\n",
                )
            if command[:2] == ["xrandr", "--newmode"]:
                return self._completed(newmode_rc, "", "xrandr: cannot find mode" if newmode_rc else "")
            if "--addmode" in command:
                return self._completed(0)
            if "--output" in command:
                return self._completed(0)
            if command[:2] == ["xdotool", "getdisplaygeometry"]:
                return self._completed(0, geometry + "\n")
            return self._completed(1, "", "unexpected")

        return run, calls

    def test_set_mode_runs_the_xrandr_sequence_and_records(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "size"
            env = {"VIRDES_DISPLAY_FILE": str(path)}
            run, calls = self._runner(geometry="900 1440")
            with patch.dict(os.environ, env), patch(
                "desktop.control.display.subprocess.run", side_effect=run
            ):
                size = display.set_mode(900, 1440)
            self.assertEqual(size, (900, 1440))
            self.assertEqual(path.read_text().strip(), "900x1440")
            joined = [" ".join(call) for call in calls]
            self.assertTrue(any("--newmode 900x1440" in line for line in joined))
            self.assertTrue(any("--addmode HDMI-1 900x1440" in line for line in joined))
            self.assertTrue(
                any(
                    "--output HDMI-1 --mode 900x1440 --fb 900x1440" in line
                    for line in joined
                )
            )

    def test_set_mode_tolerates_an_existing_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "size"
            run, _ = self._runner(geometry="900 1440", newmode_rc=1)
            with patch.dict(os.environ, {"VIRDES_DISPLAY_FILE": str(path)}), patch(
                "desktop.control.display.subprocess.run", side_effect=run
            ):
                self.assertEqual(display.set_mode(900, 1440), (900, 1440))
            self.assertEqual(path.read_text().strip(), "900x1440")

    def test_set_mode_does_not_record_when_geometry_differs(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "size"
            run, _ = self._runner(geometry="999 999")
            ticks = iter([0.0] + [100.0] * 50)
            with patch.dict(os.environ, {"VIRDES_DISPLAY_FILE": str(path)}), patch(
                "desktop.control.display.subprocess.run", side_effect=run
            ), patch("desktop.control.display.time.monotonic", side_effect=ticks):
                with self.assertRaises(RuntimeError):
                    display.set_mode(900, 1440)
            self.assertFalse(path.exists())


class RotateLauncher(FakeLauncher):
    def __init__(self):
        super().__init__()
        self.display_calls = []
        self.display_error = None
        self.display_entered = None
        self.display_gate = None

    def set_display(self, width, height):
        if self.display_error is not None:
            raise self.display_error
        if self.display_entered is not None:
            self.display_entered.set()
        if self.display_gate is not None:
            self.display_gate.wait(10)
        self.display_calls.append((width, height))
        return {"width": width, "height": height}


class RotateRecorder:
    """Minimal recorder stand-in that records resize and render state."""

    def __init__(self):
        self.active = False
        self.rendering = False
        self.size = None
        self.actions = []

    def state(self):
        render = {"status": "rendering"} if self.rendering else None
        return RecordingState(active=self.active, render=render)

    def start(self, *, through_takeover=False):
        self.active = True
        return self.state()

    def pause(self):
        return False

    def resume(self):
        return False

    def resize(self, width, height):
        self.size = (width, height)

    def log_action(self, *args):
        self.actions.append(args)

    def as_output_dir(self):
        return None


class NoopRunner:
    def run(self, command, cancelled=None):
        return None

    def cancel_current(self):
        return None


class DisplayRotateTests(unittest.TestCase):
    """POST /api/v1/display refusals, no-ops, and the success path."""

    def setUp(self):
        self.lease = ControlLease()
        self.input = InputController(
            width=1280, height=720, runner=NoopRunner(), lease=self.lease
        )
        self.launcher = RotateLauncher()
        self.recorder = RotateRecorder()
        self.app = ControlApplication(
            token="test-operator-token",
            human_token="test-human-control-token",
            lease=self.lease,
            input_controller=self.input,
            broker=FakeBroker(),
            screenshotter=FakeScreenshot(),
            accessibility=FakeAccessibility(),
            cursor=FakeCursor(),
            width=1280,
            height=720,
            recorder=self.recorder,
            terminals=FakeTerminals(),
            launcher=self.launcher,
            profile="demo",
        )
        self.server = ControlHTTPServer(("127.0.0.1", 0), self.app)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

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
            return response.status, json.loads(payload) if payload else None
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    def rotate(self, body, **kwargs):
        return self.request("POST", "/api/v1/display", body, **kwargs)

    def health(self):
        return self.request("GET", "/api/v1/health", token="test-operator-token")[1]

    def test_human_rotate_needs_a_session_id(self):
        status, body = self.rotate({"orientation": "portrait"}, human=True)
        self.assertEqual(status, 422)
        self.assertEqual(body["error"]["code"], "VALIDATION_ERROR")

    def test_agent_lease_blocks_a_person(self):
        self.request(
            "POST",
            "/api/v1/control/agent/claim",
            {"agentId": "agent-1"},
            token="test-operator-token",
        )
        status, body = self.rotate(
            {"orientation": "portrait", "sessionId": "person-1"}, human=True
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "AGENT_ACTIVE")
        self.assertEqual(
            body["error"]["message"],
            "the agent is working; try again in a moment, or take control first",
        )

    def test_another_persons_lease_blocks(self):
        self.request(
            "POST",
            "/api/v1/control/human/claim",
            {"sessionId": "person-1"},
            human=True,
        )
        status, body = self.rotate(
            {"orientation": "portrait", "sessionId": "person-2"}, human=True
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "CONTROL_HELD")
        self.assertEqual(body["error"]["message"], "another person has control")

    def test_a_person_with_their_own_lease_may_rotate(self):
        self.request(
            "POST",
            "/api/v1/control/human/claim",
            {"sessionId": "person-1"},
            human=True,
        )
        status, body = self.rotate(
            {"orientation": "portrait", "sessionId": "person-1"}, human=True
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["orientation"], "portrait")

    def test_operator_rotate_needs_an_agent_id(self):
        status, body = self.rotate(
            {"orientation": "portrait"}, token="test-operator-token"
        )
        self.assertEqual(status, 422)

    def test_operator_rotate_claims_the_agent_lease(self):
        status, body = self.rotate(
            {"orientation": "portrait", "agentId": "agent-9"},
            token="test-operator-token",
        )
        self.assertEqual(status, 200)
        self.assertEqual(self.lease.state()["owner"], "agent")
        self.assertEqual(self.lease.state()["ownerId"], "agent-9")

    def test_operator_rotate_conflicts_with_a_human(self):
        self.request(
            "POST",
            "/api/v1/control/human/claim",
            {"sessionId": "person-1"},
            human=True,
        )
        status, body = self.rotate(
            {"orientation": "portrait", "agentId": "agent-9"},
            token="test-operator-token",
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "CONTROL_CONFLICT")

    def test_an_active_recording_blocks_rotation(self):
        self.recorder.active = True
        status, body = self.rotate(
            {"orientation": "portrait", "agentId": "agent-1"},
            token="test-operator-token",
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "RECORDING_ACTIVE")
        self.assertEqual(
            body["error"]["message"], "stop the recording before you rotate the screen"
        )

    def test_a_render_in_flight_blocks_rotation(self):
        self.recorder.rendering = True
        status, body = self.rotate(
            {"orientation": "portrait", "agentId": "agent-1"},
            token="test-operator-token",
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "RECORDING_ACTIVE")

    def test_same_orientation_is_a_no_op(self):
        status, body = self.rotate(
            {"orientation": "landscape", "agentId": "agent-1"},
            token="test-operator-token",
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["revision"], 0)
        self.assertEqual(body["width"], 1280)
        self.assertEqual(self.launcher.display_calls, [])

    def test_bad_orientation_is_refused_before_anything_happens(self):
        for body in (
            {"orientation": "foo", "agentId": "agent-1"},
            {"agentId": "agent-1"},
            {"orientation": "sideways", "agentId": "agent-1"},
        ):
            status, _ = self.rotate(body, token="test-operator-token")
            self.assertEqual(status, 422)
            # The agent lease was never claimed and the display was untouched.
            self.assertEqual(self.lease.state()["owner"], "none")
            self.assertEqual(self.launcher.display_calls, [])
            self.assertEqual((self.app.width, self.app.height), (1280, 720))
            self.assertEqual(self.recorder.size, None)

    def test_native_mode_cannot_rotate(self):
        with patch.dict(os.environ, {"VIRDES_NATIVE": "1"}):
            status, body = self.rotate(
                {"orientation": "portrait", "agentId": "agent-1"},
                token="test-operator-token",
            )
        self.assertEqual(status, 503)
        self.assertEqual(body["error"]["code"], "DEPENDENCY_UNAVAILABLE")
        self.assertEqual(body["error"]["message"], "this display cannot rotate")

    def test_a_failed_mode_change_is_unavailable(self):
        self.launcher.display_error = RuntimeError("xrandr failed")
        with patch("desktop.control.display.current_size", return_value=(1280, 720)):
            status, body = self.rotate(
                {"orientation": "portrait", "agentId": "agent-1"},
                token="test-operator-token",
            )
        self.assertEqual(status, 503)
        self.assertEqual(body["error"]["message"], "this display cannot rotate")
        # Nothing changed.
        self.assertEqual(self.app.width, 1280)
        self.assertEqual(self.app.height, 720)

    def test_a_rotate_that_turned_despite_an_error_succeeds(self):
        # The adapter call failed after the mode already changed: the screen
        # is at the target, so the API finishes the success path rather than
        # reporting a failure while the display sits rotated.
        self.launcher.display_error = RuntimeError("adapter socket dropped")
        with patch("desktop.control.display.current_size", return_value=(720, 1280)):
            status, body = self.rotate(
                {"orientation": "portrait", "agentId": "agent-1"},
                token="test-operator-token",
            )
        self.assertEqual(status, 200)
        self.assertEqual(body["orientation"], "portrait")
        self.assertEqual((self.app.width, self.app.height), (720, 1280))
        self.assertEqual(self.recorder.size, (720, 1280))
        self.assertEqual(self.launcher.display_calls, [])

    def test_another_agent_lease_blocks_a_rotate(self):
        self.request(
            "POST",
            "/api/v1/control/agent/claim",
            {"agentId": "agent-1"},
            token="test-operator-token",
        )
        status, body = self.rotate(
            {"orientation": "portrait", "agentId": "agent-2"},
            token="test-operator-token",
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "CONTROL_CONFLICT")
        self.assertEqual(self.launcher.display_calls, [])

    def test_an_agent_claim_waits_while_a_rotate_holds_the_lock(self):
        entered = threading.Event()
        gate = threading.Event()
        self.launcher.display_entered = entered
        self.launcher.display_gate = gate
        outcomes = {}

        def rotate():
            outcomes["rotate"] = self.rotate(
                {"orientation": "portrait", "agentId": "agent-1"},
                token="test-operator-token",
            )

        def claim():
            outcomes["claim"] = self.request(
                "POST",
                "/api/v1/control/agent/claim",
                {"agentId": "agent-2"},
                token="test-operator-token",
            )

        rotate_thread = threading.Thread(target=rotate)
        rotate_thread.start()
        # set_display runs inside _display_lock, so the rotate holds it now.
        self.assertTrue(entered.wait(5))
        claim_thread = threading.Thread(target=claim)
        claim_thread.start()
        time.sleep(0.3)
        self.assertNotIn("claim", outcomes)
        gate.set()
        rotate_thread.join(5)
        claim_thread.join(5)
        self.assertEqual(outcomes["rotate"][0], 200)
        # The rotate claimed agent-1 inside the lock; agent-2's claim that
        # waited behind it is refused instead of slipping into the turn.
        self.assertEqual(outcomes["claim"][0], 409)
        self.assertEqual(outcomes["claim"][1]["error"]["code"], "CONTROL_CONFLICT")

    def test_a_successful_rotate_updates_everything(self):
        status, body = self.rotate(
            {"orientation": "portrait", "agentId": "agent-1"},
            token="test-operator-token",
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            body, {"width": 720, "height": 1280, "orientation": "portrait", "revision": 1}
        )
        self.assertEqual(self.launcher.display_calls, [(720, 1280)])
        # Health reports the new size, orientation, and bumped revision.
        display_state = self.health()["display"]
        self.assertEqual(display_state["width"], 720)
        self.assertEqual(display_state["height"], 1280)
        self.assertEqual(display_state["orientation"], "portrait")
        self.assertEqual(display_state["revision"], 1)
        # Input bounds, recorder, and showcase all follow the new size.
        self.assertEqual((self.input.width, self.input.height), (720, 1280))
        self.assertEqual(self.recorder.size, (720, 1280))
        self.assertEqual(self.app.showcase.state()["display"], {"width": 720, "height": 1280})
        self.assertEqual(self.app.showcase.state()["pivot"], {"x": 360, "y": 640})
        # The browser was placed with the portrait full-screen rect.
        self.assertTrue(self.launcher.placed)
        # A display.changed event was emitted.
        kinds = [event["kind"] for event in self.app.events.list(50)]
        self.assertIn("display.changed", kinds)

    def test_input_bounds_follow_the_rotation(self):
        # Claim the agent lease so /api/v1/input accepts actions.
        self.request(
            "POST",
            "/api/v1/control/agent/claim",
            {"agentId": "agent-1"},
            token="test-operator-token",
        )
        portrait_only = {"type": "move", "x": 400, "y": 1000}
        # Landscape is 1280x720: y=1000 is out of bounds.
        status, _ = self.request(
            "POST",
            "/api/v1/input",
            {"agentId": "agent-1", "actions": [portrait_only]},
            token="test-operator-token",
        )
        self.assertEqual(status, 422)
        # Rotate to portrait (720x1280): the same point is now valid.
        self.rotate({"orientation": "portrait", "agentId": "agent-1"}, token="test-operator-token")
        status, _ = self.request(
            "POST",
            "/api/v1/input",
            {"agentId": "agent-1", "actions": [portrait_only]},
            token="test-operator-token",
        )
        self.assertEqual(status, 204)

    def test_a_stale_display_revision_runs_nothing(self):
        self.rotate({"orientation": "portrait", "agentId": "agent-1"}, token="test-operator-token")
        # Revision is now 1; a client still on revision 0 must be refused.
        status, body = self.request(
            "POST",
            "/api/v1/input",
            {
                "agentId": "agent-1",
                "displayRevision": 0,
                "actions": [{"type": "move", "x": 10, "y": 10}],
            },
            token="test-operator-token",
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "DISPLAY_CHANGED")
        self.assertEqual(
            body["error"]["message"],
            "the screen is now 720x1280; take a new screenshot before using coordinates",
        )
        # The current revision is accepted.
        status, _ = self.request(
            "POST",
            "/api/v1/input",
            {
                "agentId": "agent-1",
                "displayRevision": 1,
                "actions": [{"type": "move", "x": 10, "y": 10}],
            },
            token="test-operator-token",
        )
        self.assertEqual(status, 204)


class RecorderTakeSizeTests(unittest.TestCase):
    """A take keeps the size it was captured at, across a later rotation."""

    def test_render_again_uses_the_takes_own_size(self):
        recorder = ScreenRecorder(width=1280, height=720)
        document = {
            "actions": [],
            "windows": [],
            "durationSeconds": 2.0,
            "width": 720,
            "height": 1280,
        }
        captured = {}

        def fake_source(name):
            return (Path("/tmp/raw.mp4"), Path("/tmp/timeline.json"), Path("/tmp/out.mp4"), document)

        def fake_spawn(job):
            captured["job"] = job
            return None

        with patch.object(recorder, "_find_kept_source", side_effect=fake_source), patch.object(
            recorder, "_spawn_render_locked", side_effect=fake_spawn
        ):
            recorder.render_again("virdes-20260101-000000.mp4")
        job = captured["job"]
        self.assertIsInstance(job, _RenderJob)
        self.assertEqual((job.width, job.height), (720, 1280))

    def test_render_again_falls_back_to_current_size_for_old_timelines(self):
        recorder = ScreenRecorder(width=1280, height=720)
        document = {"actions": [], "windows": [], "durationSeconds": 2.0}
        captured = {}

        def fake_source(name):
            return (Path("/tmp/raw.mp4"), Path("/tmp/timeline.json"), Path("/tmp/out.mp4"), document)

        def fake_spawn(job):
            captured["job"] = job
            return None

        with patch.object(recorder, "_find_kept_source", side_effect=fake_source), patch.object(
            recorder, "_spawn_render_locked", side_effect=fake_spawn
        ):
            recorder.render_again("virdes-20260101-000000.mp4")
        self.assertEqual((captured["job"].width, captured["job"].height), (1280, 720))


if __name__ == "__main__":
    unittest.main()
