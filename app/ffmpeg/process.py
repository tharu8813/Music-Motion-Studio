"""Bounded FFmpeg process IO shared by export and AutoMix; no Qt objects."""

from __future__ import annotations

import logging
import subprocess
import threading
from time import sleep
from math import isfinite
from collections import deque
from collections.abc import Callable

from app.utils.subprocess_utils import hidden_process_kwargs
from app.utils.native_staging_owner import record_scoped_process


LOGGER = logging.getLogger(__name__)
_SHUTDOWN_WAIT_SECONDS = 3.0
_SHUTDOWN_RETRY_SECONDS = 0.25


class FFmpegProcessError(RuntimeError):
    """FFmpeg failed to start, report progress, or complete."""


class FFmpegProcessCancelled(FFmpegProcessError):
    """The process has stopped after a cancellation request."""


def _reap_ffmpeg(process: subprocess.Popen) -> None:
    """Keep ownership until exit is confirmed, even after OS stop errors.

    Returning while FFmpeg is alive would allow enclosing TemporaryDirectory
    scopes to delete its inputs. Each stop attempt is bounded; an exceptional
    persistent OS failure deliberately keeps the owning render worker alive
    rather than reporting a false cancellation or allowing fallback.
    """
    def attempt(action) -> None:
        try:
            action()
            process.wait(timeout=_SHUTDOWN_WAIT_SECONDS)
        except (OSError, subprocess.TimeoutExpired):
            # Even if the stop or wait raised, the child may have exited.
            # The caller checks poll before deciding whether to escalate.
            pass

    if process.poll() is not None:
        return
    attempt(process.terminate)
    warned = False
    while process.poll() is None:
        attempt(process.kill)
        if process.poll() is not None:
            break
        if not warned:
            LOGGER.error("FFmpeg PID %s shutdown unconfirmed; retaining inputs and retrying",
                         process.pid)
            warned = True
        sleep(_SHUTDOWN_RETRY_SECONDS)


def _join_readers(readers: list[threading.Thread]) -> None:
    """Never close a text stream while its reader may hold the I/O lock."""
    warned = False
    for reader in readers:
        while True:
            reader.join(timeout=1.0)
            if not reader.is_alive():
                break
            if not warned:
                LOGGER.warning("FFmpeg output reader still active; waiting before closing pipes")
                warned = True


def run_ffmpeg(
    command: list[str], progress_parser: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    capture_stderr: list[str] | None = None,
    stderr_parser: Callable[[str], None] | None = None,
) -> None:
    """Drain both pipes, retain bounded diagnostics, and reap on every exit path.

    Progress callbacks run on the stdout reader, as in the existing renderers.
    A callback failure stops the process and reaches the caller instead of
    silently killing the reader and potentially filling FFmpeg's stdout pipe.
    """
    if cancel_event is not None and cancel_event.is_set():
        raise FFmpegProcessCancelled("Rendering was cancelled.")
    try:
        process = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding="utf-8", errors="replace", **hidden_process_kwargs(),
        )
    except OSError as error:
        raise FFmpegProcessError(f"Could not start FFmpeg: {error}") from error

    record_scoped_process(process, "ffmpeg")
    stderr_lines: deque[str] = deque(maxlen=400)
    reader_errors: list[Exception] = []
    reader_failed = threading.Event()

    def drain(stream, *, progress: bool) -> None:
        try:
            for line in iter(stream.readline, ""):
                if not progress:
                    stderr_lines.append(line)
                    if stderr_parser is not None:
                        stderr_parser(line)
                elif progress_parser is not None and not reader_failed.is_set():
                    progress_parser(line.strip())
        except Exception as error:
            reader_errors.append(error)
            reader_failed.set()

    readers = [
        threading.Thread(target=drain, args=(process.stdout,), kwargs={"progress": True}, daemon=True),
        threading.Thread(target=drain, args=(process.stderr,), kwargs={"progress": False}, daemon=True),
    ]
    started: list[threading.Thread] = []
    cancelled = False
    try:
        for reader in readers:
            reader.start()
            started.append(reader)
        while process.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                break
            if reader_failed.is_set():
                break
            try:
                process.wait(timeout=0.05)
            except subprocess.TimeoutExpired:
                pass
    finally:
        # Do not unwind the caller's staging scope before the child exits.
        _reap_ffmpeg(process)
        _join_readers(started)
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        if capture_stderr is not None:
            capture_stderr.extend(stderr_lines)
    if cancelled:
        raise FFmpegProcessCancelled("Rendering was cancelled.")
    if reader_errors:
        raise FFmpegProcessError(f"Could not process FFmpeg output: {reader_errors[0]}") from reader_errors[0]
    if process.returncode != 0:
        raise FFmpegProcessError("".join(stderr_lines).strip() or "FFmpeg returned an unknown error.")


def parse_progress_seconds(line: str) -> float | None:
    """Decode FFmpeg's microsecond fields (including its legacy out_time_ms).

    FFmpeg can report N/A or a negative sentinel before the first output
    packet. Never forward invalid durations into elapsed-time / ETA displays.
    """
    try:
        if line.startswith(("out_time_us=", "out_time_ms=")):
            seconds = float(line.split("=", 1)[1]) / 1_000_000
        elif line.startswith("out_time="):
            hours, minutes, seconds_field = line.split("=", 1)[1].split(":")
            # A leading sign can be lost when parsing "-00" as int(0).
            # Reject all negative components before calculating the total.
            if any(part.startswith("-") for part in (hours, minutes, seconds_field)):
                return None
            seconds = int(hours) * 3600 + int(minutes) * 60 + float(seconds_field)
        else:
            return None
    except (ValueError, OverflowError):
        return None
    return seconds if isfinite(seconds) and seconds >= 0 else None
