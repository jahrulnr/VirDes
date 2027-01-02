import io
import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

from desktop.control import camera_plan
from desktop.control.camera_plan import (
    CELL,
    Action,
    CameraMove,
    Plan,
    Rect,
    Window,
)
from desktop.control.recording import (
    KEEP_SOURCES,
    RecordingConflictError,
    RecordingError,
    RecordingNotFoundError,
    ScreenRecorder,
    VIDEO_COLORS,
    _RenderJob,
    render_timeout_seconds,
)


def _completed(command, stdout=b"", returncode=0):
    return subprocess.CompletedProcess(command, returncode, stdout=stdout)


class ScreenRecorderTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.output_dir = Path(self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    def recording_process(self):
        process = MagicMock()
        process.poll.return_value = None
        process.returncode = 0
        return process

    def changes_process(self):
        process = MagicMock()
        # Three seconds of an unchanged 800x600 screen.
        process.stdout = io.BytesIO(bytes((800 // CELL) * (600 // CELL) * 30))
        process.wait.return_value = 0
        process.returncode = 0
        return process

    def popen_for(self, capture):
        def side_effect(command, **kwargs):
            if "x11grab" in command:
                return capture
            return self.changes_process()
        return side_effect

    def run_for(self, duration="3.000000"):
        def side_effect(command, **kwargs):
            if command[0] == "ffprobe":
                return _completed(command, stdout=f"{duration}\n".encode())
            if command[0] == "ffmpeg":
                Path(command[-1]).write_bytes(b"rendered-video" * 16)
                return _completed(command)
            return _completed(command, returncode=1)
        return side_effect

    def start_recording(self, recorder):
        process = self.recording_process()
        with (
            patch(
                "desktop.control.recording.subprocess.Popen",
                side_effect=self.popen_for(process),
            ),
            patch("desktop.control.recording.subprocess.run", side_effect=self.run_for()),
            patch("desktop.control.recording.time.strftime", return_value="test"),
        ):
            return recorder.start(), process

    def test_start_captures_a_hidden_raw_source_at_thirty_fps(self):
        recorder = ScreenRecorder(width=800, height=600)
        recorder.output_dir = self.output_dir
        process = self.recording_process()

        with (
            patch(
                "desktop.control.recording.subprocess.Popen",
                side_effect=self.popen_for(process),
            ) as popen,
            patch("desktop.control.recording.subprocess.run", side_effect=self.run_for()),
            patch("desktop.control.recording.time.strftime", return_value="test"),
        ):
            state = recorder.start()

        command = popen.call_args_list[0].args[0]
        self.assertIn("-framerate", command)
        self.assertEqual(command[command.index("-framerate") + 1], "30")
        self.assertEqual(command[command.index("-crf") + 1], "18")
        self.assertTrue(command[-1].endswith("/.virdes-test.source.mp4"))
        self.assertTrue(state.outputPath.endswith("/virdes-test.mp4"))

    def test_a_pause_stops_the_capture_process_and_resume_continues_it(self):
        recorder = ScreenRecorder(width=800, height=600)
        recorder.output_dir = self.output_dir
        self.assertFalse(recorder.pause())
        _, process = self.start_recording(recorder)
        self.assertTrue(recorder.pause())
        self.assertFalse(recorder.pause())
        self.assertTrue(recorder.state().as_dict()["paused"])
        self.assertTrue(recorder.resume())
        self.assertFalse(recorder.resume())
        self.assertNotIn("paused", recorder.state().as_dict())
        self.assertEqual([action["kind"] for action in recorder._actions], ["takeover"])
        self.assertEqual(
            [call.args[0] for call in process.send_signal.call_args_list],
            [signal.SIGSTOP, signal.SIGCONT],
        )

    def test_a_take_saved_during_a_pause_ends_before_the_pause(self):
        recorder = ScreenRecorder(width=800, height=600)
        recorder.output_dir = self.output_dir
        _, process = self.start_recording(recorder)
        raw_path = recorder._raw_path
        raw_path.write_bytes(b"raw" * 16)
        recorder.pause()
        recorder._ffmpeg_started = recorder._paused_at - 2.0
        with (
            patch(
                "desktop.control.recording.subprocess.run", side_effect=self.run_for("30.0")
            ) as run,
            patch(
                "desktop.control.recording.subprocess.Popen",
                side_effect=self.popen_for(process),
            ),
        ):
            recorder.stop(save=True)
        cut = next(c.args[0] for c in run.call_args_list if "copy" in c.args[0])
        self.assertEqual(cut[cut.index("-t") + 1], "1.800")
        self.assertEqual(
            [call.args[0] for call in process.send_signal.call_args_list],
            [signal.SIGSTOP, signal.SIGINT, signal.SIGCONT],
        )

    def test_a_take_that_cannot_be_cut_at_the_pause_is_removed(self):
        recorder = ScreenRecorder(width=800, height=600)
        recorder.output_dir = self.output_dir
        self.start_recording(recorder)
        raw_path = recorder._raw_path
        raw_path.write_bytes(b"raw" * 16)
        recorder.pause()
        recorder._ffmpeg_started = recorder._paused_at
        with patch("desktop.control.recording.subprocess.run", side_effect=self.run_for()):
            with self.assertRaisesRegex(RecordingError, "nothing was saved"):
                recorder.stop(save=True)
        self.assertFalse(raw_path.exists())

    def test_log_action_is_a_noop_without_a_capture(self):
        recorder = ScreenRecorder(width=800, height=600)
        recorder.output_dir = self.output_dir
        recorder.log_action("click", 1.0, 1.1, 10, 20)
        self.assertEqual(recorder._actions, [])

    def test_stop_writes_a_timeline_and_renders_the_planned_camera(self):
        recorder = ScreenRecorder(width=800, height=600)
        recorder.output_dir = self.output_dir
        state, process = self.start_recording(recorder)
        raw_path = recorder._raw_path
        raw_path.write_bytes(b"raw-x11-capture" * 16)
        recorder.log_action("click", time.monotonic(), time.monotonic(), 100, 200)
        # A real take is never shorter than the first look at the active window.
        deadline = time.monotonic() + 10
        while not recorder._windows and time.monotonic() < deadline:
            time.sleep(0.01)

        with (
            patch("desktop.control.recording.subprocess.run", side_effect=self.run_for()),
            patch(
                "desktop.control.recording.subprocess.Popen",
                side_effect=lambda command, **kwargs: self.changes_process(),
            ),
            patch("desktop.control.recording.plan_camera", side_effect=camera_plan.plan) as plan_mock,
        ):
            result = recorder.stop(save=True)

        self.assertEqual(result["status"], "saved")
        self.assertEqual(result["path"], state.outputPath)
        self.assertIn("videoDurationMs", result)
        self.assertIn("skippedMs", result)
        # The raw source is kept for render_again, with rendered: true.
        self.assertTrue(raw_path.exists())
        timeline_path = recorder._timeline_path or raw_path.with_name(
            raw_path.name[: -len(".source.mp4")] + ".timeline.json"
        )
        document = json.loads(timeline_path.read_text())
        self.assertEqual(document["version"], 1)
        self.assertEqual(document["width"], 800)
        self.assertEqual(document["height"], 600)
        self.assertTrue(document["rendered"])
        self.assertEqual(len(document["actions"]), 1)
        action = document["actions"][0]
        self.assertEqual(set(action), {"kind", "start", "end", "x", "y"})
        self.assertEqual(action["kind"], "click")
        self.assertEqual((action["x"], action["y"]), (100, 200))
        self.assertGreaterEqual(action["start"], 0.0)
        self.assertEqual(document["windows"][0]["at"], 0.0)
        self.assertFalse(plan_mock.call_args.kwargs["keep_pauses"])
        # The first render and a later one must plan from the same times.
        planned = plan_mock.call_args.args[0][0]
        self.assertEqual((planned.start, planned.end), (action["start"], action["end"]))
        self.assertLess(planned.end, 3.0)

    def test_times_count_from_the_first_captured_frame(self):
        recorder = ScreenRecorder(width=800, height=600)
        recorder._ffmpeg_started, recorder._sigint_at = 100.0, 110.5
        take = MagicMock(
            actions=[{"kind": "click", "start": 103.0, "end": 103.1, "x": 1, "y": 2},
                     {"kind": "type", "start": 100.1, "end": 101.0, "x": None, "y": None}],
            windows=[{"at": 100.2, "x": 0}, {"at": 105.5, "x": 5}],
        )

        actions, windows = recorder._take_log(take, 10.0)

        self.assertEqual([(a["start"], a["end"]) for a in actions], [(2.5, 2.6), (0.0, 0.5)])
        self.assertEqual([w["at"] for w in windows], [0.0, 5.0])

    def test_stop_does_not_wait_for_a_slow_window_query(self):
        recorder = ScreenRecorder(width=800, height=600)
        recorder.output_dir = self.output_dir
        release = threading.Event()
        with patch.object(recorder, "_active_window", side_effect=lambda: release.wait(5) and None):
            self.start_recording(recorder)
            started = time.monotonic()
            recorder.stop(save=False)
            self.assertLess(time.monotonic() - started, 1.0)
            release.set()

    def test_keep_pauses_reaches_the_planner(self):
        recorder = ScreenRecorder(width=800, height=600)
        recorder.output_dir = self.output_dir
        self.start_recording(recorder)
        recorder._raw_path.write_bytes(b"raw" * 16)

        with (
            patch("desktop.control.recording.subprocess.run", side_effect=self.run_for()),
            patch(
                "desktop.control.recording.subprocess.Popen",
                side_effect=lambda command, **kwargs: self.changes_process(),
            ),
            patch("desktop.control.recording.plan_camera", side_effect=camera_plan.plan) as plan_mock,
        ):
            recorder.stop(save=True, keep_pauses=True)

        self.assertTrue(plan_mock.call_args.kwargs["keep_pauses"])

    def test_timeline_never_stores_typed_text_or_key_names(self):
        recorder = ScreenRecorder(width=800, height=600)
        recorder.output_dir = self.output_dir
        self.start_recording(recorder)
        recorder._raw_path.write_bytes(b"raw" * 16)
        # Even if a caller passed content-looking kinds, only the five
        # contract fields may reach the timeline.
        recorder.log_action("type", 1.0, 2.0)
        recorder.log_action("key", 2.0, 2.1)

        with (
            patch("desktop.control.recording.subprocess.run", side_effect=self.run_for()),
            patch("desktop.control.recording.plan_camera", side_effect=camera_plan.plan),
        ):
            recorder.stop(save=True)

        raw = recorder._render.rawPath
        timeline = Path(raw).with_name(
            Path(raw).name[: -len(".source.mp4")] + ".timeline.json"
        )
        text = timeline.read_text()
        self.assertNotIn("text", text)
        self.assertNotIn("keys", text)
        for entry in json.loads(text)["actions"]:
            self.assertLessEqual(set(entry), {"kind", "start", "end", "x", "y"})

    def test_planner_failure_still_produces_a_saved_video(self):
        recorder = ScreenRecorder(width=800, height=600)
        recorder.output_dir = self.output_dir
        self.start_recording(recorder)
        raw_path = recorder._raw_path
        raw_path.write_bytes(b"raw" * 16)

        buffer = io.StringIO()
        with (
            patch("desktop.control.recording.subprocess.run", side_effect=self.run_for()),
            patch(
                "desktop.control.recording.plan_camera",
                side_effect=RuntimeError("planner exploded"),
            ),
            redirect_stdout(buffer),
        ):
            result = recorder.stop(save=True)

        self.assertEqual(result["status"], "saved")
        self.assertIn("recording: camera plan failed:", buffer.getvalue())
        self.assertTrue(Path(result["path"]).exists())
        self.assertTrue(raw_path.exists())

    def test_screen_compare_failure_still_produces_a_saved_video(self):
        recorder = ScreenRecorder(width=800, height=600)
        recorder.output_dir = self.output_dir
        self.start_recording(recorder)
        recorder._raw_path.write_bytes(b"raw" * 16)

        buffer = io.StringIO()
        with (
            patch("desktop.control.recording.subprocess.run", side_effect=self.run_for()),
            patch(
                "desktop.control.recording.ScreenRecorder._screen_changes",
                side_effect=OSError("ffmpeg missing"),
            ),
            redirect_stdout(buffer),
        ):
            result = recorder.stop(save=True)

        self.assertEqual(result["status"], "saved")
        self.assertIn("recording: camera plan failed:", buffer.getvalue())

    def test_render_again_reuses_a_kept_source(self):
        recorder = ScreenRecorder(width=800, height=600)
        recorder.output_dir = self.output_dir
        state, _ = self.start_recording(recorder)
        recorder._raw_path.write_bytes(b"raw" * 16)
        with (
            patch("desktop.control.recording.subprocess.run", side_effect=self.run_for()),
            patch("desktop.control.recording.plan_camera", side_effect=camera_plan.plan),
        ):
            recorder.stop(save=True)

        with (
            patch("desktop.control.recording.subprocess.run", side_effect=self.run_for()),
            patch("desktop.control.recording.plan_camera", side_effect=camera_plan.plan),
        ):
            again = recorder.render_again()

        self.assertEqual(again["status"], "saved")
        self.assertEqual(again["path"], state.outputPath)

    def test_render_again_by_name_and_not_found(self):
        recorder = ScreenRecorder(width=800, height=600)
        recorder.output_dir = self.output_dir
        with self.assertRaises(RecordingNotFoundError) as ctx:
            recorder.render_again()
        self.assertIn("no longer kept", str(ctx.exception))
        with self.assertRaises(RecordingNotFoundError):
            recorder.render_again("virdes-19990101-000000.mp4")

        # A failed take (rendered: false) can still be rendered again.
        raw = self.output_dir / ".virdes-20200101-000000.source.mp4"
        raw.write_bytes(b"raw" * 16)
        timeline = self.output_dir / ".virdes-20200101-000000.timeline.json"
        timeline.write_text(json.dumps({
            "version": 1, "width": 800, "height": 600,
            "durationSeconds": 3.0, "rendered": False,
            "actions": [], "windows": [{"at": 0.0, "x": 0, "y": 0, "width": 800, "height": 600}],
        }))
        with (
            patch("desktop.control.recording.subprocess.run", side_effect=self.run_for()),
            patch("desktop.control.recording.plan_camera", side_effect=camera_plan.plan),
        ):
            result = recorder.render_again("virdes-20200101-000000.mp4")
        self.assertEqual(result["status"], "saved")
        self.assertTrue((self.output_dir / "virdes-20200101-000000.mp4").exists())

    def test_render_again_conflicts_with_capture_and_render(self):
        recorder = ScreenRecorder(width=800, height=600)
        recorder.output_dir = self.output_dir
        self.start_recording(recorder)
        with self.assertRaises(RecordingConflictError) as ctx:
            recorder.render_again()
        self.assertIn("already active", str(ctx.exception))

        gate = threading.Event()

        def slow_run(command, **kwargs):
            if command[0] == "ffmpeg" and "-i" in command:
                gate.wait(5)
            return self.run_for()(command, **kwargs)

        recorder._raw_path.write_bytes(b"raw" * 16)
        with (
            patch("desktop.control.recording.subprocess.run", side_effect=slow_run),
            patch("desktop.control.recording.plan_camera", side_effect=camera_plan.plan),
            patch("desktop.control.recording.RENDER_SYNC_GRACE_SECONDS", 0.05),
        ):
            result = recorder.stop(save=True)
        self.assertEqual(result["status"], "rendering")
        with self.assertRaises(RecordingConflictError) as ctx:
            recorder.render_again()
        self.assertIn("render is still in progress", str(ctx.exception))
        gate.set()
        recorder._render_thread.join(10)

    def test_discard_removes_the_raw_capture_and_writes_no_timeline(self):
        recorder = ScreenRecorder(width=800, height=600)
        recorder.output_dir = self.output_dir
        self.start_recording(recorder)
        raw_path = recorder._raw_path
        raw_path.write_bytes(b"raw" * 16)

        with patch("desktop.control.recording.subprocess.run", side_effect=self.run_for()):
            result = recorder.stop(save=False)

        self.assertEqual(result, {"status": "discarded"})
        self.assertFalse(raw_path.exists())
        self.assertEqual(list(self.output_dir.glob("*.timeline.json")), [])

    def test_start_while_active_raises_conflict(self):
        recorder = ScreenRecorder(width=800, height=600)
        recorder.output_dir = self.output_dir
        self.start_recording(recorder)
        with self.assertRaises(RecordingConflictError):
            recorder.start()

    def test_recorder_rejects_dimensions_that_yuv420p_cannot_encode(self):
        for width, height in ((799, 600), (800, 599), (0, 600)):
            with self.subTest(width=width, height=height):
                with self.assertRaisesRegex(ValueError, "positive even integers"):
                    ScreenRecorder(width=width, height=height)

    def test_stop_without_an_active_recording_does_not_spawn_a_dummy_process(self):
        recorder = ScreenRecorder(width=800, height=600)
        recorder.output_dir = self.output_dir

        with patch("desktop.control.recording.subprocess.Popen") as popen:
            with self.assertRaises(RecordingConflictError):
                recorder.stop(save=True)

        popen.assert_not_called()

    def test_render_timeout_scales_with_long_recordings(self):
        self.assertEqual(render_timeout_seconds(60), 900)
        self.assertEqual(render_timeout_seconds(3600), 14460)

    def test_filter_graph_skips_pauses_and_applies_the_camera(self):
        recorder = ScreenRecorder(width=800, height=600)
        frame = Rect(0.0, 0.0, 800.0, 600.0)
        zoomed = Rect(100.0, 50.0, 600.0, 450.0)
        plan = Plan(
            opening=frame,
            moves=[CameraMove(1.0, 2.0, zoomed)],
            skips=[(3.0, 5.0)],
        )
        graph = recorder._filter_graph(plan, recorder.width, recorder.height)
        self.assertIn("fps=30", graph)
        self.assertIn("select='not(between(n,90,149))'", graph)
        self.assertIn("setpts=N/30/TB", graph)
        self.assertIn("perspective=", graph)

        no_skips = Plan(opening=frame, moves=[CameraMove(1.0, 2.0, zoomed)], skips=[])
        graph = recorder._filter_graph(no_skips, recorder.width, recorder.height)
        self.assertNotIn("select", graph)
        self.assertIn("perspective=", graph)

        full_frame = Plan(opening=frame, moves=[], skips=[])
        self.assertEqual(recorder._filter_graph(full_frame, recorder.width, recorder.height), f"fps=30,{VIDEO_COLORS}")

        # A zoomed opening with no moves still needs the static crop.
        cropped = Plan(opening=zoomed, moves=[], skips=[])
        self.assertIn("perspective=", recorder._filter_graph(cropped, recorder.width, recorder.height))

        self.assertEqual(recorder._filter_graph(None, recorder.width, recorder.height), f"fps=30,{VIDEO_COLORS}")

    def test_visible_rect_applies_frame_extents_and_clips(self):
        recorder = ScreenRecorder(width=800, height=600)
        commands = {
            "xdotool": _completed(
                ["xdotool"],
                stdout=b"WINDOW=4660\nX=100\nY=50\nWIDTH=800\nHEIGHT=600\n",
            ),
            "xprop": _completed(
                ["xprop"],
                stdout=b"_NET_FRAME_EXTENTS(CARDINAL) = 10, 20, 30, 40, 0, 0\n",
            ),
        }

        def run(command, **kwargs):
            return commands[command[0]]

        with patch.object(recorder, "_run_desktop_command", side_effect=run):
            rect = recorder._visible_rect(recorder._active_window())

        self.assertEqual(rect, (90, 20, 710, 580))

    def test_visible_rect_without_extents_uses_client_geometry(self):
        recorder = ScreenRecorder(width=800, height=600)

        def run(command, **kwargs):
            if command[0] == "xdotool":
                return _completed(command, stdout=b"WINDOW=7\nX=10\nY=20\nWIDTH=300\nHEIGHT=200\n")
            return _completed(command, returncode=1)

        with patch.object(recorder, "_run_desktop_command", side_effect=run):
            rect = recorder._visible_rect(recorder._active_window())

        self.assertEqual(rect, (10, 20, 300, 200))

    def test_visible_rect_failures_mean_the_full_frame(self):
        recorder = ScreenRecorder(width=800, height=600)

        with patch.object(
            recorder, "_run_desktop_command", return_value=None
        ):
            self.assertEqual(
                recorder._visible_rect(recorder._active_window()), (0, 0, 800, 600)
            )

        # A window entirely off screen has zero visible area: full frame.
        def run(command, **kwargs):
            if command[0] == "xdotool":
                return _completed(
                    command,
                    stdout=b"WINDOW=9\nX=-5000\nY=-5000\nWIDTH=800\nHEIGHT=600\n",
                )
            return _completed(command, returncode=1)

        with patch.object(recorder, "_run_desktop_command", side_effect=run):
            rect = recorder._visible_rect(recorder._active_window())
        self.assertEqual(rect, (0, 0, 800, 600))

    def test_window_sampler_appends_only_changes(self):
        recorder = ScreenRecorder(width=800, height=600)
        recorder.output_dir = self.output_dir
        states = iter([
            (11, 10, 10, 100, 100),
            (11, 10, 10, 100, 100),
            (22, 10, 10, 100, 100),
            (22, 20, 20, 100, 100),
        ])

        def active():
            try:
                return next(states)
            except StopIteration:
                return (22, 20, 20, 100, 100)

        process = self.recording_process()
        with (
            patch(
                "desktop.control.recording.subprocess.Popen",
                side_effect=self.popen_for(process),
            ),
            patch("desktop.control.recording.subprocess.run", side_effect=self.run_for()),
            patch("desktop.control.recording.ScreenRecorder._active_window", side_effect=active),
            patch("desktop.control.recording.WINDOW_SAMPLE_SECONDS", 0.01),
            patch("desktop.control.recording.time.strftime", return_value="test"),
        ):
            recorder.start()
            time.sleep(0.08)
            recorder._raw_path.write_bytes(b"raw" * 16)
            with patch("desktop.control.recording.subprocess.run", side_effect=self.run_for()):
                recorder.stop(save=True)

        raw_path = Path(recorder._render.rawPath)
        timeline = json.loads(
            raw_path.with_name(raw_path.name[: -len(".source.mp4")] + ".timeline.json").read_text()
        )
        self.assertEqual(len(timeline["windows"]), 2)
        self.assertEqual(timeline["windows"][0]["at"], 0.0)
        self.assertEqual(
            [(w["x"], w["y"], w["width"], w["height"]) for w in timeline["windows"]],
            [(10, 10, 100, 100), (20, 20, 100, 100)],
        )

    def test_screen_changes_reads_one_cell_set_per_sample(self):
        recorder = ScreenRecorder(width=54 * CELL, height=40 * CELL)
        columns, rows = 54, 40
        frame_bytes = columns * rows
        first = bytearray(frame_bytes)
        first[5] = 200
        first[7] = 100
        payload = bytes(first) + bytes(frame_bytes)

        process = MagicMock()
        process.stdout = io.BytesIO(payload)
        process.wait.return_value = 0
        process.returncode = 0
        with patch(
            "desktop.control.recording.subprocess.Popen", return_value=process
        ) as popen:
            changes = recorder._screen_changes(Path("/tmp/raw.mp4"), 1.0, recorder.width, recorder.height)

        self.assertEqual(changes, [{5, 7}, set()])
        command = popen.call_args.args[0]
        self.assertIn("tblend=all_mode=difference", command[command.index("-vf") + 1])

    def test_a_failed_comparison_is_not_a_still_screen(self):
        recorder = ScreenRecorder(width=800, height=600)
        process = MagicMock()
        process.stdout = io.BytesIO(b"")
        process.returncode = 1
        with patch("desktop.control.recording.subprocess.Popen", return_value=process):
            with self.assertRaises(RecordingError):
                recorder._screen_changes(Path("/tmp/raw.mp4"), 1.0, recorder.width, recorder.height)

    def test_prune_keeps_unrendered_and_recent_sources(self):
        recorder = ScreenRecorder(width=800, height=600)
        recorder.output_dir = self.output_dir
        now = time.time()

        def make_take(stamp, rendered, age_seconds):
            raw = self.output_dir / f".virdes-{stamp}.source.mp4"
            raw.write_bytes(b"raw" * 4)
            timeline = self.output_dir / f".virdes-{stamp}.timeline.json"
            timeline.write_text(json.dumps({
                "version": 1, "width": 800, "height": 600,
                "durationSeconds": 1.0, "rendered": rendered,
                "actions": [], "windows": [],
            }))
            old = now - age_seconds
            os.utime(raw, (old, old))
            os.utime(timeline, (old, old))
            return raw, timeline

        old_rendered, old_timeline = make_take("20200101-000000", True, 25 * 3600)
        failed_raw, _ = make_take("20200102-000000", False, 25 * 3600)
        orphan_raw = self.output_dir / ".virdes-20200103-000000.source.mp4"
        orphan_raw.write_bytes(b"raw" * 4)
        output_mp4 = self.output_dir / "virdes-20200104-000000.mp4"
        output_mp4.write_bytes(b"out" * 4)
        kept = [make_take(f"2020011{i}-000000", True, i * 60) for i in range(4)]

        recorder._prune_sources()

        self.assertFalse(old_rendered.exists())
        self.assertFalse(old_timeline.exists())
        # Failed takes and raws without timelines are never pruned.
        self.assertTrue(failed_raw.exists())
        self.assertTrue(orphan_raw.exists())
        self.assertTrue(output_mp4.exists())
        # Only the newest KEEP_SOURCES rendered takes survive.
        surviving = [raw for raw, _ in kept if raw.exists()]
        self.assertEqual(len(surviving), KEEP_SOURCES)
        self.assertTrue(all(raw == kept[index][0] for index, raw in enumerate(surviving)))

    def test_recovery_info_reports_raw_path_and_download_path(self):
        recorder = ScreenRecorder(width=800, height=600)
        recorder.output_dir = self.output_dir
        raw_path = self.output_dir / ".virdes-20260908-123456.source.mp4"
        raw_path.write_bytes(b"raw-capture" * 16)
        recorder._raw_path = raw_path
        recorder._process = MagicMock()
        recorder._process.poll.return_value = None

        info = recorder.recovery_info()
        self.assertTrue(info["exists"])
        self.assertTrue(info["recordingActive"])
        self.assertEqual(info["rawPath"], str(raw_path))
        self.assertEqual(
            info["downloadPath"],
            "/api/v1/recordings/.virdes-20260908-123456.source.mp4",
        )

        recorder._process.poll.return_value = 0
        self.assertFalse(recorder.recovery_info()["recordingActive"])
        raw_path.unlink()
        empty = recorder.recovery_info()
        self.assertFalse(empty["exists"])
        self.assertIsNone(empty["downloadPath"])

    def test_long_render_returns_rendering_then_saves_in_background(self):
        """A render longer than the sync grace must not block stop()."""
        recorder = ScreenRecorder(width=800, height=600)
        recorder.output_dir = self.output_dir
        gate = threading.Event()
        finished = []

        def render(command, **kwargs):
            if command[0] == "ffprobe":
                return _completed(command, stdout=b"3.000000\n")
            if command[0] == "ffmpeg":
                gate.wait(5)
                Path(command[-1]).write_bytes(b"rendered-video" * 16)
                return _completed(command)
            return _completed(command, returncode=1)

        recorder.on_render_finished = finished.append
        with (
            patch(
                "desktop.control.recording.subprocess.Popen",
                side_effect=self.popen_for(self.recording_process()),
            ),
            patch("desktop.control.recording.subprocess.run", side_effect=render),
            patch("desktop.control.recording.plan_camera", side_effect=camera_plan.plan),
            patch("desktop.control.recording.time.strftime", return_value="test"),
            patch("desktop.control.recording.RENDER_SYNC_GRACE_SECONDS", 0.05),
        ):
            recorder.start()
            recorder._raw_path.write_bytes(b"raw-x11-capture" * 16)
            result = recorder.stop(save=True)

            self.assertEqual(result["status"], "rendering")
            self.assertEqual(recorder.state().render["status"], "rendering")
            # A repeated save polls the same render instead of conflicting.
            self.assertEqual(recorder.stop(save=True)["status"], "rendering")
            with self.assertRaises(RecordingConflictError):
                recorder.start()
            with self.assertRaises(RecordingConflictError):
                recorder.stop(save=False)

            gate.set()
            recorder._render_thread.join(10)

        state = recorder.state()
        self.assertEqual(state.render["status"], "saved")
        self.assertGreater(state.render["sizeBytes"], 0)
        self.assertEqual(len(finished), 1)
        self.assertEqual(finished[0]["status"], "saved")
        self.assertTrue(Path(state.render["path"]).exists())

    def test_background_render_failure_keeps_raw_for_recovery(self):
        """A failed background render exposes state + retains the raw file."""
        recorder = ScreenRecorder(width=800, height=600)
        recorder.output_dir = self.output_dir
        gate = threading.Event()
        finished = []

        def render(command, **kwargs):
            if command[0] == "ffprobe":
                return _completed(command, stdout=b"3.000000\n")
            if command[0] == "ffmpeg":
                gate.wait(5)
                raise subprocess.CalledProcessError(1, command)
            return _completed(command, returncode=1)

        recorder.on_render_finished = finished.append
        with (
            patch(
                "desktop.control.recording.subprocess.Popen",
                side_effect=self.popen_for(self.recording_process()),
            ),
            patch("desktop.control.recording.subprocess.run", side_effect=render),
            patch("desktop.control.recording.plan_camera", side_effect=camera_plan.plan),
            patch("desktop.control.recording.time.strftime", return_value="test"),
            patch("desktop.control.recording.RENDER_SYNC_GRACE_SECONDS", 0.05),
        ):
            recorder.start()
            raw_path = recorder._raw_path
            raw_path.write_bytes(b"raw-x11-capture" * 16)
            result = recorder.stop(save=True)
            self.assertEqual(result["status"], "rendering")

            gate.set()
            recorder._render_thread.join(10)

            state = recorder.state()
            self.assertEqual(state.render["status"], "failed")
            self.assertIn("render failed", state.render["error"])
            self.assertEqual(len(finished), 1)
            info = recorder.recovery_info()
            self.assertTrue(info["exists"])
            self.assertEqual(info["rawPath"], str(raw_path))
            self.assertFalse(info["recordingActive"])
            self.assertTrue(raw_path.exists())
            self.assertFalse(Path(state.render["path"]).exists())


@unittest.skipUnless(
    shutil.which("ffmpeg") and shutil.which("ffprobe"),
    "ffmpeg and ffprobe are required on PATH",
)
class RealFfmpegRenderTests(unittest.TestCase):
    """Render a real clip whose camera path carries 120 moves."""

    def _difference(self, raw_path, output_path, number, view):
        """Mean difference between a rendered hold and the same crop of the source."""
        at = f"{number * 0.2 + 0.16:.3f}"  # the one frame between two moves
        crop = f"crop={view.width:.0f}:{view.height:.0f}:{view.x:.0f}:{view.y:.0f}"

        def picture(path, filters):
            return subprocess.run(
                ["ffmpeg", "-v", "error", "-ss", at, "-i", str(path), "-frames:v", "1",
                 "-vf", f"{filters}scale=40:30:flags=area,format=gray", "-f", "rawvideo", "-"],
                capture_output=True, check=True, timeout=60,
            ).stdout

        rendered, source = picture(output_path, ""), picture(raw_path, crop + ",")
        return sum(abs(a - b) for a, b in zip(rendered, source, strict=True)) / len(source)

    def test_contact_sheet_shows_the_whole_recording(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            recorder = ScreenRecorder(width=320, height=200)
            recorder.output_dir = Path(temp_dir)
            with self.assertRaises(RecordingNotFoundError):
                recorder.contact_sheet()
            # The newest one is six seconds of black, then six seconds of white.
            for stamp, clip in (
                ("20260101-000000", "color=red:s=320x200:d=1"),
                ("20260102-000000", "color=black:s=320x200:d=6[a];color=white:s=320x200:d=6[b];[a][b]concat"),
            ):
                subprocess.run(
                    ["ffmpeg", "-v", "error", "-y", "-filter_complex", clip,
                     "-pix_fmt", "yuv420p", str(Path(temp_dir) / f"virdes-{stamp}.mp4")],
                    check=True, timeout=60,
                )
            sheet = Path(temp_dir) / "sheet.jpg"
            sheet.write_bytes(recorder.contact_sheet())

            size = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "stream=width,height",
                 "-of", "csv=p=0", str(sheet)],
                capture_output=True, text=True, check=True, timeout=60,
            ).stdout.strip()
            self.assertEqual(size, "1452,606")  # two rows of three 480x300 frames
            pixels = subprocess.run(
                ["ffmpeg", "-v", "error", "-i", str(sheet), "-vf", "scale=3:2:flags=area,format=gray",
                 "-f", "rawvideo", "-"],
                capture_output=True, check=True, timeout=60,
            ).stdout
            self.assertLess(max(pixels[:3]), 60)
            self.assertGreater(min(pixels[3:]), 200)

    @staticmethod
    def _colors(path):
        return subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "stream=color_range,color_space,color_transfer,color_primaries",
             "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, check=True, timeout=60,
        ).stdout.strip()

    def test_the_capture_keeps_the_colors_of_the_screen(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            recorder = ScreenRecorder(width=320, height=240)
            command = recorder._capture_command(Path(temp_dir, "take.mp4"))
            # The same command, with a red picture in place of the screen.
            source = command.index("x11grab")
            command[source:command.index("-an")] = [
                "lavfi", "-i", "color=c=0xCA3C3C:size=320x240:rate=30:duration=0.2,format=bgr0",
            ]
            subprocess.run(command, check=True, timeout=60)
            self.assertEqual(self._colors(command[-1]), "tv,bt709,bt709,bt709")
            pixel = subprocess.run(
                ["ffmpeg", "-v", "error", "-i", command[-1], "-frames:v", "1", "-vf",
                 "scale=1:1:in_color_matrix=bt709,format=rgb24", "-f", "rawvideo", "-"],
                capture_output=True, check=True, timeout=60,
            ).stdout
            for value, wanted in zip(pixel, (0xCA, 0x3C, 0x3C), strict=True):
                self.assertLessEqual(abs(value - wanted), 3)

    def test_long_move_path_renders_with_real_ffmpeg(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            directory = Path(temp_dir)
            raw_path = directory / ".virdes-ff.source.mp4"
            output_path = directory / "virdes-ff.mp4"
            subprocess.run(
                [
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi",
                    "-i", "testsrc=size=320x240:rate=30:duration=24",
                    "-c:v", "libx264", "-preset", "ultrafast",
                    "-pix_fmt", "yuv420p",
                    str(raw_path),
                ],
                check=True, timeout=120,
            )
            frame = Rect(0.0, 0.0, 320.0, 240.0)
            near = Rect(150.0, 60.0, 160.0, 120.0)
            moves = [
                CameraMove(index * 0.2, index * 0.2 + 0.15, frame if index % 2 else near)
                for index in range(120)
            ]
            plan = Plan(opening=frame, moves=moves, skips=[])
            recorder = ScreenRecorder(width=320, height=240)
            recorder.output_dir = directory

            job = _RenderJob(
                raw_path=raw_path,
                output_path=output_path,
                timeline_path=None,
                actions=[],
                windows=[{"at": 0.0, "x": 0, "y": 0, "width": 320, "height": 240}],
                duration_seconds=24.0,
                duration_ms=24000,
                keep_pauses=False,
                width=320,
                height=240,
            )
            recorder._render_video(job, plan)

            self.assertTrue(output_path.exists())
            probe = subprocess.run(
                [
                    "ffprobe", "-v", "error",
                    "-show_entries", "format=duration",
                    "-of", "csv=p=0", str(output_path),
                ],
                capture_output=True, text=True, check=True, timeout=60,
            )
            duration = float(probe.stdout.strip())
            self.assertAlmostEqual(duration, 24.0, delta=0.2)
            self.assertEqual(self._colors(output_path), "tv,bt709,bt709,bt709")
            # Odd moves return to the full frame; even ones hold the close view.
            for number in (0, 19, 20, 21, 99, 118):
                view = moves[number].view
                self.assertLess(self._difference(raw_path, output_path, number, view), 6)


if __name__ == "__main__":
    unittest.main()
