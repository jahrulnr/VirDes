import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from desktop.control.api import ControlApplication, ControlHTTPServer
from desktop.control.domain import ControlLease
from desktop.control.evidence import EvidenceStore
from tests.test_control_api import (
    FakeAccessibility,
    FakeBroker,
    FakeCursor,
    FakeDownloadRecorder,
    FakeInput,
    FakeScreenshot,
    FakeTerminals,
)

OLD = "virdes-20261225-080000.mp4"
NEW = "virdes-20261225-090000.mp4"
AGENT = {"Authorization": "Bearer test-operator-token"}
HUMAN = {"X-Human-Control-Token": "test-human-control-token"}


class RenderingRecorder(FakeDownloadRecorder):
    render = None

    def state(self):
        state = super().state()
        render = self.render

        class State:
            active = state.active

            def as_dict(self):
                return {**state.as_dict(), **({"render": render} if render else {})}

        return State()


class EvidenceApiTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.recordings, self.screenshots = root / "recordings", root / "screenshots"
        self.recordings.mkdir()
        self.screenshots.mkdir()
        self.recorder = RenderingRecorder(self.recordings)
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
            recorder=self.recorder,
            terminals=FakeTerminals(),
            evidence=EvidenceStore(self.recordings, self.screenshots, max_bytes=100),
        )
        server = ControlHTTPServer(("127.0.0.1", 0), self.app)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_port}"

    def save(self, name, data, age=0):
        path = self.recordings / name
        path.write_bytes(data)
        os.utime(path, (1_800_000_000 - age,) * 2)

    def call(self, path, headers=AGENT, body=None):
        request = urllib.request.Request(
            self.base + path,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Content-Type": "application/json", **headers},
        )
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.headers, error.read()

    def test_listing_is_newest_first_and_reports_a_failed_render(self):
        self.save(OLD, b"old", age=60)
        self.save(NEW, b"newer")
        self.recorder.render = {"status": "failed", "error": "encoder stopped", "path": "/x"}
        status, _, body = self.call("/api/v1/evidence")
        listing = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual([item["name"] for item in listing["files"]], [NEW, OLD])
        self.assertEqual(listing["files"][0]["downloadPath"], f"/api/v1/recordings/{NEW}")
        self.assertEqual(listing["render"], {"status": "failed", "error": "encoder stopped"})

    def test_listing_hides_the_file_that_is_still_rendering(self):
        self.save(NEW, b"half")
        self.recorder.render = {"status": "rendering", "path": f"/x/{NEW}"}
        listing = json.loads(self.call("/api/v1/evidence", HUMAN)[2])
        self.assertEqual(listing["files"], [])
        self.assertEqual(listing["render"], {"status": "rendering"})

    def test_listing_and_link_need_a_token(self):
        self.save(NEW, b"video")
        self.assertEqual(self.call("/api/v1/evidence", {})[0], 401)
        self.assertEqual(self.call("/api/v1/evidence/link", {}, {"name": NEW})[0], 401)

    def test_link_opens_one_file_without_a_token(self):
        self.save(NEW, b"0123456789")
        status, _, body = self.call("/api/v1/evidence/link", HUMAN, {"name": NEW})
        self.assertEqual(status, 200)
        url = json.loads(body)["url"]
        status, headers, body = self.call(url, {"Range": "bytes=2-4"})
        self.assertEqual((status, body), (206, b"234"))
        self.assertEqual(headers["Content-Type"], "video/mp4")

    def test_link_refuses_unknown_and_unsafe_names(self):
        (self.recordings.parent / "secret.png").write_bytes(b"x")
        for name in (NEW, "../secret.png", "", None, 7, ".virdes-20261225-090000.source.mp4"):
            self.assertEqual(self.call("/api/v1/evidence/link", HUMAN, {"name": name})[0], 404)
        self.assertEqual(self.call("/api/v1/evidence/files/guess", {})[0], 404)

    def test_ranges_of_a_recording(self):
        self.save(NEW, b"0123456789")
        path = f"/api/v1/recordings/{NEW}"
        for wanted, status, body, content_range in (
            ("bytes=0-0", 206, b"0", "bytes 0-0/10"),
            ("bytes=7-", 206, b"789", "bytes 7-9/10"),
            ("bytes=-3", 206, b"789", "bytes 7-9/10"),
            ("bytes=10-", 416, b"", "bytes */10"),
        ):
            answer = self.call(path, {**AGENT, "Range": wanted})
            self.assertEqual((answer[0], answer[2]), (status, body), wanted)
            self.assertEqual(answer[1]["Content-Range"], content_range)
        status, headers, body = self.call(path)
        self.assertEqual((status, body, headers["Accept-Ranges"]), (200, b"0123456789", "bytes"))

    def test_a_save_removes_the_oldest_files_over_the_limit(self):
        self.save(OLD, b"x" * 90, age=60)
        self.save(NEW, b"x" * 90)
        with patch("desktop.control.api.SCREENSHOT_DIR", self.screenshots):
            status, _, body = self.call("/api/v1/screenshot/save", body={"path": "step.png"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["downloadPath"], "/api/v1/screenshots/step.png")
        self.assertFalse((self.recordings / OLD).exists())
        self.assertTrue((self.recordings / NEW).exists())
        kinds = [event["kind"] for event in json.loads(self.call("/api/v1/events")[2])["events"]]
        self.assertIn("evidence.pruned", kinds)
        self.assertIn("screenshot.saved", kinds)

    def test_a_screenshot_name_that_cannot_be_downloaded_is_refused(self):
        with patch("desktop.control.api.SCREENSHOT_DIR", self.screenshots):
            status, _, body = self.call("/api/v1/screenshot/save", body={"path": "my shot.png"})
        self.assertEqual(status, 422)
        self.assertIn(b"letters, digits", body)
