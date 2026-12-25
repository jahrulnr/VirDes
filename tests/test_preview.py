import os
import re
import socket
import tempfile
import unittest
from pathlib import Path

from desktop.control import preview
from desktop.control.preview import VIRDES_PORTS, Previews, listening, web_ports
from tests.test_profiles import AGENT, HUMAN, AppTestCase

ROOT = Path(__file__).parents[1]
HEADER = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"


def line(address, port, uid=1000, state="0A", inode=7):
    return (f"   0: {address}:{port:04X} 00000000:0000 {state} 00000000:00000000 "
            f"00:00000000 00000000  {uid}        0 {inode} 1 0000000000000000 100 0 0 10 0\n")


class ListeningTests(unittest.TestCase):
    def ports(self, tcp="", tcp6=None):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "tcp").write_text(HEADER + tcp)
            if tcp6 is not None:
                Path(folder, "tcp6").write_text(HEADER + tcp6)
            return {port: app for port, (app, _) in listening(1000, Path(folder)).items()}

    def test_each_kind_of_address(self):
        self.assertEqual(self.ports(
            line("0100007F", 5173) + line("00000000", 3000) + line("0500A8C0", 4000),
            line("00000000000000000000000001000000", 5174)
            + line("00000000000000000000000000000000", 8001)
            + line("0000000000000000FFFF00000100007F", 8002)
            + line("00000000000000000000000001000000", 5173),
        ), {
            5173: "127.0.0.1:5173", 3000: "127.0.0.1:3000", 5174: "[::1]:5174",
            8001: "[::1]:8001", 8002: "127.0.0.1:8002",
        })

    def test_only_listening_ports_of_the_desktop_user(self):
        self.assertEqual(self.ports(
            line("0100007F", 5432, uid=0) + line("0100007F", 5173, uid=1001)
            + line("0100007F", 5174, state="01")
        ), {})

    def test_virdes_itself_is_never_listed(self):
        self.assertEqual(self.ports("".join(line("0100007F", port) for port in VIRDES_PORTS)), {})

    def test_every_port_in_the_configuration_is_reserved(self):
        for name in ("supervisord.conf", "nginx.conf", "chromium-virdes"):
            text = (ROOT / "desktop/config" / name).read_text()
            for port in re.findall(r"(?:127\.0\.0\.1:|listen |-port[= ])(\d+)", text):
                self.assertIn(int(port), VIRDES_PORTS, name)

    def test_the_real_tables_and_the_name_of_the_program(self):
        with socket.create_server(("127.0.0.1", 0)) as server:
            port = server.getsockname()[1]
            self.assertEqual(listening(os.getuid())[port][0], f"127.0.0.1:{port}")
            found = {entry["port"]: entry["program"] for entry in web_ports()["ports"]}
        self.assertEqual(found[port], Path("/proc/self/comm").read_text().strip())


class PreviewTests(AppTestCase):
    def setUp(self):
        self.now = 0.0
        self.running = {5173: ("127.0.0.1:5173", "7")}
        self.application = self.app()
        self.application.previews = Previews(lambda: self.running, clock=lambda: self.now)
        self.launcher.web_ports = lambda: {"ports": [{"port": 5173, "program": "node"}]}

    def open(self, port=5173, headers=HUMAN):
        return self.call(self.application, "POST", "/api/v1/previews/open", {"port": port}, headers)

    def ask(self, path, port, cookie=None):
        headers = {"X-VirDes-Preview-Port": port, **({"Cookie": cookie} if cookie else {})}
        response = self.application.handle("GET", f"/internal/preview/{path}", headers, None)
        return response.status, dict(response.headers)

    def enter(self):
        ticket = self.open()[1]["path"].rsplit("/", 1)[1]
        return self.ask(f"open/{ticket}", "5173")[1]["Set-Cookie"].split(";")[0]

    def test_only_a_person_can_list_and_open(self):
        self.assertEqual(self.call(self.application, "GET", "/api/v1/previews")[0], 403)
        self.assertEqual(self.open(headers=AGENT)[0], 403)
        status, body = self.call(self.application, "GET", "/api/v1/previews", headers=HUMAN)
        self.assertEqual((status, body["ports"][0]["program"]), (200, "node"))

    def test_internal_ports_are_refused(self):
        for port in VIRDES_PORTS:
            self.running[port] = (f"127.0.0.1:{port}", "8")
            status, body = self.open(port)
            self.assertEqual((status, body["error"]["code"]), (403, "PORT_RESERVED"))

    def test_other_ports_need_an_app(self):
        self.assertEqual(self.open(4000)[0], 404)
        for port in (None, "5173", True, 0, 70000, 5173.0):
            self.assertEqual(self.open(port)[0], 422)

    def test_a_ticket_works_once_soon_and_for_its_port(self):
        status, body = self.open()
        self.assertEqual((status, body["host"]), (200, "5173.localhost"))
        path = body["path"].removeprefix("/.virdes-preview/")
        status, headers = self.ask(path, "5173")
        self.assertEqual((status, headers["Location"]), (302, "/"))
        self.assertIn("; HttpOnly; SameSite=Lax", headers["Set-Cookie"])
        self.assertEqual(self.ask(path, "5173")[0], 401)
        path = self.open()[1]["path"].removeprefix("/.virdes-preview/")
        self.assertEqual(self.ask(path, "4000")[0], 401)
        path = self.open()[1]["path"].removeprefix("/.virdes-preview/")
        self.now = preview.TICKET_SECONDS
        self.assertEqual(self.ask(path, "5173")[0], 401)

    def test_a_browser_sees_only_the_port_it_opened(self):
        cookie = self.enter()
        self.assertEqual(self.ask("check", "5173", f'odd={{"a":1}}; {cookie}; b=2'),
                         (204, {"X-VirDes-App": "127.0.0.1:5173"}))
        self.running[4000] = ("127.0.0.1:4000", "9")
        self.assertEqual(self.ask("check", "4000", cookie)[0], 401)
        self.assertEqual(self.ask("check", "05173", cookie)[0], 401)
        self.assertEqual(self.ask("check", "5173")[0], 401)
        self.assertEqual(self.ask("check", "5173", "virdes_preview=guess")[0], 401)
        self.running.clear()
        self.assertEqual(self.ask("check", "5173", cookie), (403, {}))

    def test_without_a_container_there_is_no_preview(self):
        self.application.previews = Previews(None)
        self.assertEqual(self.open()[0], 404)
        self.assertEqual(self.call(self.application, "GET", "/api/v1/previews", headers=HUMAN)[0], 404)
        self.assertEqual(self.ask("check", "5173")[0], 401)


if __name__ == "__main__":
    unittest.main()
