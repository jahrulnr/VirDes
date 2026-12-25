import os
import tempfile
import unittest
from pathlib import Path

from desktop.control.evidence import (
    DEFAULT_LIMIT_MB,
    MAX_LISTED,
    TICKET_SECONDS,
    EvidenceStore,
    byte_range,
    limit_bytes,
)


class EvidenceStoreTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.recordings = Path(folder.name) / "recordings"
        self.screenshots = Path(folder.name) / "screenshots"
        self.recordings.mkdir()
        self.screenshots.mkdir()
        self.now = 0.0

    def store(self, max_bytes=0):
        return EvidenceStore(
            self.recordings, self.screenshots, max_bytes=max_bytes, clock=lambda: self.now
        )

    def video(self, second, size=10):
        return self._file(self.recordings / f"virdes-20261225-0000{second:02d}.mp4", second, size)

    def shot(self, name, second, size=10):
        return self._file(self.screenshots / name, second, size)

    @staticmethod
    def _file(path, second, size):
        path.write_bytes(b"x" * size)
        os.utime(path, (second, second))
        return path

    def names(self, store, **arguments):
        return [entry["name"] for entry in store.list(**arguments)["files"]]

    def test_lists_both_kinds_newest_first(self):
        self.video(1)
        self.shot("login.png", 2, size=7)
        self.video(3)
        listing = self.store().list()
        self.assertEqual(
            [entry["name"] for entry in listing["files"]],
            ["virdes-20261225-000003.mp4", "login.png", "virdes-20261225-000001.mp4"],
        )
        self.assertEqual(
            listing["files"][1],
            {
                "name": "login.png",
                "type": "image/png",
                "sizeBytes": 7,
                "createdAt": "1970-01-01T00:00:02+00:00",
                "downloadPath": "/api/v1/screenshots/login.png",
            },
        )
        self.assertEqual((listing["total"], listing["totalBytes"]), (3, 27))

    def test_an_empty_or_missing_folder_is_an_empty_list(self):
        self.recordings.rmdir()
        self.assertEqual(self.store().list()["files"], [])

    def test_raw_captures_links_and_other_files_stay_out(self):
        (self.recordings / ".virdes-20261225-000001.source.mp4").write_bytes(b"raw")
        (self.recordings / "notes.txt").write_bytes(b"x")
        secret = self.recordings.parent / "secret"
        secret.write_bytes(b"x")
        (self.screenshots / "link.png").symlink_to(secret)
        store = self.store(max_bytes=1)
        self.assertEqual(self.names(store), [])
        self.assertIsNone(store.ticket("link.png"))
        self.assertEqual(store.prune(), [])

    def test_a_recording_that_still_renders_is_not_listed(self):
        busy = self.video(1).name
        self.assertEqual(self.names(self.store(), busy=busy), [])

    def test_the_list_is_bounded_and_reports_the_total(self):
        for index in range(MAX_LISTED + 3):
            self.shot(f"s{index}.png", index)
        listing = self.store().list()
        self.assertEqual((len(listing["files"]), listing["total"]), (MAX_LISTED, MAX_LISTED + 3))

    def test_prune_removes_the_oldest_until_it_fits(self):
        for second in (1, 2, 3, 4):
            self.video(second)
        self.shot("old.png", 0)
        store = self.store(max_bytes=30)
        self.assertEqual(store.prune(), ["virdes-20261225-000001.mp4", "virdes-20261225-000002.mp4"])
        self.assertEqual(
            self.names(store),
            ["virdes-20261225-000004.mp4", "virdes-20261225-000003.mp4", "old.png"],
        )

    def test_prune_keeps_the_newest_and_the_busy_recording(self):
        busy = self.video(1).name
        self.video(2)
        self.video(3)
        store = self.store(max_bytes=1)
        self.assertEqual(store.prune(busy=busy), ["virdes-20261225-000002.mp4"])

    def test_no_limit_removes_nothing(self):
        self.video(1, size=5000)
        self.video(2, size=5000)
        self.assertEqual(self.store(max_bytes=0).prune(), [])

    def test_a_ticket_opens_one_file_until_it_expires(self):
        path = self.video(1)
        store = self.store()
        token = store.ticket(path.name)
        self.assertEqual(store.redeem(token), (path, "video/mp4"))
        self.assertIsNone(store.redeem("guess"))
        self.now = TICKET_SECONDS
        self.assertIsNone(store.redeem(token))

    def test_no_ticket_for_unknown_or_unsafe_names(self):
        (self.recordings.parent / "outside.png").write_bytes(b"x")
        store = self.store()
        for name in ("missing.png", "../outside.png", "virdes-1.mp4", "", ".virdes-20261225-000001.source.mp4"):
            self.assertIsNone(store.ticket(name), name)


class LimitTests(unittest.TestCase):
    def test_limit_from_the_environment(self):
        default = DEFAULT_LIMIT_MB * 1024 * 1024
        for raw, expected in (("", default), ("0", 0), ("10", 10 * 1024 * 1024), ("lots", default), ("-1", default)):
            self.assertEqual(limit_bytes({"VIRDES_EVIDENCE_MAX_MB": raw}), expected, raw)


class ByteRangeTests(unittest.TestCase):
    def test_ranges(self):
        for header, expected in (
            (None, None),
            ("bytes=0-", (0, 99)),
            ("bytes=10-19", (10, 19)),
            ("bytes=90-500", (90, 99)),
            ("bytes=-10", (90, 99)),
            ("bytes=-500", (0, 99)),
            ("bytes=0-1,5-6", None),
            ("bytes=9-3", None),
            ("bytes=-", None),
            ("items=0-1", None),
        ):
            self.assertEqual(byte_range(header, 100), expected, header)

    def test_a_range_outside_the_file_is_refused(self):
        for header, size in (("bytes=100-", 100), ("bytes=-0", 100), ("bytes=0-", 0)):
            with self.assertRaises(ValueError, msg=header):
                byte_range(header, size)


if __name__ == "__main__":
    unittest.main()
