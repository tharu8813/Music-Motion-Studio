"""Read local audio as frame-major float32 PCM for analysis."""

import logging
import math
import struct
import sys
from collections import OrderedDict
from concurrent.futures import CancelledError
from pathlib import Path
from threading import Event, Lock
from time import monotonic
from weakref import WeakKeyDictionary

import numpy as np

from app.video.duration_probe import m4a_audio_edit
from app.services.m4a_priming import _stat_signature, no_edit_copy


_LOG = logging.getLogger(__name__)
_AAC_STARTUP_FRAMES = 1024
_AAC_PROBE_FRAMES = 3072
_AAC_CACHE_ENTRIES = 32
_AAC_CACHE = OrderedDict()
_AAC_CACHE_LOCK = Lock()
_AAC_INFLIGHT = {}
_AAC_WAIT_SECONDS = 5.0
# Only formats passing both full and partial PCM verification.
# 24/32 kHz stereo remain experimental after #382.
_AAC_RECOVERY_FORMATS = frozenset({
    (24_000, 1), (32_000, 1), (44_100, 1), (44_100, 2), (48_000, 1), (48_000, 2),
})


# Explicit local qualification only; never part of the default decoder policy.
_AAC_EXPERIMENTAL_STEREO_FORMATS = frozenset({(24_000, 2), (32_000, 2)})


class AudioDecodeError(RuntimeError):
    """The in-process decoder could not read the requested audio."""


def _windows_audio(path: Path) -> bool:
    return sys.platform == "win32" and path.suffix.lower() in {".aac", ".m4a"}


def _source_snapshot(path):
    try:
        return path.resolve(), _stat_signature(path.stat())
    except OSError:
        return None


class _FullPcmBudget:
    """Account for retained cache entries, not caller-owned or temporary PCM."""

    def __init__(self, max_bytes=128 * 1024 * 1024):
        self.max_bytes = max_bytes
        self.lock = Lock()
        # Weak keys avoid leaking reservations if a caller drops its cache
        # without explicitly clearing it. Values never refer to the cache.
        self.entries = WeakKeyDictionary()


_FULL_PCM_BUDGET = _FullPcmBudget()


class M4aFullPcmCache:
    """Caller-owned single-entry cache of complete native presentation PCM.

    Only an already requested full decode may populate this cache. Later
    frame-aligned non-startup windows, or sufficiently long origin windows,
    can reuse that immutable baseline before the normal startup checks.
    Per-entry and aggregate caps cover retained payload, not total process memory.
    """

    MAX_BYTES = 64 * 1024 * 1024

    def __init__(self, max_bytes=MAX_BYTES):
        if type(max_bytes) is not int or not 0 < max_bytes <= self.MAX_BYTES:
            raise ValueError("Invalid M4A PCM cache capacity")
        self.max_bytes = max_bytes
        self._entry = None
        self._budget = _FULL_PCM_BUDGET
        self._generation = 0

    def clear(self):
        with self._budget.lock:
            self._entry = None
            self._generation += 1
            self._budget.entries.pop(self, None)

    def _lookup(self, key, start, duration):
        if key is None or duration is None or duration <= 0:
            return None
        with self._budget.lock:
            entry = self._entry
        if entry is None or entry[0] != key:
            return None
        _, rate, channels, frames, pcm = entry
        first_exact, stop_exact = start * rate, (start + duration) * rate
        if not math.isfinite(first_exact) or not math.isfinite(stop_exact):
            return None
        first, stop = round(first_exact), round(stop_exact)
        # Avoid rounding-policy differences at fractional frame boundaries.
        if (abs(first_exact - first) > 1e-6 or abs(stop_exact - stop) > 1e-6
                or not 0 <= first < stop <= frames):
            return None
        # A head read may reuse the unmodified baseline only when it starts
        # at the origin and contains the complete startup validation probe.
        # _decode_windows still runs _restore_m4a_startup on every hit.
        if first < _AAC_STARTUP_FRAMES and (first != 0 or stop < _AAC_PROBE_FRAMES):
            return None
        frame_bytes = channels * 4
        return rate, channels, frames, pcm[first * frame_bytes:stop * frame_bytes]

    def _remember(self, key, rate, channels, frames, pcm, check_source):
        if (key is None or type(rate) is not int or rate <= 0
                or channels not in (1, 2) or type(frames) is not int or frames <= 0
                or not isinstance(pcm, bytes)
                or len(pcm) != frames * channels * 4 or len(pcm) > self.max_bytes):
            return
        with self._budget.lock:
            generation = self._generation
        # Bounded validation scratch space; retain the existing immutable
        # byte object instead of making a second complete PCM copy.
        samples = np.frombuffer(pcm, dtype="<f4")
        for first in range(0, len(samples), 65536):
            check_source()
            if not np.isfinite(samples[first:first+65536]).all():
                return
        check_source()
        with self._budget.lock:
            if generation != self._generation:
                return  # A concurrent clear must not be undone by validation.
            entries = self._budget.entries
            retained = sum(entries.values()) - entries.get(self, 0)
            if retained + len(pcm) > self._budget.max_bytes:
                # Never wait for another analysis to release PCM. Drop the
                # old entry and leave this request on its normal decode path.
                self._entry = None
                entries.pop(self, None)
                return
            self._entry = (key, rate, channels, frames, pcm)
            entries[self] = len(pcm)


