"""Post-export metadata checks and automatic export workload selection."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from threading import Event
from app.utils.cancellable_subprocess import run_probe

from app.utils.subprocess_utils import hidden_process_kwargs


EXPORT_FPS_OPTIONS = (24, 30, 50, 60)


@dataclass(frozen=True, slots=True)
class ExportValidationResult:
    """Observed output metadata and any actionable mismatch messages."""

    available: bool
    width: int = 0
    height: int = 0
    fps: float = 0.0
    duration_seconds: float = 0.0
    frame_count: int = 0
    codec: str = ""
    pixel_format: str = ""
    warnings: tuple[str, ...] = ()
    error: str = ""
    audio_only: bool = False

    @property
    def passed(self) -> bool:
        return self.available and not self.warnings and not self.error

    @property
    def summary(self) -> str:
        if not self.available:
            return self.error or "Output metadata was unavailable."
        if self.audio_only:
            return f"{self.codec.upper()} · {self.duration_seconds:.2f}s"
        fps = f"{self.fps:.3f}".rstrip("0").rstrip(".")
        frame_text = f", {self.frame_count} frames" if self.frame_count else ""
        return f"{self.width} × {self.height} · {fps} FPS · {self.duration_seconds:.2f}s{frame_text}"


def select_export_work_mode(width: int, height: int, fps: int) -> str:
    """Choose a conservative workload mode from the requested export cost."""
    pixels = max(1, int(width)) * max(1, int(height))
    logical_cpus = os.cpu_count() or 4
    if pixels >= 3840 * 2160 or (pixels >= 2560 * 1440 and fps >= 50):
        return "stable"
    if logical_cpus >= 8 and pixels <= 1920 * 1080 and fps <= 30:
        return "max_speed"
    return "auto"


def _find_ffprobe(ffmpeg_executable: str | Path | None) -> Path | None:
    if ffmpeg_executable:
        candidate = Path(ffmpeg_executable)
        sibling = candidate.with_name("ffprobe.exe" if candidate.suffix.lower() == ".exe" else "ffprobe")
        if sibling.is_file():
            return sibling
    found = shutil.which("ffprobe") or shutil.which("ffprobe.exe")
    return Path(found) if found else None


def _frame_rate(value: object) -> float:
    try:
        numerator, separator, denominator = str(value).partition("/")
        num = float(numerator)
        den = float(denominator) if separator else 1.0
        if not (isfinite(num) and isfinite(den) and num > 0 and den > 0):
            return 0.0
        rate = num / den
    except (ValueError, OverflowError, ZeroDivisionError):
        return 0.0
    return rate if isfinite(rate) and rate > 0 else 0.0


def _nonnegative_integer(value: object) -> int | None:
    """FFprobe integer fields may be JSON integers or decimal strings."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    try:
        number = int(value)
    except (ValueError, OverflowError):
        return None
    return number if number >= 0 else None


def _stream_duration(value: object) -> float | None:
    """Some containers omit per-stream duration; do not invent a value."""
    if isinstance(value, bool):
        return None
    try:
        duration = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return duration if isfinite(duration) and duration > 0 else None


