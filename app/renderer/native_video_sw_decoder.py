"""FFmpeg software video probe and SDR 8-bit CFR normalizer for MotionCore.

Direct DXVA/Media Foundation decoding in the native worker accepts progressive
SDR 8-bit H.264 in MP4/MOV/M4V with CFR timing, zero start time and no rotation
side data. Other SDR 8-bit codecs (HEVC, VP9, AV1, MPEG-4, etc.), containers
(MKV, WebM, AVI, etc.), VFR streams, rotation metadata, or non-4:2:0 SDR pixel
formats are decoded in software by FFmpeg into an isolated staging H.264 CFR
MP4 inside the export temporary directory.

HDR and >8-bit inputs remain explicitly rejected (fail-closed) until a
dedicated color-space and tone-mapping pipeline is implemented.
"""
from __future__ import annotations

from concurrent.futures import CancelledError
from dataclasses import dataclass
from fractions import Fraction
import hashlib
import json
from math import isfinite
from pathlib import Path
import re
import subprocess

from app.renderer.ffmpeg_renderer import RenderCancelledError, RenderError
from app.utils.cancellable_subprocess import run_probe


_DIRECT_DXVA_SUFFIXES = frozenset({".mp4", ".mov", ".m4v"})
_SUPPORTED_SW_VIDEO_SUFFIXES = frozenset({
    ".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi", ".ts", ".m2ts", ".flv", ".wmv", ".mpg", ".mpeg",
})
_HDR_TRANSFERS = frozenset({"smpte2084", "arib-std-b67", "smpte428", "smpte428_1", "log", "log_sqrt", "iec61966-2-4"})
_HDR_PRIMARIES = frozenset({"bt2020"})
_HDR_COLOR_SPACES = frozenset({"bt2020nc", "bt2020c", "ictcp"})
_HIGH_BIT_DEPTH_PIX_FMT = re.compile(r"(?:10|12|14|16|f32|p010|p016|xyz12)", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class VideoStreamInfo:
    """Probed metadata for a single video stream."""

    path: Path
    codec_name: str
    pix_fmt: str
    width: int
    height: int
    duration: float
    r_frame_rate: Fraction | None
    avg_frame_rate: Fraction | None
    field_order: str | None
    sample_aspect_ratio: str | None
    color_space: str | None
    color_transfer: str | None
    color_primaries: str | None
    color_range: str | None
    rotation: int
    start_time: float
    is_vfr: bool
    is_hdr: bool
    is_high_bit_depth: bool
    is_hdr_or_high_bit_depth: bool
    is_direct_dxva_compatible: bool


def _parse_rate(raw: str | None) -> Fraction | None:
    if not raw or raw in {"0/0", "N/A"}:
        return None
    try:
        value = Fraction(raw)
        return value if value > 0 else None
    except (ValueError, ZeroDivisionError):
        return None


def _is_hdr(color_space: str | None, color_transfer: str | None, color_primaries: str | None) -> bool:
    if color_transfer and color_transfer.lower() in _HDR_TRANSFERS:
        return True
    if color_primaries and color_primaries.lower() in _HDR_PRIMARIES:
        return True
    if color_space and color_space.lower() in _HDR_COLOR_SPACES:
        return True
    return False


def _is_high_bit_depth(pix_fmt: str) -> bool:
    return bool(_HIGH_BIT_DEPTH_PIX_FMT.search(pix_fmt or ""))


def _is_hdr_or_high_bit_depth(
    pix_fmt: str, color_space: str | None, color_transfer: str | None, color_primaries: str | None,
) -> bool:
    return _is_hdr(color_space, color_transfer, color_primaries) or _is_high_bit_depth(pix_fmt)


def _is_vfr_from_packets(probe: Path | str, path: Path, cancel) -> bool:
    """Inspect up to 30 video packets to catch VFR even when header rates match."""
    try:
        result = run_probe([
            str(probe), "-v", "error", "-select_streams", "v:0",
            "-read_intervals", "%+#30",
            "-show_entries", "packet=pts_time,duration_time",
            "-of", "json", str(path),
        ], cancel_event=cancel, timeout=10, output_limit=65536)
        if result.returncode != 0:
            return False
        packets = json.loads(result.stdout).get("packets") or []
        if len(packets) < 4:
            return False
        pts_values: list[float] = []
        for pkt in packets:
            raw_pts = pkt.get("pts_time")
            if raw_pts not in (None, "N/A"):
                pts_values.append(float(raw_pts))
        if len(pts_values) < 4:
            return False
        pts_values.sort()
        deltas = [b - a for a, b in zip(pts_values, pts_values[1:]) if b > a + 1e-6]
        if len(deltas) < 3:
            return False
        median_delta = sorted(deltas)[len(deltas) // 2]
        if median_delta <= 0:
            return False
        # Flag VFR if any frame step deviates by more than 10% from median cadence.
        return any(abs(delta - median_delta) / median_delta > 0.10 for delta in deltas)
    except CancelledError as error:
        raise RenderCancelledError("MotionCore export was cancelled.") from error
    except (ValueError, TypeError, KeyError, OSError, subprocess.TimeoutExpired):
        return False


def _is_vfr(r_rate: Fraction | None, avg_rate: Fraction | None) -> bool:
    if r_rate is None or avg_rate is None or avg_rate <= 0:
        return False
    ratio = float(r_rate / avg_rate)
    return abs(ratio - 1.0) > 0.02


def probe_video_stream(probe: Path | str, path: Path, cancel, *, check_packet_vfr: bool = True) -> VideoStreamInfo:
    """Inspect a local video file with FFprobe and classify DXVA vs SW decode."""
    try:
        result = run_probe([
            str(probe), "-v", "error", "-select_streams", "v:0",
            "-show_entries",
            "stream=codec_name,pix_fmt,width,height,sample_aspect_ratio,field_order,"
            "color_space,color_transfer,color_primaries,color_range,start_time,duration,"
            "r_frame_rate,avg_frame_rate:stream_side_data=rotation:format=duration",
            "-of", "json", str(path),
        ], cancel_event=cancel, timeout=15)
        if result.returncode:
            raise ValueError("Could not read media metadata")
        payload = json.loads(result.stdout)
        streams = payload.get("streams") or []
        if not streams:
            raise ValueError("No video stream found")
        video = streams[0]
        codec_name = str(video["codec_name"]).lower()
        pix_fmt = str(video.get("pix_fmt") or "").lower()
        width = int(video["width"])
        height = int(video["height"])
        raw_duration = video.get("duration") or (payload.get("format") or {}).get("duration")
        if raw_duration in (None, "N/A"):
            raise ValueError("Video duration is unavailable")
        duration = float(Fraction(str(raw_duration)))
        if not (isfinite(duration) and 0 < duration <= 86400):
            raise ValueError("Video duration is out of range")
        if not (0 < width <= 3840 and 0 < height <= 3840 and width * height <= 3840 * 2160):
            raise ValueError("Video dimensions are out of supported range")
        r_rate = _parse_rate(video.get("r_frame_rate"))
        avg_rate = _parse_rate(video.get("avg_frame_rate"))
        field_order = video.get("field_order")
        sar = video.get("sample_aspect_ratio")
        color_space = video.get("color_space")
        color_transfer = video.get("color_transfer")
        color_primaries = video.get("color_primaries")
        color_range = video.get("color_range")
        rotations = [int(item.get("rotation", 0)) for item in video.get("side_data_list", ()) if "rotation" in item]
        rotation = rotations[0] if rotations else 0
        start_time = float(video.get("start_time") or 0.0)
        hdr = _is_hdr(color_space, color_transfer, color_primaries)
        high_bit = _is_high_bit_depth(pix_fmt)
        hdr_or_high_bit = hdr or high_bit
        vfr = _is_vfr(r_rate, avg_rate)
        if not vfr and check_packet_vfr and path.suffix.lower() in _DIRECT_DXVA_SUFFIXES and codec_name == "h264":
            vfr = _is_vfr_from_packets(probe, path, cancel)
        direct_dxva = (
            path.suffix.lower() in _DIRECT_DXVA_SUFFIXES
            and not hdr_or_high_bit
            and not vfr
            and codec_name == "h264"
            and pix_fmt in {"yuv420p", "yuvj420p"}
            and width % 2 == 0 and height % 2 == 0
            and field_order in (None, "unknown", "progressive")
            and sar in (None, "N/A", "1:1")
            and color_space in (None, "unknown", "bt709", "smpte170m", "bt470bg")
            and color_transfer in (None, "unknown", "bt709", "smpte170m", "bt470bg")
            and color_range in (None, "unknown", "tv", "pc")
            and rotation == 0
            and abs(start_time) < 1e-6
        )
        return VideoStreamInfo(
            path=path,
            codec_name=codec_name,
            pix_fmt=pix_fmt,
            width=width,
            height=height,
            duration=duration,
            r_frame_rate=r_rate,
            avg_frame_rate=avg_rate,
            field_order=field_order,
            sample_aspect_ratio=sar,
            color_space=color_space,
            color_transfer=color_transfer,
            color_primaries=color_primaries,
            color_range=color_range,
            rotation=rotation,
            start_time=start_time,
            is_vfr=vfr,
            is_hdr=hdr,
            is_high_bit_depth=high_bit,
            is_hdr_or_high_bit_depth=hdr_or_high_bit,
            is_direct_dxva_compatible=direct_dxva,
        )
    except CancelledError as error:
        raise RenderCancelledError("MotionCore export was cancelled.") from error
    except (ValueError, TypeError, KeyError, ZeroDivisionError, OSError, subprocess.TimeoutExpired) as error:
        raise RenderError(f"Could not inspect video stream in {path.name}: {error}") from error


def supports_sw_video_container(path: Path) -> bool:
    return path.suffix.lower() in _SUPPORTED_SW_VIDEO_SUFFIXES


_SUPPORTED_HDR_TONEMAP_TRANSFERS = frozenset({"smpte2084", "arib-std-b67"})


def _can_tonemap_hdr(info: VideoStreamInfo) -> bool:
    """Only PQ (smpte2084) and HLG (arib-std-b67) have a defined SDR tone-map."""
    transfer = (info.color_transfer or "").lower()
    return transfer in _SUPPORTED_HDR_TONEMAP_TRANSFERS


def normalize_video_to_sdr_cfr_h264(
    ffmpeg: Path | str,
    info: VideoStreamInfo,
    staging_dir: Path,
    *,
    target_fps: int,
    cancel,
) -> Path:
    """Decode a video with FFmpeg software decode to SDR 8-bit CFR H.264 MP4.

    - Normalizes non-H.264 codecs, non-MP4 containers, VFR timing, rotation side
      data, non-zero start times, odd dimensions, SDR 10-bit, and non-4:2:0 SDR.
    - For supported HDR transfers (PQ ``smpte2084`` and HLG ``arib-std-b67``),
      applies explicit linear-light BT.709 Hable tone-mapping via ``zscale`` and
      ``tonemap``. Unsupported/ambiguous HDR metadata fails closed.
    """
    if info.is_hdr and not _can_tonemap_hdr(info):
        raise RenderError(
            f"Unsupported HDR video metadata in {info.path.name} "
            f"(transfer={info.color_transfer}, primaries={info.color_primaries}, "
            f"space={info.color_space}). Only PQ (smpte2084) and HLG (arib-std-b67) "
            "can be tone-mapped to SDR."
        )
    if not supports_sw_video_container(info.path):
        raise RenderError(f"Unsupported video container for MotionCore: {info.path.name}")
    cfr_fps = max(1, min(60, int(target_fps)))
    stat = info.path.stat()
    hdr_tag = "hdr-tonemap" if info.is_hdr else "sdr"
    digest = hashlib.sha256(
        f"{info.path.resolve()}|{stat.st_size}|{stat.st_mtime_ns}|{info.width}x{info.height}|{cfr_fps}|{hdr_tag}".encode("utf-8")
    ).hexdigest()[:12]
    staged = staging_dir / f"sw-norm-{digest}.mp4"
    if staged.is_file():
        return staged
    staging_dir.mkdir(parents=True, exist_ok=True)
    # Keep even dimensions within 4K (3840x2160 or 2160x3840) and square pixels; FFmpeg auto-rotates by default.
    max_w, max_h = (2160, 3840) if info.height > info.width else (3840, 2160)
    scale_chain = (
        "scale=trunc(iw*sar/2)*2:trunc(ih/2)*2,"
        f"scale='min({max_w},iw)':'min({max_h},ih)':force_original_aspect_ratio=decrease,"
        "scale=trunc(iw/2)*2:trunc(ih/2)*2,"
        "setsar=1"
    )
    if info.is_hdr:
        # Explicit linear-light Hable tone-mapping from PQ/HLG BT.2020 to BT.709 SDR.
        vf = (
            f"{scale_chain},"
            "zscale=t=linear:npl=100,format=gbrpf32le,"
            "zscale=p=bt709,tonemap=tonemap=hable:desat=0,"
            "zscale=t=bt709:m=bt709:r=tv,format=yuv420p"
        )
    else:
        vf = scale_chain
    command = [
        str(ffmpeg), "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-i", str(info.path),
        "-map", "0:v:0", "-an", "-sn", "-dn",
        "-vf", vf,
        "-fps_mode", "cfr", "-r", str(cfr_fps),
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "14", "-g", "15",
        "-pix_fmt", "yuv420p",
        "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
        "-movflags", "+faststart",
        str(staged),
    ]
    try:
        result = run_probe(command, cancel_event=cancel, timeout=300, output_limit=8192)
    except CancelledError as error:
        staged.unlink(missing_ok=True)
        raise RenderCancelledError("MotionCore export was cancelled.") from error
    except (OSError, subprocess.TimeoutExpired) as error:
        staged.unlink(missing_ok=True)
        raise RenderError(f"FFmpeg software video decoding failed for {info.path.name}: {error}") from error
    if result.returncode != 0 or not staged.is_file():
        staged.unlink(missing_ok=True)
        detail = result.stderr.decode("utf-8", errors="replace").strip()[-400:]
        raise RenderError(
            f"FFmpeg software video decoding failed for {info.path.name}: {detail or f'exit {result.returncode}'}"
        )
    return staged
