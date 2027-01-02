import json
import os
import subprocess
import sys
import threading
import unittest
from pathlib import Path

from desktop.control.api import ControlApplication
from desktop.control.domain import ConflictError, ControlLease
from desktop.control.input_controller import InputController
from desktop.control.profiles import PROFILES, startup_profile
from tests.test_control_api import (
    FakeAccessibility,
    FakeBroker,
    FakeCursor,
    FakeLauncher,
    FakeRecorder,
    FakeScreenshot,
    FakeTerminals,
)

SCRIPT = Path(__file__).parents[1] / "desktop/control/profiles.py"
AGENT = {"Authorization": "Bearer test-operator-token"}
HUMAN = {"X-Human-Control-Token": "test-human-control-token"}


class BlockingRunner:
    """Stands for an xdotool process that runs until it is cancelled."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.stopped = threading.Event()

    def run(self, command, cancelled=None):
        if command[:2] != ["xdotool", "type"]:
            return
        self.started.set()
        self.stopped.wait(5)

    def cancel_current(self):
        self.stopped.set()


class ProfileValueTests(unittest.TestCase):
    def test_dev_is_the_default_and_an_unknown_name_is_refused(self):
        self.assertEqual(startup_profile({}).name, "dev")
        self.assertEqual(startup_profile({"VIRDES_PROFILE": ""}).name, "dev")
        self.assertEqual(startup_profile({"VIRDES_PROFILE": "demo"}).name, "demo")
        with self.assertRaisesRegex(ValueError, "dev, demo"):
            startup_profile({"VIRDES_PROFILE": "fast"})

    def test_the_demo_window_keeps_its_place_and_every_window_fits(self):
        self.assertEqual(PROFILES["demo"].browser_rect(1440, 900), (170, 60, 1100, 760))
        for size in ((1440, 900), (1920, 1080), (1280, 720), (1024, 768), (800, 600)):
            for profile in PROFILES.values():
                left, top, width, height = profile.browser_rect(*size)
                self.assertGreaterEqual(min(left, width - 1, height - 1), 0)
                self.assertGreaterEqual(top, 29)
                self.assertLessEqual(left + width, size[0])
                self.assertLessEqual(top + height, size[1])

    def test_a_portrait_display_uses_the_full_screen_rect(self):
        # On a portrait screen every profile fills the height, not a centered
        # window that would leave unusable side space.
        for profile in PROFILES.values():
            with self.subTest(profile=profile.name):
                self.assertEqual(profile.browser_rect(720, 1280), (20, 40, 680, 1220))

    def test_dev_types_1000_characters_in_seconds(self):
        self.assertLess(PROFILES["dev"].pace.character_ms * 1000, 10_000)

    def test_chromium_gets_its_window_from_the_same_values(self):
        def flags(**environ):
            return subprocess.run(
                [sys.executable, "-I", str(SCRIPT), "chromium-flags"],
                env={**os.environ, "WIDTH": "1440", "HEIGHT": "900", **environ},
                capture_output=True, text=True,
            )

        self.assertEqual(
            flags(VIRDES_PROFILE="demo").stdout.strip(),
            "--window-size=1100,760 --window-position=170,60",
        )
        self.assertEqual(
            flags(VIRDES_PROFILE="dev").stdout.strip(),
            "--window-size=1400,840 --window-position=20,40",
        )
        self.assertEqual(flags(VIRDES_PROFILE="x").returncode, 64)


class AppTestCase(unittest.TestCase):
    """A control application with fakes around it."""

    def app(self, profile="dev", runner=None):
        self.lease = ControlLease()
        self.recorder = FakeRecorder()
        self.launcher = FakeLauncher()
        self.input = InputController(
            width=1440, height=900, runner=runner or BlockingRunner(), lease=self.lease
        )
        return ControlApplication(
            token="test-operator-token", human_token="test-human-control-token",
            lease=self.lease, input_controller=self.input, broker=FakeBroker(),
            screenshotter=FakeScreenshot(), accessibility=FakeAccessibility(),
            cursor=FakeCursor(), width=1440, height=900, recorder=self.recorder,
            terminals=FakeTerminals(), launcher=self.launcher, profile=profile,
        )

    def call(self, app, method, path, body=None, headers=AGENT):
        response = app.handle(method, path, headers, body)
        return response.status, json.loads(response.body) if response.body else None


class ProfileAPITests(AppTestCase):
    def test_only_a_person_can_switch(self):
        app = self.app()
        status, _ = self.call(app, "POST", "/api/v1/profile", {"profile": "demo"})
        self.assertEqual((status, app.profile.name), (403, "dev"))
        status, body = self.call(app, "POST", "/api/v1/profile", {"profile": "demo"}, HUMAN)
        self.assertEqual((status, body["profile"], body["pace"]["characterMs"]), (200, "demo", 110))
        for name in ("fast", None, ["demo"]):
            status, _ = self.call(app, "POST", "/api/v1/profile", {"profile": name}, HUMAN)
            self.assertEqual(status, 422)

    def test_a_switch_shows_in_health_and_events_and_moves_the_browser(self):
        app = self.app()
        for _ in range(2):  # the second one changes nothing
            self.call(app, "POST", "/api/v1/profile", {"profile": "demo"}, HUMAN)
        self.assertEqual(self.call(app, "GET", "/api/v1/health")[1]["profile"], "demo")
        kinds = [event["kind"] for event in app.events.list(20)]
        self.assertEqual(kinds.count("profile.changed"), 1)
        self.assertEqual(self.launcher.placed, [(170, 60, 1100, 760)])
        self.call(app, "POST", "/api/v1/apps/open", {"url": "http://example.com"})
        self.assertEqual(self.launcher.windows, [(170, 60, 1100, 760)])

    def test_a_switch_works_without_the_session_adapter(self):
        app = self.app()
        self.launcher.place_browser = lambda window: (_ for _ in ()).throw(OSError("down"))
        status, body = self.call(app, "POST", "/api/v1/profile", {"profile": "demo"}, HUMAN)
        self.assertEqual((status, body["profile"]), (200, "demo"))

    def test_the_view_zooms_only_in_demo(self):
        app = self.app()
        app.showcase.follow(300, 300)
        self.assertEqual(app.showcase.state()["zoom"], 1.0)
        self.assertNotIn("showcase.camera", [event["kind"] for event in app.events.list(20)])
        self.call(app, "POST", "/api/v1/profile", {"profile": "demo"}, HUMAN)
        app.showcase.follow(300, 300)
        self.assertEqual(app.showcase.state()["zoom"], 2.0)
        self.call(app, "POST", "/api/v1/profile", {"profile": "dev"}, HUMAN)
        self.assertEqual(app.showcase.state()["zoom"], 1.0)

    def test_a_recording_uses_the_demo_pace_and_then_the_fast_one_returns(self):
        app = self.app()
        pace = lambda: self.call(app, "GET", "/api/v1/profile")[1]["pace"]["characterMs"]
        self.assertEqual(pace(), 6)
        self.recorder.active = True
        self.assertEqual((pace(), self.input.pace().character_ms, app.profile.name), (110, 110, "dev"))
        self.recorder.active = False
        self.assertEqual(pace(), 6)

    def test_a_person_stops_typing_in_both_profiles(self):
        for profile in PROFILES:
            with self.subTest(profile):
                runner = BlockingRunner()
                app = self.app(profile, runner)
                self.lease.claim_agent("agent-1")
                errors = []

                def type_text():
                    try:
                        self.input.apply("agent-1", [
                            {"type": "text", "text": "first"}, {"type": "text", "text": "second"},
                        ])
                    except ConflictError as error:
                        errors.append(error)

                typing = threading.Thread(target=type_text)
                typing.start()
                self.assertTrue(runner.started.wait(5))
                status, _ = self.call(
                    app, "POST", "/api/v1/control/human/claim", {"sessionId": "viewer-1"}, HUMAN
                )
                typing.join(5)
                self.assertEqual((status, len(errors)), (200, 1))


if __name__ == "__main__":
    unittest.main()
