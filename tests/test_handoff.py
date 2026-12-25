"""The agent asks a person to take over (ticket #9)."""

import json
import threading
import unittest

from desktop.control.api import ControlApplication
from desktop.control.domain import ConflictError, ControlLease, ValidationError
from desktop.control.handoff import REQUEST_SECONDS, HandoffRequest
from tests.test_control_api import (
    FakeAccessibility,
    FakeBroker,
    FakeCursor,
    FakeInput,
    FakeRecorder,
    FakeScreenshot,
    FakeTerminals,
)
from tests.test_private_takeover import AGENT, HUMAN, Clock


class HandoffRequestTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.lease = ControlLease(clock=self.clock)
        self.request = HandoffRequest(self.lease, clock=self.clock)

    def status(self):
        return self.request.state()["status"]

    def test_taken_and_handed_back_with_a_note(self):
        self.assertEqual(self.status(), "none")
        self.assertEqual(self.request.ask("Please sign in")["status"], "pending")
        self.lease.claim_human("person")
        self.assertEqual(self.status(), "taken")
        self.lease.release("human", "person")
        self.request.released("Signed in as\nthe test user")
        self.assertEqual(self.request.state()["note"], "Signed in as the test user")
        self.assertEqual(self.status(), "handed_back")

    def test_a_closed_page_hands_back_when_its_lease_ends(self):
        self.request.ask("Please sign in")
        self.lease.claim_human("person")
        self.request.taken()
        self.clock.now += 31
        state = self.request.state()
        self.assertEqual(state["status"], "handed_back")
        self.assertNotIn("note", state)

    def test_nobody_answers(self):
        self.request.ask("Please sign in")
        self.clock.now += REQUEST_SECONDS
        self.assertEqual(self.status(), "expired")
        self.lease.claim_human("person")
        self.assertEqual(self.status(), "expired")

    def test_a_long_takeover_does_not_expire(self):
        self.request.ask("Please sign in")
        self.lease.claim_human("person")
        self.request.taken()
        for _ in range(60):
            self.clock.now += 20
            self.lease.heartbeat("human", "person")
        self.assertEqual(self.status(), "taken")

    def test_asking_while_a_person_already_has_control_counts_as_taken(self):
        self.lease.claim_human("person")
        self.assertEqual(self.request.ask("Please also solve the CAPTCHA")["status"], "taken")

    def test_one_request_at_a_time(self):
        first = self.request.ask("Please sign in")
        self.assertEqual(self.request.ask(" Please  sign in ")["id"], first["id"])
        with self.assertRaises(ConflictError):
            self.request.ask("Something else")

    def test_decline_loses_against_a_takeover_and_ignores_an_old_request(self):
        old = self.request.ask("Please sign in")["id"]
        self.assertEqual(self.request.decline(old)["status"], "declined")
        with self.assertRaises(ConflictError):
            self.request.decline(old)
        new = self.request.ask("Please sign in")["id"]
        with self.assertRaises(ConflictError):
            self.request.decline(old)
        self.lease.claim_human("person")
        with self.assertRaises(ConflictError):
            self.request.decline(new)
        self.assertEqual(self.status(), "taken")

    def test_decline_and_takeover_at_once_end_in_one_state(self):
        for _ in range(50):
            lease = ControlLease()
            request = HandoffRequest(lease)
            identifier = request.ask("Please sign in")["id"]
            declined = []

            def decline():
                try:
                    declined.append(request.decline(identifier))
                except ConflictError:
                    pass

            def take():
                lease.claim_human("person")
                request.taken()

            threads = [threading.Thread(target=decline), threading.Thread(target=take)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(request.state()["status"], "declined" if declined else "taken")

    def test_reason_is_short_plain_text(self):
        for reason in (None, 7, "", " \n\t", "x" * 301):
            with self.assertRaises(ValidationError):
                self.request.ask(reason)
        self.assertEqual(self.request.ask("a\x1b[31m\u202eb")["reason"], "a [31m b")


class HandoffApiTests(unittest.TestCase):
    def setUp(self):
        self.app = ControlApplication(
            token="test-operator-token",
            human_token="test-human-control-token",
            lease=ControlLease(),
            input_controller=FakeInput(),
            broker=FakeBroker(),
            screenshotter=FakeScreenshot(),
            accessibility=FakeAccessibility(),
            cursor=FakeCursor(),
            width=1440,
            height=900,
            recorder=FakeRecorder(),
            terminals=FakeTerminals(),
        )

    def call(self, path, body=None, headers=AGENT):
        response = self.app.handle("GET" if body is None else "POST", path, headers, body)
        return response.status, json.loads(response.body)

    def ask(self):
        return self.call("/api/v1/handoff", {"agentId": "agent-1", "reason": "Please sign in"})

    def test_the_whole_handoff(self):
        self.call("/api/v1/control/agent/claim", {"agentId": "agent-1"})
        self.assertEqual(self.ask()[1]["status"], "pending")
        self.assertEqual(self.app.lease.state()["owner"], "none")
        # A viewer that connects later still finds the request.
        self.assertEqual(self.call("/api/v1/handoff", headers=HUMAN)[1]["reason"], "Please sign in")
        person = {"sessionId": "person"}
        self.call("/api/v1/control/human/claim", person, HUMAN)
        self.assertEqual(self.call("/api/v1/handoff")[1]["status"], "taken")
        self.call("/api/v1/control/human/release", {**person, "note": "Done"}, HUMAN)
        state = self.call("/api/v1/handoff")[1]
        self.assertEqual((state["status"], state["note"]), ("handed_back", "Done"))

    def test_the_reason_is_not_public(self):
        self.ask()
        self.assertEqual(self.call("/api/v1/handoff", headers={})[0], 401)
        for path in ("/api/v1/health", "/api/v1/events"):
            self.assertNotIn("Please sign in", json.dumps(self.call(path, headers={})[1]))
        self.assertEqual(self.call("/api/v1/health")[1]["handoff"]["request"], "pending")

    def test_only_a_person_can_decline(self):
        identifier = self.ask()[1]["id"]
        self.assertEqual(self.call("/api/v1/handoff/decline", {"id": identifier})[0], 403)
        status, state = self.call("/api/v1/handoff/decline", {"id": identifier}, HUMAN)
        self.assertEqual((status, state["status"]), (200, "declined"))

    def test_a_bad_note_does_not_release_control(self):
        person = {"sessionId": "person"}
        self.call("/api/v1/control/human/claim", person, HUMAN)
        status, _ = self.call("/api/v1/control/human/release", {**person, "note": "x" * 501}, HUMAN)
        self.assertEqual(status, 422)
        self.assertEqual(self.app.lease.state()["owner"], "human")

    def test_another_agents_lease_is_left_alone(self):
        self.call("/api/v1/control/agent/claim", {"agentId": "agent-2"})
        self.ask()
        self.assertEqual(self.app.lease.state()["ownerId"], "agent-2")


if __name__ == "__main__":
    unittest.main()
