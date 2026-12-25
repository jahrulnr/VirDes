import os
import subprocess
import sys
import unittest
from pathlib import Path

from desktop.control.embed import TICKET_SECONDS, EmbedTickets, allowed_origins
from tests.test_profiles import AGENT, HUMAN, AppTestCase

SCRIPT = Path(__file__).parents[1] / "desktop/control/embed.py"


class OriginTests(unittest.TestCase):
    def test_origins_are_written_as_a_browser_reports_them(self):
        self.assertEqual(allowed_origins({}), ())
        self.assertEqual(
            allowed_origins({
                "VIRDES_EMBED_ORIGINS":
                    " HTTPS://App.example.com:443, http://127.0.0.1:5173\nhttp://[::1]:80 "
                    "https://app.example.com",
            }),
            ("https://app.example.com", "http://127.0.0.1:5173", "http://[::1]"),
        )

    def test_anything_but_an_exact_origin_is_refused(self):
        for value in (
            "*", "https://*", "https://*.example.com", "https:", "example.com", "null",
            "https://example.com/", "https://example.com/app", "https://user@example.com",
            "http://a:0", "http://a:70000", "ftp://example.com", "'none'",
            'http://a";add_header', "http://a;", "http://a}", "http://a$uri", "https://-a.com",
        ):
            with self.subTest(value), self.assertRaises(ValueError):
                allowed_origins({"VIRDES_EMBED_ORIGINS": value})
        with self.assertRaises(ValueError):
            allowed_origins({"VIRDES_EMBED_ORIGINS": " ".join(f"http://a{n}" for n in range(21))})

    def test_nginx_opens_only_the_embed_page(self):
        def maps(value):
            return subprocess.run(
                [sys.executable, "-I", str(SCRIPT), "nginx-maps"],
                env={**os.environ, "VIRDES_EMBED_ORIGINS": value}, capture_output=True, text=True,
            )

        self.assertNotIn("/embed", maps("").stdout)
        opened = maps("http://127.0.0.1:5173").stdout
        self.assertIn("default \"'self'\";", opened)
        self.assertIn("\"~^/embed(?:\\?|$)\" \"'self' http://127.0.0.1:5173\";", opened)
        self.assertEqual((maps("*").returncode, maps("*").stdout), (64, ""))


class TicketTests(unittest.TestCase):
    def test_a_ticket_works_once_and_only_for_a_minute(self):
        now = [0.0]
        tickets = EmbedTickets(clock=lambda: now[0])
        first, second = tickets.issue(), tickets.issue()
        self.assertNotEqual(first, second)
        self.assertTrue(tickets.redeem(first))
        self.assertFalse(tickets.redeem(first))
        now[0] = TICKET_SECONDS
        self.assertFalse(tickets.redeem(second))
        for value in (None, "", 5, "x" * 200, "\ud800"):
            self.assertFalse(tickets.redeem(value))

    def test_waiting_tickets_are_limited(self):
        tickets = EmbedTickets()
        issued = [tickets.issue() for _ in range(101)]
        self.assertFalse(tickets.redeem(issued[0]))
        self.assertTrue(tickets.redeem(issued[-1]))


class EmbedAPITests(AppTestCase):
    def test_only_the_person_gets_a_ticket_and_it_signs_in_once(self):
        app = self.app()
        for headers in ({}, AGENT):
            status, _ = self.call(app, "POST", "/api/v1/embed/tickets", {}, headers)
            self.assertEqual(status, 403)
        status, body = self.call(app, "POST", "/api/v1/embed/tickets", {}, HUMAN)
        self.assertEqual((status, body["expiresInSeconds"]), (200, 60))
        self.assertNotIn("test-human-control-token", str(body))
        ticket = {"ticket": body["ticket"]}
        status, session = self.call(app, "POST", "/api/v1/embed/session", ticket, {})
        self.assertEqual((status, session["humanToken"]), (200, "test-human-control-token"))
        status, refused = self.call(app, "POST", "/api/v1/embed/session", ticket, {})
        self.assertEqual((status, refused["error"]["code"]), (403, "TICKET_REFUSED"))

    def test_the_page_can_read_who_may_embed_it(self):
        app = self.app()
        self.assertEqual(
            self.call(app, "GET", "/api/v1/embed", headers={}), (200, {"version": 1, "origins": []})
        )


if __name__ == "__main__":
    unittest.main()
