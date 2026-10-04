"""FFmpeg recording with a pointer-following AI showcase camera."""

from __future__ import annotations

import math
import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .showcase import (
    SHOWCASE_ACTIVE_ZOOM,
    SHOWCASE_IDLE_ZOOM,
    SHOWCASE_TRANSITION_SECONDS,
)


RECORDING_FRAME_RATE = 30

# FFmpeg's expression evaluator rejects nested if() chains beyond roughly
# 90-100 calls (verified against ffmpeg 5.1 and 6.x). Each piecewise camera
# expression is therefore capped well below that limit and long recordings
# are rendered in bounded segments that are later concatenated.
ZOOM_MAX_EXPRESSION_POINTS = 72
ZOOM_KEYFRAME_PROBE_TIMEOUT_SECONDS = 60
ZOOM_CONCAT_TIMEOUT_SECONDS = 300

# Tolerances for the over-budget timeline simplification. A zoom chord
# error of 0.01 displaces frame edges by <4 px; a 1 px crop error is
# imperceptible next to encoder noise. Both are far tighter than the
# uniform stride they replace, which stretched transitions by the stride.
ZOOM_SIMPLIFY_TOLERANCE = 0.01
CROP_SIMPLIFY_TOLERANCE = 1.0

# stop() waits this long for the showcase render before returning a
# "rendering" status. Short takes still answer "saved" in one call; longer
# renders finish in the background and are reported through the render state.
RENDER_SYNC_GRACE_SECONDS = 25


def render_timeout_seconds(duration_seconds: float) -> int:
    """Bound rendering time while allowing long recordings to finish."""
    return max(900, math.ceil(max(0.0, duration_seconds) * 4 + 60))


class RecordingError(Exception):
    """Base class for recording failures safe to expose via the API."""


class RecordingConflictError(RecordingError):
    """A recording is already active or no recording is active."""


@dataclass(frozen=True)
class RecordingState:
    active: bool
    startedAtMs: int | None = None
    outputPath: str | None = None
    render: dict[str, object] | None = None

    def as_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {"active": self.active}
        if self.startedAtMs is not None:
            payload["startedAtMs"] = self.startedAtMs
        if self.outputPath is not None:
            payload["outputPath"] = self.outputPath
        if self.render is not None:
            payload["render"] = self.render
        return payload


@dataclass(frozen=True)
class RenderState:
    """Terminal-or-progress state of one showcase render job."""

    status: str  # "rendering" | "saved" | "failed"
    path: str | None = None
    rawPath: str | None = None
    sizeBytes: int | None = None
    durationMs: int | None = None
    error: str | None = None

    def as_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {"status": self.status}
        if self.path is not None:
            payload["path"] = self.path
        if self.rawPath is not None:
            payload["rawPath"] = self.rawPath
        if self.sizeBytes is not None:
            payload["sizeBytes"] = self.sizeBytes
        if self.durationMs is not None:
            payload["durationMs"] = self.durationMs
        if self.error is not None:
            payload["error"] = self.error
        return payload


@dataclass(frozen=True)
class CameraKeyframe:
    elapsed_seconds: float
    crop_x: int
    crop_y: int
    zoom: float = SHOWCASE_ACTIVE_ZOOM