def _cached_startup(key):
    if key is None:
        return None
    with _AAC_CACHE_LOCK:
        value = _AAC_CACHE.get(key)
        if value is not None:
            _AAC_CACHE.move_to_end(key)
        return value


def _wait_startup(token, timeout):
    return token.wait(timeout)


def _claim_startup(key, cancel):
    """Return cached PCM or exclusive ownership of a missing candidate."""
    if key is None:
        return None, None
    deadline = monotonic() + _AAC_WAIT_SECONDS
    while True:
        if cancel.is_set():
            raise CancelledError()
        with _AAC_CACHE_LOCK:
            value = _AAC_CACHE.get(key)
            if value is not None:
                _AAC_CACHE.move_to_end(key)
                return value, None
            token = _AAC_INFLIGHT.get(key)
            if token is None:
                token = Event()
                _AAC_INFLIGHT[key] = token
                return None, token
        remaining = deadline - monotonic()
        if remaining <= 0:
            # A blocked decoder must not stall other requests indefinitely.
            return None, None
        _wait_startup(token, min(remaining, 0.05))


def _release_startup(key, token):
    if token is not None:
        with _AAC_CACHE_LOCK:
            if _AAC_INFLIGHT.get(key) is token:
                del _AAC_INFLIGHT[key]
            token.set()


def _store_startup(key, recovered):
    if key is None:
        return
    with _AAC_CACHE_LOCK:
        _AAC_CACHE[key] = recovered
        _AAC_CACHE.move_to_end(key)
        while len(_AAC_CACHE) > _AAC_CACHE_ENTRIES:
            _AAC_CACHE.popitem(last=False)


def _discard_startup(key, recovered):
    """Discard only the exact cache generation that failed validation."""
    if key is not None:
        with _AAC_CACHE_LOCK:
            if _AAC_CACHE.get(key) is recovered:
                _AAC_CACHE.pop(key, None)


def _accept_cached_startup(key, recovered):
    """Do not resurrect a cache hit invalidated or evicted during validation."""
    with _AAC_CACHE_LOCK:
        if _AAC_CACHE.get(key) is not recovered:
            return False
        _AAC_CACHE.move_to_end(key)
        return True


def _recovery_tail_matches(actual, expected):
    """Check every channel and access-unit segment, including partial units."""
    if actual.shape != expected.shape or not len(actual) or not np.isfinite(actual).all():
        return False
    block = _AAC_STARTUP_FRAMES
    for first in range(0, len(actual), block):
        stop = first + block
        errors = np.mean(
            np.abs(np.subtract(actual[first:stop], expected[first:stop], dtype=np.float64)),
            axis=0,
        )
        if not np.isfinite(errors).all() or np.any(errors >= 0.002):
            return False
    return True


