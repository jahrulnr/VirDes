"""FFmpeg recording with a planned camera for saved takes."""

from __future__ import annotations

import json
import math
import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .camera_plan import (
    CELL,
    SAMPLE_RATE,
    Action,
    CameraMove,
    Plan,
    Rect,
    Window,
    plan as plan_camera,
)


# Players assume these colours for a video of this size, and ffmpeg would use older ones.
VIDEO_COLORS = "setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709"
RECORDING_FRAME_RATE = 30
MOVES_PER_FILTER = 20

# stop() waits this long for the render before returning a "rendering"
# status. Short takes still answer "saved" in one call; longer renders
# finish in the background and are reported through the render state.
RENDER_SYNC_GRACE_SECONDS = 25

# Rendered takes keep their raw source for a while so the camera plan can
# be tried again; older or excess sources are pruned. A raw file without a
# timeline, or one whose timeline says "rendered": false, is a failed take
# kept for recovery and is never pruned.
KEEP_SOURCES = 3
KEEP_SOURCE_SECONDS = 24 * 60 * 60

# A contact sheet shows a whole recording in one picture: rows of three
# frames, about one frame every three seconds, and never more than five rows.
SHEET_COLUMNS = 3
SHEET_MAX_ROWS = 5
SHEET_FRAME_SECONDS = 3
SHEET_FRAME_WIDTH = 480
SHEET_TIMEOUT_SECONDS = 25

# The active-window sampler runs while capturing so the planner knows which
# rectangle was in front. It only records changes, never titles or text.
WINDOW_SAMPLE_SECONDS = 0.5
DESKTOP_COMMAND_TIMEOUT = 2.0

# The first captured frame lands after ffmpeg starts; this bounds how far
# the action/window log may be shifted to line up with frame zero.
MAX_CAPTURE_OFFSET_SECONDS = 3.0

# A take that is stopped while it is paused ends this long before the pause:
# ffmpeg still grabs a frame or two on its way out, and those are private.
PAUSE_TRIM_SECONDS = 0.2


def render_timeout_seconds(duration_seconds: float) -> int:
    """Bound rendering time while allowing long recordings to finish."""
    return max(900, int(max(0.0, duration_seconds) * 4 + 60))


class RecordingError(Exception):
    """Base class for recording failures safe to expose via the API."""


class RecordingConflictError(RecordingError):
    """A recording is already active or no recording is active."""


class RecordingNotFoundError(RecordingError):
    """The requested kept source is no longer available."""


@dataclass(frozen=True)
class RecordingState:
    active: bool
    paused: bool = False
    startedAtMs: int | None = None
    outputPath: str | None = None
    render: dict[str, object] | None = None

    def as_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {"active": self.active}
        if self.paused:
            payload["paused"] = True
        if self.startedAtMs is not None:
            payload["startedAtMs"] = self.startedAtMs
        if self.outputPath is not None:
            payload["outputPath"] = self.outputPath
        if self.render is not None:
            payload["render"] = self.render
        return payload


@dataclass(frozen=True)
class RenderState:
    """Terminal-or-progress state of one render job."""

    status: str  # "rendering" | "saved" | "failed"
    path: str | None = None
    downloadPath: str | None = None
    rawPath: str | None = None
    sizeBytes: int | None = None
    durationMs: int | None = None
    videoDurationMs: int | None = None
    skippedMs: int | None = None
    error: str | None = None

    def as_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {"status": self.status}
        if self.path is not None:
            payload["path"] = self.path
        if self.downloadPath is not None:
            payload["downloadPath"] = self.downloadPath
        if self.rawPath is not None:
            payload["rawPath"] = self.rawPath
        if self.sizeBytes is not None:
            payload["sizeBytes"] = self.sizeBytes
        if self.durationMs is not None:
            payload["durationMs"] = self.durationMs
        if self.videoDurationMs is not None:
            payload["videoDurationMs"] = self.videoDurationMs
        if self.skippedMs is not None:
            payload["skippedMs"] = self.skippedMs
        if self.error is not None:
            payload["error"] = self.error
        return payload


@dataclass(frozen=True)
class _RenderJob:
    """Everything one render needs, from stop() or render_again()."""

    raw_path: Path
    output_path: Path
    timeline_path: Path | None
    actions: list[dict[str, object]]
    windows: list[dict[str, object]]
    duration_seconds: float
    duration_ms: int
    keep_pauses: bool
    # The size the take was captured at; a RENDER_AGAIN of a take made in the
    # other orientation still plans and renders at that take's size.
    width: int
    height: int


