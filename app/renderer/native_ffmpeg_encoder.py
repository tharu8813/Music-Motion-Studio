"""H.264 encoder choice for Rust GPU exports on GPUs without NVENC.

The native worker composites on any Direct3D 11 GPU (NVIDIA, AMD, Intel).
NVIDIA cards encode with NVENC inside the worker. Other GPUs hand finished
NV12 frames to FFmpeg, using the first hardware encoder that actually works on
this PC (Intel Quick Sync, AMD AMF, Windows Media Foundation) and libx264 only
when none does.
"""
from __future__ import annotations

from functools import lru_cache
import json
from pathlib import Path
import subprocess

from app.utils.subprocess_utils import hidden_process_kwargs


# Automatic quality (CQ 0) maps to a visually transparent constant quality.
_DEFAULT_QUALITY = 20


def _candidates(quality: int, bitrate: int) -> tuple[tuple[str, list[str]], ...]:
    q = str(quality)
    common = ["-bf", "0", "-pix_fmt", "nv12"]
    return (
        ("h264_qsv", ["-c:v", "h264_qsv", "-preset", "medium", "-global_quality", q,
                      "-look_ahead", "0", *common]),
        ("h264_amf", ["-c:v", "h264_amf", "-usage", "transcoding", "-quality", "balanced",
                      "-rc", "cqp", "-qp_i", q, "-qp_p", q, *common]),
        # Media Foundation drivers do not reliably honor a quality mode (one
        # produced a tenth of the expected size), so give it a bitrate.
        ("h264_mf", ["-c:v", "h264_mf", "-hw_encoding", "1", "-rate_control", "pc_vbr",
                     "-b:v", str(bitrate), "-maxrate", str(bitrate * 3 // 2), *common]),
        ("libx264", ["-c:v", "libx264", "-preset", "veryfast", "-crf", q, *common]),
    )


def _works(ffmpeg: str, arguments: list[str]) -> bool:
    try:
        completed = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
             "-f", "lavfi", "-i", "color=c=gray:s=320x180:r=30", "-frames:v", "8",
             *arguments, "-f", "null", "-"],
            capture_output=True, timeout=20, check=False, **hidden_process_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return completed.returncode == 0


def _bitrate(width: int, height: int, fps: int, quality: int) -> int:
    # ~0.15 bit per pixel at quality 20 (18.7 Mbit/s at 1080p60), halving
    # every 6 quality steps like x264's CRF scale.
    return max(2_000_000, round(width * height * fps * 0.15 * 2 ** ((20 - quality) / 6)))


@lru_cache(maxsize=8)
def _select(ffmpeg: str, quality: int, bitrate: int) -> tuple[str, ...]:
    for _name, arguments in _candidates(quality, bitrate):
        if _works(ffmpeg, arguments):
            return tuple(arguments)
    raise RuntimeError("FFmpeg has no usable H.264 encoder on this PC.")


def ffmpeg_encoder_arguments(ffmpeg: str | Path, native_cq: int = 0, *,
                             width: int = 1920, height: int = 1080, fps: int = 60) -> list[str]:
    """Native worker CLI options for its non-NVENC FFmpeg encoder."""
    quality = native_cq if native_cq else _DEFAULT_QUALITY
    selected = _select(str(ffmpeg), quality, _bitrate(width, height, fps, quality))
    return ["--ffmpeg", str(ffmpeg), "--ffmpeg-encoder-args", json.dumps(list(selected))]
