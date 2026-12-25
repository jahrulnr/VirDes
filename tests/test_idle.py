import importlib.util
import signal
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from desktop.control.idle import IdleClock, stop_after_seconds

ROOT = Path(__file__).parents[1]
SPEC = importlib.util.spec_from_file_location(
    "idle_stop", ROOT / "desktop/scripts/idle-stop.py"
)
idle_stop = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(idle_stop)


class StopAfterSecondsTests(unittest.TestCase):
    def test_unset_empty_and_zero_never_stop(self):
        for environ in (
            {},
            {"VIRDES_IDLE_STOP_SECONDS": ""},
            {"VIRDES_IDLE_STOP_SECONDS": "0"},
        ):
            with self.subTest(environ=environ):
                self.assertIsNone(stop_after_seconds(environ))

    def test_whole_numbers(self):
        for raw, expected in (("10", 10), ("900", 900), ("604800", 604800)):
            with self.subTest(raw=raw):
                self.assertEqual(
                    stop_after_seconds({"VIRDES_IDLE_STOP_SECONDS": raw}), expected
                )

    def test_invalid_values_raise(self):
        for raw in ("9", "604801", "-1", "1.5", "abc"):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    stop_after_seconds({"VIRDES_IDLE_STOP_SECONDS": raw})


class IdleClockTests(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        self.busy = False
        self.clock = IdleClock(
            60, lambda: self.busy, clock=lambda: self.now
        )

    def advance(self, seconds):
        self.now += seconds

    def test_counts_idle_seconds(self):
        self.advance(30)
        self.assertEqual(
            self.clock.state(), {"seconds": 30, "stopAfterSeconds": 60}
        )

    def test_touch_resets(self):
        self.advance(30)
        self.clock.touch()
        self.assertEqual(self.clock.state()["seconds"], 0)

    def test_busy_stays_at_zero_and_restarts_after(self):
        self.advance(30)
        self.busy = True
        self.assertEqual(self.clock.state()["seconds"], 0)
        self.advance(50)
        self.assertEqual(self.clock.state()["seconds"], 0)
        self.busy = False
        self.advance(10)
        self.assertEqual(self.clock.state()["seconds"], 10)

    def test_busy_exception_counts_as_busy(self):
        def explode():
            raise RuntimeError("state unreadable")

        clock = IdleClock(60, explode, clock=lambda: self.now)
        self.advance(30)
        self.assertEqual(clock.state()["seconds"], 0)

    def test_never_stop_reports_null_limit(self):
        clock = IdleClock(None, lambda: False, clock=lambda: self.now)
        self.advance(5)
        self.assertEqual(
            clock.state(), {"seconds": 5, "stopAfterSeconds": None}
        )


class IdleStopStepTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.pid_file = Path(self.directory.name) / "supervisord.pid"
        self.pid_file.write_text("4321\n", encoding="utf-8")
        self.signals = []
        self.messages = []

    def step(self, seconds, limit=20):
        return idle_stop.stop_when_idle(
            limit,
            fetch=lambda: seconds,
            pid_file=self.pid_file,
            emit=self.messages.append,
            terminate=lambda pid, sig: self.signals.append((pid, sig)),
        )

    def test_below_the_limit_sends_nothing(self):
        self.assertFalse(self.step(19))
        self.assertEqual(self.signals, [])
        self.assertEqual(self.messages, [])

    def test_at_the_limit_sends_one_sigterm(self):
        self.assertTrue(self.step(20))
        self.assertEqual(self.signals, [(4321, signal.SIGTERM)])
        self.assertEqual(
            self.messages,
            [
                "VirDes: not used for 20 seconds, stopping. "
                "Files are kept; start the container to continue."
            ],
        )

    def test_unreachable_health_sends_nothing(self):
        stopped = idle_stop.stop_when_idle(
            20,
            fetch=lambda: None,
            pid_file=self.pid_file,
            emit=self.messages.append,
            terminate=lambda pid, sig: self.signals.append((pid, sig)),
        )
        self.assertFalse(stopped)
        self.assertEqual(self.signals, [])

    def test_main_returns_zero_when_never_stop(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(idle_stop.main(), 0)


if __name__ == "__main__":
    unittest.main()
