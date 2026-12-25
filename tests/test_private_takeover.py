"""While a person has control, the agent neither sees nor acts (ticket #8)."""

import json
import time
import unittest

from desktop.control.api import ControlApplication
from desktop.control.domain import ControlLease, ObservationPausedError
from tests.test_control_api import (
    FakeAccessibility,
    FakeBroker,
    FakeCursor,
    FakeInput,
    FakeRecorder,
    FakeScreenshot,
    FakeTerminals,
)

AGENT = {"Authorization": "Bearer test-operator-token"}
HUMAN = {"X-Human-Control-Token": "test-human-control-token"}
LOOKS = (
    ("GET", "/api/v1/screenshot", None),
    ("GET", "/api/v1/accessibility", None),
    ("GET", "/api/v1/cursor", None),
    ("GET", "/api/v1/terminals/demo/capture", None),
    ("POST", "/api/v1/ui/observe", {}),
    ("POST", "/api/v1/ui/resolve", {"ref": "s1e1"}),
    ("POST", "/api/v1/screenshot/save", {"path": "/tmp/virdes-takeover-test.png"}),
    ("POST", "/api/v1/recording/start", {}),
)
ACTS = (
    ("POST", "/api/v1/apps/open", {"url": "http://127.0.0.1/"}),
    ("POST", "/api/v1/terminals", {"name": "demo"}),
    ("POST", "/api/v1/terminals/demo/input", {"text": "ls"}),
)


class Accessibility(FakeAccessibility):
    def observe(self, window):
        return {"windows": []}

    def resolve(self, ref):
        return {"ref": ref}


class Clock:
    now = 100.0

    def __call__(self):
        return self.now


class LeaseObservationTests(unittest.TestCase):
    def test_a_takeover_during_the_look_discards_it(self):
        lease = ControlLease()

        def look():
            lease.claim_human("person")
            lease.release("human", "person")
            return b"private"

        with self.assertRaises(ObservationPausedError):
            lease.observe(look)
        self.assertEqual(lease.observe(lambda: b"fine"), b"fine")

    def test_renewing_a_human_claim_is_not_another_takeover(self):
        lease = ControlLease()
        lease.claim_human("person")
        self.assertEqual(lease.claim_human("person")["takeovers"], 1)


class PrivateTakeoverTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.recorder = FakeRecorder()
        self.app = ControlApplication(
            token="test-operator-token",
            human_token="test-human-control-token",
            lease=ControlLease(clock=self.clock),
            input_controller=FakeInput(),
            broker=FakeBroker(),
            screenshotter=FakeScreenshot(),
            accessibility=Accessibility(),
            cursor=FakeCursor(),
            width=1440,
            height=900,
            recorder=self.recorder,
            terminals=FakeTerminals(),
        )

    def call(self, method, path, body, headers=AGENT):
        response = self.app.handle(method, path, headers, body)
        try:
            return response.status, json.loads(response.body)
        except ValueError:
            return response.status, response.body

    def human(self, action):
        status, _ = self.call(
            "POST", f"/api/v1/control/human/{action}", {"sessionId": "person"}, HUMAN
        )
        self.assertEqual(status, 200)

    def wait_until(self, condition):
        deadline = time.monotonic() + 3
        while not condition():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)

    def test_agent_neither_sees_nor_acts_until_release(self):
        self.human("claim")
        for method, path, body in LOOKS:
            status, answer = self.call(method, path, body)
            self.assertEqual((status, answer["error"]["code"]), (409, "OBSERVATION_PAUSED"), path)
            self.assertIn("wait_for_idle", answer["error"]["message"])
        for method, path, body in ACTS:
            status, answer = self.call(method, path, body)
            self.assertEqual((status, answer["error"]["code"]), (409, "CONTROL_CONFLICT"), path)
        for path in ("/api/v1/health", "/api/v1/control", "/api/v1/recording", "/api/v1/terminals"):
            self.assertEqual(self.call("GET", path, None)[0], 200, path)
        self.human("release")
        for method, path, body in LOOKS[:-1]:
            self.assertEqual(self.call(method, path, body)[0], 200, path)

    def test_agent_sees_again_when_the_lease_expires(self):
        self.human("claim")
        self.clock.now += 31
        self.assertEqual(self.call("GET", "/api/v1/screenshot", None)[0], 200)

    def test_a_person_may_still_save_a_screenshot(self):
        self.human("claim")
        self.assertEqual(self.call(*LOOKS[6], HUMAN)[0], 200)

    def test_recording_pauses_for_the_takeover(self):
        self.call("POST", "/api/v1/recording/start", {})
        self.human("claim")
        self.assertTrue(self.call("GET", "/api/v1/recording", None)[1]["paused"])
        self.human("claim")
        self.human("release")
        self.wait_until(lambda: not self.recorder.paused)
        self.human("claim")
        self.assertTrue(self.recorder.paused)
        self.clock.now += 31
        self.wait_until(lambda: not self.recorder.paused)
        self.wait_until(lambda: self.kinds().count("recording.resumed") == 2)
        self.assertEqual(self.kinds().count("recording.paused"), 2)

    def kinds(self):
        return [event["kind"] for event in self.app.events.list(50)]

    def test_a_person_who_records_their_own_work_is_recorded(self):
        self.human("claim")
        self.assertEqual(self.call("POST", "/api/v1/recording/start", {}, HUMAN)[0], 200)
        self.assertTrue(self.recorder.through_takeover)

    def test_a_recording_that_a_person_starts_as_observer_still_pauses(self):
        self.call("POST", "/api/v1/recording/start", {}, HUMAN)
        self.human("claim")
        self.assertTrue(self.recorder.paused)