def _restore_m4a_startup(path, start, length, offset, rate, channels, raw, decoder, cancel,
                         snapshot, *, recovery_report=None, experimental_stereo=False,
                         cached_probe=None):
    """Replace only the affected presentation frames; preserve the original tail."""
    cache_hit = False

    def finish(status, pcm=raw, replaced=0):
        if recovery_report is not None:
            recovery_report.update(status=status, replaced_frames=replaced, cache_hit=cache_hit)
        return pcm

    block = _AAC_STARTUP_FRAMES
    # Limit production recovery to the measured sample rates and channels.
    if ((rate, channels) not in _AAC_RECOVERY_FORMATS
            and not (experimental_stereo is True
                     and (rate, channels) in _AAC_EXPERIMENTAL_STEREO_FORMATS)):
        return finish("unsupported-format")
    if (length is None or round(length * rate) < _AAC_PROBE_FRAMES
            or abs(offset * rate - block) > 1e-6):
        return finish("unsupported-edit")
    if not raw:
        return finish("empty")
    first = round(start * rate)
    frame_bytes = channels * 4
    count = min(len(raw) // frame_bytes, block - first)
    if count <= 0:
        return finish("outside-startup")
    if len(raw) % frame_bytes:
        return finish("invalid-baseline")
    event = cancel if cancel is not None else Event()
    # Recovery combines independent decodes. Without the pre-decode source
    # identity, even a stable candidate copy cannot establish consistency.
    if event.is_set():
        raise CancelledError()
    if snapshot is None:
        return finish("source-unavailable")
    key = (snapshot, rate, channels, offset, length, decoder)
    token = None
    try:
        if _source_snapshot(path) != snapshot:
            return finish("source-changed")
        recovered, token = _claim_startup(key, event)
        cache_hit = recovered is not None
        if event.is_set():
            raise CancelledError()
        if _source_snapshot(path) != snapshot:
            return finish("source-changed")
        if recovered is None and token is None:
            return finish("busy")  # Another request still owns this candidate.
        if recovered is None:
            with no_edit_copy(path, event) as (candidate, candidate_offset, candidate_length):
                if event.is_set():
                    raise CancelledError()
                if candidate_offset != offset or candidate_length != length:
                    return finish("candidate-edit-mismatch")
                candidate_rate, candidate_channels, _, recovered = decoder(
                    candidate.resolve(), offset, _AAC_PROBE_FRAMES / rate, event.is_set)
                if event.is_set():
                    raise CancelledError()
                if (candidate_rate, candidate_channels) != (rate, channels):
                    return finish("candidate-format-mismatch")
            if event.is_set():
                raise CancelledError()
            if _source_snapshot(path) != snapshot:
                return finish("source-changed")
        if len(recovered) != _AAC_PROBE_FRAMES * frame_bytes:
            _discard_startup(key, recovered)
            return finish("invalid-candidate")
        samples = np.frombuffer(recovered, dtype="<f4").reshape(-1, channels)
        if not np.isfinite(samples).all():
            _discard_startup(key, recovered)
            return finish("invalid-candidate")
        # Revalidate the full known-good tail even on cache hits. Only the
        # candidate copy and decode are avoided, not the timeline guard.
        tail_count = _AAC_PROBE_FRAMES - block
        baseline = np.frombuffer(raw, dtype="<f4").reshape(-1, channels)
        if len(baseline) - count >= tail_count:
            tail = baseline[count:count + tail_count]
        else:
            # A caller-owned complete native baseline can supply the same
            # origin probe without a second native decode. The actual short
            # request still comes from its own decoder and is checked below.
            prior = cached_probe() if cached_probe is not None else None
            if prior is None or prior[:2] != (rate, channels):
                prior = decoder(path.resolve(), 0.0, _AAC_PROBE_FRAMES / rate, event.is_set)
            baseline_rate, baseline_channels, _, probe = prior
            if event.is_set():
                raise CancelledError()
            if ((baseline_rate, baseline_channels) != (rate, channels)
                    or len(probe) != _AAC_PROBE_FRAMES * frame_bytes):
                _discard_startup(key, recovered)
                return finish("invalid-baseline")
            tail = np.frombuffer(probe, dtype="<f4").reshape(-1, channels)[block:]
        # Validate the full known-good tail. When a separate probe was
        # necessary, also verify the actual requested PCM at the splice:
        # the probe cannot establish that this particular seek was aligned.
        expected_tail = samples[block:]
        if not _recovery_tail_matches(tail, expected_tail):
            _discard_startup(key, recovered)
            return finish("tail-mismatch")
        overlap = len(baseline) - count
        if 0 < overlap < tail_count and not _recovery_tail_matches(
                baseline[count:], expected_tail[:overlap]):
            _discard_startup(key, recovered)
            return finish("tail-mismatch")
        if event.is_set():
            raise CancelledError()
        if _source_snapshot(path) != snapshot:
            _discard_startup(key, recovered)
            return finish("source-changed")
        if cache_hit:
            if not _accept_cached_startup(key, recovered):
                return finish("cache-invalidated")
        else:
            _store_startup(key, bytes(recovered))
        return finish("applied", recovered[first * frame_bytes:(first + count) * frame_bytes]
                      + raw[count * frame_bytes:], count)
    except InterruptedError as error:
        raise CancelledError() from error
    except (OSError, RuntimeError, ValueError, struct.error):
        if event.is_set():
            raise CancelledError()
        # Unsupported containers or unavailable temporary storage must not
        # prevent the existing decoder from reading otherwise playable audio.
        _LOG.debug("M4A startup recovery unavailable; retaining native PCM")
        return finish("unavailable")
    finally:
        _release_startup(key, token)


def _validate_m4a_presentation_pcm(rate, channels, length, start, duration, pcm):
    """Reject truncated PCM when the simple edit declares exact frame bounds.

    Movie time scales can round presentation durations to milliseconds. Do
    not enforce an exact frame count for non-frame-aligned edit lengths or
    requests; native rounding and container padding may differ there.
    """
    if rate <= 0 or channels not in (1, 2) or len(pcm) % (channels * 4):
        raise AudioDecodeError("The M4A decoder returned invalid PCM geometry.")
    if duration == 0.0:
        if pcm:
            raise AudioDecodeError("The M4A metadata request returned unexpected PCM.")
        return
    positions = (length * rate, start * rate, (start + duration) * rate)
    if not all(math.isfinite(p) and abs(p-round(p)) <= 1e-6 for p in positions):
        return
    count, first, stop = map(round, positions)
    expected = max(0, min(count, stop) - min(count, first))
    if len(pcm) != expected * channels * 4:
        raise AudioDecodeError("The M4A decoder returned incomplete or excess presentation PCM.")


def _decode_windows(path: Path, start: float, duration: float | None, cancel: Event | None = None,
                    *, recovery_report=None, full_pcm_cache=None, experimental_stereo=False):
    if recovery_report is not None:
        recovery_report.update(status="not-attempted", replaced_frames=0, cache_hit=False)
    snapshot = None

    def check_source():
        if cancel is not None and cancel.is_set():
            raise CancelledError()
        changed = snapshot is not None and _source_snapshot(path) != snapshot
        if cancel is not None and cancel.is_set():
            raise CancelledError()
        if changed:
            if recovery_report is not None:
                recovery_report.update(status="source-changed", replaced_frames=0, cache_hit=False)
            raise AudioDecodeError("The M4A source changed while reading its timeline. Try again.")

    try:
        check_source()
        from music_motion_native import decode_windows_audio

        is_m4a = path.suffix.lower() == ".m4a"
        # The edit duration and native PCM must describe the same source,
        # including metadata-only and non-startup requests.
        snapshot = _source_snapshot(path) if is_m4a else None
        # Media Foundation's MP4 source exposes the presentation timeline.
        # The edit's media offset is not an additional presentation-time seek:
        # adding it again can discard AAC priming twice and shorten the track.
        # Keep the edit's duration to trim trailing encoder padding.
        _media_offset, length = m4a_audio_edit(path) if is_m4a else (0.0, None)
        full_request = start == 0.0 and duration is None
        cache_key = ((snapshot, decode_windows_audio, _media_offset, length)
                     if full_pcm_cache is not None and snapshot is not None
                     and length is not None and length > 0 and math.isfinite(length)
                     else None)
        if length is not None:
            remaining = max(0.0, length - start)
            duration = remaining if duration is None else min(duration, remaining)
        check_source()
        cached = (full_pcm_cache._lookup(cache_key, start, duration)
                  if cache_key is not None and not full_request else None)
        if cached is None:
            rate, channels, frames, pcm = decode_windows_audio(
                path.resolve(), start, duration, cancel.is_set if cancel is not None else None,
            )
        else:
            rate, channels, frames, pcm = cached
        check_source()
        baseline = pcm
        if length is not None:
            frames = round(length * rate)
            if is_m4a:
                _validate_m4a_presentation_pcm(rate, channels, length, start, duration, pcm)
                kwargs = {"experimental_stereo": True} if experimental_stereo is True else {}
                if cache_key is not None and not full_request:
                    # Lazy lookup: only short startup requests that reach the
                    # separate-tail validation need this bounded slice.
                    kwargs["cached_probe"] = lambda: full_pcm_cache._lookup(
                        cache_key, 0.0, _AAC_PROBE_FRAMES / rate)
                pcm = _restore_m4a_startup(path, start, length, _media_offset,
                                           rate, channels, pcm, decode_windows_audio, cancel, snapshot,
                                           recovery_report=recovery_report, **kwargs)
        elif is_m4a and frames is not None:
            pcm = pcm[:max(0, frames - round(start * rate)) * channels * 4]
        # Optional recovery may have declined a candidate because the
        # source changed, or a cancellation may have arrived during cleanup.
        # Never expose a stale baseline as a successful read.
        check_source()
        if cache_key is not None and full_request:
            full_pcm_cache._remember(cache_key, rate, channels, frames, baseline, check_source)
            check_source()
        return rate, channels, frames, pcm
    except InterruptedError as error:
        raise CancelledError() from error
    except (ImportError, OSError, RuntimeError, ValueError, struct.error) as error:
        # A failed metadata/native operation may be the first indication of
        # replacement/deletion. Cancellation retains priority over both.
        check_source()
        raise AudioDecodeError(str(error)) from error


def pcm_info(path: Path) -> tuple[int, int | None, int]:
    """Return the local decoder's sample rate, frame count, and channel count."""
    try:
        import soundfile

        info = soundfile.info(path)
    except (ImportError, OSError, RuntimeError, ValueError) as error:
        if not _windows_audio(path):
            raise AudioDecodeError(str(error)) from error
        rate, channels, frames, _ = _decode_windows(path, 0, 0)
        if path.suffix.lower() == ".aac":
            frames = None  # The ADTS source estimates duration from bitrate.
        return rate, frames, channels
    return info.samplerate, info.frames, info.channels


def _convert_channels(pcm: np.ndarray, channels: int) -> np.ndarray:
    # Match FFmpeg's default mono/stereo mix levels.
    if pcm.shape[1] == channels:
        return pcm
    if channels == 1:
        # Accumulate in float64: adding two finite float32 peaks can overflow
        # even though their arithmetic mean is representable as float32.
        return pcm.mean(axis=1, keepdims=True, dtype=np.float64).astype(np.float32)
    return np.repeat(pcm * np.float32(math.sqrt(0.5)), channels, axis=1)


def read_pcm(
    path: Path, cancel_event: Event, *, sample_rate: int, channels: int,
    start: float = 0.0, duration: float | None = None,
    full_pcm_cache: M4aFullPcmCache | None = None,
) -> np.ndarray:
    """Read mono or stereo PCM, with an optional window in source seconds."""
    if sample_rate <= 0 or channels not in (1, 2):
        raise ValueError("PCM requires a positive sample rate and one or two channels.")
    if not math.isfinite(start) or start < 0:
        raise ValueError("The PCM start time must be finite and non-negative.")
    if duration is not None and (not math.isfinite(duration) or duration < 0):
        raise ValueError("The PCM duration must be finite and non-negative.")
    if cancel_event.is_set():
        raise CancelledError()
    if not path.is_file():
        raise AudioDecodeError(f"Audio file is missing: {path}")

    try:
        import soundfile
        import soxr

        with soundfile.SoundFile(path) as source:
            if source.channels not in (1, 2):
                raise AudioDecodeError("The in-process decoder expects mono or stereo audio.")
            first = min(source.frames, round(start * source.samplerate))
            stop = (source.frames if duration is None else
                    min(source.frames, round((start + duration) * source.samplerate)))
            if stop <= first:
                return np.empty((0, channels), dtype=np.float32)
            if first:
                source.seek(first)
            resampler = (None if source.samplerate == sample_rate else
                         soxr.ResampleStream(source.samplerate, sample_rate, channels))
            blocks = []
            remaining = stop - first
            while remaining:
                if cancel_event.is_set():
                    raise CancelledError()
                count = min(remaining, 65_536)
                block = source.read(count, dtype="float32", always_2d=True)
                if len(block) != count or not np.isfinite(block).all():
                    raise AudioDecodeError("The audio file contains incomplete or invalid samples.")
                remaining -= count
                block = _convert_channels(block, channels)
                if resampler is not None:
                    block = resampler.resample_chunk(block, last=remaining == 0)
                if cancel_event.is_set():
                    raise CancelledError()
                if not np.isfinite(block).all():
                    raise AudioDecodeError("Audio conversion produced invalid samples.")
                blocks.append(block)
    except (ImportError, OSError, RuntimeError, ValueError) as error:
        if _windows_audio(path):
            kwargs = {} if full_pcm_cache is None else {"full_pcm_cache": full_pcm_cache}
            return _read_windows_pcm(path, cancel_event, sample_rate, channels, start, duration, **kwargs)
        if isinstance(error, AudioDecodeError):
            raise
        raise AudioDecodeError(f"Could not read audio: {error}") from error
    if cancel_event.is_set():
        raise CancelledError()
    return np.concatenate(blocks, axis=0)


def _read_windows_pcm(
    path: Path, cancel: Event, sample_rate: int, channels: int,
    start: float, duration: float | None, *, full_pcm_cache=None,
) -> np.ndarray:
    kwargs = {} if full_pcm_cache is None else {"full_pcm_cache": full_pcm_cache}
    rate, source_channels, _frames, raw = _decode_windows(path, start, duration, cancel, **kwargs)
    pcm = np.frombuffer(raw, dtype="<f4").reshape(-1, source_channels)
    if not np.isfinite(pcm).all():
        raise AudioDecodeError("The audio file contains invalid samples.")
    pcm = _convert_channels(pcm, channels)
    if rate != sample_rate and len(pcm):
        try:
            import soxr

            pcm = soxr.resample(pcm, rate, sample_rate)
        except (ImportError, RuntimeError, ValueError) as error:
            raise AudioDecodeError(f"Could not resample Windows audio: {error}") from error
    if cancel.is_set():
        raise CancelledError()
    if not np.isfinite(pcm).all():
        raise AudioDecodeError("Audio conversion produced invalid samples.")
    return pcm if pcm.flags.writeable else pcm.copy()
