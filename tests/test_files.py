import hashlib
import http.client
import json
import os
import socketserver
import tempfile
import threading
import time
import unittest
from collections import namedtuple
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

from desktop.control import a11y_service, files
from desktop.control.api import ControlHTTPServer
from desktop.control.files import DesktopFiles, FileError, FileTransfer, safe_name, upload_limit
from tests.test_profiles import AppTestCase

TOKEN = "test-human-control-token"


class AdapterServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


class NameTests(unittest.TestCase):
    def test_names_stay_readable(self):
        for given, wanted in {
            "report.pdf": "report.pdf",
            "Übersicht 你好 🎉.txt": "Übersicht 你好 🎉.txt",
            "U\u0308.txt": "Ü.txt",
            " spaced .txt ": "spaced .txt",
            "a\nb\x07.txt": "a_b_.txt",
            ".bashrc": "_.bashrc",
        }.items():
            self.assertEqual(safe_name(given), wanted)
        long = safe_name("你" * 300 + ".tar")
        self.assertTrue(long.endswith("你.tar"))
        self.assertLessEqual(len(long.encode()), files.MAX_NAME_BYTES)

    def test_a_path_is_not_a_name(self):
        for name in ("../x", "/etc/passwd", "a/b", "..\\x", "..", ".", "", "  ", "a\0b", None):
            with self.assertRaises(FileError):
                safe_name(name)

    def test_limit_comes_from_the_environment(self):
        self.assertEqual(upload_limit({}), 2048 * 1024 * 1024)
        self.assertEqual(upload_limit({"VIRDES_UPLOAD_MAX_MB": "5"}), 5 * 1024 * 1024)
        self.assertEqual(upload_limit({"VIRDES_UPLOAD_MAX_MB": "0"}), 2048 * 1024 * 1024)