class ScreenRecorder:
    OUTPUT_DIR = Path(os.environ.get("VIRDES_RECORDING_DIR", "/home/desktop/Downloads/recordings"))
    MAX_BYTES = 512 * 1024 * 1024

    def __init__(self, *, display: str | None = None, width: int = 1280, height: int = 720) -> None:
        if width <= 0 or height <= 0 or width % 2 or height % 2:
            raise ValueError("recording dimensions must be positive even integers")
        self.display = display or os.environ.get("DISPLAY", ":0")
        self.width = width
        self.height = height
        self.output_dir = Path(os.environ.get("VIRDES_RECORDING_DIR", str(self.OUTPUT_DIR)))
        self._lock = threading.RLock()
        self._process: subprocess.Popen[bytes] | None = None
        self._started_at = 0.0
        self._ffmpeg_started = 0.0
        self._sigint_at = 0.0
        self._paused_at: float | None = None
        self._through_takeover = False
        self._raw_path: Path | None = None
        self._output_path: Path | None = None
        self._timeline_path: Path | None = None
        self._actions: list[dict[str, object]] = []
        self._windows: list[dict[str, object]] = []
        self._sampler_stop = threading.Event()
        self._sampler: threading.Thread | None = None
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
                paused=self._paused_at is not None,
                startedAtMs=round(self._started_at * 1000),
                outputPath=str(self._output_path) if self._output_path else None,
                render=render,
            )

    def resize(self, width: int, height: int) -> None:
        """Follow a display rotation; the next take captures at the new size."""
        if width <= 0 or height <= 0 or width % 2 or height % 2:
            raise ValueError("recording dimensions must be positive even integers")
        with self._lock:
            self.width = width
            self.height = height

    def _render_active_locked(self) -> bool:
        return self._render is not None and self._render.status == "rendering"

    def start(self, *, through_takeover: bool = False) -> RecordingState:
        """Begin a take. It pauses while a person has control, unless that
        person started it to record their own work (``through_takeover``)."""
        with self._lock:
            self._cleanup_finished()
            self._prune_sources()
            if self._render_active_locked() or (
                self._process is not None and self._process.poll() is None
            ):
                raise RecordingConflictError("a recording is already active")
            self.output_dir.mkdir(parents=True, exist_ok=True)
            suffix = time.strftime("%Y%m%d-%H%M%S")
            output_path = self.output_dir / f"virdes-{suffix}.mp4"
            raw_path = self.output_dir / f".virdes-{suffix}.source.mp4"
            timeline_path = self.output_dir / f".virdes-{suffix}.timeline.json"
            self._ffmpeg_started = time.monotonic()
            self._process = subprocess.Popen(self._capture_command(raw_path))
            self._started_at = self._ffmpeg_started
            self._sigint_at = 0.0
            self._paused_at = None
            self._through_takeover = through_takeover
            self._raw_path = raw_path
            self._output_path = output_path
            self._timeline_path = timeline_path
            self._actions = []
            self._windows = []
            self._sampler_stop = threading.Event()
            self._sampler = threading.Thread(
                target=self._sample_windows,
                args=(self._sampler_stop,),
                name="virdes-window-sampler",
                daemon=True,
            )
            self._sampler.start()
            self._render = None
            self._render_thread = None
            return self.state()

    def pause(self) -> bool:
        """Capture nothing until resume(). False when there is nothing to pause."""
        with self._lock:
            if (
                self._process is None
                or self._process.poll() is not None
                or self._through_takeover
                or self._paused_at is not None
            ):
                return False
            self._process.send_signal(signal.SIGSTOP)
            self._paused_at = time.monotonic()
            return True

    def resume(self) -> bool:
        with self._lock:
            if self._process is None or self._paused_at is None:
                return False
            self._process.send_signal(signal.SIGCONT)
            self.log_action("takeover", self._paused_at, time.monotonic())
            self._paused_at = None
            return True

    def log_action(
        self,
        kind: str,
        start: float,
        end: float,
        x: int | None = None,
        y: int | None = None,
    ) -> None:
        """Record one agent action for the camera planner.

        Only the kind, monotonic times, and pointer coordinates are kept;
        typed text, key names, and window titles never reach the timeline.
        """
        with self._lock:
            if self._process is None or self._process.poll() is not None:
                return
            self._actions.append(
                {
                    "kind": kind,
                    "start": start,
                    "end": end,
                    "x": x,
                    "y": y,
                }
            )

    # --- Active-window sampler -------------------------------------------

    def _desktop_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["DISPLAY"] = self.display
        return env

    def _run_desktop_command(self, command: list[str]) -> subprocess.CompletedProcess[bytes] | None:
        try:
            return subprocess.run(
                command,
                capture_output=True,
                timeout=DESKTOP_COMMAND_TIMEOUT,
                env=self._desktop_env(),
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None

    def _active_window(self) -> tuple[int, int, int, int, int] | None:
        """Id and geometry of the active window, or None without one."""
        result = self._run_desktop_command(
            ["xdotool", "getactivewindow", "getwindowgeometry", "--shell"]
        )
        if result is None or result.returncode != 0:
            return None
        fields = dict(
            line.split("=", 1)
            for line in result.stdout.decode("utf-8", "replace").splitlines()
            if "=" in line
        )
        try:
            return tuple(int(fields[name]) for name in ("WINDOW", "X", "Y", "WIDTH", "HEIGHT"))
        except (KeyError, ValueError):
            return None

    def _visible_rect(
        self, window: tuple[int, int, int, int, int] | None
    ) -> tuple[int, int, int, int]:
        """The window with its title bar, clipped to the frame; full frame without one."""
        full = (0, 0, self.width, self.height)
        if window is None:
            return full
        identifier, x, y, width, height = window
        left = right = top = bottom = 0
        extents = self._run_desktop_command(
            ["xprop", "-id", str(identifier), "_NET_FRAME_EXTENTS"]
        )
        if extents is not None and extents.returncode == 0:
            try:
                values = extents.stdout.decode("utf-8", "replace").split("=", 1)[1]
                left, right, top, bottom = (int(part) for part in values.split(",")[:4])
            except (IndexError, ValueError):
                left = right = top = bottom = 0
        x0, y0 = max(0, x - left), max(0, y - top)
        x1 = min(self.width, x + width + right)
        y1 = min(self.height, y + height + bottom)
        if x1 <= x0 or y1 <= y0:
            return full
        return x0, y0, x1 - x0, y1 - y0

    def _sample_windows(self, stop: threading.Event) -> None:
        """Log the active window whenever it changes, moves, or is resized."""
        last_window: object = object()
        last_rect = None
        while True:
            window = self._active_window()
            if window != last_window:
                last_window = window
                rect = self._visible_rect(window)
                with self._lock:
                    if self._sampler is not threading.current_thread():
                        return
                    if rect != last_rect:
                        last_rect = rect
                        x, y, width, height = rect
                        self._windows.append(
                            {"at": time.monotonic(), "x": x, "y": y, "width": width, "height": height}
                        )
            if stop.wait(WINDOW_SAMPLE_SECONDS):
                return

    # --- Stop / render ----------------------------------------------------

    def stop(self, *, save: bool, keep_pauses: bool = False) -> dict[str, object]:
        """Stop capture and save or discard it.

        Saving writes the action/window timeline next to the raw file and
        renders the planned camera in the background when it takes longer
        than the sync grace window. Calling stop(save=True) again while a
        render is in flight returns the live render status instead of a 409.
        """
        thread: threading.Thread | None = None
        with self._lock:
            job = self._stop_capture_locked()
            if job is None:
                if not self._render_active_locked():
                    raise RecordingConflictError("no recording is active")
                if not save:
                    raise RecordingConflictError(
                        "a recording render is still in progress"
                    )
                thread = self._render_thread
            else:
                if not save:
                    job.raw_path.unlink(missing_ok=True)
                    return {"status": "discarded"}
                if job.process.returncode not in (0, None) and not job.raw_path.exists():
                    raise RecordingError("recording process failed before saving")
                if not job.raw_path.exists() or job.raw_path.stat().st_size <= 0:
                    raise RecordingError("recording produced an empty file")
                duration_seconds = probe_duration_seconds(job.raw_path)
                if duration_seconds is None or duration_seconds <= 0:
                    raise RecordingError("recording produced an unreadable file")
                actions, windows = self._take_log(job, duration_seconds)
                if job.paused_at is not None:
                    first_frame = self._first_frame(duration_seconds)
                    duration_seconds = self._cut_at_pause(
                        job.raw_path, job.paused_at - first_frame - PAUSE_TRIM_SECONDS
                    )
                job = _RenderJob(
                    raw_path=job.raw_path,
                    output_path=job.output_path,
                    timeline_path=job.timeline_path,
                    actions=actions,
                    windows=windows,
                    duration_seconds=duration_seconds,
                    duration_ms=job.duration_ms,
                    keep_pauses=keep_pauses,
                    width=self.width,
                    height=self.height,
                )
                self._write_timeline(job)
                self._render = RenderState(
                    status="rendering",
                    path=str(job.output_path),
                    rawPath=str(job.raw_path),
                    durationMs=job.duration_ms,
                )
                thread = self._spawn_render_locked(job)
        if thread is not None:
            thread.join(RENDER_SYNC_GRACE_SECONDS)
        with self._lock:
            render = self._render
        if render is None:
            raise RecordingConflictError("no recording is active")
        if render.status == "failed":
            raise RecordingError(render.error or "recording render failed")
        return render.as_dict()

    def render_again(
        self, name: str | None = None, *, keep_pauses: bool = False
    ) -> dict[str, object]:
        """Render a kept take again to the same output path.

        `name` is the output file name (virdes-YYYYMMDD-HHMMSS.mp4); None
        picks the newest kept take. The raw source and its timeline must
        still exist.
        """
        thread: threading.Thread | None = None
        with self._lock:
            if self._render_active_locked() or (
                self._process is not None and self._process.poll() is None
            ):
                if self._process is not None and self._process.poll() is None:
                    raise RecordingConflictError("a recording is already active")
                raise RecordingConflictError("a recording render is still in progress")
            source = self._find_kept_source(name)
            if source is None:
                raise RecordingNotFoundError(
                    "the source of this recording is no longer kept"
                )
            raw_path, timeline_path, output_path, document = source
            try:
                actions = document["actions"]
                windows = document["windows"]
                duration_seconds = float(document["durationSeconds"])
            except (KeyError, TypeError, ValueError):
                raise RecordingNotFoundError(
                    "the source of this recording is no longer kept"
                ) from None
            take_width = document.get("width")
            take_height = document.get("height")
            if (
                not isinstance(take_width, int)
                or not isinstance(take_height, int)
                or take_width <= 0
                or take_height <= 0
            ):
                take_width, take_height = self.width, self.height
            duration_ms = round(duration_seconds * 1000)
            job = _RenderJob(
                raw_path=raw_path,
                output_path=output_path,
                timeline_path=timeline_path,
                actions=actions,
                windows=windows,
                duration_seconds=duration_seconds,
                duration_ms=duration_ms,
                keep_pauses=keep_pauses,
                width=take_width,
                height=take_height,
            )
            self._render = RenderState(
                status="rendering",
                path=str(output_path),
                rawPath=str(raw_path),
                durationMs=duration_ms,
            )
            thread = self._spawn_render_locked(job)
        if thread is not None:
            thread.join(RENDER_SYNC_GRACE_SECONDS)
        with self._lock:
            render = self._render
        if render is None:
            raise RecordingConflictError("no recording is active")
        if render.status == "failed":
            raise RecordingError(render.error or "recording render failed")
        return render.as_dict()

    def contact_sheet(self, name: str | None = None) -> bytes:
        """Return a JPEG with evenly spaced, time-stamped frames of a saved recording.

        `name` is the output file name; None picks the newest recording.
        """
        if name is None:
            path = max(
                self.output_dir.glob("virdes-*.mp4"), key=lambda entry: entry.name, default=None
            )
        else:
            path = self.output_dir / name
        if path is None or not path.is_file():
            raise RecordingNotFoundError("recording not found")
        try:
            probe = subprocess.run(
                [
                    "ffprobe", "-v", "error", "-show_entries", "format=duration",
                    "-of", "csv=p=0", str(path),
                ],
                check=True, capture_output=True, text=True, timeout=SHEET_TIMEOUT_SECONDS,
            )
            duration = max(0.1, float(probe.stdout))
            rows = math.ceil(duration / SHEET_FRAME_SECONDS / SHEET_COLUMNS)
            rows = min(max(rows, 1), SHEET_MAX_ROWS)
            step = duration / (rows * SHEET_COLUMNS)
            # Each frame comes from the middle of its share of the video.
            count = f"floor(%s/{step:.4f}+0.5)"
            sheet = subprocess.run(
                [
                    "ffmpeg", "-v", "error", "-i", str(path), "-vf",
                    f"select='gt({count % 't'},{count % 'prev_t'})',"
                    f"scale={SHEET_FRAME_WIDTH}:-2,"
                    "drawtext=text='%{pts\\:hms}':x=6:y=6:fontsize=18:"
                    "fontcolor=white:box=1:boxcolor=black@0.7:boxborderw=4,"
                    f"tile={SHEET_COLUMNS}x{rows}:padding=6:color=white",
                    "-frames:v", "1", "-q:v", "3", "-f", "mjpeg", "pipe:1",
                ],
                check=True, capture_output=True, timeout=SHEET_TIMEOUT_SECONDS,
            ).stdout
        except (OSError, ValueError, subprocess.SubprocessError):
            raise RecordingError("the recording could not be read") from None
        if not sheet:
            raise RecordingError("the recording could not be read")
        return sheet

    def _find_kept_source(
        self, name: str | None
    ) -> tuple[Path, Path, Path, dict[str, object]] | None:
        """Locate a raw source plus its timeline, newest first when unnamed."""
        candidates: list[tuple[float, Path, Path, Path, dict[str, object]]] = []
        for raw_path in self.output_dir.glob(".virdes-*.source.mp4"):
            timeline_path = raw_path.with_name(
                raw_path.name[: -len(".source.mp4")] + ".timeline.json"
            )
            if not timeline_path.is_file():
                continue
            try:
                document = json.loads(timeline_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            stamp = raw_path.name[len(".virdes-") : -len(".source.mp4")]
            output_name = f"virdes-{stamp}.mp4"
            if name is not None and output_name != name:
                continue
            output_path = self.output_dir / output_name
            candidates.append(
                (timeline_path.stat().st_mtime, raw_path, timeline_path, output_path, document)
            )
        if not candidates:
            return None
        candidates.sort(key=lambda entry: entry[0], reverse=True)
        _, raw_path, timeline_path, output_path, document = candidates[0]
        return raw_path, timeline_path, output_path, document

    def _spawn_render_locked(self, job: _RenderJob) -> threading.Thread:
        thread = threading.Thread(
            target=self._finish_render,
            args=(job,),
            daemon=True,
        )
        self._render_thread = thread
        thread.start()
        return thread

    def _finish_render(self, job: _RenderJob) -> None:
        skipped_ms: int | None = None
        video_ms: int | None = None
        try:
            plan = self._plan_for(job)
            skipped_ms = (
                round(sum(end - start for start, end in plan.skips) * 1000)
                if plan is not None
                else 0
            )
            self._render_video(job, plan)
            size = job.output_path.stat().st_size if job.output_path.exists() else 0
            if size <= 0:
                job.output_path.unlink(missing_ok=True)
                raise RecordingError("recording render produced an empty file")
            if size > self.MAX_BYTES:
                job.output_path.unlink(missing_ok=True)
                raise RecordingError("recording exceeded the 512 MiB limit")
            duration = probe_duration_seconds(job.output_path)
            if duration is not None and duration > 0:
                video_ms = round(duration * 1000)
            self._mark_timeline_rendered(job.timeline_path)
            self._prune_sources()
            result = RenderState(
                status="saved",
                path=str(job.output_path),
                downloadPath=f"/api/v1/recordings/{job.output_path.name}",
                rawPath=str(job.raw_path),
                sizeBytes=size,
                durationMs=job.duration_ms,
                videoDurationMs=video_ms,
                skippedMs=skipped_ms,
            )
        except RecordingError as error:
            result = RenderState(
                status="failed",
                path=str(job.output_path),
                rawPath=str(job.raw_path),
                durationMs=job.duration_ms,
                error=str(error),
            )
        except Exception as error:
            result = RenderState(
                status="failed",
                path=str(job.output_path),
                rawPath=str(job.raw_path),
                durationMs=job.duration_ms,
                error=f"recording render failed: {error}",
            )
        with self._lock:
            self._render = result
        callback = self.on_render_finished
        if callback is not None:
            try:
                callback(result.as_dict())
            except Exception:
                pass

    # --- Planning ---------------------------------------------------------

    def _plan_for(self, job: _RenderJob) -> Plan | None:
        """Build the camera plan; a failure renders the plain full frame."""
        try:
            actions = [
                Action(
                    kind=str(entry.get("kind", "other")),
                    start=float(entry["start"]),
                    end=float(entry["end"]),
                    x=entry.get("x") if isinstance(entry.get("x"), int) else None,
                    y=entry.get("y") if isinstance(entry.get("y"), int) else None,
                )
                for entry in job.actions
            ]
            windows = [
                Window(
                    at=float(entry["at"]),
                    rect=Rect(
                        float(entry["x"]),
                        float(entry["y"]),
                        float(entry["width"]),
                        float(entry["height"]),
                    ),
                )
                for entry in job.windows
            ]
            changes = self._screen_changes(
                job.raw_path, job.duration_seconds, job.width, job.height
            )
            return plan_camera(
                actions,
                windows,
                changes,
                duration=job.duration_seconds,
                width=job.width,
                height=job.height,
                keep_pauses=job.keep_pauses,
            )
        except Exception as error:
            print(f"recording: camera plan failed: {error}", flush=True)
            return None

    def _capture_command(self, raw_path: Path) -> list[str]:
        return [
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
            "-vf",
            f"scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,{VIDEO_COLORS}",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            # A pause leaves a gap here; the render fills it with a still frame.
            "-vsync",
            "vfr",
            str(raw_path),
        ]

    def _screen_changes(
        self, raw_path: Path, duration_seconds: float, width: int, height: int
    ) -> list[set[int]]:
        """Grid cells that changed, one set per sampled frame."""
        columns = width // CELL
        rows = height // CELL
        frame_bytes = columns * rows
        command = [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(raw_path),
            "-vf",
            (
                f"fps={SAMPLE_RATE},scale={columns}:{rows}:flags=area,"
                "format=gray,tblend=all_mode=difference,"
                "lut=y='if(gte(val,8),255,0)'"
            ),
            "-f",
            "rawvideo",
            "-",
        ]
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        changes: list[set[int]] = []
        assert process.stdout is not None
        try:
            while True:
                frame = process.stdout.read(frame_bytes)
                if len(frame) < frame_bytes:
                    break
                changed = any(frame)
                changes.append(
                    {index for index, value in enumerate(frame) if value} if changed else set()
                )
        finally:
            process.stdout.close()
            try:
                process.wait(timeout=render_timeout_seconds(duration_seconds))
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        if process.returncode != 0 or not changes:
            # Without this, a failed comparison would look like a still screen.
            raise RecordingError("the take could not be compared")
        return changes

    # --- Render ------------------------------------------------------------

    def _render_video(self, job: _RenderJob, plan: Plan | None) -> None:
        """Render one ffmpeg pass: skip pauses, apply the camera path."""
        rendering_path = job.output_path.with_name(f".{job.output_path.stem}.rendering.mp4")
        script_path = job.output_path.with_name(f".{job.output_path.stem}.filter.txt")
        try:
            graph = self._filter_graph(plan, job.width, job.height)
            script_path.write_text(graph + "\n", encoding="utf-8")
            command = [
                "ffmpeg",
                "-v",
                "error",
                "-y",
                "-i",
                str(job.raw_path),
                "-filter_script:v",
                str(script_path),
                "-r",
                str(RECORDING_FRAME_RATE),
                "-an",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "20",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                str(rendering_path),
            ]
            subprocess.run(
                command,
                check=True,
                timeout=render_timeout_seconds(job.duration_seconds),
            )
        except (OSError, subprocess.SubprocessError):
            rendering_path.unlink(missing_ok=True)
            raise RecordingError(
                "recording render failed; raw capture retained for recovery"
            ) from None
        finally:
            script_path.unlink(missing_ok=True)
        if not rendering_path.exists() or rendering_path.stat().st_size <= 0:
            rendering_path.unlink(missing_ok=True)
            raise RecordingError(
                "recording render failed; raw capture retained for recovery"
            )
        rendering_path.replace(job.output_path)

    def _filter_graph(self, plan: Plan | None, width: int, height: int) -> str:
        parts = [f"fps={RECORDING_FRAME_RATE}"]
        if plan is not None and plan.skips:
            terms = "+".join(
                f"between(n,{round(start * RECORDING_FRAME_RATE)},"
                f"{round(end * RECORDING_FRAME_RATE) - 1})"
                for start, end in plan.skips
            )
            parts.append(f"select='not({terms})'")
            parts.append(f"setpts=N/{RECORDING_FRAME_RATE}/TB")
        if plan is not None and self._needs_perspective(plan, width, height):
            parts.extend(_camera_filters(plan))
        parts.append(VIDEO_COLORS)
        return ",".join(parts)

    def _needs_perspective(self, plan, width: int, height: int) -> bool:
        """Moves need the camera; a non-full-frame opening needs a static crop."""
        if plan.moves:
            return True
        opening = plan.opening
        return not (
            abs(opening.x) <= 0.001
            and abs(opening.y) <= 0.001
            and abs(opening.width - width) <= 0.001
            and abs(opening.height - height) <= 0.001
        )

    # --- Timeline ----------------------------------------------------------

    def _write_timeline(self, job: _RenderJob) -> None:
        """Persist actions and window rectangles next to the raw file."""
        if job.timeline_path is None:
            return
        document = {
            "version": 1,
            "width": job.width,
            "height": job.height,
            "durationSeconds": round(job.duration_seconds, 3),
            "rendered": False,
            "actions": job.actions,
            "windows": job.windows,
        }
        try:
            job.timeline_path.write_text(
                json.dumps(document, separators=(",", ":")), encoding="utf-8"
            )
        except OSError as error:
            print(f"recording: timeline write failed: {error}", flush=True)

    def _first_frame(self, duration_seconds: float) -> float:
        """When ffmpeg captured its first frame; it needs a moment to start."""
        offset = (self._sigint_at - self._ffmpeg_started) - duration_seconds
        return self._ffmpeg_started + min(MAX_CAPTURE_OFFSET_SECONDS, max(0.0, offset))

    @staticmethod
    def _cut_at_pause(raw_path: Path, seconds: float) -> float:
        """Drop everything after the pause began; returns the new duration.

        When that fails, the capture is removed: it may show what a person did
        while they had control.
        """
        cut_path = raw_path.with_name(raw_path.name.replace(".source.", ".cut."))
        try:
            if seconds <= 0:
                raise ValueError
            subprocess.run(
                [
                    "ffmpeg", "-v", "error", "-y", "-i", str(raw_path),
                    "-t", f"{seconds:.3f}", "-c", "copy", str(cut_path),
                ],
                check=True,
                timeout=60,
            )
            duration = probe_duration_seconds(cut_path)
            if not duration or duration <= 0:
                raise ValueError
            cut_path.replace(raw_path)
            return duration
        except (OSError, ValueError, subprocess.SubprocessError):
            cut_path.unlink(missing_ok=True)
            raw_path.unlink(missing_ok=True)
            raise RecordingError(
                "nothing was saved: a person had control, and the part before that "
                "could not be separated"
            ) from None

    def _take_log(
        self, take: _StoppedTake, duration_seconds: float
    ) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
        """Actions and windows in seconds from the first captured frame."""
        first_frame = self._first_frame(duration_seconds)

        def take_time(value: float) -> float:
            return round(max(0.0, value - first_frame), 3)

        actions = [
            {**entry, "start": take_time(entry["start"]), "end": take_time(entry["end"])}
            for entry in take.actions
        ]
        windows = [
            {**entry, "at": take_time(entry["at"]) if index else 0.0}
            for index, entry in enumerate(take.windows)
        ]
        return actions, windows

    @staticmethod
    def _mark_timeline_rendered(timeline_path: Path | None) -> None:
        if timeline_path is None or not timeline_path.is_file():
            return
        try:
            document = json.loads(timeline_path.read_text(encoding="utf-8"))
            document["rendered"] = True
            timeline_path.write_text(
                json.dumps(document, separators=(",", ":")), encoding="utf-8"
            )
        except (OSError, json.JSONDecodeError):
            pass

    # --- Source pruning ------------------------------------------------------

    def _prune_sources(self) -> None:
        """Drop rendered sources that are old or beyond the newest few."""
        try:
            entries: list[tuple[float, Path, Path]] = []
            for raw_path in self.output_dir.glob(".virdes-*.source.mp4"):
                timeline_path = raw_path.with_name(
                    raw_path.name[: -len(".source.mp4")] + ".timeline.json"
                )
                if not timeline_path.is_file():
                    continue
                try:
                    document = json.loads(timeline_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if document.get("rendered") is not True:
                    continue
                entries.append((timeline_path.stat().st_mtime, raw_path, timeline_path))
            entries.sort(key=lambda entry: entry[0], reverse=True)
            cutoff = time.time() - KEEP_SOURCE_SECONDS
            for index, (mtime, raw_path, timeline_path) in enumerate(entries):
                if mtime < cutoff or index >= KEEP_SOURCES:
                    raw_path.unlink(missing_ok=True)
                    timeline_path.unlink(missing_ok=True)
        except OSError:
            pass

    # --- Recovery / cleanup ---------------------------------------------------

    def recovery_info(self) -> dict[str, object]:
        """Return raw recording file status without stopping anything."""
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
            self._timeline_path = None
            self._actions = []
            self._windows = []
            self._stop_sampler()

    def _stop_sampler(self) -> None:
        # Do not wait: the sampler needs the lock the caller holds, and it stops
        # logging as soon as it is no longer the current sampler.
        self._sampler_stop.set()
        self._sampler = None

    def _stop_capture_locked(self) -> _StoppedTake | None:
        """SIGINT ffmpeg and gather the take's log; None when idle."""
        self._stop_sampler()
        if self._process is None:
            return None
        process = self._process
        raw_path = self._raw_path
        output_path = self._output_path
        timeline_path = self._timeline_path
        actions = list(self._actions)
        windows = list(self._windows)
        duration_ms = round((time.monotonic() - self._started_at) * 1000)
        self._process = None
        self._raw_path = None
        self._output_path = None
        self._timeline_path = None
        self._actions = []
        self._windows = []
        paused_at = self._paused_at
        self._paused_at = None
        self._sigint_at = time.monotonic()
        if process.poll() is None:
            process.send_signal(signal.SIGINT)
            if paused_at is not None:
                process.send_signal(signal.SIGCONT)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
        return _StoppedTake(
            process=process,
            raw_path=raw_path,
            output_path=output_path,
            timeline_path=timeline_path,
            actions=actions,
            windows=windows,
            duration_ms=duration_ms,
            paused_at=paused_at,
        )


@dataclass(frozen=True)
class _StoppedTake:
    process: subprocess.Popen[bytes]
    raw_path: Path
    output_path: Path
    timeline_path: Path | None
    actions: list[dict[str, object]]
    windows: list[dict[str, object]]
    duration_ms: int
    paused_at: float | None = None


def probe_duration_seconds(path: Path) -> float | None:
    """Container duration of a media file via ffprobe, or None."""
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "csv=p=0",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=DESKTOP_COMMAND_TIMEOUT * 15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    try:
        return float(result.stdout.strip())
    except ValueError:
        return None


def _camera_filters(plan: Plan) -> list[str]:
    """The camera path as perspective filters, which sample at subpixel positions.

    FFmpeg refuses very long expressions, so each filter handles a few moves and
    is active only for its own part of the video.
    """
    filters = []
    opening = plan.opening
    first_frame = 0
    for index in range(0, max(1, len(plan.moves)), MOVES_PER_FILTER):
        moves = plan.moves[index : index + MOVES_PER_FILTER]
        following = plan.moves[index + MOVES_PER_FILTER : index + MOVES_PER_FILTER + 1]
        last_frame = (
            math.ceil(following[0].start * RECORDING_FRAME_RATE) - 1 if following else None
        )
        text = f"perspective={_camera_path(opening, moves)}"
        if first_frame or last_frame is not None:
            text += (
                f":enable='between(n,{first_frame},{last_frame})'"
                if last_frame is not None
                else f":enable='gte(n,{first_frame})'"
            )
            first_frame = (last_frame or 0) + 1
        filters.append(text)
        if moves:
            opening = moves[-1].view
    return filters


def _camera_path(opening: Rect, moves: list[CameraMove]) -> str:
    """Smoothstep between views, as a flat sum with one term for each move."""

    def path(side: str) -> str:
        text = f"{getattr(opening, side):.3f}"
        current = opening
        for move in moves:
            delta = getattr(move.view, side) - getattr(current, side)
            current = move.view
            if abs(delta) < 0.001:
                continue
            start = move.start * RECORDING_FRAME_RATE
            span = (move.end - move.start) * RECORDING_FRAME_RATE
            text += (
                f"+({delta:.3f})*(st(0,clip((on-{start:.2f})/{span:.2f},0,1))*0"
                "+ld(0)*ld(0)*(3-2*ld(0)))"
            )
        return text

    x, y, width, height = (path(side) for side in ("x", "y", "width", "height"))
    return (
        f"x0='{x}':y0='{y}':x1='{x}+{width}':y1='{y}':"
        f"x2='{x}':y2='{y}+{height}':x3='{x}+{width}':y3='{y}+{height}':"
        "interpolation=cubic:sense=source:eval=frame"
    )
