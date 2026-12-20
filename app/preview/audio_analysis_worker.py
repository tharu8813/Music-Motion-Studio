"""Background audio analysis used by the export-preview playback UI.

No QWidget, player or scene is accessed by the worker thread. Qt signals
deliver the resulting immutable analysis payload back to the GUI owner.
"""

from __future__ import annotations

import threading
from concurrent.futures import CancelledError
from pathlib import Path
import numpy as np
from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import QWidget

from app.models.playlist import PlaylistTrack
from app.renderer.ffmpeg_renderer import VisualizerOverlay
from app.renderer.python_visualizer import CANVAS_REACTION_BANDS, PythonVisualizerRenderer
from app.utils.visualizer_geometry import clamp_visualizer_bars
from app.services.audio_decode import AudioDecodeError, read_pcm
from app.services.track_tempo_service import analyze_track_tempos

class AudioAnalysisWorker(QThread):
    """Build audio-reactive preview frames without blocking the playback UI."""

    ready = Signal(str, int, object)
    failed = Signal(str)

    def __init__(self, renderer: PythonVisualizerRenderer, track: PlaylistTrack,
                 bands: int, fps: int = 30, needs_waveform: bool = False,
                 overlays: tuple[VisualizerOverlay, ...] = (),
                 parent: QWidget | None = None, *, music_profiles: tuple = (),
                 cached_analysis: dict | None = None, needs_tempo: bool = False,
                 needs_levels: bool = True, prepared_mix: bool = False,
                 canvas_reactive: bool = False) -> None:
        super().__init__(parent)
        self.renderer = renderer
        self.track = track
        self.bands = bands
        self.fps = fps
        self.needs_waveform = needs_waveform
        self.overlays = overlays
        self.cancel_event = threading.Event()
        self.music_profiles = music_profiles
        self.cached_analysis = cached_analysis
        self.needs_tempo = needs_tempo
        self.needs_levels = needs_levels
        self.prepared_mix = prepared_mix
        self.canvas_reactive = canvas_reactive or bool(music_profiles)

    def cancel(self) -> None:
        """Request cancellation before the next analysis block."""
        self.cancel_event.set()

    def run(self) -> None:
        try:
            payload = dict(self.cached_analysis or {})
            if self.needs_levels and "levels" not in payload:
                payload.update(self._analyze_audio())
            if self.needs_tempo and "tempo" not in payload:
                tempos = analyze_track_tempos(
                    [self.track], self.renderer.ffmpeg_executable, self.cancel_event,
                )
                payload["tempo"] = tempos.get(self.track.id)
            reaction = payload.get("reaction_levels", payload.get("levels"))
            payload["music_envelopes"] = {
                profile: self.renderer.music_envelope(reaction, self.fps, profile, self.cancel_event)
                for profile in self.music_profiles
            }
        except Exception as error:
            if not self.cancel_event.is_set():
                self.failed.emit(str(error))
            return
        if not self.cancel_event.is_set():
            self.ready.emit(self.track.id, self.fps, payload)

    def _analyze_audio(self) -> dict:
        if self.prepared_mix:
            # The final soundtrack is already normalized, filtered and mixed.
            # Use the export decoder and analysis path (not per-track decoding),
            # reusing cached raw FFT/waveform/RMS when the same lossless mix
            # file is analyzed again (e.g. after reopening Preview).
            from app.preview.audio_reaction_cache import MIXED_ANALYSIS_CACHE

            mix_path = Path(self.track.playback_path)
            needs_stereo = any(getattr(o, "kind", "") == "level_meter" for o in self.overlays)
            needs_spectrum = any(
                getattr(o, "kind", "visualizer") not in {"particles", "level_meter", "waveform"}
                for o in self.overlays
            )
            needs_waveform = any(getattr(o, "kind", "") == "waveform" for o in self.overlays)
            spec_bands = max(
                (clamp_visualizer_bars(getattr(o, "bar_count", 32)) for o in self.overlays),
                default=self.bands,
            )
            wf_points = max(
                (int(getattr(o, "bar_count", 32)) for o in self.overlays),
                default=32,
            )
            file_key = MIXED_ANALYSIS_CACHE.file_key(mix_path)
            cache_key = (
                (file_key, self.fps, spec_bands, max(32, wf_points),
                 needs_spectrum, needs_waveform, needs_stereo)
                if file_key is not None else None
            )
            cached_raw = MIXED_ANALYSIS_CACHE.get(cache_key)
            if cached_raw is not None:
                levels, waveform, raw_meter = cached_raw
            else:
                levels, waveform, stereo = self.renderer._audio_levels(
                    mix_path, self.overlays, self.fps, self.cancel_event, None,
                )
                raw_meter = np.column_stack(stereo) if stereo is not None else None
                MIXED_ANALYSIS_CACHE.store(cache_key, levels, waveform, raw_meter)
            if waveform is None:
                waveform = np.zeros((1, max(32, self.bands)), dtype=np.float32)
            return self._processed_analysis(levels, waveform, raw_meter)
        needs_meter = any(overlay.kind == "level_meter" for overlay in self.overlays)
        path = Path(self.track.playback_path)
        channels = 2 if needs_meter else 1
        # Canvas reactions must see the same mono PCM as both export
        # engines. Keep native decoding for non-reactive previews and stereo
        # meters; do not silently switch reaction decoders on an FFmpeg error.
        export_reaction = self.canvas_reactive and self.renderer.ffmpeg_executable is not None
        from app.preview.audio_reaction_cache import AudioReactionCache
        provenance = (AudioReactionCache.provenance(self.track, self.renderer.ffmpeg_executable)
                      if export_reaction else None)
        reaction_samples = (
            self.renderer._decode_mono_audio(path, self.cancel_event)
            if export_reaction else None
        )
        try:
            pcm = (reaction_samples[:, None] if reaction_samples is not None and not needs_meter else
                   read_pcm(path, self.cancel_event, sample_rate=self.renderer.sample_rate, channels=channels))
        except AudioDecodeError:
            if self.cancel_event.is_set():
                raise CancelledError()
            if self.renderer.ffmpeg_executable is None:
                raise
            pcm = (self.renderer._decode_stereo_audio(path, self.cancel_event) if needs_meter else
                   self.renderer._decode_mono_audio(path, self.cancel_event)[:, None])
        else:
            if not len(pcm):
                pcm = np.zeros((1, channels), dtype=np.float32)
            # Preserve the sample range and resolution of the FFmpeg s16le preview path.
            # Clamp finite out-of-range samples before scaling to avoid overflow.
            if reaction_samples is None or needs_meter:
                np.clip(pcm, -1.0, 32767.0 / 32768.0, out=pcm)
                pcm *= 32768.0
                np.rint(pcm, out=pcm)
                pcm /= 32768.0
        volume_db = float(getattr(self.track, "volume_db", 0.0))
        if abs(volume_db) >= 0.05:
            pcm = pcm * np.float32(10.0 ** (volume_db / 20.0))
        stereo = pcm if needs_meter else None
        samples = pcm.mean(axis=1, dtype=np.float32) if needs_meter else pcm[:, 0]
        reaction = None
        if reaction_samples is not None and needs_meter:
            # The mean of stereo meter channels is not necessarily FFmpeg's
            # direct mono downmix. Reuse the overlay FFT only when PCM matches.
            levels = self.renderer._analyze_levels(samples, self.fps, self.bands, self.cancel_event)
            reaction = self.renderer._analyze_levels(
                reaction_samples, self.fps, CANVAS_REACTION_BANDS, self.cancel_event,
            )
        elif self.canvas_reactive and self.bands != CANVAS_REACTION_BANDS:
            layouts = self.renderer._analyze_level_layouts(
                samples, self.fps, (self.bands, CANVAS_REACTION_BANDS), self.cancel_event,
            )
            levels, reaction = layouts[self.bands], layouts[CANVAS_REACTION_BANDS]
        else:
            levels = self.renderer._analyze_levels(samples, self.fps, self.bands, self.cancel_event)
        waveform = (
            self.renderer._analyze_waveform(samples, self.fps, max(32, self.bands), self.cancel_event)
            if self.needs_waveform else np.zeros((1, max(32, self.bands)), dtype=np.float32)
        )
        raw_meter = (
            np.column_stack((
                self.renderer._analyze_rms(stereo[:, 0], self.fps, self.cancel_event),
                self.renderer._analyze_rms(stereo[:, 1], self.fps, self.cancel_event),
            ))
            if stereo is not None else None
        )
        result = self._processed_analysis(levels, waveform, raw_meter, reaction)
        result["reaction_ffmpeg_mono"] = export_reaction
        result["reaction_provenance"] = (
            provenance if provenance is not None and provenance == AudioReactionCache.provenance(
                self.track, self.renderer.ffmpeg_executable) else None
        )
        return result

    def _processed_analysis(self, levels, waveform, raw_meter, reaction=None) -> dict:
        processed_list = []
        for overlay in self.overlays:
            if self.cancel_event.is_set():
                raise CancelledError()
            if overlay.kind in {"particles", "level_meter"}:
                processed_list.append(np.zeros((1, 1), dtype=np.float32))
            else:
                processed_list.append(self.renderer.process_level_sequence(
                    waveform if overlay.kind == "waveform" else levels,
                    overlay,
                    clamp_visualizer_bars(overlay.bar_count), fps=self.fps,
                ))
        processed = tuple(processed_list)
        meters_list = []
        for overlay in self.overlays:
            if self.cancel_event.is_set():
                raise CancelledError()
            if overlay.kind == "level_meter" and raw_meter is not None:
                meters_list.append(self.renderer.process_meter_sequence(raw_meter, overlay, self.fps))
            else:
                meters_list.append(None)
        meters = tuple(meters_list)
        if self.cancel_event.is_set():
            raise CancelledError()
        reaction = levels if reaction is None else reaction
        return {"levels": levels, "reaction_levels": reaction, "waveform": waveform,
                "bass": self.renderer.bass_envelope(reaction, self.fps),
                "processed": processed, "meters": meters}