def validate_export_output(
    output_path: str | Path,
    *,
    expected_width: int,
    expected_height: int,
    expected_fps: int,
    expected_duration_seconds: float = 0.0,
    ffmpeg_executable: str | Path | None = None,
    cancel_event: Event | None = None,
    require_audio: bool = False,
    expected_video_codec: str | None = None,
    expected_audio_codec: str | None = None,
) -> ExportValidationResult:
    """Probe metadata, including optional bitstream codecs; warnings are advisory.

    Codec expectations are FFprobe codec names (e.g. h264, hevc, aac),
    not hardware encoder implementation names.
    """
    require_audio = require_audio or expected_audio_codec is not None
    probe = _find_ffprobe(ffmpeg_executable)
    if probe is None:
        return ExportValidationResult(False, error="FFprobe was not found.")
    try:
        arguments = [str(probe), "-v", "error",
             *([] if require_audio else ["-select_streams", "v:0"]),
             "-show_entries", "stream=codec_type,width,height,r_frame_rate,avg_frame_rate,nb_frames,codec_name,pix_fmt,duration",
             "-show_entries", "format=duration", "-of", "json", str(output_path)]
        if cancel_event is None:
            completed = subprocess.run(arguments, capture_output=True, text=True,
                                       check=False, timeout=15, **hidden_process_kwargs())
        else:
            completed = run_probe(arguments, cancel_event=cancel_event, timeout=15)
            completed.stdout = completed.stdout.decode("utf-8", "replace")
            completed.stderr = completed.stderr.decode("utf-8", "replace")
        if completed.returncode:
            return ExportValidationResult(False, error=(completed.stderr or "FFprobe failed").strip())
        payload = json.loads(completed.stdout or "{}")
        if not isinstance(payload, dict):
            return ExportValidationResult(False, error="FFprobe returned invalid video metadata.")
        streams = payload.get("streams")
        if not isinstance(streams, list):
            streams = []
        stream = next((item for item in streams if isinstance(item, dict) and item
                       and (item.get("codec_type") == "video"
                            or (not require_audio and "codec_type" not in item))), None)
        if stream is None:
            return ExportValidationResult(False, error="FFprobe found no video stream.")
        audio = next((item for item in streams if isinstance(item, dict)
                      and item.get("codec_type") == "audio"), None)
        format_data = payload.get("format")
        if format_data is None:
            format_data = {}
        if not isinstance(format_data, dict) or any(not isinstance(item, dict) for item in streams):
            return ExportValidationResult(False, error="FFprobe returned invalid video metadata.")

        observed_fps = _frame_rate(stream.get("avg_frame_rate")) or _frame_rate(stream.get("r_frame_rate"))
        duration = _stream_duration(format_data.get("duration"))
        width = _nonnegative_integer(stream.get("width")) or 0
        height = _nonnegative_integer(stream.get("height")) or 0
        raw_count = stream.get("nb_frames")
        frame_count = _nonnegative_integer(raw_count)
        warnings: list[str] = []
        video_codec = str(stream.get("codec_name") or "")
        if expected_video_codec is not None and video_codec != expected_video_codec:
            warnings.append(f"Video codec {video_codec or 'unknown'} (expected {expected_video_codec})")
        if audio is not None and expected_audio_codec is not None:
            audio_codec = str(audio.get("codec_name") or "")
            if audio_codec != expected_audio_codec:
                warnings.append(f"Audio codec {audio_codec or 'unknown'} (expected {expected_audio_codec})")
        if width <= 0 or height <= 0 or width != int(expected_width) or height != int(expected_height):
            warnings.append(f"resolution {width}×{height} (expected {expected_width}×{expected_height})")
        if frame_count is None and raw_count not in (None, "", "N/A"):
            warnings.append("Video frame count is invalid.")
        if abs(observed_fps - expected_fps) > 0.05:
            warnings.append(f"FPS {observed_fps:.3f} (expected {expected_fps})")
        tolerance = max(0.12, 2.0 / max(1, expected_fps))
        if duration is None:
            warnings.append("Container duration is unavailable or invalid.")
        elif expected_duration_seconds > 0 and abs(duration - expected_duration_seconds) > tolerance:
            warnings.append(f"duration {duration:.2f}s (expected {expected_duration_seconds:.2f}s)")
        if require_audio:
            if audio is None:
                warnings.append("No audio stream was found.")
            # Compare reported stream durations independently: the container
            # duration alone can hide a truncated audio or video stream.
            for kind, metadata in (("video", stream), ("audio", audio)):
                observed = _stream_duration(metadata.get("duration")) if metadata else None
                if (observed is not None and expected_duration_seconds > 0
                        and abs(observed - expected_duration_seconds) > tolerance):
                    warnings.append(
                        f"{kind} stream duration {observed:.2f}s "
                        f"(expected {expected_duration_seconds:.2f}s)"
                    )
        return ExportValidationResult(
            True, width, height, observed_fps, duration or 0.0, frame_count or 0,
            video_codec,
            str(stream.get("pix_fmt") or ""), tuple(warnings),
        )
    except (OSError, ValueError, TypeError, subprocess.TimeoutExpired) as error:
        return ExportValidationResult(False, error=f"FFprobe failed: {error}")


def validate_audio_export_output(
    output_path: str | Path, expected_duration_seconds: float,
    ffmpeg_executable: str | Path | None = None, *, cancel_event: Event | None = None,
) -> ExportValidationResult:
    """Check that an audio export has sound, no video, and the resolved mix duration."""
    probe = _find_ffprobe(ffmpeg_executable)
    if probe is None:
        return ExportValidationResult(False, error="FFprobe was not found.", audio_only=True)
    try:
        arguments = [str(probe), "-v", "error", "-show_entries", "stream=codec_type,codec_name",
                     "-show_entries", "format=duration", "-of", "json", str(output_path)]
        if cancel_event is None:
            completed = subprocess.run(arguments, capture_output=True, text=True,
                                       check=False, timeout=15, **hidden_process_kwargs())
        else:
            completed = run_probe(arguments, cancel_event=cancel_event, timeout=15)
            completed.stdout = completed.stdout.decode("utf-8", "replace")
            completed.stderr = completed.stderr.decode("utf-8", "replace")
        if completed.returncode:
            return ExportValidationResult(
                False, error=(completed.stderr or "FFprobe failed").strip(), audio_only=True,
            )
        payload = json.loads(completed.stdout or "{}")
        if not isinstance(payload, dict):
            return ExportValidationResult(False, error="FFprobe returned invalid audio metadata.", audio_only=True)
        streams = payload.get("streams")
        format_data = payload.get("format")
        if streams is None:
            streams = []
        if format_data is None:
            format_data = {}
        if (not isinstance(streams, list) or any(not isinstance(item, dict) for item in streams)
                or not isinstance(format_data, dict)):
            return ExportValidationResult(False, error="FFprobe returned invalid audio metadata.", audio_only=True)
        audio = next((item for item in streams if item.get("codec_type") == "audio"), {})
        duration = _stream_duration(format_data.get("duration"))
        warnings = []
        if not audio:
            warnings.append("No audio stream was found.")
        if any(item.get("codec_type") == "video" for item in streams):
            warnings.append("An unexpected video stream was found.")
        if duration is None:
            warnings.append("Container duration is unavailable or invalid.")
        elif abs(duration - expected_duration_seconds) > 0.15:
            warnings.append(f"duration {duration:.2f}s (expected {expected_duration_seconds:.2f}s)")
        return ExportValidationResult(
            True, duration_seconds=duration if duration is not None else 0.0,
            codec=str(audio.get("codec_name") or ""),
            warnings=tuple(warnings), audio_only=True,
        )
    except (OSError, ValueError, TypeError, subprocess.TimeoutExpired) as error:
        return ExportValidationResult(False, error=f"FFprobe failed: {error}", audio_only=True)