class TransferTests(AppTestCase):
    """The whole way: HTTP, control API, adapter socket, files."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name, "home")
        self.downloads = self.home / "Downloads"
        (self.home / "workspace/app").mkdir(parents=True)
        self.downloads.mkdir()
        patcher = patch.object(a11y_service, "_files", DesktopFiles(self.home))
        patcher.start()
        self.addCleanup(patcher.stop)
        adapter = AdapterServer(str(Path(folder.name, "sock")), a11y_service.SessionHandler)
        self.application = self.app()
        self.application.files = FileTransfer(adapter.server_address)
        self.application.upload_limit = 4 * 1024 * 1024
        web = ControlHTTPServer(("127.0.0.1", 0), self.application)
        web.RequestHandlerClass.log_message = lambda *_: None
        self.port = web.server_address[1]
        for server in (adapter, web):
            threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(connection.close)
        connection.request(method, path, body, headers or {})
        return connection.getresponse()

    def upload(self, name, data, **headers):
        response = self.request("POST", "/api/v1/files/upload", data, {
            "X-Human-Control-Token": TOKEN, "X-File-Name": quote(name), **headers,
        })
        return response.status, json.loads(response.read())

    def ask(self, action, **body):
        response = self.request(
            "POST", f"/api/v1/files/{action}", json.dumps(body),
            {"X-Human-Control-Token": TOKEN, "Content-Type": "application/json"},
        )
        return response.status, json.loads(response.read())

    def names(self):
        return sorted(os.listdir(self.downloads))

    def test_a_file_comes_back_unchanged(self):
        data = os.urandom(3 * 1024 * 1024 + 7)
        status, saved = self.upload("Übersicht 你好.bin", data)
        self.assertEqual((status, saved["name"]), (201, "Übersicht 你好.bin"))
        self.assertEqual(saved["path"], str(self.downloads / "Übersicht 你好.bin"))
        self.assertEqual(self.names(), ["Übersicht 你好.bin"])
        status, link = self.ask("link", path="Downloads/Übersicht 你好.bin")
        self.assertEqual(status, 200)
        response = self.request("GET", link["url"])
        self.assertEqual(hashlib.sha256(response.read()).digest(), hashlib.sha256(data).digest())
        disposition = response.getheader("Content-Disposition")
        self.assertIn("attachment;", disposition)
        self.assertIn(f"filename*=UTF-8''{quote('Übersicht 你好.bin')}", disposition)

    def test_an_existing_file_is_kept(self):
        for data in (b"one", b"two", b""):
            self.assertEqual(self.upload("a.tar.gz", data)[0], 201)
        self.assertEqual(self.names(), ["a.tar (1).gz", "a.tar (2).gz", "a.tar.gz"])
        self.assertEqual((self.downloads / "a.tar.gz").read_bytes(), b"one")

    def test_refused_uploads_leave_nothing(self):
        big = b"x" * (self.application.upload_limit + 1)
        self.assertEqual(self.upload("big", big)[1]["error"]["code"], "PAYLOAD_TOO_LARGE")
        self.assertEqual(self.upload("../x", b"1")[0], 422)
        self.assertEqual(self.upload("x", b"1", **{"X-File-Name": "%ff"})[0], 422)
        self.assertEqual(self.upload("x", b"1", **{"X-Human-Control-Token": "no"})[0], 403)
        usage = namedtuple("usage", "free")(files.RESERVE_BYTES + 1)
        with patch.object(files.shutil, "disk_usage", return_value=usage):
            self.assertEqual(self.upload("x", b"12")[0], 507)
        self.assertEqual(self.names(), [])

    def test_an_interrupted_upload_leaves_nothing(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        connection.putrequest("POST", "/api/v1/files/upload")
        for name, value in {
            "X-Human-Control-Token": TOKEN, "X-File-Name": "half", "Content-Length": "2000000",
        }.items():
            connection.putheader(name, value)
        connection.endheaders(b"x" * 1_000_000)
        self.wait_for(lambda: self.names())
        self.assertTrue(self.names()[0].startswith(files.PART_PREFIX))
        connection.close()
        self.wait_for(lambda: not self.names())

    def wait_for(self, condition):
        deadline = time.monotonic() + 5
        while not condition():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)

    def test_leftovers_go_at_the_next_start(self):
        (self.downloads / f"{files.PART_PREFIX}abc").touch()
        (self.downloads / "mine").touch()
        DesktopFiles(self.home).remove_leftovers()
        self.assertEqual(self.names(), ["mine"])

    def test_lists_only_the_shared_folders(self):
        (self.home / "artifacts").mkdir()
        (self.home / "secret").write_text("x")
        (self.home / "workspace/app/a.txt").write_text("abc")
        (self.home / "workspace/app/.hidden").touch()
        (self.home / "workspace/out").symlink_to(self.home)
        os.mkfifo(self.home / "workspace/app/pipe")
        listing = self.ask("list")[1]
        self.assertEqual([entry["path"] for entry in listing["entries"]], ["Downloads", "artifacts", "workspace"])
        self.assertEqual(listing["maxUploadBytes"], self.application.upload_limit)
        entries = self.ask("list", folder="workspace/app")[1]["entries"]
        self.assertEqual([(e["path"], e["sizeBytes"]) for e in entries], [("workspace/app/a.txt", 3)])
        for path in ("workspace/../secret", "secret", "/etc/passwd", "workspace//app", ".", 5):
            self.assertEqual(self.ask("link", path=path)[0], 422, path)
        for path in ("workspace/out/secret", "workspace/none", "workspace/app", "workspace/app/pipe"):
            self.assertEqual(self.ask("link", path=path)[0], 404, path)
        self.assertEqual(self.ask("list", folder="workspace/out")[0], 404)

    def test_only_a_person_gets_in_and_links_end(self):
        for path in ("list", "link"):
            response = self.request("POST", f"/api/v1/files/{path}", "{}", {
                "Authorization": "Bearer test-operator-token",
            })
            self.assertEqual(response.status, 403)
        (self.downloads / "x").touch()
        url = self.ask("link", path="Downloads/x")[1]["url"]
        self.assertEqual(self.request("GET", url).status, 200)
        self.application.files._clock = lambda: time.monotonic() + files.LINK_SECONDS + 1
        self.assertEqual(self.request("GET", url).status, 404)

    def test_the_public_event_does_not_name_the_file(self):
        self.upload("divorce papers.pdf", b"1")
        self.assertNotIn("divorce", json.dumps(self.application.events.list(50)))

    def test_without_the_adapter_the_answer_is_503(self):
        self.application.files.socket_path = str(self.home / "none")
        self.assertEqual(self.upload("x", b"1")[0], 503)
        self.assertEqual(self.ask("list")[0], 503)


if __name__ == "__main__":
    unittest.main()
