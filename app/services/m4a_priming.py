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
import shutil
from tempfile import TemporaryDirectory
from threading import Event

from app.video.duration_probe import _boxes, _box_prefix, m4a_audio_edit

MAX_COPY_BYTES = 256 * 1024 * 1024
MIN_FREE_BYTES = 64 * 1024 * 1024


def _stat_signature(info):
    """Compare snapshots taken by the same stat API, not across APIs."""
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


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
    path_before = _stat_signature(source.stat())
    with source.open("rb") as original:
        handle_before = _stat_signature(os.fstat(original.fileno()))
        if path_before != _stat_signature(source.stat()):
            raise ValueError("Source changed while opening")
        end = original.seek(0, 2)
        if end != path_before[2] or end != handle_before[2]:
            raise ValueError("Source size changed while opening")
        if not 0 < end <= min(limit, MAX_COPY_BYTES):
            raise ValueError("M4A exceeds priming copy limit")
        offset, duration = m4a_audio_edit(source)
        if offset <= 0 or duration is None or duration <= 0:
            raise ValueError("Expected a positive simple presentation edit")
        position = _edit_type_position(original, end)
        with TemporaryDirectory(prefix="mms-priming-") as folder:
            # Check the actual temporary volume before opening the destination.
            # This is a best-effort preflight, not a reservation against other
            # processes; write failures still unwind the private directory.
            if shutil.disk_usage(folder).free < end + MIN_FREE_BYTES:
                raise OSError("Insufficient temporary disk space for M4A recovery")
            if cancel.is_set():
                raise CancelledError()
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
            # Windows can report different file identity metadata through
            # path-based stat and descriptor-based fstat. Compare each API
            # against its own initial snapshot to detect writes/replacements.
            if (handle_before != _stat_signature(os.fstat(original.fileno()))
                    or path_before != _stat_signature(source.stat())):
                raise ValueError("Source changed while copying")
            if cancel.is_set():
                raise CancelledError()
            if m4a_audio_edit(target) != (0.0, None):
                raise ValueError("Candidate still has an audio edit")
            yield target, offset, duration
