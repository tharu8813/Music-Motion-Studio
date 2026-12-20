"""Serializable playlist track model."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from math import isfinite
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from app.utils.time_format import format_clock

if TYPE_CHECKING:
    from app.automix.models import TrackAnalysis
    from app.automix.structure.models import TrackStructureAnalysis

LEGACY_EQ_BANDS_HZ = (60, 250, 1000, 4000, 12000)
EQ_BANDS_HZ = (60, 125, 250, 500, 1000, 2000, 4000, 12000)
"""8-band per-track EQ, retaining all five original center frequencies."""
EQ_LIMIT_DB = 12.0
BASS_LIMIT_DB = 12.0
VOLUME_RANGE_DB = (-24.0, 12.0)
EQ_WIDTH_OCTAVES = 2
EQ_SHELF_Q = 0.5


def expanded_eq_gains(eq_db: list[float]) -> list[float]:
    """Preserve original 5-band projects' sound when showing the 8-band editor.

    Old saved curves have at most five entries. Newly edited non-flat curves
    always persist all eight gains, avoiding format ambiguity.
    """
    if len(eq_db) <= len(LEGACY_EQ_BANDS_HZ):
        existing = dict(zip(LEGACY_EQ_BANDS_HZ, eq_db))
        return [float(existing.get(frequency, 0.0)) for frequency in EQ_BANDS_HZ]
    return [float(value) for value in eq_db] + [0.0] * (len(EQ_BANDS_HZ) - len(eq_db))


def track_eq_filters(eq_db: list[float], bass_db: float = 0.0) -> tuple[tuple[str, int, float], ...]:
    """Filter type, center frequency and dB, shared by playback and AutoMix's level estimate."""
    filters = []
    if abs(bass_db) >= 0.05:
        filters.append(("lowshelf", 100, float(f"{bass_db:.2f}")))
    last = len(EQ_BANDS_HZ) - 1
    for index, (frequency, gain) in enumerate(zip(EQ_BANDS_HZ, expanded_eq_gains(eq_db))):
        if abs(gain) < 0.05:
            continue
        kind = "lowshelf" if index == 0 else "highshelf" if index == last else "equalizer"
        filters.append((kind, frequency, float(f"{gain:.2f}")))
    return tuple(filters)


def track_audio_filter(volume_db: float, eq_db: list[float], bass_db: float = 0.0) -> str:
    """FFmpeg filters for per-track bass, graphic EQ and relative gain."""
    parts = []
    for kind, frequency, gain in track_eq_filters(eq_db, bass_db):
        width = f":t=o:w={EQ_WIDTH_OCTAVES}" if kind == "equalizer" else ""
        parts.append(f"{kind}=f={frequency}{width}:g={gain:.2f}")
    if abs(volume_db) >= 0.05:
        parts.append(f"volume={volume_db:.2f}dB")
    return ",".join(parts)


