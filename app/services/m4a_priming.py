"""Bounded private copy of a simple M4A without its edit list.

Replace just the
edts box type in a temporary copy, keeping packet bytes and offsets unchanged.
"""
from __future__ import annotations

from concurrent.futures import CancelledError
from contextlib import contextmanager
from pathlib import Path
import struct
import os
from tempfile import TemporaryDirectory
from threading import Event

from app.video.duration_probe import _boxes, _box_prefix, m4a_audio_edit

MAX_COPY_BYTES = 64 * 1024 * 1024


def _unique(boxes, kind):
    matches = [(start, end) for name, start, end in boxes if name == kind]
    if len(matches) != 1:
        raise ValueError("Expected exactly one " + kind.decode("ascii") + " box")
    return matches[0]


def _edit_type_position(stream, end: int) -> int:
    top = _boxes(stream, 0, end)
    if any(kind == b"moof" for kind, _, _ in top):
        raise ValueError("Fragmented MP4 not supported")
    movie = _unique(top, b"moov")
    track = _unique(_boxes(stream, *movie), b"trak")
    track_boxes = _boxes(stream, *track)
    media = _unique(track_boxes, b"mdia")
    media_boxes = _boxes(stream, *media)
    handler = _unique(media_boxes, b"hdlr")
    if _box_prefix(stream, handler, 12)[8:] != b"soun":
        raise ValueError("Expected a single audio track")
    information = _unique(media_boxes, b"minf")
    table = _unique(_boxes(stream, *information), b"stbl")
    descriptions = _unique(_boxes(stream, *table), b"stsd")
    header = _box_prefix(stream, descriptions, 16)
    # FullBox + entry_count + first sample-entry size/type.
    if len(header) != 16 or header[4:8] != b"\0\0\0\1" or header[12:16] != b"mp4a":
        raise ValueError("Expected one mp4a sample description")
    start, stop = _unique(track_boxes, b"edts")
    _unique(_boxes(stream, start, stop), b"elst")
    # Only ordinary 32-bit headers are accepted in this candidate.
    stream.seek(start - 8)
    size, kind = struct.unpack(">I4s", stream.read(8))
    if kind != b"edts" or size != stop - start + 8:
        raise ValueError("Unsupported edit box header")
    return start - 4


@contextmanager
def no_edit_copy(source: Path, cancel: Event, *, limit: int = MAX_COPY_BYTES):
    """Yield a private same-size copy; clean up on success, error and cancellation."""
    if cancel.is_set():
        raise CancelledError()
    if source.suffix.lower() != ".m4a":
        raise ValueError("Only M4A is supported")
    with source.open("rb") as original:
        initial = os.fstat(original.fileno())
        end = original.seek(0, 2)
        if not 0 < end <= limit:
            raise ValueError("M4A exceeds priming copy limit")
        offset, duration = m4a_audio_edit(source)
        if offset <= 0 or duration is None or duration <= 0:
            raise ValueError("Expected a positive simple presentation edit")
        position = _edit_type_position(original, end)
        with TemporaryDirectory(prefix="mms-priming-") as folder:
            target = Path(folder) / "candidate.m4a"
            original.seek(0)
            remaining = end
            with target.open("xb") as copy:
                while remaining:
                    if cancel.is_set():
                        raise CancelledError()
                    chunk = original.read(min(remaining, 1024 * 1024))
                    if not chunk:
                        raise ValueError("Source changed while copying")
                    copy.write(chunk)
                    remaining -= len(chunk)
                if original.read(1):
                    raise ValueError("Source grew while copying")
                if cancel.is_set():
                    raise CancelledError()
                copy.seek(position)
                copy.write(b"free")
            # Reject concurrent replacements or changes during the copy.
            def identity(stat):
                return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns
            if (identity(initial) != identity(os.fstat(original.fileno()))
                    or identity(initial) != identity(source.stat())):
                raise ValueError("Source changed while copying")
            if cancel.is_set():
                raise CancelledError()
            if m4a_audio_edit(target) != (0.0, None):
                raise ValueError("Candidate still has an audio edit")
            yield target, offset, duration
