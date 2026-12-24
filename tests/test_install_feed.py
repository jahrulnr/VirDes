import json
import socket
import socketserver
import tempfile
import threading
import unittest
from pathlib import Path

from desktop.control import install_feed


class FakeEvents:
    def __init__(self):
        self.emitted = []

    def emit(self, kind, title, detail=None):
        self.emitted.append((kind, title, detail))
        return {"kind": kind}


class StubBroker:
    """Unix socket server that speaks the broker watch protocol."""

    def __init__(self, script):
        self.script = script  # list of lines to write after the hello
        self.connections = []
        self._ready = threading.Event()
        self._tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self._tmp.name) / "installer.sock")
        outer = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                outer.connections.append(self)
                outer._ready.set()
                request = self.rfile.readline()
                if json.loads(request).get("action") != "watch":
                    self.wfile.write(b'{"ok":false,"error":{"code":"X","message":"x"}}\n')
                    return
                self.wfile.write(
                    b'{"ok":true,"data":{"status":"watching"}}\n'
                )
                self.wfile.flush()
                for line in outer.script:
                    self.wfile.write(line.encode() + b"\n")
                    self.wfile.flush()
                # close so the client's readline sees EOF and returns

        self.server = socketserver.ThreadingUnixStreamServer(self.path, Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()


class InstallFeedTests(unittest.TestCase):
    def test_emits_install_events_and_ignores_junk(self):
        broker = StubBroker(
            [
                '{"kind":"heartbeat"}',
                "not json at all",
                "[1,2,3]",
                '{"kind":"install.completed","title":"Installed jq 1.6-2.1",'
                '"detail":{"plan":{"kind":"apt","packages":["jq"]}}}',
                '{"kind":"install.failed","title":"Install failed: go",'
                '"detail":{"tool":"go"}}',
                '{"kind":"something.else","title":"noise"}',
            ]
        )
        self.addCleanup(broker.close)
        events = FakeEvents()
        install_feed.stream(broker.path, events.emit)
        self.assertEqual(
            [(k, t) for k, t, _ in events.emitted],
            [
                ("install.completed", "Installed jq 1.6-2.1"),
                ("install.failed", "Install failed: go"),
            ],
        )
        self.assertEqual(
            events.emitted[0][2], {"plan": {"kind": "apt", "packages": ["jq"]}}
        )

    def test_run_reconnects_after_disconnect(self):
        broker = StubBroker(['{"kind":"heartbeat"}'])
        self.addCleanup(broker.close)
        events = FakeEvents()
        sleeps = []

        def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= 2:
                raise RuntimeError("stop")

        with self.assertRaises(RuntimeError):
            install_feed.run(
                broker.path, events, reconnect_seconds=0.01, sleep=fake_sleep
            )
        self.assertEqual(sleeps, [0.01, 0.01])
        # two watch sessions = two connections
        deadline = threading.Event()
        for _ in range(100):
            if len(broker.connections) >= 2:
                break
            deadline.wait(0.01)
        self.assertGreaterEqual(len(broker.connections), 2)

    def test_run_survives_missing_socket(self):
        sleeps = []

        def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= 2:
                raise RuntimeError("stop")

        with self.assertRaises(RuntimeError):
            install_feed.run(
                "/nonexistent/installer.sock",
                FakeEvents(),
                reconnect_seconds=0.01,
                sleep=fake_sleep,
            )
        self.assertEqual(sleeps, [0.01, 0.01])


if __name__ == "__main__":
    unittest.main()
