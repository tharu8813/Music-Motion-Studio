"""Adapt only the application's rawvideo input queue option to actual FFmpeg capability.

No version guessing, no retry of a running live encode. The tiny finite probe
uses the selected executable before FFmpeg opens any real Canvas pipes.
"""
from __future__ import annotations

import logging
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from threading import Event

from app.utils.cancellable_subprocess import run_probe

LOGGER = logging.getLogger(__name__)
_PREFIX = ("-thread_queue_size", "4", "-probesize", "32",
           "-analyzeduration", "0", "-f", "rawvideo")


def _queue_positions(arguments: list[str]) -> list[int]:
    # Match the full input layout emitted by PipedCanvasStream, not a loose
    # token substitution that could remove an output/muxer queue option.
    positions = []
    for index in range(len(arguments) - 15):
        block = arguments[index:index + 16]
        if (tuple(block[:8]) == _PREFIX
                and block[8] == "-pix_fmt" and block[9] in {"bgr0", "bgr24", "rgba"}
                and block[10] == "-video_size" and block[12] == "-framerate"
                and block[14] == "-i"
                and (block[15].startswith("\\\\.\\pipe\\") or block[15].endswith(".fifo"))):
            positions.append(index)
    return positions


def _probe(executable: str | Path, fixture: Path, queue: bool, cancelled: Event):
    return run_probe(
        [str(executable), "-nostdin", "-hide_banner", "-loglevel", "error",
         *(["-thread_queue_size", "4"] if queue else []),
         "-probesize", "32", "-analyzeduration", "0", "-f", "rawvideo",
         "-pix_fmt", "bgr0", "-video_size", "16x16", "-framerate", "30",
         "-i", str(fixture), "-frames:v", "3", "-f", "framemd5", "-"],
        cancel_event=cancelled, timeout=5, output_limit=65536,
    )


def _three_frames(result: subprocess.CompletedProcess) -> bool:
    return (result.returncode == 0
            and len(re.findall(rb"(?m)^\s*0,\s*\d+,", result.stdout)) == 3)


def adapt_rawvideo_input_queues(
    executable: str | Path, arguments: list[str], *, cancel_event: Event | None = None,
) -> list[str]:
    """Keep explicit queues unless rejection AND a successful default probe are proven.

    On an inconclusive probe retain the original command and its normal error
    handling. The Python producer queues, OS pipes and cancellation stay intact.
    FFmpeg's internal default queue size is not asserted here.
    """
    positions = _queue_positions(arguments)
    if not positions:
        return arguments
    cancelled = cancel_event if cancel_event is not None else Event()
    try:
        with TemporaryDirectory(prefix="mms-ffmpeg-queue-") as raw:
            fixture = Path(raw) / "frames.raw"
            fixture.write_bytes(bytes([0, 0, 255, 0]) * (16 * 16 * 3))
            explicit = _probe(executable, fixture, True, cancelled)
            if _three_frames(explicit):
                return arguments
            error = explicit.stderr.decode("utf-8", "replace").lower()
            if (explicit.returncode == 0 or "thread_queue_size" not in error
                    or "cannot be applied to input" not in error):
                LOGGER.warning("FFmpeg input queue probe inconclusive; retaining explicit queue")
                return arguments
            if not _three_frames(_probe(executable, fixture, False, cancelled)):
                LOGGER.warning("FFmpeg default input queue probe failed; retaining explicit queue")
                return arguments
    except (OSError, subprocess.TimeoutExpired):
        LOGGER.warning("FFmpeg input queue probe unavailable; retaining explicit queue")
        return arguments
    LOGGER.info("FFmpeg rejects input thread_queue_size; using verified default input scheduling")
    skipped = {position + offset for position in positions for offset in (0, 1)}
    return [value for index, value in enumerate(arguments) if index not in skipped]
