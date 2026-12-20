"""Reuse AutoMix's per-track rhythm analysis for Canvas loop motion."""

from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, wait
from math import isfinite
from pathlib import Path
from statistics import median
from threading import Event

from app.animation.curves import TrackTempo
from app.automix.models import TrackAnalysis
from app.models.playlist import PlaylistTrack
from app.models.source import Source, SourceType
from app.utils.subprocess_utils import lower_thread_if_background


def track_tempo(analysis: TrackAnalysis) -> TrackTempo | None:
    if analysis.bpm is None or analysis.beat_alignment_quality() == "insufficient":
        return None
    # Existing analysis files permit equal timestamps. Drop duplicates before
    # interpolating so every beat interval has positive length.
    beats = tuple(dict.fromkeys(analysis.beats))
    period = 60.0 / analysis.bpm
    phase_offset = 0.0
    if beats and analysis.downbeats:
        meter = analysis.meter_numerator or 4
        first_downbeat = analysis.downbeats[0]
        nearest_idx = min(range(len(beats)), key=lambda i: abs(beats[i] - first_downbeat))
        if abs(beats[nearest_idx] - first_downbeat) <= 0.25 * period:
            phase_offset = float((-nearest_idx) % meter)
    return TrackTempo(period, beats, phase_offset) if isfinite(period) and 0.2 <= period <= 3.0 else None


def track_tempo_from_track(track: PlaylistTrack) -> TrackTempo | None:
    """Resolve TrackTempo directly from a track's persisted analysis if available."""
    analysis = track.track_analysis()
    return track_tempo(analysis) if analysis is not None else None


def analyze_track_tempos(
    tracks: Sequence[PlaylistTrack], ffmpeg: Path | None, cancel_event: Event,
) -> dict[str, TrackTempo]:
    from app.automix.analysis.registry import create_analysis_provider
    from app.automix.analysis.service import AnalysisService

    eligible = [track for track in tracks if track.enabled and track.file_path and track.duration_seconds > 0]
    if not eligible or cancel_event.is_set():
        return {}
    tempos: dict[str, TrackTempo] = {}
    missing: list[PlaylistTrack] = []
    for track in eligible:
        saved = track.track_analysis()
        if saved is not None:
            if (tempo := track_tempo(saved)) is not None:
                tempos[track.id] = tempo
        else:
            missing.append(track)
    if not missing or cancel_event.is_set():
        return tempos
    result = AnalysisService(create_analysis_provider("auto", ffmpeg)).analyze_tracks(
        missing, cancel_event=cancel_event,
    )
    for track_id, analysis in result.analyses.items():
        if (tempo := track_tempo(analysis)) is not None:
            tempos[track_id] = tempo
    return tempos


def _sources_need_tempo(sources: Sequence[Source]) -> bool:
    return any(
        source.visible and (
            (source.uses_tempo_sync and source.loop_motion_amount > 0)
            or (source.source_type is SourceType.LYRICS and source.subtitle_design == "karaoke")
        )
        for source in sources
    )


def prepare_track_tempos(
    tracks: Sequence[PlaylistTrack], sources: Sequence[Source], ffmpeg: str | Path,
    cancel_event: Event, *, pump_ui=None, on_start=None,
) -> dict[str, TrackTempo]:
    """Freeze tempo data before capturing export frames."""
    from app.renderer.ffmpeg_renderer import RenderCancelledError

    if cancel_event.is_set():
        raise RenderCancelledError("Tempo analysis was cancelled.")
    if not _sources_need_tempo(sources):
        return {}
    eligible = [track for track in tracks if track.enabled and track.file_path and track.duration_seconds > 0]
    if eligible and all(track.track_analysis() is not None for track in eligible):
        return {
            track.id: tempo for track in eligible
            if (tempo := track_tempo_from_track(track)) is not None
        }
    if on_start is not None:
        on_start()
    if pump_ui is None:
        tempos = analyze_track_tempos(tracks, Path(ffmpeg), cancel_event)
    else:
        with ThreadPoolExecutor(max_workers=1, initializer=lower_thread_if_background) as worker:
            future = worker.submit(analyze_track_tempos, tracks, Path(ffmpeg), cancel_event)
            try:
                while not future.done():
                    pump_ui()
                    wait((future,), timeout=0.05)
            finally:
                if not future.done():
                    cancel_event.set()
            tempos = future.result()
    if cancel_event.is_set():
        raise RenderCancelledError("Tempo analysis was cancelled.")
    return tempos
