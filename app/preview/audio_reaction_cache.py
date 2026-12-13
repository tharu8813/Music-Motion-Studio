"""Bounded, read-only reuse of completed preview reaction envelopes.

No decoding, FFT or analysis is initiated by readers. Fingerprints prevent
reusing results after a track file has changed at the same path.
"""
from collections import OrderedDict
from pathlib import Path
from threading import Lock


class AudioReactionCache:
    def __init__(self):
        self.entries = OrderedDict()
        self._lock = Lock()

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
        entry = (fps, analysis.get("bass"), dict(analysis.get("music_envelopes", {})), provenance)
        with self._lock:
            self.entries.pop(key, None)
            self.entries[key] = entry
            while len(self.entries) > 2:
                self.entries.popitem(last=False)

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
            cached_fps, bass, music, cached_provenance = entry
            if (cached_provenance != provenance or cached_fps != fps
                    or bass is None or not len(bass)
                    or any(profile not in music or music[profile] is None
                           or len(music[profile]) != len(bass) for profile in profiles)):
                return None
            return bass, {profile: music[profile] for profile in profiles}


REACTION_CACHE = AudioReactionCache()