def smooth_camera_keyframes(
    keyframes: list[CameraKeyframe],
    *,
    duration_seconds: float,
) -> list[CameraKeyframe]:
    """Sample interruptible ease-out camera motion at the recording frame rate."""
    if not keyframes:
        return []

    recording_end = max(0.0, duration_seconds)
    ordered = [frame for frame in keyframes if frame.elapsed_seconds <= recording_end]
    if not ordered:
        return []

    initial = ordered[0]
    samples = [CameraKeyframe(0.0, initial.crop_x, initial.crop_y, initial.zoom)]
    # The crop chase retargets on every camera event, matching the live
    # transform-origin animation. The zoom ramp only restarts when the target
    # zoom changes, matching the CSS scale transition: re-emitting the same
    # zoom value must not stretch the ramp across the whole pointer path.
    pan_started = 0.0
    pan_end = 0.0
    pan_from = (float(initial.crop_x), float(initial.crop_y))
    pan_to = pan_from
    zoom_started = 0.0
    zoom_end = 0.0
    zoom_from = float(initial.zoom)
    zoom_to = zoom_from

    def transition_end_for(timestamp: float) -> float:
        frame_index = math.floor(
            (timestamp + SHOWCASE_TRANSITION_SECONDS) * RECORDING_FRAME_RATE + 0.5
        )
        return max(timestamp, frame_index / RECORDING_FRAME_RATE)

    def eased(start: float, end: float, timestamp: float) -> float:
        duration = end - start
        if duration <= 0:
            return 1.0
        progress = min(1.0, max(0.0, (timestamp - start) / duration))
        return 1.0 - (1.0 - progress) ** 3

    def position_at(timestamp: float) -> tuple[float, float]:
        eased_progress = eased(pan_started, pan_end, timestamp)
        return (
            pan_from[0] + (pan_to[0] - pan_from[0]) * eased_progress,
            pan_from[1] + (pan_to[1] - pan_from[1]) * eased_progress,
        )

    def zoom_at(timestamp: float) -> float:
        eased_progress = eased(zoom_started, zoom_end, timestamp)
        return zoom_from + (zoom_to - zoom_from) * eased_progress

    event_index = 1
    last_frame_index = max(
        0,
        math.ceil(recording_end * RECORDING_FRAME_RATE - 1e-9) - 1,
    )
    motion_end = min(
        last_frame_index / RECORDING_FRAME_RATE,
        transition_end_for(max(0.0, ordered[-1].elapsed_seconds)),
    )
    final_frame_index = math.floor(motion_end * RECORDING_FRAME_RATE + 1e-9)
    for frame_index in range(1, final_frame_index + 1):
        timestamp = frame_index / RECORDING_FRAME_RATE
        while (
            event_index < len(ordered)
            and ordered[event_index].elapsed_seconds <= timestamp
        ):
            event = ordered[event_index]
            event_time = max(0.0, event.elapsed_seconds)
            pan_from = position_at(event_time)
            pan_to = (float(event.crop_x), float(event.crop_y))
            pan_started = event_time
            pan_end = transition_end_for(event_time)
            target_zoom = float(event.zoom)
            if target_zoom != zoom_to:
                zoom_from = zoom_at(event_time)
                zoom_to = target_zoom
                zoom_started = event_time
                zoom_end = transition_end_for(event_time)
            event_index += 1

        position = position_at(timestamp)
        zoom = zoom_at(timestamp)
        sample = CameraKeyframe(timestamp, round(position[0]), round(position[1]), zoom)
        previous = samples[-1]
        settled_on_target = (
            event_index > 1
            and frame_index == final_frame_index
            and timestamp >= pan_end
            and timestamp >= zoom_end
        )
        if (
            (sample.crop_x, sample.crop_y) != (previous.crop_x, previous.crop_y)
            or sample.zoom != previous.zoom
            or settled_on_target
        ):
            samples.append(sample)

    return samples


