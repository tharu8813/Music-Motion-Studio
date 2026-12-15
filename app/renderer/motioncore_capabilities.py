"""MotionCore rendering-device and video-encoder capability separation (STEP 4).

Rendering device availability (Direct3D 11 hardware GPU vs WARP software
compositing) and video encoder availability (NVENC, Intel QSV, AMD AMF,
CPU libx264/libx265) are probed independently. Detecting a GPU vendor never
implies its hardware encoder is usable; each FFmpeg encoder is verified via a
short real encoding probe.
"""
from __future__ import annotations

from concurrent.futures import CancelledError
from dataclasses import dataclass
from pathlib import Path
import subprocess
from threading import Event

from app.renderer.ffmpeg_renderer import RenderCancelledError
from app.utils.cancellable_subprocess import run_probe


VENDOR_NAMES: dict[int, str] = {
    0x10DE: "NVIDIA",
    0x1002: "AMD",
    0x1022: "AMD",
    0x8086: "Intel",
    0x1414: "Microsoft WARP",
}

PROBE_ENCODERS: tuple[tuple[str, list[str]], ...] = (
    ("h264_nvenc", ["-c:v", "h264_nvenc", "-preset", "p3", "-cq", "20", "-bf", "0", "-pix_fmt", "nv12"]),
    ("hevc_nvenc", ["-c:v", "hevc_nvenc", "-preset", "p3", "-cq", "20", "-bf", "0", "-pix_fmt", "nv12"]),
    ("h264_qsv", ["-c:v", "h264_qsv", "-preset", "medium", "-global_quality", "20", "-look_ahead", "0", "-bf", "0", "-pix_fmt", "nv12"]),
    ("hevc_qsv", ["-c:v", "hevc_qsv", "-preset", "medium", "-global_quality", "20", "-look_ahead", "0", "-bf", "0", "-pix_fmt", "nv12"]),
    ("h264_amf", ["-c:v", "h264_amf", "-usage", "transcoding", "-quality", "balanced", "-rc", "cqp", "-qp_i", "20", "-qp_p", "20", "-bf", "0", "-pix_fmt", "nv12"]),
    ("hevc_amf", ["-c:v", "hevc_amf", "-usage", "transcoding", "-quality", "balanced", "-rc", "cqp", "-qp_i", "20", "-qp_p", "20", "-bf", "0", "-pix_fmt", "nv12"]),
    ("libx264", ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-bf", "0", "-pix_fmt", "nv12"]),
    ("libx265", ["-c:v", "libx265", "-preset", "veryfast", "-crf", "20", "-bf", "0", "-pix_fmt", "nv12"]),
)


@dataclass(frozen=True, slots=True)
class RenderAdapterInfo:
    name: str
    vendor_id: int
    vendor_name: str
    device_id: int
    luid: int
    dedicated_video_memory_mb: int


@dataclass(frozen=True, slots=True)
class EncoderProbeResult:
    codec: str
    available: bool
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class MotionCoreCapabilityReport:
    compositor_backend: str
    selected_adapter_name: str
    hardware_adapters: tuple[RenderAdapterInfo, ...]
    encoders: tuple[EncoderProbeResult, ...]
    selected_encoder: str | None
    selection_mode: str


def vendor_label(vendor_id: int) -> str:
    return VENDOR_NAMES.get(vendor_id, f"Vendor 0x{vendor_id:04X}")


def parse_adapter_list(raw_adapters: list[dict] | tuple[dict, ...]) -> tuple[RenderAdapterInfo, ...]:
    parsed: list[RenderAdapterInfo] = []
    for item in raw_adapters:
        vendor_id = int(item.get("vendor_id", 0))
        parsed.append(RenderAdapterInfo(
            name=str(item.get("name") or "Unknown adapter"),
            vendor_id=vendor_id,
            vendor_name=vendor_label(vendor_id),
            device_id=int(item.get("device_id", 0)),
            luid=int(item.get("luid", 0)),
            dedicated_video_memory_mb=int(item.get("dedicated_video_memory_mb", 0)),
        ))
    return tuple(parsed)


def _cancellable_encoder_probe(ffmpeg: str, arguments: list[str], cancel_event: Event | None) -> str | None:
    """Short 8-frame encode probe with bounded timeout and clean process kill on cancel."""
    try:
        completed = run_probe(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
             "-f", "lavfi", "-i", "color=c=gray:s=320x180:r=30", "-frames:v", "8",
             *arguments, "-f", "null", "-"],
            cancel_event=cancel_event or Event(), timeout=15, output_limit=8192,
        )
    except CancelledError as error:
        raise RenderCancelledError("MotionCore encoder probe was cancelled.") from error
    except (OSError, subprocess.TimeoutExpired) as error:
        return str(error)
    if completed.returncode == 0:
        return None
    detail = completed.stderr.decode("utf-8", "replace").strip()
    return detail[-500:] or f"FFmpeg exited with code {completed.returncode}."


def probe_ffmpeg_encoders(
    ffmpeg: str | Path, *, codecs: tuple[str, ...] | None = None, cancel_event: Event | None = None,
) -> tuple[EncoderProbeResult, ...]:
    """Verify each requested encoder via a short real 8-frame FFmpeg encode."""
    wanted = set(codecs) if codecs is not None else None
    results: list[EncoderProbeResult] = []
    for codec, args in PROBE_ENCODERS:
        if wanted is not None and codec not in wanted:
            continue
        detail = _cancellable_encoder_probe(str(ffmpeg), args, cancel_event)
        results.append(EncoderProbeResult(codec=codec, available=detail is None, detail=detail))
    return tuple(results)


def choose_encoder(
    probes: tuple[EncoderProbeResult, ...],
    *,
    requested_codec: str | None = None,
    selection_mode: str = "auto",
) -> str:
    """Resolve an encoder without silently replacing explicit user selections."""
    by_name = {entry.codec: entry for entry in probes}
    if selection_mode in {"explicit", "nvenc"}:
        if not requested_codec:
            raise RuntimeError("Explicit encoder selection requires a codec name.")
        entry = by_name.get(requested_codec)
        if entry is None:
            raise RuntimeError(f"Unknown MotionCore encoder: {requested_codec}")
        if not entry.available:
            raise RuntimeError(
                f"The selected encoder '{requested_codec}' cannot be used on this PC. "
                f"{entry.detail or 'Probe failed.'}"
            )
        return entry.codec
    # Automatic mode: prefer verified hardware H.264, then CPU libx264, then HEVC.
    for candidate in ("h264_nvenc", "h264_qsv", "h264_amf", "libx264", "hevc_nvenc", "hevc_qsv", "hevc_amf", "libx265"):
        entry = by_name.get(candidate)
        if entry is not None and entry.available:
            return entry.codec
    raise RuntimeError("No usable MotionCore video encoder was found on this PC.")
