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
        if not track.file_path:
            return None
        try:
            path = Path(track.file_path).resolve()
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
