"""Write one lossless mix from many parts at once, straight into the final file (no Qt).

Preview used to normalize every part into its own float file and then encode them
all again in one single-threaded FLAC pass, a third of the whole wait. The length
of every part is known beforehand, so each FFmpeg writes its samples to its own
place in one 24-bit WAV instead. FLAC stored the same 24 bits per sample.
"""

from __future__ import annotations

import os
import struct
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from app.ffmpeg.process import FFmpegProcessCancelled, FFmpegProcessError, run_ffmpeg
from app.utils.subprocess_utils import lower_thread_if_background

SAMPLE_RATE = 48000
CHANNELS = 2
FRAME_BYTES = 3 * CHANNELS
_FILL_BYTES = 4 * 1024 * 1024
WAV_CODEC_ARGS = ("-c:a", "pcm_s24le", "-rf64", "auto", "-f", "wav")
"""The same file written by a single FFmpeg, for mixes that cannot be split."""
FLOAT = "aformat=sample_fmts=flt"


@dataclass(frozen=True, slots=True)
class WavPart:
    """``count`` sample frames that ``graph`` delivers as ``[n]`` from ``inputs``.

    The graph ends in float samples (``FLOAT``): left to choose, FFmpeg resamples
    straight to integers, which rounds differently from the single pass.
    """

    inputs: tuple[str, ...]
    graph: str
    count: int


def wav_header(frames: int) -> bytes:
    """Header of a 48 kHz stereo 24-bit WAV, as RF64 where RIFF's 4 GB limit is passed."""
    size = frames * FRAME_BYTES
    fmt = b"fmt " + struct.pack("<IHHIIHH", 16, 1, CHANNELS, SAMPLE_RATE, SAMPLE_RATE * FRAME_BYTES, FRAME_BYTES, 24)
    if size + 36 <= 0xFFFFFFFF:
        return b"RIFF" + struct.pack("<I", size + 36) + b"WAVE" + fmt + b"data" + struct.pack("<I", size)
    sizes = b"ds64" + struct.pack("<IQQQI", 28, size + 72, size, frames, 0)
    return b"RF64\xff\xff\xff\xffWAVE" + sizes + fmt + b"data\xff\xff\xff\xff"


def write_wav_parts(
    executable: Path, parts: Sequence[WavPart], output: Path, *, workers: int,
    cancel_event: threading.Event, progress: Callable[[int, int], None] | None = None,
) -> None:
    """Render ``parts`` in parallel into ``output``; an incomplete file is never left behind.

    Raises FFmpegProcessCancelled or FFmpegProcessError.
    """
    header = wav_header(sum(part.count for part in parts))
    offsets, end = [], len(header)
    for part in parts:
        offsets.append(end)
        end += part.count * FRAME_BYTES
    failed = threading.Event()
    lock = threading.Lock()
    done = 0

    def write(index: int) -> None:
        nonlocal done
        if failed.is_set():
            return
        part = parts[index]
        try:
            with output.open("r+b", buffering=0) as target:
                target.seek(offsets[index])
                run_ffmpeg(
                    [str(executable), "-hide_banner", "-loglevel", "error", "-nostdin", "-threads", "1",
                     *part.inputs, "-filter_complex", part.graph, "-map", "[n]",
                     "-c:a", "pcm_s24le", "-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS), "-f", "s24le", "pipe:1"],
                    cancel_event=cancel_event, stdout_file=target,
                )
                # FFmpeg shares this file position. A wrong length would leave a
                # hole here or have overwritten the start of the next part.
                written = os.lseek(target.fileno(), 0, os.SEEK_CUR) - offsets[index]
            if written != part.count * FRAME_BYTES:
                raise FFmpegProcessError(f"Part {index} has {written} bytes, expected {part.count * FRAME_BYTES}")
        except BaseException:
            failed.set()
            raise
        with lock:
            done += 1
            if progress is not None:
                progress(done, len(parts))

    try:
        with output.open("wb") as target:
            target.write(header)
            # Not truncate(): Windows' C runtime then zero-fills in tiny writes
            # (1.7 s instead of 0.3 s for 70 minutes of audio).
            zeros = memoryview(bytes(_FILL_BYTES))
            for position in range(len(header), end, _FILL_BYTES):
                if cancel_event.is_set():
                    raise FFmpegProcessCancelled("Rendering was cancelled.")
                target.write(zeros[:end - position])
        with ThreadPoolExecutor(max_workers=max(1, min(workers, len(parts))), thread_name_prefix="wav-part",
                                initializer=lower_thread_if_background) as pool:
            futures = [pool.submit(write, index) for index in range(len(parts))]
        for future in futures:
            future.result()
    except OSError as error:
        output.unlink(missing_ok=True)
        raise FFmpegProcessError(f"Could not write the mix: {error}") from error
    except BaseException:
        output.unlink(missing_ok=True)
        raise
