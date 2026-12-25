import unittest

from tests.test_profiles import AGENT, HUMAN, AppTestCase

PATH = "/api/v1/takeover"
CLAIM = "/api/v1/control/human/claim"
ME = {"sessionId": "me"}


class TakeoverModeTests(AppTestCase):
    def switch(self, app, mode, headers=HUMAN):
        return self.call(app, "POST", PATH, {"takeover": mode}, headers)

    def test_button_and_click_let_a_person_preempt_the_agent(self):
        for mode in ("button", "click"):
            app = self.app()
            self.assertEqual(self.switch(app, mode), (200, {"takeover": mode}))
            self.lease.claim_agent("agent")
            self.assertEqual(self.call(app, "POST", CLAIM, ME, HUMAN)[0], 200)
            self.assertEqual(self.lease.state()["ownerId"], "me")

    def test_locked_refuses_people_and_leaves_the_agent_alone(self):
        app = self.app()
        self.switch(app, "locked")
        self.lease.claim_agent("agent")
        status, body = self.call(app, "POST", CLAIM, ME, HUMAN)
        self.assertEqual((status, body["error"]["code"]), (409, "CONTROL_LOCKED"))
        self.assertEqual(self.lease.state()["ownerId"], "agent")
        self.switch(app, "button")
        self.assertEqual(self.call(app, "POST", CLAIM, ME, HUMAN)[0], 200)

    def test_locking_ends_the_control_a_person_has(self):
        app = self.app()
        self.call(app, "POST", CLAIM, ME, HUMAN)
        self.switch(app, "locked")
        self.assertEqual(self.lease.state()["owner"], "none")
        self.assertEqual(
            self.call(app, "POST", "/api/v1/control/human/heartbeat", ME, HUMAN)[0], 409
        )

    def test_only_a_person_switches(self):
        app = self.app()
        self.assertEqual(self.switch(app, "locked", AGENT)[0], 403)
        self.assertEqual(self.switch(app, "never")[0], 422)
        self.assertEqual(self.switch(app, ["locked"])[0], 422)

    def test_the_mode_is_public_and_a_change_is_an_event(self):
        app = self.app()
        for mode in ("click", "click"):
            self.switch(app, mode)
        self.assertEqual(self.call(app, "GET", "/api/v1/health")[1]["takeover"], "click")
        changes = [event for event in app.events.list(50) if event["kind"] == "takeover.changed"]
        self.assertEqual([event["detail"] for event in changes], [{"takeover": "click"}])


if __name__ == "__main__":
    unittest.main()