def camera_crop(
    width: int,
    height: int,
    zoom: float,
    pivot: dict[str, int],
) -> tuple[int, int, int, int]:
    """Return an even crop rectangle equivalent to CSS scale around a pivot."""
    crop_width = max(2, int(width / zoom) // 2 * 2)
    crop_height = max(2, int(height / zoom) // 2 * 2)
    x = round(pivot["x"] * (1 - 1 / zoom))
    y = round(pivot["y"] * (1 - 1 / zoom))
    x = min(width - crop_width, max(0, x))
    y = min(height - crop_height, max(0, y))
    return crop_width, crop_height, x, y


class ScreenRecorder:
    OUTPUT_DIR = Path(os.environ.get("RELAY_RECORDING_DIR", "/home/desktop/Downloads/recordings"))
    MAX_BYTES = 512 * 1024 * 1024

    def __init__(self, *, display: str | None = None, width: int = 1440, height: int = 900) -> None:
        if width <= 0 or height <= 0 or width % 2 or height % 2:
            raise ValueError("recording dimensions must be positive even integers")
        self.display = display or os.environ.get("DISPLAY", ":0")
        self.width = width
        self.height = height
        self.output_dir = Path(os.environ.get("RELAY_RECORDING_DIR", str(self.OUTPUT_DIR)))
        self._lock = threading.RLock()
        self._process: subprocess.Popen[bytes] | None = None
        self._started_at = 0.0
        self._raw_path: Path | None = None
        self._output_path: Path | None = None
        self._camera_keyframes: list[CameraKeyframe] = []
        self._render: RenderState | None = None
        self._render_thread: threading.Thread | None = None
        self.on_render_finished: Callable[[dict[str, object]], None] | None = None

    def state(self) -> RecordingState:
        with self._lock:
            render = self._render.as_dict() if self._render is not None else None
            if self._process is None or self._process.poll() is not None:
                return RecordingState(active=False, render=render)
            return RecordingState(
                active=True,
                startedAtMs=round(self._started_at * 1000),
                outputPath=str(self._output_path) if self._output_path else None,
                render=render,
            )

    def _render_active_locked(self) -> bool:
        return self._render is not None and self._render.status == "rendering"

    def start(self) -> RecordingState:
        with self._lock:
            self._cleanup_finished()
            if self._render_active_locked() or (
                self._process is not None and self._process.poll() is None
            ):
                raise RecordingConflictError("a recording is already active")
            self.output_dir.mkdir(parents=True, exist_ok=True)
            suffix = time.strftime("%Y%m%d-%H%M%S")
            output_path = self.output_dir / f"relay-{suffix}.mp4"
            raw_path = self.output_dir / f".relay-{suffix}.source.mp4"
            command = [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "x11grab",
                "-framerate",
                str(RECORDING_FRAME_RATE),
                "-video_size",
                f"{self.width}x{self.height}",
                "-i",
                self.display,
                "-an",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-pix_fmt",
                "yuv420p",
                str(raw_path),
            ]
            self._process = subprocess.Popen(command)
            self._started_at = time.monotonic()
            self._raw_path = raw_path
            self._output_path = output_path
            self._camera_keyframes = []
            self._render = None
            self._render_thread = None
            return self.state()

    def track_camera(self, state: dict[str, object]) -> None:
        """Record a camera keyframe only while X11 capture is active."""
        with self._lock:
            if self._process is None or self._process.poll() is not None:
                return
            pivot = state.get("pivot")
            if not isinstance(pivot, dict):
                return
            x = pivot.get("x")
            y = pivot.get("y")
            if isinstance(x, bool) or not isinstance(x, int):
                return
            if isinstance(y, bool) or not isinstance(y, int):
                return
            zoom = state.get("zoom")
            if isinstance(zoom, bool) or not isinstance(zoom, (int, float)):
                return
            if not math.isfinite(float(zoom)):
                return
            if not SHOWCASE_IDLE_ZOOM <= float(zoom) <= SHOWCASE_ACTIVE_ZOOM:
                return
            _, _, crop_x, crop_y = camera_crop(
                self.width,
                self.height,
                float(zoom),
                {"x": x, "y": y},
            )
            if self._camera_keyframes:
                latest = self._camera_keyframes[-1]
                if (latest.crop_x, latest.crop_y) == (crop_x, crop_y) and math.isclose(
                    latest.zoom, float(zoom), rel_tol=0.0, abs_tol=1e-6
                ):
                    return
            self._camera_keyframes.append(
                CameraKeyframe(
                    elapsed_seconds=max(0.0, time.monotonic() - self._started_at),
                    crop_x=crop_x,
                    crop_y=crop_y,
                    zoom=float(zoom),
                )
            )

    def stop(self, *, save: bool) -> dict[str, object]:
        """Stop capture and save or discard it.

        Saving returns once the showcase render finishes or the sync grace
        window elapses; longer renders continue in a background thread and are
        reported through state()["render"]. Calling stop(save=True) again while
        a render is in flight returns the live render status instead of a 409.
        """
        thread: threading.Thread | None = None
        with self._lock:
            process, raw_path, output_path, keyframes = self._stop_capture_locked()
            if process is None or output_path is None or raw_path is None:
                if not self._render_active_locked():
                    raise RecordingConflictError("no recording is active")
                if not save:
                    raise RecordingConflictError(
                        "a recording render is still in progress"
                    )
                thread = self._render_thread
            else:
                duration_ms = round((time.monotonic() - self._started_at) * 1000)
                if not save:
                    raw_path.unlink(missing_ok=True)
                    return {"status": "discarded"}
                if process.returncode not in (0, None) and not raw_path.exists():
                    raise RecordingError("recording process failed before saving")
                if not raw_path.exists() or raw_path.stat().st_size <= 0:
                    raise RecordingError("recording produced an empty file")
                self._render = RenderState(
                    status="rendering",
                    path=str(output_path),
                    rawPath=str(raw_path),
                    durationMs=duration_ms,
                )
                thread = threading.Thread(
                    target=self._finish_render,
                    args=(raw_path, output_path, keyframes, duration_ms),
                    daemon=True,
                )
                self._render_thread = thread
                thread.start()
        if thread is not None:
            thread.join(RENDER_SYNC_GRACE_SECONDS)
        with self._lock:
            render = self._render
        if render is None:
            raise RecordingConflictError("no recording is active")
        if render.status == "failed":
            raise RecordingError(render.error or "showcase render failed")
        return render.as_dict()

    def _finish_render(
        self,
        raw_path: Path,
        output_path: Path,
        keyframes: list[CameraKeyframe],
        duration_ms: int,
    ) -> None:
        try:
            self._render_showcase(
                raw_path,
                output_path,
                keyframes,
                duration_seconds=duration_ms / 1000,
            )
            size = output_path.stat().st_size if output_path.exists() else 0
            if size <= 0:
                output_path.unlink(missing_ok=True)
                raise RecordingError("showcase render produced an empty file")
            if size > self.MAX_BYTES:
                output_path.unlink(missing_ok=True)
                raise RecordingError("recording exceeded the 512 MiB limit")
            raw_path.unlink(missing_ok=True)
            result = RenderState(
                status="saved",
                path=str(output_path),
                rawPath=str(raw_path),
                sizeBytes=size,
                durationMs=duration_ms,
            )
        except RecordingError as error:
            result = RenderState(
                status="failed",
                path=str(output_path),
                rawPath=str(raw_path),
                durationMs=duration_ms,
                error=str(error),
            )
        except Exception as error:
            result = RenderState(
                status="failed",
                path=str(output_path),
                rawPath=str(raw_path),
                durationMs=duration_ms,
                error=f"showcase render failed: {error}",
            )
        with self._lock:
            self._render = result
        callback = self.on_render_finished
        if callback is not None:
            try:
                callback(result.as_dict())
            except Exception:
                pass

    def _render_showcase(
        self,
        raw_path: Path,
        output_path: Path,
        keyframes: list[CameraKeyframe],
        *,
        duration_seconds: float,
    ) -> None:
        """Render the pointer-following camera in bounded FFmpeg segments.

        Each segment's zoompan expressions stay under the evaluator's nesting
        limit, so long recordings with heavy pointer activity no longer fail
        with "Missing ')' or too many args". Segments are trimmed from the raw
        capture with exact frame bounds and concatenated losslessly.
        """
        motion = smooth_camera_keyframes(
            keyframes,
            duration_seconds=duration_seconds,
        )
        if not motion:
            motion = [CameraKeyframe(0.0, 0, 0, SHOWCASE_IDLE_ZOOM)]
        points = self._timeline_points(motion, duration_seconds)
        recording_end_frame = max(
            points[-1][0] + 1,
            math.ceil(max(0.0, duration_seconds) * RECORDING_FRAME_RATE - 1e-9),
        )

        chunk_paths: list[Path] = []
        list_path = output_path.with_name(f".{output_path.stem}.chunks.txt")
        rendering_path = output_path.with_name(f".{output_path.stem}.rendering.mp4")
        keyframe_frames: list[float] | None = None
        try:
            for segment_index in range(0, len(points), ZOOM_MAX_EXPRESSION_POINTS):
                segment = points[segment_index : segment_index + ZOOM_MAX_EXPRESSION_POINTS]
                start_frame = segment[0][0]
                end_frame = (
                    points[segment_index + ZOOM_MAX_EXPRESSION_POINTS][0]
                    if segment_index + ZOOM_MAX_EXPRESSION_POINTS < len(points)
                    else recording_end_frame
                )
                if end_frame <= start_frame:
                    end_frame = start_frame + 1
                start_seconds = start_frame / RECORDING_FRAME_RATE
                duration = (end_frame - start_frame) / RECORDING_FRAME_RATE

                # ffprobe rescans the whole capture per call; probe once and
                # reuse it now that long timelines render many segments.
                if keyframe_frames is None and start_frame > 0:
                    keyframe_frames = self._probe_keyframes(raw_path)
                seek_seconds = self._seek_before(
                    keyframe_frames or [],
                    start_frame,
                    duration,
                )
                trim_start = start_seconds - seek_seconds
                trim_end = trim_start + duration
                chunk_target = output_path.with_name(
                    f".{output_path.stem}.chunk{segment_index}.mp4"
                )
                chunk_paths.append(chunk_target)
                filter_graph = self._segment_filter_graph(
                    segment,
                    start_frame,
                    trim_start,
                    trim_end,
                )
                command = [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-ss",
                    f"{seek_seconds:.6f}",
                    "-i",
                    str(raw_path),
                    "-vf",
                    filter_graph,
                    "-t",
                    f"{trim_end:.6f}",
                    "-an",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-pix_fmt",
                    "yuv420p",
                    str(chunk_target),
                ]
                subprocess.run(
                    command,
                    check=True,
                    timeout=render_timeout_seconds(duration),
                )
                if not chunk_target.exists() or chunk_target.stat().st_size <= 0:
                    raise RecordingError(
                        "showcase render failed; raw capture retained for recovery"
                    )

            list_path.write_text(
                "".join(f"file '{path.as_posix()}'\n" for path in chunk_paths),
                encoding="utf-8",
            )
            subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    str(list_path),
                    "-c",
                    "copy",
                    "-movflags",
                    "+faststart",
                    str(rendering_path),
                ],
                check=True,
                timeout=ZOOM_CONCAT_TIMEOUT_SECONDS,
            )
        except (OSError, subprocess.SubprocessError):
            rendering_path.unlink(missing_ok=True)
            raise RecordingError(
                "showcase render failed; raw capture retained for recovery"
            ) from None
        finally:
            for path in chunk_paths:
                path.unlink(missing_ok=True)
            list_path.unlink(missing_ok=True)

        if not rendering_path.exists() or rendering_path.stat().st_size <= 0:
            rendering_path.unlink(missing_ok=True)
            raise RecordingError(
                "showcase render failed; raw capture retained for recovery"
            )
        rendering_path.replace(output_path)

    @staticmethod
    def _timeline_points(
        motion: list[CameraKeyframe],
        duration_seconds: float,
    ) -> list[tuple[int, float, int, int]]:
        """Collapse eased motion to (frame, zoom, x, y) samples.

        Two fidelity rules keep the rendered camera at live-transition speed:
        settled spans get a hold anchor just before motion resumes (the ramp
        expressions interpolate linearly, so an unanchored gap would smear
        the next transition backwards), and over-budget timelines are
        simplified by interpolation error instead of a uniform stride that
        used to stretch every transition.
        """
        points: list[tuple[int, float, int, int]] = []
        for frame in motion:
            frame_index = max(0, round(frame.elapsed_seconds * RECORDING_FRAME_RATE))
            sample = (frame_index, float(frame.zoom), frame.crop_x, frame.crop_y)
            if points and points[-1][0] == frame_index:
                points[-1] = sample
            else:
                points.append(sample)
        if not points:
            points.append((0, SHOWCASE_IDLE_ZOOM, 0, 0))
        if points[0][0] != 0:
            points.insert(0, (0, points[0][1], points[0][2], points[0][3]))
        points = ScreenRecorder._hold_anchors(points)
        if len(points) > ZOOM_MAX_EXPRESSION_POINTS:
            points = ScreenRecorder._simplify_points(
                points,
                zoom_tolerance=ZOOM_SIMPLIFY_TOLERANCE,
                crop_tolerance=CROP_SIMPLIFY_TOLERANCE,
            )
        return points

    @staticmethod
    def _hold_anchors(
        points: list[tuple[int, float, int, int]],
    ) -> list[tuple[int, float, int, int]]:
        """Pin a settled value until the frame before motion resumes.

        The piecewise-linear ramp expressions interpolate between consecutive
        points, so without an anchor a (deduplicated) hold of N frames would
        be rendered as a slow drift into the next transition.
        """
        anchored: list[tuple[int, float, int, int]] = []
        for index, point in enumerate(points):
            if index > 0:
                previous = anchored[-1]
                if point[0] - previous[0] > 1 and point[1:] != previous[1:]:
                    anchored.append(
                        (point[0] - 1, previous[1], previous[2], previous[3])
                    )
            anchored.append(point)
        return anchored

    @staticmethod
    def _simplify_points(
        points: list[tuple[int, float, int, int]],
        *,
        zoom_tolerance: float,
        crop_tolerance: float,
    ) -> list[tuple[int, float, int, int]]:
        """Drop samples a linear chord reproduces within tight tolerances.

        Unlike the old uniform stride, this preserves every ramp: eased
        transitions curve too sharply to survive a chord check, so they keep
        their per-frame samples, while steady pans and holds collapse.
        The result may still exceed the per-expression budget; segmentation
        bounds each rendered chunk instead of stretching motion.
        """
        if len(points) <= 2:
            return points
        kept = [points[0]]
        anchor = 0
        while anchor < len(points) - 1:
            far = anchor + 1
            probe = anchor + 2
            while probe < len(points) and ScreenRecorder._chord_within(
                points,
                anchor,
                probe,
                zoom_tolerance=zoom_tolerance,
                crop_tolerance=crop_tolerance,
            ):
                far = probe
                probe += 1
            kept.append(points[far])
            anchor = far
        return kept

    @staticmethod
    def _chord_within(
        points: list[tuple[int, float, int, int]],
        start: int,
        end: int,
        *,
        zoom_tolerance: float,
        crop_tolerance: float,
    ) -> bool:
        """True when every interior sample stays on the start→end chord."""
        frame_start, zoom_start, x_start, y_start = points[start]
        frame_end, zoom_end, x_end, y_end = points[end]
        span = frame_end - frame_start
        if span <= 0:
            return False
        for index in range(start + 1, end):
            frame, zoom, x, y = points[index]
            progress = (frame - frame_start) / span
            if abs(zoom_start + (zoom_end - zoom_start) * progress - zoom) > zoom_tolerance:
                return False
            if abs(x_start + (x_end - x_start) * progress - x) > crop_tolerance:
                return False
            if abs(y_start + (y_end - y_start) * progress - y) > crop_tolerance:
                return False
        return True

    def _segment_filter_graph(
        self,
        segment: list[tuple[int, float, int, int]],
        start_frame: int,
        trim_start: float,
        trim_end: float,
    ) -> str:
        """Build trim + zoompan with chunk-local expressions and linear ramps."""
        local = [(frame - start_frame, zoom, x, y) for frame, zoom, x, y in segment]
        zoom_expression = ScreenRecorder._ramp_expression(
            [(frame, zoom) for frame, zoom, _, _ in local]
        )
        x_expression = ScreenRecorder._ramp_expression(
            [(frame, x) for frame, _, x, _ in local]
        )
        y_expression = ScreenRecorder._ramp_expression(
            [(frame, y) for frame, _, _, y in local]
        )
        zoompan = (
            f"zoompan=z='{zoom_expression}':x='{x_expression}':y='{y_expression}':"
            f"d=1:s={self.width}x{self.height}:fps={RECORDING_FRAME_RATE}"
        )
        return (
            f"trim=start={trim_start:.6f}:end={trim_end:.6f},"
            f"setpts=PTS-STARTPTS,{zoompan}"
        )

    @staticmethod
    def _ramp_expression(points: list[tuple[int, float]]) -> str:
        """Piecewise linear expression: if(lt(on,F),v+(dv)*(on-f)/d,next)."""
        if not points:
            return "0"
        segments: list[str] = []
        for index in range(len(points) - 1):
            frame, value = points[index]
            next_frame, next_value = points[index + 1]
            step = next_frame - frame
            if step <= 0:
                continue
            delta = next_value - value
            segments.append(
                f"if(lt(on,{next_frame}),{value:.2f}+({delta:.2f})*(on-{frame})/{step},"
            )
        return "".join(segments) + f"{points[-1][1]:.2f}" + ")" * len(segments)

    @staticmethod
    def _probe_keyframes(raw_path: Path) -> list[float]:
        """Return absolute keyframe times (seconds) of the raw capture."""
        try:
            result = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-skip_frame",
                    "nokey",
                    "-show_entries",
                    "frame=pts_time",
                    "-of",
                    "csv=p=0",
                    str(raw_path),
                ],
                capture_output=True,
                text=True,
                timeout=ZOOM_KEYFRAME_PROBE_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.SubprocessError, ValueError):
            return []
        frames: list[float] = []
        for line in result.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                frames.append(float(line))
            except ValueError:
                continue
        return sorted(frames)

    @staticmethod
    def _seek_before(
        keyframe_frames: list[float],
        start_frame: int,
        segment_duration: float,
    ) -> float:
        """Choose an exact (keyframe-aligned) seek point for a segment start.

        Falls back to the exact start when there is no usable keyframe, so the
        trim offset never exceeds the segment itself.
        """
        start_seconds = start_frame / RECORDING_FRAME_RATE
        usable = [
            frame
            for frame in keyframe_frames
            if frame <= start_seconds + 1e-9
            and start_seconds - frame < segment_duration - 1 / RECORDING_FRAME_RATE
        ]
        if not usable:
            return start_seconds
        return max(usable)

    def recovery_info(self) -> dict[str, object]:
        """Return raw recording file status without stopping anything.

        Used when a showcase render fails so the agent can recover the raw
        capture file instead of losing the recording entirely. While a
        capture is live this reports the growing raw file; after stop() it
        reports the raw file tracked by the in-flight or failed render. The
        downloadPath is served by the control API (operator token) so the
        raw file can be fetched without docker cp.
        """
        with self._lock:
            active = self._process is not None and self._process.poll() is None
            raw_path = self._raw_path
            if raw_path is None and self._render is not None and self._render.rawPath:
                raw_path = Path(self._render.rawPath)
            if raw_path and raw_path.exists():
                return {
                    "rawPath": str(raw_path),
                    "exists": True,
                    "sizeBytes": raw_path.stat().st_size,
                    "recordingActive": active,
                    "downloadPath": f"/api/v1/recordings/{raw_path.name}",
                }
            return {
                "rawPath": None,
                "exists": False,
                "sizeBytes": 0,
                "recordingActive": bool(active),
                "downloadPath": None,
            }

    def _cleanup_finished(self) -> None:
        if self._process is not None and self._process.poll() is not None:
            self._process = None
            self._raw_path = None
            self._output_path = None
            self._camera_keyframes = []

    def _stop_capture_locked(
        self,
    ) -> tuple[
        subprocess.Popen[bytes] | None,
        Path | None,
        Path | None,
        list[CameraKeyframe],
    ]:
        if self._process is None:
            return None, None, None, []
        process = self._process
        raw_path = self._raw_path
        output_path = self._output_path
        keyframes = list(self._camera_keyframes)
        self._process = None
        self._raw_path = None
        self._output_path = None
        self._camera_keyframes = []
        if process.poll() is None:
            process.send_signal(signal.SIGINT)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
        return process, raw_path, output_path, keyframes