@dataclass(slots=True)
class PlaylistTrack:
    """Audio metadata and inclusion state for a single playlist entry."""

    file_path: str
    title: str
    artist: str = "Unknown Artist"
    album: str = "Unknown Album"
    duration_seconds: float = 0.0
    start_time_seconds: float | None = None
    enabled: bool = True
    lyrics_path: str = ""
    lyrics: list[dict[str, Any]] = field(default_factory=list)
    lyrics_timing_offset_seconds: float = 0.0
    id: str = field(default_factory=lambda: str(uuid4()))
    cover_path: str = ""
    video_paths: list[str] = field(default_factory=list)
    volume_db: float = 0.0
    eq_db: list[float] = field(default_factory=list)
    """Five legacy values or eight full EQ gains; empty is flat."""
    mr_model: str = "original"
    pitch_semitones: int = 0
    processed_audio_path: str = ""
    bass_db: float = 0.0
    """Separate low-shelf gain for bass at 100 Hz."""
    analysis: dict[str, Any] | None = None
    """Persisted TrackAnalysis fields (BPM, beats, key, vocals, curves, etc.)."""
    structure_analysis: dict[str, Any] | None = None
    """Persisted TrackStructureAnalysis fields (intro/outro, sections, energy curve)."""

    @property
    def playback_path(self) -> str:
        return self.processed_audio_path or self.file_path

    @property
    def analyzed_bpm(self) -> float | None:
        """Return the persisted analyzed BPM when valid, else None."""
        if not isinstance(self.analysis, dict):
            return None
        bpm = self.analysis.get("bpm")
        if isinstance(bpm, (int, float)) and not isinstance(bpm, bool) and isfinite(float(bpm)) and float(bpm) > 0.0:
            return float(bpm)
        return None

    def track_analysis(self) -> "TrackAnalysis | None":
        """Rebuild a validated TrackAnalysis from persisted fields, or None."""
        if not isinstance(self.analysis, dict) or not self.file_path:
            return None
        from app.automix.models import TrackAnalysis

        try:
            return TrackAnalysis.from_cache_fields(self.id, self.file_path, self.analysis)
        except (KeyError, TypeError, ValueError):
            return None

    def track_structure(self) -> "TrackStructureAnalysis | None":
        """Rebuild a validated TrackStructureAnalysis from persisted fields, or None."""
        if not isinstance(self.structure_analysis, dict) or not self.file_path:
            return None
        from app.automix.structure.models import TrackStructureAnalysis

        try:
            return TrackStructureAnalysis.from_cache_fields(self.id, self.file_path, self.structure_analysis)
        except (KeyError, TypeError, ValueError):
            return None

    def set_analysis(self, analysis: "TrackAnalysis | None") -> None:
        """Persist a TrackAnalysis on this track (or clear it when None)."""
        self.analysis = analysis.to_cache_fields() if analysis is not None else None

    def set_structure_analysis(self, structure: "TrackStructureAnalysis | None") -> None:
        """Persist a TrackStructureAnalysis on this track (or clear it when None)."""
        self.structure_analysis = structure.to_cache_fields() if structure is not None else None

    @property
    def audio_filter(self) -> str:
        """FFmpeg filters for this track's volume/EQ, applied before any mixing; "" when neutral."""
        return track_audio_filter(self.volume_db, self.eq_db, self.bass_db)

    @property
    def filename(self) -> str:
        """Return only the user-facing source file name."""
        return Path(self.file_path).name

    @property
    def duration_label(self) -> str:
        """Format duration as minutes and seconds."""
        return format_clock(round(self.duration_seconds), hours=False)

    def to_dict(self) -> dict[str, Any]:
        """Convert the model to JSON-compatible data without recursive deepcopy overhead."""
        payload: dict[str, Any] = {
            "file_path": self.file_path,
            "title": self.title,
            "artist": self.artist,
            "album": self.album,
            "duration_seconds": self.duration_seconds,
            "start_time_seconds": self.start_time_seconds,
            "enabled": self.enabled,
            "lyrics_path": self.lyrics_path,
            "lyrics": list(self.lyrics),
            "lyrics_timing_offset_seconds": self.lyrics_timing_offset_seconds,
            "id": self.id,
            "cover_path": self.cover_path,
            "video_paths": list(self.video_paths),
            "volume_db": self.volume_db,
            "eq_db": list(self.eq_db),
            "mr_model": self.mr_model,
            "pitch_semitones": self.pitch_semitones,
            "processed_audio_path": self.processed_audio_path,
            "bass_db": self.bass_db,
        }
        if self.analysis is not None:
            payload["analysis"] = self.analysis
        if self.structure_analysis is not None:
            payload["structure_analysis"] = self.structure_analysis
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PlaylistTrack":
        """Restore a playlist track from JSON-compatible data."""
        if not isinstance(data, dict):
            raise ValueError("Project playlist tracks must be objects.")
        track = cls(**data)
        if not isinstance(track.id, str) or not track.id.strip():
            raise ValueError("Every playlist track must have a non-empty string ID.")
        if not isinstance(track.file_path, str) or not isinstance(track.title, str):
            raise ValueError("Playlist file paths and titles must be strings.")
        if (track.mr_model not in ("original", "umx", "hq3")
                or type(track.pitch_semitones) is not int or not -12 <= track.pitch_semitones <= 12
                or not isinstance(track.processed_audio_path, str)):
            raise ValueError("Invalid instrumental or key settings.")
        if not isinstance(track.cover_path, str):
            raise ValueError("Playlist cover paths must be strings.")
        if not isinstance(track.video_paths, list) or not all(
            isinstance(path, str) for path in track.video_paths
        ):
            raise ValueError(f"Track '{track.title}' has invalid video paths.")
        duration = track.duration_seconds
        if (not isinstance(duration, (int, float)) or isinstance(duration, bool)
                or not isfinite(float(duration)) or duration < 0):
            raise ValueError(f"Track '{track.title}' has an invalid duration.")
        if track.start_time_seconds is not None:
            start = track.start_time_seconds
            if (not isinstance(start, (int, float)) or isinstance(start, bool)
                    or not isfinite(float(start)) or start < 0):
                raise ValueError(f"Track '{track.title}' has an invalid start time.")
        if not isinstance(track.enabled, bool) or not isinstance(track.lyrics, list):
            raise ValueError(f"Track '{track.title}' has invalid enabled or lyrics data.")
        offset = track.lyrics_timing_offset_seconds
        if (not isinstance(offset, (int, float)) or isinstance(offset, bool)
                or not isfinite(float(offset)) or abs(float(offset)) > 3_600):
            raise ValueError(f"Track '{track.title}' has an invalid lyric timing offset.")
        low, high = VOLUME_RANGE_DB
        if (not isinstance(track.volume_db, (int, float)) or isinstance(track.volume_db, bool)
                or not low <= track.volume_db <= high):
            raise ValueError(f"Track '{track.title}' has an invalid volume.")
        if (not isinstance(track.eq_db, list) or len(track.eq_db) > len(EQ_BANDS_HZ)
                or not all(isinstance(gain, (int, float)) and not isinstance(gain, bool)
                           and isfinite(float(gain)) and abs(gain) <= EQ_LIMIT_DB
                           for gain in track.eq_db)):
            raise ValueError(f"Track '{track.title}' has invalid EQ settings.")
        if (not isinstance(track.bass_db, (int, float)) or isinstance(track.bass_db, bool)
                or not isfinite(float(track.bass_db)) or abs(track.bass_db) > BASS_LIMIT_DB):
            raise ValueError(f"Track '{track.title}' has invalid bass boost.")
        if track.analysis is not None:
            if not isinstance(track.analysis, dict):
                raise ValueError(f"Track '{track.title}' has invalid analysis data.")
            if track.file_path and track.track_analysis() is None:
                track.analysis = None
        if track.structure_analysis is not None:
            if not isinstance(track.structure_analysis, dict):
                raise ValueError(f"Track '{track.title}' has invalid structure analysis data.")
            if track.file_path and track.track_structure() is None:
                track.structure_analysis = None
        for cue in track.lyrics:
            if not isinstance(cue, dict) or not isinstance(cue.get("text", ""), str):
                raise ValueError(f"Track '{track.title}' contains an invalid lyric cue.")
            if "translation" in cue:
                from app.services.lyrics_translation_service import validate_translation
                validate_translation(cue["translation"])
            for key in ("start", "end"):
                value = cue.get(key)
                if (not isinstance(value, (int, float)) or isinstance(value, bool)
                        or not isfinite(float(value)) or value < 0):
                    raise ValueError(
                        f"Track '{track.title}' lyric cue has an invalid '{key}' value."
                    )
            if float(cue["end"]) < float(cue["start"]):
                raise ValueError(f"Track '{track.title}' lyric cue ends before it starts.")
            cue["text"] = str(cue.get("text", "")).replace("\\n", "\n")
            words = cue.get("words", [])
            if not isinstance(words, list):
                raise ValueError(f"Track '{track.title}' has invalid word timing data.")
            previous_start, previous_offset = float(cue["start"]), 0
            for word in words:
                if not isinstance(word, dict) or not isinstance(word.get("text"), str) or not word["text"]:
                    raise ValueError(f"Track '{track.title}' contains an invalid lyric word.")
                for key in ("start", "end"):
                    value = word.get(key)
                    if (not isinstance(value, (int, float)) or isinstance(value, bool)
                            or not isfinite(float(value))):
                        raise ValueError(f"Track '{track.title}' has an invalid word timestamp.")
                offset = word.get("offset")
                if isinstance(offset, int) and "\n" in cue["text"][previous_offset:offset]:
                    previous_start = float(cue["start"])
                # Word intervals may overlap intentionally. Starts must remain
                # chronological and each word must stay inside its cue.
                if (not float(cue["start"]) <= word["start"] <= word["end"] <= float(cue["end"])
                        or word["start"] + 1e-9 < previous_start
                        or not isinstance(offset, int) or isinstance(offset, bool) or offset < previous_offset
                        or cue["text"][offset:offset + len(word["text"])] != word["text"]):
                    raise ValueError(f"Track '{track.title}' has invalid word timing or text offsets.")
                previous_start, previous_offset = word["start"], offset + len(word["text"])
        track.lyrics.sort(key=lambda cue: (float(cue["start"]), float(cue["end"])))
        return track
