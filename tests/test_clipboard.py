import json
import os
import shutil
import stat
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from desktop.control.clipboard import MAX_CLIPBOARD_BYTES, Clipboard
from tests.test_profiles import AGENT, HUMAN, AppTestCase

# Stands for xclip: a file is the clipboard, and `-quiet` holds it until it is ended.
FAKE_XCLIP = """#!/bin/sh
case " $* " in
  *" -in "*) cat > "$CLIP.new"; mv "$CLIP.new" "$CLIP"
     trap 'rm -f "$CLIP"; exit 0' TERM
     while :; do sleep 0.02; done ;;
  *" TIMESTAMP "*) exit 1 ;;
  *) [ -e "$CLIP" ] && cat "$CLIP" ;;
esac
"""


@unittest.skipUnless(shutil.which("timeout"), "needs coreutils")
class ClipboardTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        tool = Path(folder.name, "xclip")
        tool.write_text(FAKE_XCLIP)
        tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
        self.file = Path(folder.name, "clip")
        environ = {"PATH": f"{folder.name}:{os.environ['PATH']}", "CLIP": str(self.file)}
        patcher = patch.dict(os.environ, environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.clipboard = Clipboard()
        self.addCleanup(self.clipboard.forget)

    def test_text_comes_back_unchanged_and_changes_the_version(self):
        before = self.clipboard.read()
        self.assertIsNone(before["text"])
        text = "ça va 你好 🎉\n\ttwo"
        version = self.clipboard.write(text)["version"]
        self.assertNotEqual(version, before["version"])
        self.assertEqual(
            self.clipboard.read(), {"text": text, "tooLong": False, "version": version}
        )

    def test_forget_removes_only_what_was_written(self):
        self.assertEqual(self.clipboard.forget(), {"cleared": False})
        self.clipboard.write("secret")
        self.assertEqual(self.clipboard.forget(), {"cleared": True})
        self.assertIsNone(self.clipboard.read()["text"])

    def test_long_text_is_refused_both_ways(self):
        with self.assertRaisesRegex(ValueError, "at most"):
            self.clipboard.write("é" * MAX_CLIPBOARD_BYTES)
        self.file.write_text("a" * (MAX_CLIPBOARD_BYTES + 1))
        seen = self.clipboard.read()
        self.assertEqual((seen["text"], seen["tooLong"]), (None, True))

    def test_bad_text_is_refused(self):
        for text in (None, "", 5, "\ud800"):
            with self.assertRaises(ValueError):
                self.clipboard.write(text)


class ClipboardAPITests(AppTestCase):
    def test_only_the_person_in_control_reaches_it(self):
        app = self.app()
        read, write = "/api/v1/clipboard/read", "/api/v1/clipboard/write"
        body = {"sessionId": "me", "text": "x"}
        self.assertEqual(self.call(app, "POST", read, body, HUMAN)[0], 409)
        self.lease.claim_human("me")
        self.assertEqual(self.call(app, "POST", read, body, AGENT)[0], 403)
        self.assertEqual(self.call(app, "POST", write, body, AGENT)[0], 403)
        other = {"sessionId": "you", "text": "x"}
        self.assertEqual(self.call(app, "POST", write, other, HUMAN)[0], 409)
        self.assertEqual(self.call(app, "POST", read, body, HUMAN)[0], 200)
        self.assertEqual(self.launcher.clipboard, "")

    def test_pasted_text_goes_when_control_ends_and_is_never_an_event(self):
        app = self.app()
        for end in (lambda: self.lease.release("human", "me"), self._expire):
            self.lease.claim_human("me")
            body = {"sessionId": "me", "text": "hunter2"}
            self.assertEqual(
                self.call(app, "POST", "/api/v1/clipboard/write", body, HUMAN),
                (200, {"version": "v2"}),
            )
            time.sleep(0.25)
            self.assertEqual(self.launcher.clipboard, "hunter2")
            end()
            deadline = time.monotonic() + 3
            while self.launcher.clipboard and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(self.launcher.clipboard, "")
        self.assertNotIn("hunter2", json.dumps(app.events.list(200), default=str))

    def _expire(self):
        self.lease._expires_at = 0.0


if __name__ == "__main__":
    unittest.main()
