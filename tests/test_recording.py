import os
import re
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from desktop.control.recording import (
    ZOOM_MAX_EXPRESSION_POINTS,
    CameraKeyframe,
    RecordingConflictError,
    RecordingError,
    ScreenRecorder,
    camera_crop,
    render_timeout_seconds,
    smooth_camera_keyframes,
)


def _rendered_channel(
    points: list[tuple[int, float, int, int]], column: int, frame: int
) -> float:
    """Piecewise-linear value the generated ramp expressions evaluate to."""
    value = points[0][column]
    for left, right in zip(points, points[1:]):
        if frame < right[0]:
            span = right[0] - left[0]
            if span <= 0:
                return float(right[column])
            progress = (frame - left[0]) / span
            return left[column] + (right[column] - left[column]) * progress
        value = right[column]
    return float(value)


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

    def test_camera_motion_eases_across_multiple_video_frames(self):
        frames = smooth_camera_keyframes(
            [
                CameraKeyframe(0.0, 80, 60),
                CameraKeyframe(1.0, 140, 90),
            ],
            duration_seconds=2.0,
        )

        motion = [frame for frame in frames if frame.elapsed_seconds > 1.0]
        self.assertGreaterEqual(len(motion), 4)
        self.assertLess(motion[0].crop_x, 140)
        self.assertLess(motion[0].crop_y, 90)
        self.assertEqual((motion[-1].crop_x, motion[-1].crop_y), (140, 90))
        self.assertEqual(
            [frame.crop_x for frame in motion],
            sorted(frame.crop_x for frame in motion),
        )
        self.assertEqual(
            [frame.crop_y for frame in motion],
            sorted(frame.crop_y for frame in motion),
        )

    def test_camera_motion_retargets_from_its_interpolated_position(self):
        frames = smooth_camera_keyframes(
            [
                CameraKeyframe(0.0, 80, 60),
                CameraKeyframe(1.0, 200, 120),
                CameraKeyframe(1.08, 20, 20),
            ],
            duration_seconds=2.0,
        )

        positions = [(frame.crop_x, frame.crop_y) for frame in frames]
        self.assertNotIn((200, 120), positions)
        self.assertEqual(positions[-1], (20, 20))
        self.assertTrue(all(20 <= x <= 200 and 20 <= y <= 120 for x, y in positions))
        self.assertTrue(
            all(abs(right[0] - left[0]) < 120 for left, right in zip(positions, positions[1:]))
        )

    def test_camera_motion_interpolates_active_zoom_and_returns_to_idle(self):
        frames = smooth_camera_keyframes(
            [
                CameraKeyframe(0.0, 0, 0, 1.0),
                CameraKeyframe(0.2, 40, 30, 1.5),
                CameraKeyframe(1.2, 40, 30, 1.0),
            ],
            duration_seconds=2.0,
        )

        zooms = [frame.zoom for frame in frames]
        self.assertEqual(zooms[0], 1.0)
        self.assertGreater(max(zooms), 1.0)
        self.assertEqual(frames[-1].zoom, 1.0)

    def test_camera_motion_settles_on_a_real_frame_before_a_nearby_recording_end(self):
        frames = smooth_camera_keyframes(
            [
                CameraKeyframe(0.0, 80, 60),
                CameraKeyframe(1.0, 140, 90),
            ],
            duration_seconds=1.25,
        )

        self.assertTrue(
            all(
                abs(frame.elapsed_seconds * 30 - round(frame.elapsed_seconds * 30))
                < 1e-9
                for frame in frames
            )
        )
        self.assertEqual(frames[-1], CameraKeyframe(37 / 30, 140, 90))

    def test_camera_transition_duration_is_rounded_to_the_nearest_video_frame(self):
        event_time = 1.02
        frames = smooth_camera_keyframes(
            [
                CameraKeyframe(0.0, 80, 60),
                CameraKeyframe(event_time, 140, 90),
            ],
            duration_seconds=2.0,
        )

        self.assertEqual(frames[-1], CameraKeyframe(38 / 30, 140, 90))
        self.assertLessEqual(abs((frames[-1].elapsed_seconds - event_time) - 0.24), 1 / 60)

    def test_zoom_reaches_target_once_under_paced_pointer_events(self):
        """A paced path must not stretch the zoom-in past ~0.24 s.

        MCP moves arrive as ~36 ms step keyframes that all carry the same
        zoom target. The ramp used to restart on every one of them, so the
        recorded zoom only settled a full transition after the last step —
        roughly a second late. Live, the CSS zoom transition completes
        0.24 s after the first activity while the pointer still glides.
        """
        keyframes = [CameraKeyframe(0.0, 0, 0, 1.0)]
        for step in range(18):
            keyframes.append(
                CameraKeyframe(1.02 + step * 0.036, 550 - step * 20, 375 - step * 12, 2.0)
            )
        keyframes.append(CameraKeyframe(2.632, 0, 0, 1.0))

        motion = smooth_camera_keyframes(keyframes, duration_seconds=4.0)
        zoom_by_frame = {
            round(frame.elapsed_seconds * 30): frame.zoom for frame in motion
        }

        # Zoom-in: eased ramp ends ~7 frames after the first step (1.02 s).
        for frame_index in range(39, 78):
            self.assertGreaterEqual(zoom_by_frame.get(frame_index, 2.0), 1.99)
        # Zoom-out: eased ramp ends ~7 frames after the idle event (2.632 s).
        for frame_index in range(88, 100):
            self.assertLessEqual(zoom_by_frame.get(frame_index, 1.0), 1.01)

    def test_zoom_ramp_eases_out_like_the_live_css_transition(self):
        frames = smooth_camera_keyframes(
            [
                CameraKeyframe(0.0, 0, 0, 1.0),
                CameraKeyframe(1.0, 80, 60, 2.0),
            ],
            duration_seconds=2.0,
        )

        midpoint = next(
            frame.zoom
            for frame in frames
            if frame.elapsed_seconds >= 1.0 + 0.12
        )
        self.assertGreater(midpoint, 1.7)

    def test_hold_between_transitions_does_not_drift(self):
        """A settled camera must hold until the next event's transition.

        Deduplicated quiet spans used to be bridged by the linear ramp
        expressions, smearing the next transition backwards over the gap.
        """
        recorder = ScreenRecorder(width=800, height=600)
        motion = smooth_camera_keyframes(
            [
                CameraKeyframe(0.0, 0, 0, 1.0),
                CameraKeyframe(0.5, 300, 200, 2.0),
                CameraKeyframe(3.0, 0, 0, 1.0),
            ],
            duration_seconds=4.0,
        )
        points = recorder._timeline_points(motion, 4.0)

        self.assertAlmostEqual(_rendered_channel(points, 1, 75), 2.0, delta=0.02)
        self.assertAlmostEqual(_rendered_channel(points, 2, 75), 300.0, delta=1.5)
        self.assertLessEqual(_rendered_channel(points, 1, 98), 1.01)

    def test_paced_pointer_path_renders_at_live_speed_end_to_end(self):
        """Timeline points reproduce the paced take's real camera timing."""
        recorder = ScreenRecorder(width=800, height=600)
        keyframes = [CameraKeyframe(0.0, 0, 0, 1.0)]
        for step in range(18):
            keyframes.append(
                CameraKeyframe(1.02 + step * 0.036, 550 - step * 20, 375 - step * 12, 2.0)
            )
        keyframes.append(CameraKeyframe(2.632, 0, 0, 1.0))

        motion = smooth_camera_keyframes(keyframes, duration_seconds=4.0)
        points = recorder._timeline_points(motion, 4.0)

        for frame_index in range(39, 79):
            self.assertGreaterEqual(
                _rendered_channel(points, 1, frame_index), 1.99
            )
        for frame_index in range(88, 100):
            self.assertLessEqual(_rendered_channel(points, 1, frame_index), 1.01)

    def test_render_timeout_scales_with_long_recordings(self):
        self.assertEqual(render_timeout_seconds(60), 900)
        self.assertEqual(render_timeout_seconds(3600), 14460)

    def test_camera_crop_matches_the_pointer_anchored_web_transform(self):
        self.assertEqual(
            camera_crop(1440, 900, 1.25, {"x": 900, "y": 420}),
            (1152, 720, 180, 84),
        )
        self.assertEqual(
            camera_crop(1440, 900, 1.25, {"x": 1439, "y": 899}),
            (1152, 720, 288, 180),
        )

    def test_start_captures_a_hidden_raw_source_at_thirty_fps(self):
        recorder = ScreenRecorder(width=800, height=600)
        recorder.output_dir = self.output_dir
        process = self.recording_process()

        with (
            patch("desktop.control.recording.subprocess.Popen", return_value=process) as popen,
            patch("desktop.control.recording.time.strftime", return_value="test"),
        ):
            state = recorder.start()

        command = popen.call_args.args[0]
        self.assertIn("-framerate", command)
        self.assertEqual(command[command.index("-framerate") + 1], "30")
        self.assertTrue(command[-1].endswith("/.relay-test.source.mp4"))
        self.assertTrue(state.outputPath.endswith("/relay-test.mp4"))

    def test_save_renders_the_camera_timeline_and_never_returns_raw_capture(self):
        recorder = ScreenRecorder(width=800, height=600)
        recorder.output_dir = self.output_dir
        process = self.recording_process()
        commands = []

        def render(command, **kwargs):
            commands.append(command)
            Path(command[-1]).write_bytes(b"rendered-showcase" * 16)
            return subprocess.CompletedProcess(command, 0)

        with (
            patch("desktop.control.recording.subprocess.Popen", return_value=process),
            patch("desktop.control.recording.subprocess.run", side_effect=render),
            patch("desktop.control.recording.time.strftime", return_value="test"),
            patch("desktop.control.recording.time.monotonic", side_effect=[100.0, 100.0, 100.5, 101.0]),
        ):
            state = recorder.start()
            raw_path = recorder._raw_path
            self.assertIsNotNone(raw_path)
            raw_path.write_bytes(b"raw-x11-capture" * 16)
            recorder.track_camera({
                "zoom": 1.25,
                "pivot": {"x": 400, "y": 300},
                "display": {"width": 800, "height": 600},
            })
            recorder.track_camera({
                "zoom": 1.25,
                "pivot": {"x": 700, "y": 450},
                "display": {"width": 800, "height": 600},
            })
            result = recorder.stop(save=True)

        self.assertEqual(result["status"], "saved")
        self.assertEqual(result["path"], state.outputPath)
        self.assertFalse(raw_path.exists())
        self.assertTrue(Path(state.outputPath).exists())
        render_commands = [command for command in commands if "-vf" in command]
        self.assertEqual(len(render_commands), 1)
        filter_graph = render_commands[0][render_commands[0].index("-vf") + 1]
        self.assertIn("zoompan=", filter_graph)
        self.assertIn("s=800x600", filter_graph)
        self.assertIn("fps=30", filter_graph)
        self.assertIn("trim=start=0.000000", filter_graph)
        self.assertNotIn("sendcmd", filter_graph)
        self.assertNotIn("crop@relay_camera", filter_graph)
        self.assertEqual(commands[-1][commands[-1].index("-f") + 1], "concat")

    def test_render_failure_keeps_raw_source_but_does_not_publish_it(self):
        recorder = ScreenRecorder(width=800, height=600)
        recorder.output_dir = self.output_dir
        process = self.recording_process()

        with (
            patch("desktop.control.recording.subprocess.Popen", return_value=process),
            patch(
                "desktop.control.recording.subprocess.run",
                side_effect=subprocess.CalledProcessError(1, ["ffmpeg"]),
            ),
            patch("desktop.control.recording.time.strftime", return_value="test"),
        ):
            state = recorder.start()
            raw_path = recorder._raw_path
            raw_path.write_bytes(b"raw-x11-capture" * 16)
            with self.assertRaises(RecordingError):
                recorder.stop(save=True)

        self.assertTrue(raw_path.exists())
        self.assertFalse(Path(state.outputPath).exists())

    def test_discard_removes_the_raw_capture_and_allows_another_recording(self):
        recorder = ScreenRecorder(width=800, height=600)
        recorder.output_dir = self.output_dir
        first_process = self.recording_process()
        second_process = self.recording_process()

        with (
            patch(
                "desktop.control.recording.subprocess.Popen",
                side_effect=[first_process, second_process],
            ),
            patch("desktop.control.recording.time.strftime", return_value="test"),
        ):
            recorder.start()
            raw_path = recorder._raw_path
            raw_path.write_bytes(b"raw-x11-capture" * 16)
            result = recorder.stop(save=False)
            restarted = recorder.start()

        self.assertEqual(result, {"status": "discarded"})
        self.assertFalse(raw_path.exists())
        self.assertTrue(restarted.active)

    def test_start_while_active_raises_conflict(self):
        recorder = ScreenRecorder(width=800, height=600)
        recorder.output_dir = self.output_dir
        process = self.recording_process()
        with (
            patch("desktop.control.recording.subprocess.Popen", return_value=process),
            patch("desktop.control.recording.time.strftime", return_value="test"),
        ):
            recorder.start()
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

    def test_long_recording_render_keeps_expression_within_evaluator_budget(self):
        """A multi-minute, pointer-heavy take renders in bounded passes."""
        recorder = ScreenRecorder(width=800, height=600)
        recorder.output_dir = self.output_dir
        keyframes = [
            CameraKeyframe(index * 2.0, 60 + (index % 5) * 60, 40 + (index % 3) * 40)
            for index in range(120)
        ]
        raw_path = self.output_dir / ".relay-long.source.mp4"
        output_path = self.output_dir / "relay-long.mp4"
        raw_path.write_bytes(b"raw-capture" * 16)

        commands = []

        def fake_run(command, **kwargs):
            commands.append(command)
            if command[0] == "ffprobe":
                return subprocess.CompletedProcess(command, 0, stdout="0.000000\n8.333333\n")
            Path(command[-1]).write_bytes(b"rendered" * 16)
            return subprocess.CompletedProcess(command, 0)

        with patch("desktop.control.recording.subprocess.run", side_effect=fake_run):
            recorder._render_showcase(
                raw_path,
                output_path,
                keyframes,
                duration_seconds=240.0,
            )

        render_commands = [
            command
            for command in commands
            if command[0] == "ffmpeg" and "-vf" in command
        ]
        self.assertTrue(output_path.exists())
        self.assertGreater(len(render_commands), 1)
        for command in render_commands:
            filter_graph = command[command.index("-vf") + 1]
            self.assertIn("zoompan=", filter_graph)
            self.assertIn("trim=start=", filter_graph)
            zoom_expression = re.search(r"z='([^']*)'", filter_graph)
            self.assertIsNotNone(zoom_expression)
            self.assertLessEqual(
                zoom_expression.group(1).count("if(lt(on,"),
                ZOOM_MAX_EXPRESSION_POINTS,
            )
        self.assertTrue(
            any(
                "-f" in command and "concat" in command
                for command in commands
                if command[0] == "ffmpeg"
            )
        )
        self.assertTrue(
            all(
                not path.exists()
                for path in self.output_dir.glob(".relay-long.chunk*.mp4")
            )
        )
        self.assertFalse((self.output_dir / ".relay-long.chunks.txt").exists())

    def test_render_splits_into_segments_when_budget_is_lowered(self):
        recorder = ScreenRecorder(width=800, height=600)
        recorder.output_dir = self.output_dir
        raw_path = self.output_dir / ".relay-seg.source.mp4"
        output_path = self.output_dir / "relay-seg.mp4"
        raw_path.write_bytes(b"raw-capture" * 16)

        # Simulate a timeline that still exceeds the budget after decimation
        # (defensive path): the renderer must split into bounded segments.
        oversized = [
            (index * 240, 2.0, 60 + (index % 5) * 60, 40 + (index % 3) * 40)
            for index in range(13)
        ]
        commands = []

        def fake_run(command, **kwargs):
            commands.append(command)
            if command[0] == "ffprobe":
                return subprocess.CompletedProcess(
                    command,
                    0,
                    stdout="0.000000\n8.333333\n16.666667\n24.000000\n32.000000\n40.000000\n",
                )
            Path(command[-1]).write_bytes(b"rendered" * 16)
            return subprocess.CompletedProcess(command, 0)

        with (
            patch(
                "desktop.control.recording.ScreenRecorder._timeline_points",
                return_value=oversized,
            ),
            patch("desktop.control.recording.ZOOM_MAX_EXPRESSION_POINTS", 4),
            patch("desktop.control.recording.subprocess.run", side_effect=fake_run),
        ):
            recorder._render_showcase(
                raw_path,
                output_path,
                [CameraKeyframe(0.0, 60, 40)],
                duration_seconds=100.0,
            )

        chunk_commands = [
            command
            for command in commands
            if command[0] == "ffmpeg"
            and "-vf" in command
            and "zoompan=" in command[command.index("-vf") + 1]
        ]
        self.assertGreaterEqual(len(chunk_commands), 2)
        chunk_seeks = []
        for command in chunk_commands:
            filter_graph = command[command.index("-vf") + 1]
            zoom_expression = re.search(r"z='([^']*)'", filter_graph)
            self.assertIsNotNone(zoom_expression)
            self.assertLessEqual(
                zoom_expression.group(1).count("if(lt(on,"),
                4,
            )
            chunk_seeks.append(float(command[command.index("-ss") + 1]))
        self.assertGreater(max(chunk_seeks), 0.0)
        self.assertTrue(output_path.exists())

    def test_render_failure_cleans_partial_segments_and_keeps_raw(self):
        recorder = ScreenRecorder(width=800, height=600)
        recorder.output_dir = self.output_dir
        keyframes = [CameraKeyframe(0.0, 80, 60), CameraKeyframe(1.0, 140, 90)]
        raw_path = self.output_dir / ".relay-fail.source.mp4"
        output_path = self.output_dir / "relay-fail.mp4"
        raw_path.write_bytes(b"raw-capture" * 16)

        def failing_run(command, **kwargs):
            if command[0] == "ffprobe":
                return subprocess.CompletedProcess(command, 0, stdout="")
            raise subprocess.CalledProcessError(1, command)

        with (
            patch("desktop.control.recording.subprocess.run", side_effect=failing_run),
            self.assertRaisesRegex(
                RecordingError, "raw capture retained for recovery"
            ),
        ):
            recorder._render_showcase(
                raw_path,
                output_path,
                keyframes,
                duration_seconds=2.0,
            )

        self.assertTrue(raw_path.exists())
        self.assertFalse(output_path.exists())
        self.assertEqual(list(self.output_dir.glob(".relay-fail.chunk*.mp4")), [])
        self.assertFalse((self.output_dir / ".relay-fail.chunks.txt").exists())

    def test_timeline_points_start_at_frame_zero_without_stretching_motion(self):
        """Over-budget timelines simplify by error, not by a slowing stride."""
        recorder = ScreenRecorder(width=800, height=600)
        keyframes = [
            CameraKeyframe(index * 0.1, 60 + (index % 7) * 40, 40 + (index % 5) * 30)
            for index in range(500)
        ]
        motion = smooth_camera_keyframes(keyframes, duration_seconds=50.0)
        points = recorder._timeline_points(motion, 50.0)
        self.assertGreater(len(motion), 1000)
        self.assertEqual(points[0][0], 0)
        frames = [point[0] for point in points]
        self.assertTrue(all(b > a for a, b in zip(frames, frames[1:])))
        # Every sampled value is reproduced within tolerance at its own
        # frame: a transition still completes in ~0.24 s of samples instead
        # of being smeared across a decimation stride.
        for frame in motion:
            frame_index = round(frame.elapsed_seconds * 30)
            self.assertAlmostEqual(
                _rendered_channel(points, 1, frame_index), frame.zoom, delta=0.02
            )
            self.assertAlmostEqual(
                _rendered_channel(points, 2, frame_index), frame.crop_x, delta=1.5
            )
            self.assertAlmostEqual(
                _rendered_channel(points, 3, frame_index), frame.crop_y, delta=1.5
            )

    def test_recovery_info_reports_raw_path_and_download_path(self):
        recorder = ScreenRecorder(width=800, height=600)
        recorder.output_dir = self.output_dir
        raw_path = self.output_dir / ".relay-20260908-123456.source.mp4"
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
            "/api/v1/recordings/.relay-20260908-123456.source.mp4",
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
        process = self.recording_process()
        gate = threading.Event()
        finished = []

        def render(command, **kwargs):
            if command[0] == "ffprobe":
                return subprocess.CompletedProcess(command, 0, stdout="0.000000\n")
            gate.wait(5)
            Path(command[-1]).write_bytes(b"rendered-showcase" * 16)
            return subprocess.CompletedProcess(command, 0)

        recorder.on_render_finished = finished.append
        with (
            patch("desktop.control.recording.subprocess.Popen", return_value=process),
            patch("desktop.control.recording.subprocess.run", side_effect=render),
            patch("desktop.control.recording.time.strftime", return_value="test"),
            patch("desktop.control.recording.RENDER_SYNC_GRACE_SECONDS", 0.05),
        ):
            recorder.start()
            raw_path = recorder._raw_path
            raw_path.write_bytes(b"raw-x11-capture" * 16)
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
        self.assertFalse(raw_path.exists())

    def test_background_render_failure_keeps_raw_for_recovery(self):
        """A failed background render exposes state + retains the raw file."""
        recorder = ScreenRecorder(width=800, height=600)
        recorder.output_dir = self.output_dir
        process = self.recording_process()
        gate = threading.Event()
        finished = []

        def render(command, **kwargs):
            if command[0] == "ffprobe":
                return subprocess.CompletedProcess(command, 0, stdout="0.000000\n")
            gate.wait(5)
            raise subprocess.CalledProcessError(1, command)

        recorder.on_render_finished = finished.append
        with (
            patch("desktop.control.recording.subprocess.Popen", return_value=process),
            patch("desktop.control.recording.subprocess.run", side_effect=render),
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
    os.environ.get("RELAY_RUN_FFMPEG_TESTS") == "1",
    "set RELAY_RUN_FFMPEG_TESTS=1 to run real ffmpeg integration tests",
)
class RealFfmpegRenderTests(unittest.TestCase):
    """End-to-end render regression against the real FFmpeg evaluator.

    Reproduces the historical 503: a >3 minute raw capture with heavy
    pointer activity used to overflow the zoompan expression parser.
    """

    def test_long_pointer_heavy_take_renders_with_real_ffmpeg(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            directory = Path(temp_dir)
            raw_path = directory / ".relay-long.source.mp4"
            output_path = directory / "relay-long.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc=size=640x360:rate=30:duration=150",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-pix_fmt",
                    "yuv420p",
                    str(raw_path),
                ],
                check=True,
                timeout=300,
            )
            keyframes = [
                CameraKeyframe(index * 2.5, 60 + (index % 6) * 80, 40 + (index % 4) * 60)
                for index in range(60)
            ]
            recorder = ScreenRecorder(width=640, height=360)
            recorder.output_dir = directory
            recorder._render_showcase(
                raw_path,
                output_path,
                keyframes,
                duration_seconds=150.0,
            )

            self.assertTrue(output_path.exists())
            probe = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "csv=p=0",
                    str(output_path),
                ],
                capture_output=True,
                text=True,
                check=True,
                timeout=120,
            )
            duration = float(probe.stdout.strip())
            self.assertGreaterEqual(duration, 149.0)
            self.assertLessEqual(duration, 151.0)


if __name__ == "__main__":
    unittest.main()
