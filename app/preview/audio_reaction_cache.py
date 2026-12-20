"""Bounded, read-only reuse of completed preview reaction envelopes.

No decoding, FFT or analysis is initiated by readers. Fingerprints prevent
reusing results after a track file has changed at the same path.
"""
from collections import OrderedDict
from pathlib import Path
from sys import getsizeof
from threading import Lock

import numpy as np


class AudioReactionCache:
    MAX_BYTES = 32 * 1024 * 1024

    def __init__(self, max_bytes=MAX_BYTES):
        if type(max_bytes) is not int or not 0 < max_bytes <= self.MAX_BYTES:
            raise ValueError("Invalid reaction cache capacity")
        self.entries = OrderedDict()
        self._lock = Lock()
        self._max_bytes = max_bytes
        self._retained_bytes = 0

    @property
    def retained_bytes(self):
        with self._lock:
            return self._retained_bytes

    @staticmethod
    def _payload_bytes(bass, music):
        # Count backing arrays rather than just visible slices. Count shared
        # arrays once within an entry and conservatively across entries.
        seen = set()
        total = 0
        for value in (bass, *music.values()):
            if value is None:
                continue
            if isinstance(value, np.ndarray):
                while isinstance(value.base, np.ndarray):
                    value = value.base
                if id(value) in seen:
                    continue
                seen.add(id(value))
                total += max(value.nbytes, getsizeof(value))
                if value.base is not None:
                    try:
                        total += memoryview(value.base).nbytes
                    except TypeError:
                        return None
            elif isinstance(value, (list, tuple)):
                if id(value) not in seen:
                    seen.add(id(value))
                    total += getsizeof(value) + sum(getsizeof(item) for item in value)
            else:
                return None
        return total

    def _discard_locked(self, key):
        entry = self.entries.pop(key, None)
        if entry is not None:
            self._retained_bytes -= entry[4]

    @staticmethod
    def key(track):
        if not track.playback_path:
            return None
        try:
            path = Path(track.playback_path).resolve()
            stat = path.stat()
            return track.id, str(path), stat.st_size, stat.st_mtime_ns
        except OSError:
            return None

    @classmethod
    def provenance(cls, track, executable):
        """Fingerprint the input and decoder before and after analysis."""
        key = cls.key(track)
        if key is None or executable is None:
            return None
        try:
            path = Path(executable).resolve()
            stat = path.stat()
            if not path.is_file():
                return None
            decoder = (str(path), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        except OSError:
            return None
        return key, decoder

    def store(self, track, fps, analysis):
        key = self.key(track)
        if key is None or not isinstance(analysis, dict):
            return
        provenance = analysis.get("reaction_provenance")
        if (not analysis.get("reaction_ffmpeg_mono") or provenance is None
                or provenance[0] != key):
            provenance = None
        # Envelopes are already completed and never modified by either UI.
        bass, music = analysis.get("bass"), dict(analysis.get("music_envelopes", {}))
        size = self._payload_bytes(bass, music)
        with self._lock:
            self._discard_locked(key)
            if size is None or size > self._max_bytes:
                return
            self.entries[key] = (fps, bass, music, provenance, size)
            self._retained_bytes += size
            while len(self.entries) > 2 or self._retained_bytes > self._max_bytes:
                self._discard_locked(next(iter(self.entries)))

    def get(self, track):
        key = self.key(track)
        with self._lock:
            entry = self.entries.get(key)
            return entry[:3] if entry is not None else None

    def get_export(self, track, executable, fps, profiles):
        """Reuse only complete envelopes from the exact export PCM contract."""
        provenance = self.provenance(track, executable)
        if provenance is None:
            return None
        with self._lock:
            entry = self.entries.get(provenance[0])
            if entry is None:
                return None
            cached_fps, bass, music, cached_provenance, _size = entry
            if (cached_provenance != provenance or cached_fps != fps
                    or bass is None or not len(bass)
                    or any(profile not in music or music[profile] is None
                           or len(music[profile]) != len(bass) for profile in profiles)):
                return None
            return bass, {profile: music[profile] for profile in profiles}


REACTION_CACHE = AudioReactionCache()


class MixedAudioAnalysisCache:
    """Bounded session-local cache of raw prepared-mix FFT/waveform/RMS arrays.

    Allows re-opening Preview or tweaking overlay styles on large playlists
    without re-decoding and re-running FFT over the entire rendered mix.
    """

    MAX_BYTES = 128 * 1024 * 1024
    MAX_ENTRIES = 2

    def __init__(self, max_bytes: int = MAX_BYTES, max_entries: int = MAX_ENTRIES) -> None:
        if type(max_bytes) is not int or not 0 < max_bytes <= self.MAX_BYTES:
            raise ValueError("Invalid mixed analysis cache capacity")
        self._entries: OrderedDict[tuple, tuple[np.ndarray, np.ndarray | None, np.ndarray | None, int]] = OrderedDict()
        self._lock = Lock()
        self._max_bytes = max_bytes
        self._max_entries = max(1, int(max_entries))
        self._retained_bytes = 0

    @property
    def retained_bytes(self) -> int:
        with self._lock:
            return self._retained_bytes

    @staticmethod
    def file_key(path: Path) -> tuple | None:
        try:
            resolved = Path(path).resolve(strict=True)
            stat = resolved.stat()
            if not resolved.is_file():
                return None
            if stat.st_ino:
                return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
            return (str(resolved), stat.st_size, stat.st_mtime_ns)
        except OSError:
            return None

    @staticmethod
    def _array_bytes(levels: np.ndarray, waveform: np.ndarray | None, raw_meter: np.ndarray | None) -> int:
        total = int(levels.nbytes)
        if waveform is not None:
            total += int(waveform.nbytes)
        if raw_meter is not None:
            total += int(raw_meter.nbytes)
        return total

    def _discard_locked(self, key: tuple) -> None:
        entry = self._entries.pop(key, None)
        if entry is not None:
            self._retained_bytes -= entry[3]

    def get(self, key: tuple | None) -> tuple[np.ndarray, np.ndarray | None, np.ndarray | None] | None:
        if key is None:
            return None
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            self._entries.move_to_end(key)
            return entry[0], entry[1], entry[2]

    def store(
        self,
        key: tuple | None,
        levels: np.ndarray,
        waveform: np.ndarray | None,
        raw_meter: np.ndarray | None,
    ) -> None:
        if key is None:
            return
        size = self._array_bytes(levels, waveform, raw_meter)
        with self._lock:
            self._discard_locked(key)
            if size > self._max_bytes:
                return
            for arr in (levels, waveform, raw_meter):
                if isinstance(arr, np.ndarray):
                    arr.setflags(write=False)
            self._entries[key] = (levels, waveform, raw_meter, size)
            self._retained_bytes += size
            while len(self._entries) > self._max_entries or self._retained_bytes > self._max_bytes:
                self._discard_locked(next(iter(self._entries)))

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._retained_bytes = 0


MIXED_ANALYSIS_CACHE = MixedAudioAnalysisCache()
