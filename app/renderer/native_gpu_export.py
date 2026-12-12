"""Production finalization for a COMPLETE native D3D11/NVENC playlist stream.

Unlike tools.native_canvas_project_probe, this adapter is part of the actual
export renderer boundary. It does not generate frames. It deliberately refuses
6-frame diagnostic captures, partial playlists, mismatched timestamps or
unverified GPU reports.

A future continuous native frame producer will provide the full-length H264
and a production-specific manifest; this adapter then reuses the existing
FFmpegRenderer production audio/metadata mux without re-encoding video.
"""
from __future__ import annotations

import json
from concurrent.futures import CancelledError
from dataclasses import replace
from fractions import Fraction
from hashlib import sha256
import math
import logging
import os
from pathlib import Path
import re
import subprocess
import tempfile
from threading import Event
from uuid import uuid4
from app.utils.native_staging_owner import record_native_staging_process, native_child_scope
from typing import TYPE_CHECKING
from app.utils.cancellable_subprocess import run_probe

from app.renderer.ffmpeg_renderer import (
    ExportMetadata, FFmpegRenderer, PreparedVideoInput, RenderCancelledError,
    RenderError, RenderResult, RenderSettings,
)
from app.services.export_formats import VIDEO_FORMATS, video_muxer
from app.services.video_encoder_service import (
    NATIVE_VIDEO_ENCODERS, elementary_stream_format,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from app.models.playlist import PlaylistTrack
    from app.timeline.render_plan import CompiledRenderPlan


PRODUCTION_NATIVE_SCOPE = "production_complete_playlist"


def _encoder_completed(report: dict, total_frames: int) -> bool:
    """NVENC encodes GPU surfaces in place; the FFmpeg encoder used on GPUs
    without NVENC reads every composited NV12 frame back exactly once."""
    encoder = report.get("video_encoder", "nvenc")
    if encoder == "nvenc":
        return (report.get("nvenc_output_synchronously_completed") is True
                and report.get("gpu_nv12_to_cpu_readbacks") == 0)
    return (isinstance(encoder, str) and encoder.startswith("ffmpeg:")
            and report.get("gpu_nv12_to_cpu_readbacks") == total_frames)


def _load_native_production_report(
    report_path: Path, *, video_path: Path, width: int, height: int,
    fps: int, total_frames: int, duration_seconds: float,
) -> dict:
    if not report_path.is_file() or report_path.is_symlink():
        raise RenderError("The native GPU production report is missing.")
    if report_path.stat().st_size > 128 * 1024:
        raise RenderError("The native GPU production report is unreasonably large.")
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RenderError("The native GPU production report is unreadable.") from exc
    if not isinstance(report, dict):
        raise RenderError("The native GPU production report must be an object.")
    # The earlier 6-frame diagnostic reports intentionally say
    # production_export_changed=false and omit production_export_scope.
    # Never treat their successful 6-frame parity as a full movie export.
    if (report.get("production_export_scope") != PRODUCTION_NATIVE_SCOPE
            or report.get("production_export_changed") is not True
            or report.get("status") != "measured"
            or report.get("d3d11_alpha_composition_on_gpu") is not True
            or not _encoder_completed(report, total_frames)
            or report.get("source") != "real_qt_canvas_snapshot_cpu_raster_packets"
            or report.get("resolution") != [width, height]
            or report.get("fps") != fps
            or report.get("frames_encoded") != total_frames
            or report.get("expected_frames") != total_frames
            or report.get("pts_monotonic") is not True
            or not isinstance(report.get("duration_seconds"), (int, float))
            or not math.isfinite(report["duration_seconds"])
            or abs(report["duration_seconds"] - duration_seconds) > 1e-6):
        raise RenderError(
            "A complete, measured native GPU playlist export is required. "
            "Six-frame diagnostic reports cannot be converted into a complete MP4."
        )
    if report.get("h264_file") != str(video_path):
        raise RenderError("The GPU report does not refer to the requested video file.")
    return report


def _frame_rate_matches(rate, fps: int, frame_count: int, duration: float | None) -> bool:
    """Accept an exact CFR rate, or a duration-derived rate when the container omits it."""
    parsed = None
    if rate not in (None, "", "N/A"):
        try:
            parsed = Fraction(str(rate))
        except (ValueError, ZeroDivisionError):
            parsed = None
    if parsed is not None and parsed > 0:
        return parsed == fps
    if duration and duration > 0 and frame_count:
        return abs(frame_count / duration - fps) <= 0.05
    return False


def _timestamps_match(stream: dict, fps: int, frame_count: int) -> bool:
    """Check stream PTS when the container provides them.

    Missing timestamps fall back to start_time and duration. A non-zero
    start_pts, or a duration_ts that disagrees with the CFR length, fails.
    Encoders used here disable B-frames, so DTS follows PTS.
    """
    start_pts = _optional_int(stream.get("start_pts"))
    if start_pts not in (None, 0):
        return False
    duration_ts = _optional_int(stream.get("duration_ts"))
    time_base = stream.get("time_base")
    if duration_ts is None or time_base in (None, "", "N/A"):
        return True
    try:
        ticks = float(duration_ts * Fraction(str(time_base)))
    except (ValueError, ZeroDivisionError, OverflowError):
        return False
    return abs(ticks - frame_count / fps) <= 1 / fps


def _packet_span(ffprobe: str | Path, path: Path, selector: str, cancel_event: Event):
    """Return the first PTS and the end of the last packet for one stream.

    Matroska often omits stream duration. The retained probe tail is the last
    packet, so a long file does not need every timestamp kept in memory.
    """
    probe = run_probe([
        str(ffprobe), "-v", "error", "-select_streams", selector,
        "-show_entries", "packet=pts_time,dts_time,duration_time",
        "-of", "csv=p=0", str(path),
    ], cancel_event=cancel_event, timeout=max(60, path.stat().st_size / 1_000_000),
       output_limit=256 * 1024)
    if probe.returncode != 0 or probe.stderr.strip():
        raise RenderError(
            "FFprobe could not read packet timestamps: "
            + (probe.stderr.decode("utf-8", "replace").strip()[-500:]
               or f"exit code {probe.returncode}")
        )
    lines = [line for line in probe.stdout.decode("utf-8", "replace").splitlines() if line.strip()]
    if not lines:
        raise RenderError(f"No {selector} packets were found in the output file.")
    def fields(line: str) -> tuple[float | None, float | None, float | None]:
        parts = line.split(",")
        while len(parts) < 3:
            parts.append("")
        return (_optional_float(parts[0]), _optional_float(parts[1]), _optional_float(parts[2]))
    first_pts, first_dts, _first_duration = fields(lines[0])
    last_pts, last_dts, last_duration = fields(lines[-1])
    if last_pts is None:
        raise RenderError(f"The last {selector} packet has no PTS.")
    end = last_pts + (last_duration or 0.0)
    return first_pts, first_dts, last_pts, last_dts, end


def _container_label(path: Path) -> str:
    return {".mp4": "MP4", ".mov": "MOV", ".mkv": "MKV"}.get(path.suffix.lower(), "video")


def _optional_int(value) -> int | None:
    if isinstance(value, bool) or value in (None, "N/A", ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _optional_float(value) -> float | None:
    if isinstance(value, bool) or value in (None, "N/A", ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _require_container(payload: dict, destination: Path) -> None:
    """Reject a file whose muxer does not match the destination suffix.

    MP4 and MOV share the ISO BMFF demuxer name, so the QuickTime major brand
    distinguishes them. Matroska often omits ``nb_frames``; that is checked
    separately and is not treated as a successful container match.
    """
    described = payload.get("format")
    if not isinstance(described, dict):
        raise RenderError("FFprobe did not return the output container format.")
    name = str(described.get("format_name") or "")
    tags = described.get("tags") if isinstance(described.get("tags"), dict) else {}
    brand = str(tags.get("major_brand") or "").strip().lower()
    suffix = destination.suffix.lower()
    if suffix == ".mkv":
        matched = "matroska" in name
    elif suffix == ".mov":
        matched = brand == "qt"
    elif suffix == ".mp4":
        matched = ("mp4" in name or "mov" in name or "isom" in name) and brand != "qt"
    else:
        matched = False
    if not matched:
        raise RenderError(
            f"The output container does not match {suffix or 'the destination'}: "
            f"format={name or 'unknown'}, major_brand={brand or 'unknown'}."
        )


def _probe_complete_h264(
    ffprobe: str | Path, path: Path, *,
    width: int, height: int, fps: int, frame_count: int,
    cancel_event: Event, count_packets: bool,
    stream_format: str = "h264",
) -> None:
    if cancel_event.is_set():
        raise RenderCancelledError("Native GPU export was cancelled.")
    counter = "nb_read_packets" if count_packets else "nb_read_frames"
    try:
        arguments = [
            str(ffprobe), "-v", "error", "-f", stream_format,
            "-count_packets" if count_packets else "-count_frames",
            "-show_entries", f"stream=codec_name,width,height,{counter},has_b_frames",
            "-of", "json", str(path),
        ]
        # Keep the duration-scaled timeout for older workers that need decoding.
        process = run_probe(arguments, cancel_event=cancel_event,
                            timeout=max(180, 2 * frame_count / fps))
    except CancelledError as exc:
        raise RenderCancelledError("Native GPU export was cancelled.") from exc
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RenderError(f"Cannot probe the native GPU {stream_format} stream: {exc}") from exc
    if process.returncode != 0 or process.stderr.strip():
        raise RenderError(
            f"FFprobe could not verify the native GPU {stream_format} stream: "
            + process.stderr.decode("utf-8", "replace")[-500:]
        )
    try:
        stream, = json.loads(process.stdout)["streams"]
        if not isinstance(stream, dict):
            raise ValueError("stream must be an object")
        counted = int(stream[counter])
    except (ValueError, KeyError, TypeError) as exc:
        raise RenderError(f"Native {stream_format} stream metadata is invalid.") from exc
    # The worker verifies one synchronous encoder output per submitted PTS.
    # With its write-time hash verified, ffprobe only needs to confirm the
    # number of parsed access units and reject reordered (B-frame) output.
    # Annex-B carries no timestamps. The muxer assigns CFR PTS at the
    # requested FPS, and the final container check verifies the timeline.
    if (stream.get("codec_name") != stream_format
            or stream.get("width") != width
            or stream.get("height") != height
            or counted != frame_count
            or stream.get("has_b_frames") != 0):
        raise RenderError(
            f"Native GPU {stream_format} does not match the complete playlist: "
            f"{counted}/{frame_count} frames, "
            f"{stream.get('width')}x{stream.get('height')}."
        )


def _verify_h264_bytes(path: Path, report: dict, cancel_event: Event) -> bool:
    """Check the complete on-disk stream against the encoder's write-time hash."""
    if "h264_sha256" not in report:
        return False  # Older workers keep the full decode check.
    expected = report["h264_sha256"]
    size = report.get("compressed_h264_bytes")
    if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise RenderError("The native GPU production report has an invalid H264 checksum.")
    try:
        if type(size) is not int or size <= 0 or path.stat().st_size != size:
            raise RenderError("Native GPU H264 size differs from the encoder report.")
        digest = sha256()
        with path.open("rb") as stream:
            while not cancel_event.is_set() and (chunk := stream.read(4 * 1024 * 1024)):
                digest.update(chunk)
    except OSError as exc:
        raise RenderError(f"Cannot verify native GPU H264 bytes: {exc}") from exc
    if cancel_event.is_set():
        raise RenderCancelledError("Native GPU export was cancelled.")
    if digest.hexdigest() != expected:
        raise RenderError("Native GPU H264 checksum differs from the encoder report.")
    return True


def finalize_native_gpu_mp4(
    renderer: FFmpegRenderer, *, h264_path: Path, gpu_report_path: Path,
    prepared_audio_path: Path, tracks: list["PlaylistTrack"],
    compiled_plan: "CompiledRenderPlan", output_path: Path,
    settings: RenderSettings, ffprobe: str | Path = "ffprobe",
    metadata: ExportMetadata | None = None,
    cancel_event: Event | None = None,
    progress_callback: "Callable[[str, float, str], None] | None" = None,
    storage_path_callback=None,
    staging_job_id: str | None = None,
) -> RenderResult:
    """Mux a complete GPU elementary stream and prepared AAC into MP4, MOV, or MKV.

    The same FFmpegRenderer.render production code performs metadata, chapters,
    audio muxing, temporary output staging, cancellation and final validation.
    Rendering stays on the GPU. The elementary stream is already encoded, so
    this step only muxes. A directly selected encoder is not replaced here.
    Cancellation is honored until the final publication attempt. Once the
    exclusive rename/link succeeds, the container is committed and late
    cancellation or a completion notification failure cannot undo it.
    """
    cancel_event = cancel_event or Event()
    if cancel_event.is_set():
        raise RenderCancelledError("Native GPU export was cancelled.")
    if settings.video_codec not in NATIVE_VIDEO_ENCODERS:
        raise RenderError(
            f"The selected encoder '{settings.video_codec}' is not supported for Rust GPU export."
        )
    stream_format = elementary_stream_format(settings.video_codec)
    renderer._validate_settings(settings)
    if compiled_plan is None or compiled_plan.duration_seconds <= 0:
        raise RenderError("Native GPU export requires the compiled playlist plan.")
    if (not tracks or any(not track.enabled or track.duration_seconds <= 0 for track in tracks)):
        raise RenderError("Native GPU export requires valid enabled playlist tracks.")
    video = Path(h264_path)
    if not video.is_file() or video.is_symlink() or video.suffix.lower() != f".{stream_format}":
        raise RenderError("A complete .h264 or .hevc native GPU file is required.")
    audio = Path(prepared_audio_path)
    if not audio.is_file() or audio.is_symlink():
        raise RenderError("The prepared export soundtrack is missing.")
    duration = compiled_plan.duration_seconds
    # Include every frame whose start is inside the playlist, even when the
    # audio ends partway through that frame. The audio keeps its exact length.
    expected_frames = math.ceil(duration * settings.fps - 1e-9)
    report = _load_native_production_report(
        Path(gpu_report_path), video_path=video,
        width=settings.output_width, height=settings.output_height,
        fps=settings.fps, total_frames=expected_frames, duration_seconds=duration,
    )
    reported_encoder = report.get("video_encoder", "nvenc")
    if reported_encoder == "nvenc":
        if settings.video_codec != "h264_nvenc":
            raise RenderError(
                "The native worker used in-process NVENC H.264, not the selected "
                f"encoder '{settings.video_codec}'."
            )
    elif not (isinstance(reported_encoder, str) and reported_encoder.startswith("ffmpeg:")
              and reported_encoder.split(":", 1)[1] == settings.video_codec):
        raise RenderError(
            f"The selected encoder '{settings.video_codec}' was not used "
            f"(worker reported {reported_encoder})."
        )
    codec_label = "HEVC" if stream_format == "hevc" else "H.264"
    if progress_callback is not None:
        progress_callback(f"Checking {codec_label} video", 0.10,
                          "Checking encoded video integrity and packet count" if "h264_sha256" in report
                          else "Reading the encoded video and checking its frame count")
    count_packets = _verify_h264_bytes(video, report, cancel_event)
    _probe_complete_h264(
        ffprobe, video,
        width=settings.output_width, height=settings.output_height,
        fps=settings.fps, frame_count=expected_frames, cancel_event=cancel_event,
        count_packets=count_packets, stream_format=stream_format,
    )
    if cancel_event.is_set():
        raise RenderCancelledError("Native GPU export was cancelled.")
    target = Path(output_path).expanduser().resolve()
    if target.suffix.lower().lstrip(".") not in VIDEO_FORMATS:
        raise RenderError("Native GPU finalization requires an MP4, MOV, or MKV destination.")
    try:
        video_muxer(target)
    except ValueError as error:
        raise RenderError(str(error)) from error
    label = _container_label(target)
    target.parent.mkdir(parents=True, exist_ok=True)

    def mux_progress(stage: str, fraction: float, message: str) -> None:
        if progress_callback is not None and stage == "Finalizing export":
            progress_callback(f"Saving {label}", 0.20 + 0.65 * fraction,
                              f"Writing the {label} file" if message == "Finishing the MP4 file" else message)

    # Same filesystem: preserve an existing destination until all checks pass.
    job_id = staging_job_id if staging_job_id is not None else uuid4().hex
    with tempfile.TemporaryDirectory(prefix=".mms-native-mux-", dir=target.parent) as staging, native_child_scope(Path(staging), job_id):
        record_native_staging_process(Path(staging), job_id=job_id)
        if storage_path_callback is not None:
            storage_path_callback("output", Path(staging))
        staged = Path(staging) / f"complete{target.suffix.lower()}"
        try:
            if progress_callback is not None:
                progress_callback(f"Saving {label}", 0.20, "Muxing prepared video and audio")
            if cancel_event.is_set():
                raise RenderCancelledError("Native GPU export was cancelled.")
            result = renderer.render(
                PreparedVideoInput(
                    path=video, duration_seconds=duration,
                    width=settings.output_width, height=settings.output_height,
                    fps=settings.fps, ready_for_mux=True, encoded_codec=settings.video_codec,
                ),
                tracks, staged, settings,
                progress_callback=mux_progress, cancel_event=cancel_event,
                visualizers=[], static_layers=[], video_clips=[],
                metadata=metadata, compiled_plan=compiled_plan,
                prepared_audio_path=audio,
            )
            if cancel_event.is_set():
                raise RenderCancelledError("Native GPU export was cancelled.")
            if progress_callback is not None:
                progress_callback(f"Checking {label}", 0.90,
                                  "Checking video and audio timing before publishing the file")
            if cancel_event.is_set():
                raise RenderCancelledError("Native GPU export was cancelled.")
            probe = run_probe([
                str(ffprobe), "-v", "error", "-show_entries",
                "format=format_name,duration:format_tags=major_brand:"
                "stream=codec_type,codec_name,width,height,pix_fmt,color_range,color_space,"
                "nb_frames,avg_frame_rate,start_time,duration,has_b_frames,start_pts,duration_ts,time_base",
                "-of", "json", str(staged),
            ], cancel_event=cancel_event, timeout=30)
            if cancel_event.is_set():
                raise RenderCancelledError("Native GPU export was cancelled.")
            # With -v error, stderr indicates a damaged or unreadable stream
            # even if ffprobe still managed to return metadata and exit zero.
            if probe.returncode != 0 or probe.stderr.strip():
                raise RenderError(
                    f"FFprobe could not verify the native GPU {label}: "
                    + (probe.stderr.decode("utf-8", "replace").strip()[-500:]
                       or f"exit code {probe.returncode}")
                )
            payload = json.loads(probe.stdout)
            _require_container(payload, staged)
            streams = payload["streams"]
            if not isinstance(streams, list) or any(not isinstance(s, dict) for s in streams):
                raise ValueError(f"{label} streams must be objects")
            v, = [s for s in streams if s.get("codec_type") == "video"]
            a, = [s for s in streams if s.get("codec_type") == "audio"]
            counted_frames = _optional_int(v.get("nb_frames"))
            if counted_frames is None:
                if progress_callback is not None:
                    progress_callback(
                        f"Checking {label}", 0.94,
                        "Container omitted the frame count; decoding packets and timestamps",
                    )
                counted = run_probe([
                    str(ffprobe), "-v", "error", "-select_streams", "v:0",
                    "-count_frames", "-count_packets",
                    "-show_entries",
                    "stream=nb_read_frames,nb_read_packets,avg_frame_rate,start_time,duration,"
                    "start_pts,duration_ts,time_base",
                    "-of", "json", str(staged),
                ], cancel_event=cancel_event, timeout=max(60, 2 * expected_frames / settings.fps))
                if counted.returncode != 0 or counted.stderr.strip():
                    raise RenderError(
                        f"FFprobe could not count {label} frames: "
                        + (counted.stderr.decode("utf-8", "replace").strip()[-500:]
                           or f"exit code {counted.returncode}")
                    )
                counted_payload = json.loads(counted.stdout)
                counted_stream, = counted_payload["streams"]
                counted_frames = _optional_int(counted_stream.get("nb_read_frames"))
                packet_count = _optional_int(counted_stream.get("nb_read_packets"))
                if counted_frames is None or packet_count != counted_frames:
                    raise RenderError(
                        f"{label} frame count is not reliable: "
                        f"decoded={counted_frames}, packets={packet_count}."
                    )
                for field in ("duration", "start_time", "avg_frame_rate", "start_pts", "duration_ts", "time_base"):
                    if v.get(field) in (None, "N/A", "") and counted_stream.get(field) not in (None, "N/A", ""):
                        v[field] = counted_stream[field]
                packets = run_probe([
                    str(ffprobe), "-v", "error", "-select_streams", "v:0",
                    "-show_entries", "packet=pts_time,dts_time",
                    "-read_intervals", "%+#1",
                    "-of", "json", str(staged),
                ], cancel_event=cancel_event, timeout=30)
                if packets.returncode != 0 or packets.stderr.strip():
                    raise RenderError(
                        f"FFprobe could not read the first {label} video packet: "
                        + (packets.stderr.decode("utf-8", "replace").strip()[-500:]
                           or f"exit code {packets.returncode}")
                    )
                first_packets = json.loads(packets.stdout).get("packets") or []
                if not first_packets:
                    raise RenderError(f"{label} has no readable video packet timestamps.")
                first = first_packets[0]
                pts = _optional_float(first.get("pts_time"))
                dts = _optional_float(first.get("dts_time"))
                if pts is None or dts is None or abs(pts) > 1e-4 or abs(dts) > 1e-4:
                    raise RenderError(f"The first {label} video packet does not start at PTS/DTS 0.")
            video_duration = _optional_float(v.get("duration"))
            if video_duration is None and counted_frames:
                # A container duration can include a longer audio tail. The
                # decoded frame count is the video timeline.
                video_duration = counted_frames / settings.fps
            audio_duration = _optional_float(a.get("duration"))
            video_start = _optional_float(v.get("start_time"))
            audio_start = _optional_float(a.get("start_time"))
            if audio_duration is None:
                _first_pts, _first_dts, _last_pts, _last_dts, audio_end = _packet_span(
                    ffprobe, staged, "a:0", cancel_event,
                )
                if audio_start is None:
                    audio_start = _first_pts
                if audio_duration is None and audio_start is not None:
                    audio_duration = audio_end - audio_start
            rate_matches = _frame_rate_matches(
                v.get("avg_frame_rate"), settings.fps, expected_frames, video_duration,
            )
            timestamps_match = _timestamps_match(v, settings.fps, expected_frames)
            pixel_format = v.get("pix_fmt")
            # yuvj420p is full-range 4:2:0. NVENC tags it that way for full-range
            # sources. It is the same layout as yuv420p, not a timeline failure.
            if (v.get("codec_name") != stream_format
                    or v.get("width") != settings.output_width
                    or v.get("height") != settings.output_height
                    or counted_frames != expected_frames
                    or not rate_matches
                    or video_duration is None or video_duration <= 0
                    or video_start is None or abs(video_start) > 1e-6
                    or abs(video_duration - expected_frames / settings.fps) > 1 / settings.fps
                    or not timestamps_match
                    or (pixel_format not in (None, "N/A", "", "yuv420p", "yuvj420p", "nv12"))
                    or _optional_int(v.get("has_b_frames")) not in (None, 0)
                    or a.get("codec_name") != "aac"
                    or audio_duration is None or audio_duration <= 0
                    # Permit AAC priming, but never publish equal-duration
                    # streams whose timestamps shift the soundtrack.
                    or audio_start is None or abs(audio_start) > 0.05
                    or abs(audio_duration - duration) > max(0.12, 2 / settings.fps)
                    or abs(audio_start + audio_duration - duration) > max(0.12, 2 / settings.fps)):
                raise RenderError("Native GPU output does not match the CFR video/audio timeline.")
            if cancel_event.is_set():
                raise RenderCancelledError("Native GPU export was cancelled.")
            # Commit point: cancellation is cooperative, not atomic with the
            # filesystem call. If publication wins the race, keep the MP4
            # and return success; never unlink a published destination.
            # Windows rename refuses replacement; other hosts use an exclusive link.
            if os.name == "nt":
                staged.rename(target)
            else:
                os.link(staged, target)
            if progress_callback is not None:
                try:
                    progress_callback("Complete", 1.0, "Export completed")
                except Exception:
                    logging.getLogger(__name__).exception(
                        "Native MP4 was published but completion notification failed"
                    )
            return replace(result, output_path=target)
        except CancelledError as exc:
            raise RenderCancelledError("Native GPU export was cancelled.") from exc
        except (OSError, ValueError, KeyError, TypeError, ZeroDivisionError, OverflowError,
                subprocess.TimeoutExpired) as exc:
            raise RenderError(f"Cannot finalize native GPU MP4: {exc}") from exc
