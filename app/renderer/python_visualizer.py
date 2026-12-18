"""Python-rendered, audio-reactive visualizer overlay generation."""

from __future__ import annotations

from app.utils.performance import timed

import math
import os
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import numpy as np
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPainterPath, QPen

from app.animation.curves import (
    AnimationPose, animation_pose, ease_in_out_cubic, loop_pose,
)
from app.utils.level_meter_painter import paint_level_meter
from app.utils.mask_shapes import mask_path
from app.utils.source_decoration import mirror_content, paint_frame
from app.utils.particle_painter import paint_particles
from app.utils.visualizer_geometry import clamp_visualizer_bars
from app.utils.visualizer_paint import draw_visualizer_content
from app.utils.waveform_paint import paint_waveform
from app.utils.subprocess_utils import hidden_process_kwargs
from app.utils.native_staging_owner import record_scoped_process
from app.renderer.native_export import (
    analyze_pcm_windows,
    process_level_sequence_native,
    process_meter_sequence_native,
    reduce_frequency_bands,
)


CANVAS_REACTION_BANDS = 24
# Canvas reactions use a fixed source-audio analysis clock. Output FPS only
# determines when those envelopes are sampled, not how they are constructed.
CANVAS_REACTION_FPS = 60
# Musical audio energy drops roughly 3-6 dB/octave toward higher frequencies,
# and per-bin FFT peak reduction does not integrate across wider high-frequency
# log bands. Apply a perceptual spectral tilt from 35 Hz to Nyquist so mid and
# high visualizer bands react cleanly alongside bass.
SPECTRUM_TILT_FREQ_RATIO = 4000.0 / 35.0
SPECTRUM_TILT_EXPONENT = 0.55
# Slow automatic gain control (AGC) keeps visualizer intensity consistent across
# quiet and loud tracks and lets musical peaks reach full maximum height without
# amplifying silence or flattening within-song dynamics.
SPECTRUM_AGC_MIN_REF = 0.005
SPECTRUM_AGC_INIT_REF = 0.12
SPECTRUM_AGC_TARGET_GAIN = 0.68
SPECTRUM_AGC_RISE_SECONDS = 0.8
SPECTRUM_AGC_FALL_SECONDS = 3.0
SPECTRUM_LOG_COMPRESSION = 2.0


class PythonVisualizerError(RuntimeError):
    """Raised when Python visualizer analysis or layer encoding fails."""


class PythonVisualizerRenderer:
    """Analyze playlist audio and draw transparent layers for export and preview."""

    sample_rate = 8_000
    fft_size = 512

    def __init__(self, ffmpeg_executable: Path | None) -> None:
        self.ffmpeg_executable = ffmpeg_executable

    def _audio_levels(
        self, audio_path: Path, overlays: Sequence[object], fps: int,
        cancel_event: threading.Event,
        progress_callback: Callable[[float, str], None] | None,
    ) -> tuple[np.ndarray, np.ndarray | None, tuple[np.ndarray, np.ndarray] | None]:
        self._report(progress_callback, 0.0, "Decoding audio for visualizers")
        needs_stereo = any(getattr(item, "kind", "") == "level_meter" for item in overlays)
        stereo = self._decode_stereo_audio(audio_path, cancel_event) if needs_stereo else None
        samples = (
            np.mean(stereo, axis=1, dtype=np.float32)
            if stereo is not None else self._decode_mono_audio(audio_path, cancel_event)
        )
        needs_spectrum = any(getattr(item, "kind", "visualizer") not in {
            "particles", "level_meter", "waveform",
        } for item in overlays)
        if needs_spectrum:
            self._report(progress_callback, 0.04, "Analyzing visualizer frequency levels")
        bands = max(
            clamp_visualizer_bars(getattr(item, "bar_count", 32))
            for item in overlays
        )
        levels = (
            self._analyze_levels(samples, fps, bands, cancel_event)
            if needs_spectrum
            else np.zeros((max(1, math.ceil(len(samples) * fps / self.sample_rate)), 1), dtype=np.float32)
        )
        waveform_levels = None
        if any(getattr(item, "kind", "") == "waveform" for item in overlays):
            self._report(progress_callback, 0.08, "Analyzing waveform samples")
            waveform_levels = self._analyze_waveform(
                samples, fps, max(32, max(int(getattr(item, "bar_count", 32)) for item in overlays)), cancel_event
            )
        stereo_levels: tuple[np.ndarray, np.ndarray] | None = None
        if stereo is not None:
            self._report(progress_callback, 0.11, "Analyzing stereo level meter channels")
            stereo_levels = (
                self._analyze_rms(stereo[:, 0], fps, cancel_event),
                self._analyze_rms(stereo[:, 1], fps, cancel_event),
            )
        return levels, waveform_levels, stereo_levels

    def render_layers(
        self,
        audio_path: Path,
        overlays: Sequence[object],
        fps: int,
        directory: Path,
        cancel_event: threading.Event,
        progress_callback: Callable[[float, str], None] | None = None,
        track_windows: Sequence[tuple[float, ...]] = (),
    ) -> list[Path]:
        """Create one alpha-preserving video layer for every configured source."""
        if not overlays:
            return []
        levels, waveform_levels, stereo_levels = self._audio_levels(
            audio_path, overlays, fps, cancel_event, progress_callback,
        )
        paths: list[Path | None] = [None] * len(overlays)
        layer_progress = [0.0] * len(overlays)
        layer_frames = [0] * len(overlays)
        layer_frame_totals = [len(levels)] * len(overlays)
        progress_lock = threading.Lock()
        failure_lock = threading.Lock()
        layer_stop = threading.Event()
        first_failure: list[Exception] = []

        class LayerCancellation:
            def is_set(self) -> bool:
                return cancel_event.is_set() or layer_stop.is_set()

        layer_cancel = LayerCancellation()

        def encode_layer(index: int, overlay: object) -> tuple[int, Path]:
            if layer_cancel.is_set():
                raise PythonVisualizerError("Rendering was cancelled.")
            path = directory / f"python_visualizer_{index:02d}.mov"
            source_levels = waveform_levels if getattr(overlay, "kind", "") == "waveform" else levels
            if source_levels is None:
                source_levels = levels

            def report_layer(
                local: float, completed: int, total: int,
            ) -> None:
                # Retain every concurrent layer's latest state and publish one
                # combined message instead of letting worker messages overwrite
                # one another in the progress dialog.
                with progress_lock:
                    layer_progress[index] = max(
                        layer_progress[index], min(1.0, max(0.0, local)),
                    )
                    layer_frames[index] = max(layer_frames[index], completed)
                    layer_frame_totals[index] = max(1, total)
                    aggregate = sum(layer_progress) / len(layer_progress)
                    message = self._combined_layer_progress_message(
                        layer_frames, layer_frame_totals,
                    )
                self._report(
                    progress_callback, 0.15 + 0.85 * aggregate, message,
                )

            try:
                self._encode_layer(
                    path, overlay, source_levels, fps, layer_cancel, report_layer,
                    stereo_levels, track_windows,
                )
            except Exception as error:
                # Publish the root failure before waking siblings. Do not set
                # the caller's cancellation event: a failure is not a user cancel.
                with failure_lock:
                    if not first_failure:
                        first_failure.append(error)
                    layer_stop.set()
                raise
            return index, path

        worker_count = min(
            len(overlays), max(1, min(2, (os.cpu_count() or 2) // 2)),
        )
        self._report(
            progress_callback, 0.15,
            f"Preparing {len(overlays)} visualizer layer(s)",
        )
        with ThreadPoolExecutor(
            max_workers=worker_count, thread_name_prefix="visualizer-layer",
        ) as executor:
            futures = [
                executor.submit(copy_context().run, encode_layer, index, overlay)
                for index, overlay in enumerate(overlays)
            ]
            try:
                for future in as_completed(futures):
                    index, path = future.result()
                    paths[index] = path
            except BaseException:
                layer_stop.set()
                for future in futures:
                    future.cancel()
                # A stopped sibling can complete first; surface the original
                # error instead of an internal "cancelled" exception.
                with failure_lock:
                    failure = first_failure[0] if first_failure else None
                if failure is not None:
                    raise failure
                raise
        if cancel_event.is_set():
            raise PythonVisualizerError("Rendering was cancelled.")
        self._report(progress_callback, 1.0, "Visualizer frames complete")
        return [path for path in paths if path is not None]

    @contextmanager
    def stream_layers(
        self, audio_path: Path, overlays: Sequence[object], fps: int,
        directory: Path, cancel_event: threading.Event,
        progress_callback: Callable[[float, str], None] | None = None,
        track_windows: Sequence[tuple[float, ...]] = (),
    ) -> Iterator[list[list[str]]]:
        """Render visualizer overlay inputs using the file-backed fallback path."""
        yield [["-i", str(path)] for path in self.render_layers(
            audio_path, overlays, fps, directory, cancel_event,
            progress_callback, track_windows,
        )]

    @staticmethod
    def _report(
        callback: Callable[[float, str], None] | None, fraction: float, message: str,
    ) -> None:
        if callback is not None:
            callback(max(0.0, min(1.0, fraction)), message)

    def _decode_mono_audio(self, audio_path: Path, cancel_event: threading.Event) -> np.ndarray:
        """Decode compact PCM for analysis; FFmpeg does no visualizer rendering here."""
        values = self._decode_pcm(audio_path, 1, cancel_event)
        return values if len(values) else np.zeros(1, dtype=np.float32)

    def _decode_stereo_audio(self, audio_path: Path, cancel_event: threading.Event) -> np.ndarray:
        """Decode true left/right PCM through the same cancellable streaming path."""
        values = self._decode_pcm(audio_path, 2, cancel_event)
        if len(values) < 2:
            return np.zeros((1, 2), dtype=np.float32)
        return values[:len(values) // 2 * 2].reshape(-1, 2)

    def _decode_pcm(self, audio_path: Path, channels: int,
                    cancel_event: threading.Event) -> np.ndarray:
        """Drain binary PCM and bounded diagnostics concurrently; reap on exit."""
        if cancel_event.is_set():
            raise PythonVisualizerError("Rendering was cancelled.")
        command = [
            str(self.ffmpeg_executable), "-hide_banner", "-loglevel", "error", "-nostdin",
            "-i", str(audio_path), "-vn", "-ac", str(channels),
            "-ar", str(self.sample_rate), "-f", "s16le", "-",
        ]
        try:
            process = subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                **hidden_process_kwargs(),
            )
        except OSError as error:
            raise PythonVisualizerError(f"Could not start FFmpeg audio decoding: {error}") from error
        raw, diagnostics = bytearray(), bytearray()
        reader_errors: list[Exception] = []
        reader_failed = threading.Event()

        def drain(stream, sink, limit=None):
            try:
                if stream is None:
                    return
                while chunk := stream.read1(16 * 1024):
                    sink.extend(chunk)
                    if limit is not None and len(sink) > limit:
                        del sink[:-limit]
            except Exception as error:
                reader_errors.append(error)
                reader_failed.set()

        readers = [
            threading.Thread(target=drain, args=(process.stdout, raw), daemon=True),
            threading.Thread(target=drain, args=(process.stderr, diagnostics, 65536), daemon=True),
        ]
        started = []
        try:
            record_scoped_process(process, "ffmpeg")
            for reader in readers:
                reader.start()
                started.append(reader)
            # A blocked stdout read must not block cancellation or stderr.
            while process.poll() is None:
                if cancel_event.is_set() or reader_failed.is_set():
                    break
                cancel_event.wait(0.05)
        finally:
            try:
                self._stop_process(process)
                return_code = process.wait()
            finally:
                for reader in started:
                    reader.join()
                for stream in (process.stdout, process.stderr):
                    if stream is not None:
                        stream.close()
        if cancel_event.is_set():
            raise PythonVisualizerError("Rendering was cancelled.")
        if reader_errors:
            raise PythonVisualizerError("Could not read FFmpeg audio output.") from reader_errors[0]
        if return_code != 0:
            raise PythonVisualizerError(
                diagnostics.decode("utf-8", "replace").strip()
                or "Could not decode audio for the visualizer."
            )
        if len(raw) % (channels * 2):
            raise PythonVisualizerError("FFmpeg returned an incomplete PCM frame.")
        samples = np.frombuffer(raw, dtype="<i2").astype(np.float32)
        samples /= 32768.0
        return samples

    @staticmethod
    def _stop_process(process: subprocess.Popen[bytes]) -> None:
        """Terminate and reap a helper process, escalating only when necessary."""
        if process.poll() is not None:
            return
        try:
            process.terminate()
        except OSError:
            if process.poll() is None:
                raise
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
            except OSError:
                if process.poll() is None:
                    raise
            process.wait(timeout=3)

    @timed("audio.rms_seconds")
    def _analyze_rms(self, samples: np.ndarray, fps: int,
                     cancel_event: threading.Event) -> np.ndarray:
        """Return one actual channel RMS value per rendered frame."""
        if cancel_event.is_set():
            raise PythonVisualizerError("Rendering was cancelled.")
        native_values = analyze_pcm_windows(samples, fps, self.sample_rate)
        if native_values is not None:
            if cancel_event.is_set():
                raise PythonVisualizerError("Rendering was cancelled.")
            return native_values
        frame_count = max(1, math.ceil(len(samples) * fps / self.sample_rate))
        result = np.zeros(frame_count, dtype=np.float32)
        for index in range(frame_count):
            if cancel_event.is_set():
                raise PythonVisualizerError("Rendering was cancelled.")
            start = round(index * self.sample_rate / fps)
            end = min(len(samples), round((index + 1) * self.sample_rate / fps))
            window = samples[start:end]
            result[index] = float(np.sqrt(np.mean(window * window))) if len(window) else 0.0
        return result

    @timed("audio.waveform_seconds")
    def _analyze_waveform(self, samples: np.ndarray, fps: int, points: int,
                          cancel_event: threading.Event) -> np.ndarray:
        """Sample signed PCM windows for a genuine time-domain waveform."""
        if cancel_event.is_set():
            raise PythonVisualizerError("Rendering was cancelled.")
        native_values = analyze_pcm_windows(samples, fps, self.sample_rate, points=points)
        if native_values is not None:
            if cancel_event.is_set():
                raise PythonVisualizerError("Rendering was cancelled.")
            return native_values
        frame_count = max(1, math.ceil(len(samples) * fps / self.sample_rate))
        result = np.zeros((frame_count, points), dtype=np.float32)
        for index in range(frame_count):
            if cancel_event.is_set():
                raise PythonVisualizerError("Rendering was cancelled.")
            start = round(index * self.sample_rate / fps)
            end = min(len(samples), round((index + 1) * self.sample_rate / fps))
            window = samples[start:end]
            if len(window) > 1:
                result[index] = np.interp(
                    np.linspace(0, len(window) - 1, points), np.arange(len(window)), window
                )
        return result

    def preview_levels(self, audio_path: Path, seconds: float, bands: int) -> np.ndarray:
        """Analyze a short real-audio window for an export-preview frame."""
        command = [
            str(self.ffmpeg_executable), "-hide_banner", "-loglevel", "error",
            "-ss", f"{max(0.0, seconds):.3f}", "-t", "0.18", "-i", str(audio_path),
            "-vn", "-ac", "1", "-ar", str(self.sample_rate), "-f", "s16le", "-",
        ]
        try:
            completed = subprocess.run(
                command, capture_output=True, check=False, timeout=10,
                **hidden_process_kwargs(),
            )
        except (OSError, subprocess.TimeoutExpired):
            # Full Preview must remain recoverable when a damaged/network audio
            # file or a broken FFmpeg process stops responding. The idle level
            # is deliberately nonzero so the source remains visible for repair.
            return np.full(max(4, bands), 0.08, dtype=np.float32)
        if completed.returncode != 0 or not completed.stdout:
            return np.full(max(4, bands), 0.08, dtype=np.float32)
        samples = np.frombuffer(completed.stdout, dtype="<i2").astype(np.float32) / 32768.0
        window = np.hanning(self.fft_size).astype(np.float32)
        segment = np.zeros(self.fft_size, dtype=np.float32)
        length = min(len(samples), self.fft_size)
        segment[:length] = samples[:length]
        frequencies = np.fft.rfftfreq(self.fft_size, 1 / self.sample_rate)
        edges = np.geomspace(35.0, self.sample_rate / 2, max(4, bands) + 1)
        spectrum = np.abs(np.fft.rfft(segment * window)) / (self.fft_size / 2)
        bins, probes = self._frequency_band_layout(frequencies, edges)
        return self._frequency_band_values(spectrum, frequencies, bins, probes)

    @staticmethod
    def music_envelope(levels: np.ndarray, fps: float, profile: tuple,
                       cancel_event: threading.Event | None = None) -> np.ndarray:
        """Source-specific response, evaluated once on the track clock."""
        values = np.asarray(levels, dtype=np.float32)
        if values.ndim == 1:
            values = values.reshape(1, -1)
        if values.size == 0:
            return np.zeros(1, dtype=np.float32)
        band, attack_seconds, release_seconds, sensitivity, threshold, curve = profile
        count = values.shape[1]
        # FFT bands are logarithmic, from 35 Hz to Nyquist.
        bounds = {"bass": (0, max(1, count // 6)),
                  "mid": (count // 6, max(count // 6 + 1, count * 2 // 3)),
                  "treble": (count * 2 // 3, count), "full": (0, count)}
        start, end = bounds[band]
        energy = np.mean(values[:, start:end], axis=1)
        floor, ceiling = np.percentile(energy, (20, 95))
        normalized = np.clip((energy - floor) / max(1e-6, ceiling - floor), 0, 1)
        target = np.clip((normalized * sensitivity - threshold) / (1 - threshold), 0, 1)
        target = target ** {"soft": 0.6, "linear": 1.0, "punchy": 2.0}[curve]
        rates = [1.0 if seconds <= 0 else 1 - math.exp(-math.log(10) / (max(1, fps) * seconds))
                 for seconds in (attack_seconds, release_seconds)]
        result = np.zeros_like(target, dtype=np.float32)
        previous = 0.0
        for index, value in enumerate(target):
            if cancel_event is not None and index % 1024 == 0 and cancel_event.is_set():
                raise PythonVisualizerError("Music reaction analysis cancelled.")
            previous += (float(value) - previous) * rates[0 if value > previous else 1]
            result[index] = previous
        return result

    @staticmethod
    def music_reaction_level(envelope: object, fps: float, elapsed: float, offset: float = 0) -> float:
        if envelope is None or elapsed - offset < 0:
            return 0.0
        try:
            frame = round((elapsed - offset) * fps)
            return float(envelope[frame]) if frame < len(envelope) else 0.0
        except (IndexError, TypeError, ValueError):
            return 0.0

    @staticmethod
    def bass_envelope(levels: np.ndarray, fps: float = 30) -> np.ndarray:
        """Return a smooth, track-normalized 0..1 low-frequency envelope."""
        values = np.asarray(levels, dtype=np.float32)
        if values.ndim == 1:
            values = values.reshape(1, -1)
        if values.size == 0:
            return np.zeros(1, dtype=np.float32)
        low = np.mean(values[:, :max(1, values.shape[1] // 6)], axis=1)
        floor = float(np.percentile(low, 20))
        ceiling = float(np.percentile(low, 95))
        target = np.clip((low - floor) / max(1e-6, ceiling - floor), 0.0, 1.0)
        result = np.zeros_like(target, dtype=np.float32)
        step = 30.0 / max(1.0, fps)
        attack, release = 1.0 - 0.28 ** step, 1.0 - 0.82 ** step
        previous = 0.0
        for index, value in enumerate(target):
            rate = attack if value > previous else release
            previous += (float(value) - previous) * rate
            result[index] = previous
        return result

    @staticmethod
    def preview_image(width: int, height: int, overlay: object, levels: np.ndarray,
                      frame_index: int, processed: bool = False,
                      frame_rate: int = 60,
                      channel_values: tuple[float, ...] | None = None,
                      peak_values: tuple[float, ...] | None = None,
                      logical_size: tuple[float, float] | None = None,
                      time_seconds: float | None = None) -> QImage:
        """Create one overlay image with the same drawing rules used for export."""
        count = clamp_visualizer_bars(getattr(overlay, "bar_count", 32))
        if processed:
            values = PythonVisualizerRenderer._resample_levels(levels, count)
        else:
            values = PythonVisualizerRenderer.process_level_sequence(
                np.asarray(levels, dtype=np.float32).reshape(1, -1), overlay, count, fps=frame_rate,
            )[0]
        return PythonVisualizerRenderer._draw_frame(
            width, height, overlay, values, frame_index,
            channel_values=channel_values, frame_rate=frame_rate,
            peak_values=peak_values,
            logical_size=logical_size,
            time_seconds=time_seconds,
        )

    @timed("audio.fft_levels_seconds")
    def _analyze_levels(self, samples: np.ndarray, fps: int, bands: int,
                        cancel_event: threading.Event) -> np.ndarray:
        """Return smooth logarithmic-frequency levels for every output frame."""
        return self._analyze_level_layouts(samples, fps, (bands,), cancel_event)[bands]

    def _analyze_level_layouts(self, samples, fps, band_counts, cancel_event):
        """Reduce one FFT batch into independent Canvas and overlay band layouts."""
        frame_count = max(1, math.ceil(len(samples) * fps / self.sample_rate))
        window = np.hanning(self.fft_size).astype(np.float32)
        frequencies = np.fft.rfftfreq(self.fft_size, 1 / self.sample_rate)
        layouts = {}
        interp_plans = {}
        results = {}
        for count in dict.fromkeys(band_counts):
            edges = np.geomspace(35.0, self.sample_rate / 2, count + 1)
            bins, probes = self._frequency_band_layout(frequencies, edges)
            layouts[count] = (bins, probes)
            # Precompute linear interpolation indices and weights once per band
            # layout so the NumPy fallback never runs per-frame np.interp loops.
            flat_probes = probes.reshape(-1).astype(np.float64)
            right_idx = np.clip(
                np.searchsorted(frequencies, flat_probes, side="right"),
                1, len(frequencies) - 1,
            )
            left_idx = right_idx - 1
            f_left = frequencies[left_idx]
            f_right = frequencies[right_idx]
            dx = f_right - f_left
            safe_dx = np.where(dx == 0.0, 1.0, dx)
            weight = np.where(dx == 0.0, 1.0, (flat_probes - f_left) / safe_dx)
            weight = np.where(
                flat_probes <= frequencies[0], 0.0,
                np.where(flat_probes >= frequencies[-1], 1.0, weight),
            )
            interp_plans[count] = (left_idx, right_idx, weight)
            results[count] = np.zeros((frame_count, count), dtype=np.float32)
        # Pad the signal once so every centered FFT window can be gathered with
        # direct integer indexing instead of per-batch boolean masking.
        half = self.fft_size // 2
        safe_fps = max(1, fps)
        max_center = (frame_count - 1) * self.sample_rate // safe_fps
        right_pad = max(half, max_center + self.fft_size - (half + len(samples)))
        padded_samples = np.pad(
            np.asarray(samples, dtype=np.float32), (half, right_pad), mode="constant",
        )
        window_offsets = np.arange(self.fft_size, dtype=np.int64)
        batch_size = 2048
        for batch_start in range(0, frame_count, batch_size):
            if cancel_event.is_set():
                raise PythonVisualizerError("Rendering was cancelled.")
            batch_end = min(frame_count, batch_start + batch_size)
            frame_indices = np.arange(batch_start, batch_end, dtype=np.int64)
            centers = frame_indices * self.sample_rate // safe_fps
            segments = padded_samples[centers[:, None] + window_offsets[None, :]]
            # Normalize FFT magnitude by its window size.  Raw FFT values are much
            # larger than audible amplitude and previously saturated almost every
            # bar, making quiet passages look like a solid rectangle.
            spectra = (
                np.abs(np.fft.rfft(segments * window, axis=1))
                / (self.fft_size / 2)
            )
            for count, (bins, probes) in layouts.items():
                result = results[count]
                accelerated = reduce_frequency_bands(spectra, frequencies, bins, probes)
                if accelerated is not None:
                    result[batch_start:batch_end] = accelerated
                    continue
                left_idx, right_idx, weight = interp_plans[count]
                interpolated = (
                    spectra[:, left_idx]
                    + (spectra[:, right_idx] - spectra[:, left_idx]) * weight
                )
                values = np.max(interpolated.reshape(len(spectra), count, 5), axis=2)
                for band_index, band in enumerate(bins):
                    if len(band):
                        values[:, band_index] = np.maximum(
                            values[:, band_index], np.max(spectra[:, band], axis=1),
                        )
                # The scalar reducer returned float32 before clipping. Keep that
                # rounding order for byte-identical bass/music reaction envelopes.
                result[batch_start:batch_end] = np.clip(values.astype(np.float32), 0.0, 2.0)
        return results

    @staticmethod
    def _frequency_band_layout(
        frequencies: np.ndarray, edges: np.ndarray,
    ) -> tuple[tuple[np.ndarray, ...], np.ndarray]:
        """Prepare logarithmic bands without assuming each contains an FFT bin.

        At 8 kHz with a 512-point FFT, low-frequency bins are 15.625 Hz apart.
        A 36–96 band logarithmic layout has several narrower bands, so assigning
        only whole FFT bins leaves deterministic holes. Five logarithmic probes
        per band let those ranges interpolate the neighboring measured bins while
        the real in-band maximum still preserves sharp musical peaks.
        """
        bins = tuple(
            np.flatnonzero(
                (frequencies >= edges[index])
                & (frequencies < edges[index + 1])
            )
            for index in range(len(edges) - 1)
        )
        probes = np.stack([
            np.geomspace(edges[index], edges[index + 1], 5)
            for index in range(len(edges) - 1)
        ]).astype(np.float32, copy=False)
        return bins, probes

    @staticmethod
    def _frequency_band_values(
        spectrum: np.ndarray,
        frequencies: np.ndarray,
        bins: tuple[np.ndarray, ...],
        probes: np.ndarray,
    ) -> np.ndarray:
        """Measure every band using real peaks plus interpolated FFT samples."""
        interpolated = np.interp(
            probes.reshape(-1), frequencies, spectrum,
        ).reshape(probes.shape)
        values = np.max(interpolated, axis=1)
        for index, band in enumerate(bins):
            if len(band):
                values[index] = max(values[index], float(np.max(spectrum[band])))
        return values.astype(np.float32, copy=False)

    def _encode_layer(
        self,
        path: Path,
        overlay: object,
        all_levels: np.ndarray,
        fps: int,
        cancel_event: threading.Event,
        progress_callback: Callable[[float, int, int], None] | None,
        stereo_levels: tuple[np.ndarray, np.ndarray] | None = None,
        track_windows: Sequence[tuple[float, ...]] = (),
    ) -> None:
        """Stream local RGBA frames into an alpha-capable MOV file."""
        if cancel_event.is_set():
            raise PythonVisualizerError("Rendering was cancelled.")
        width = max(8, int(getattr(overlay, "width")))
        height = max(8, int(getattr(overlay, "height")))
        command = [
            str(self.ffmpeg_executable), "-hide_banner", "-loglevel", "error", "-y",
            "-f", "rawvideo", "-pix_fmt", "rgba", "-video_size", f"{width}x{height}",
            "-framerate", str(fps), "-i", "-", "-an", "-c:v", "qtrle", "-pix_fmt", "argb", str(path),
        ]
        try:
            process = subprocess.Popen(
                command, stdin=subprocess.PIPE, stderr=subprocess.PIPE,
                **hidden_process_kwargs(),
            )
        except OSError as error:
            raise PythonVisualizerError(f"Could not start Python visualizer encoding: {error}") from error
        diagnostics = bytearray()
        reader_errors: list[Exception] = []
        reader_failed = threading.Event()
        finished = threading.Event()
        stop_errors: list[Exception] = []

        def drain_stderr():
            try:
                if process.stderr is not None:
                    while chunk := process.stderr.read1(16 * 1024):
                        diagnostics.extend(chunk)
                        if len(diagnostics) > 65536:
                            del diagnostics[:-65536]
            except Exception as error:
                reader_errors.append(error)
                reader_failed.set()

        def watch_cancel():
            # Frame production stays on the caller's thread. A separate
            # watcher can stop FFmpeg even while its stdin write is blocked.
            while not finished.wait(0.05):
                if cancel_event.is_set() or reader_failed.is_set():
                    try:
                        self._stop_process(process)
                    except Exception as error:
                        stop_errors.append(error)
                    return

        reader = threading.Thread(target=drain_stderr, daemon=True)
        watcher = threading.Thread(target=watch_cancel, daemon=True)
        started = []
        write_error = None
        return_code = None
        try:
            record_scoped_process(process, "ffmpeg")
            assert process.stdin is not None
            for thread in (reader, watcher):
                thread.start()
                started.append(thread)
            try:
                for image in self._layer_frames(
                    overlay, all_levels, fps, cancel_event, progress_callback,
                    stereo_levels, track_windows,
                ):
                    if cancel_event.is_set():
                        raise PythonVisualizerError("Rendering was cancelled.")
                    if reader_failed.is_set():
                        raise PythonVisualizerError("Could not read visualizer encoder output.")
                    process.stdin.write(image.constBits())
                process.stdin.close()
                return_code = process.wait()
            except OSError as error:
                write_error = error
        finally:
            finished.set()
            if watcher in started:
                watcher.join()
            try:
                self._stop_process(process)
            finally:
                if reader in started:
                    reader.join()
                for stream in (process.stdin, process.stderr):
                    if stream is not None and not stream.closed:
                        try:
                            stream.close()
                        except OSError:
                            pass
        if cancel_event.is_set():
            raise PythonVisualizerError("Rendering was cancelled.")
        if stop_errors:
            raise PythonVisualizerError("Could not stop visualizer encoder.") from stop_errors[0]
        if reader_errors:
            raise PythonVisualizerError("Could not read visualizer encoder output.") from reader_errors[0]
        stderr = diagnostics.decode("utf-8", "replace").strip()
        if write_error is not None:
            raise PythonVisualizerError(
                stderr or f"Visualizer encoder stopped unexpectedly: {write_error}"
            ) from write_error
        if return_code != 0:
            raise PythonVisualizerError(stderr or "Could not encode the Python visualizer layer.")

    def _layer_frames(
        self, overlay: object, all_levels: np.ndarray, fps: int,
        cancel_event: threading.Event,
        progress_callback: Callable[[float, int, int], None] | None,
        stereo_levels: tuple[np.ndarray, np.ndarray] | None = None,
        track_windows: Sequence[tuple[float, ...]] = (),
        *, start_frame: int = 0, frame_step: int = 1,
        image_format: QImage.Format = QImage.Format.Format_RGBA8888,
    ) -> Iterator[QImage]:
        """Share exactly the same drawing, timing and alpha on both output paths.

        A diagnostic may seek to a distant presentation frame without painting
        every intervening Qt image. Attack/release and meter peak history are
        still computed from frame zero using the production sequence processors.
        This optional path does not alter ordinary export (start_frame=0).
        """
        width = max(8, int(getattr(overlay, "width")))
        height = max(8, int(getattr(overlay, "height")))
        bar_count = clamp_visualizer_bars(getattr(overlay, "bar_count", 32))
        processed_levels = (
            np.zeros((len(all_levels), 1), dtype=np.float32)
            if getattr(overlay, "kind", "") in {"particles", "level_meter"}
            else self.process_level_sequence(all_levels, overlay, bar_count, fps=fps)
        )
        meter_levels: np.ndarray | None = None
        meter_peaks: np.ndarray | None = None
        if getattr(overlay, "kind", "") == "level_meter":
            if stereo_levels is not None:
                raw_meter = np.column_stack(stereo_levels)
            else:
                raw_meter = np.mean(np.maximum(all_levels, 0.0), axis=1, keepdims=True)
            meter_levels, meter_peaks = self.process_meter_sequence(
                raw_meter, overlay, fps,
            )
        if (type(start_frame) is not int or start_frame < 0
                or (start_frame > 0 and start_frame >= len(processed_levels))):
            raise ValueError("Requested overlay start frame exceeds the analyzed audio")
        if type(frame_step) is not int or frame_step < 1:
            raise ValueError("Overlay frame step must be a positive integer")
        frame_buffer = QImage()
        colored_overlay = overlay
        colored_track_index = -2
        # Parallel native producers render every Nth frame. Every value used
        # below is indexed by the absolute frame, so a stride is exact.
        for frame_index in range(start_frame, len(processed_levels), frame_step):
            selected = processed_levels[frame_index]
            if cancel_event.is_set():
                raise PythonVisualizerError("Rendering was cancelled.")
            channel_values = None
            peak_values = None
            if meter_levels is not None and meter_peaks is not None:
                meter_index = min(frame_index, len(meter_levels) - 1)
                channel_values = tuple(float(value) for value in meter_levels[meter_index])
                peak_values = tuple(float(value) for value in meter_peaks[meter_index])
            timeline_start = max(0.0, float(getattr(overlay, "timeline_start", 0.0)))
            timeline_duration = max(0.0, float(getattr(overlay, "timeline_duration", 0.0)))
            frame_seconds = frame_index / max(1, fps)
            personal_colors = tuple(getattr(overlay, "personal_colors", ()))
            track_index = self._track_index_at(frame_seconds, track_windows)
            if personal_colors and track_index != colored_track_index:
                selected_color = (
                    personal_colors[track_index]
                    if 0 <= track_index < len(personal_colors)
                    else str(getattr(overlay, "color", "#FFFFFF"))
                )
                colored_overlay = replace(
                    overlay,
                    color=selected_color,
                    particle_secondary_color=selected_color,
                    level_meter_low_color=selected_color,
                    level_meter_mid_color=selected_color,
                    level_meter_high_color=selected_color,
                )
                colored_track_index = track_index
            visible = not (
                frame_seconds < timeline_start
                or (timeline_duration > 0.0
                    and frame_seconds >= timeline_start + timeline_duration)
            )
            if visible:
                frame_buffer = self._draw_frame(
                    width, height, colored_overlay, selected, frame_index,
                    channel_values=channel_values, image_buffer=frame_buffer,
                    frame_rate=fps, peak_values=peak_values,
                    image_format=image_format,
                )
                frame_buffer = self.transform_layer(
                    frame_buffer, overlay, frame_seconds, track_windows,
                )
            else:
                if (frame_buffer.width() != width or frame_buffer.height() != height
                        or frame_buffer.format() != image_format):
                    frame_buffer = QImage(width, height, image_format)
                frame_buffer.fill(0)
            yield frame_buffer
            completed_in_layer = frame_index + 1
            if progress_callback and (
                completed_in_layer == 1
                or completed_in_layer % 12 == 0
                or completed_in_layer == len(processed_levels)
            ):
                progress_callback(
                    completed_in_layer / len(processed_levels),
                    completed_in_layer,
                    len(processed_levels),
                )

    @staticmethod
    def _animation_state(
        seconds: float,
        track_windows: Sequence[tuple[float, ...]],
        overlay: object,
    ) -> tuple[str, float, bool] | None:
        """Resolve one reactive source's per-track entrance or exit state.

        A window may carry ``(start, duration, mix_in, mix_out)``: the audio mix
        after its start / before its end, which ``animation_fit_mix`` animations
        last instead of their own durations (see frame_state.mix_animation).
        """
        if not track_windows:
            return None
        animation_in = str(getattr(overlay, "animation_in", "none"))
        animation_out = str(getattr(overlay, "animation_out", "none"))
        configured_in = max(0.001, float(getattr(overlay, "animation_in_duration", 0.45)))
        configured_out = max(0.001, float(getattr(overlay, "animation_out_duration", 0.45)))
        fit_mix = bool(getattr(overlay, "animation_fit_mix", False))
        for index, window in enumerate(track_windows):
            start, duration = window[0], window[1]
            mix_in, mix_out = (window[2], window[3]) if len(window) > 3 else (0.0, 0.0)
            in_duration = mix_in if fit_mix and mix_in > 0.0 else configured_in
            out_duration = mix_out if fit_mix and mix_out > 0.0 else configured_out
            end = start + duration
            if seconds < start:
                if index == 0 and animation_in != "none":
                    return animation_in, 0.0, True
                if index > 0 and animation_out != "none":
                    return animation_out, 1.0, False
                return None
            if seconds < end:
                if animation_in != "none" and seconds < start + in_duration:
                    return animation_in, min(1.0, (seconds - start) / in_duration), True
                if animation_out != "none" and seconds >= end - out_duration:
                    return animation_out, min(1.0, (seconds - (end - out_duration)) / out_duration), False
                return None
        if animation_out != "none":
            return animation_out, 1.0, False
        return None

    @staticmethod
    def _track_index_at(
        seconds: float, track_windows: Sequence[tuple[float, ...]],
    ) -> int:
        """Return the active track index, or -1 while the timeline is in a gap."""
        for index, (start, duration, *_mix) in enumerate(track_windows):
            if start <= seconds < start + duration:
                return index
        return -1

    @classmethod
    def transform_layer(
        cls, image: QImage, overlay: object, seconds: float,
        track_windows: Sequence[tuple[float, ...]], size: tuple[float, float] | None = None,
    ) -> QImage:
        """Apply the source's entrance/exit and its looping motion at ``seconds``.

        ``size`` is the layer size the motion is scaled to (default: the overlay's).
        """
        width, height = size or (
            float(getattr(overlay, "width", image.width())),
            float(getattr(overlay, "height", image.height())),
        )
        loop = loop_pose(
            str(getattr(overlay, "loop_motion", "none")), seconds,
            float(getattr(overlay, "loop_motion_period", 4.0)),
            float(getattr(overlay, "loop_motion_amount", 1.0)), width, height,
        )
        state = cls._animation_state(seconds, track_windows, overlay)
        if state is None and loop.is_identity:
            return image
        style, progress, entering = state or ("none", 1.0, True)
        return cls._apply_animation(image, style, progress, entering, width, height, loop)

    @staticmethod
    def _apply_animation(
        image: QImage, style: str, raw_progress: float, entering: bool,
        source_width: float | None = None, source_height: float | None = None,
        loop: AnimationPose = AnimationPose(),
    ) -> QImage:
        """Apply the Canvas animation pose (plus any loop motion) to a reactive layer."""
        width = float(image.width())
        height = float(image.height())
        pose = animation_pose(
            style, raw_progress, entering,
            source_width if source_width is not None else width,
            source_height if source_height is not None else height,
        )
        if style != "none":
            # Reactive layers keep a balanced fade: their motion is clipped to
            # the layer box, so the fade carries more of the transition.
            raw_progress = max(0.0, min(1.0, raw_progress))
            pose = replace(pose, opacity=(
                ease_in_out_cubic(raw_progress)
                if entering else 1.0 - ease_in_out_cubic(raw_progress)
            ))
        pose = pose.combined(loop)
        if pose.opacity <= 0.0:
            transparent = QImage(image.size(), image.format())
            transparent.fill(0)
            return transparent
        result = QImage(image.size(), image.format())
        result.fill(0)
        painter = QPainter(result)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.setOpacity(pose.opacity)
        painter.translate(width / 2.0 + pose.dx, height / 2.0 + pose.dy)
        painter.rotate(pose.rotation)
        painter.scale(pose.scale * pose.scale_x, pose.scale)
        painter.translate(-width / 2.0, -height / 2.0)
        painter.drawImage(QPointF(0.0, 0.0), image)
        painter.end()
        return result

    @staticmethod
    def _frame_progress_message(
        layer_number: int, layer_count: int, frame_number: int, layer_frames: int,
        completed_frames: int, total_frames: int, elapsed_seconds: float,
    ) -> str:
        """Build a detailed and stable progress description for the export dialog."""
        percent = 100.0 * completed_frames / max(1, total_frames)
        message = (
            f"Visualizer {layer_number}/{layer_count} · frame "
            f"{frame_number:,}/{layer_frames:,} · {percent:.1f}%"
        )
        if completed_frames >= 12 and elapsed_seconds > 0.2:
            rate = completed_frames / elapsed_seconds
            remaining = max(0.0, total_frames - completed_frames) / max(0.001, rate)
            message += f" · about {PythonVisualizerRenderer._format_duration(remaining)} remaining"
        return message

    @staticmethod
    def _combined_layer_progress_message(
        completed_frames: Sequence[int], total_frames: Sequence[int],
    ) -> str:
        """Show every parallel visualizer's latest state in one stable message."""
        layer_count = len(total_frames)
        lines = []
        for index, (completed, total) in enumerate(
            zip(completed_frames, total_frames, strict=True),
        ):
            bounded_total = max(1, total)
            bounded_completed = min(bounded_total, max(0, completed))
            percent = 100.0 * bounded_completed / bounded_total
            lines.append(
                f"Visualizer {index + 1}/{layer_count} · frame "
                f"{bounded_completed:,}/{bounded_total:,} · {percent:.1f}%"
            )
        completed_total = sum(max(0, value) for value in completed_frames)
        frame_total = sum(max(1, value) for value in total_frames)
        overall_percent = 100.0 * completed_total / max(1, frame_total)
        lines.append(
            f"All visualizers · frame {completed_total:,}/{frame_total:,}"
            f" · {overall_percent:.1f}%"
        )
        return "\n".join(lines)

    @staticmethod
    def _format_duration(seconds: float) -> str:
        total = max(0, round(seconds))
        minutes, seconds_part = divmod(total, 60)
        hours, minutes = divmod(minutes, 60)
        if hours:
            return f"{hours:d}:{minutes:02d}:{seconds_part:02d}"
        return f"{minutes:02d}:{seconds_part:02d}"

    @staticmethod
    def _resample_levels(values: np.ndarray, count: int) -> np.ndarray:
        positions = np.linspace(0, len(values) - 1, count)
        return np.interp(positions, np.arange(len(values)), values)

    @staticmethod
    def process_level_sequence(all_levels: np.ndarray, overlay: object,
                               count: int, *, fps: float = 60) -> np.ndarray:
        """Apply response controls in time, using 60 FPS as the legacy reference."""
        if not math.isfinite(fps) or fps <= 0:
            raise ValueError("Visualizer FPS must be positive and finite.")
        levels = np.asarray(all_levels, dtype=np.float32)
        if levels.ndim == 1:
            levels = levels.reshape(1, -1)
        count = clamp_visualizer_bars(count)
        kind = str(getattr(overlay, "kind", "visualizer"))
        waveform = kind == "waveform"
        sensitivity = max(0.25, min(3.0, float(getattr(overlay, "sensitivity", 1.2))))
        gate = max(0.0, min(0.1, float(getattr(overlay, "noise_gate", 0.003))))
        minimum = max(0.0, min(0.5, float(getattr(overlay, "min_level", 0.0))))
        maximum = max(minimum, min(1.0, float(getattr(overlay, "max_level", 0.96))))
        curve = max(0.25, min(3.0, float(getattr(overlay, "curve", 0.9))))
        spatial = max(0.0, min(1.0, float(getattr(overlay, "smoothing", 0.18))))

        # Overall response remains a useful master control.  Attack and release
        # then independently shape upward and downward motion around its legacy
        # default of 0.22.
        reactivity = max(0.05, min(0.8, float(getattr(overlay, "reactivity", 0.22))))
        response_scale = (reactivity / 0.22) * (60.0 / fps)
        attack = max(0.01, min(1.0, float(getattr(overlay, "attack", 0.55))))
        release = max(0.01, min(1.0, float(getattr(overlay, "release", 0.16))))
        attack_alpha = 1.0 - (1.0 - attack) ** response_scale
        release_alpha = 1.0 - (1.0 - release) ** response_scale
        agc_up_alpha = 1.0 - math.exp(-1.0 / (fps * SPECTRUM_AGC_RISE_SECONDS))
        agc_down_alpha = 1.0 - math.exp(-1.0 / (fps * SPECTRUM_AGC_FALL_SECONDS))

        native_result = process_level_sequence_native(
            levels,
            count,
            waveform=waveform,
            sensitivity=sensitivity,
            gate=gate,
            minimum=minimum,
            maximum=maximum,
            curve=curve,
            spatial=spatial,
            attack_alpha=attack_alpha,
            release_alpha=release_alpha,
            agc_up_alpha=agc_up_alpha,
            agc_down_alpha=agc_down_alpha,
        )
        if native_result is not None:
            return native_result

        if len(levels) == 0:
            return np.zeros((0, count), dtype=np.float32)

        src_cols = levels.shape[1]
        if src_cols == count:
            work = levels.astype(np.float32, copy=True)
        else:
            positions = np.linspace(0, src_cols - 1, count)
            lower = np.floor(positions).astype(np.intp)
            upper = np.minimum(lower + 1, src_cols - 1)
            frac = (positions - lower).astype(np.float64)
            left_vals = levels[:, lower].astype(np.float64)
            right_vals = levels[:, upper].astype(np.float64)
            work = (left_vals + (right_vals - left_vals) * frac).astype(np.float32)

        if waveform:
            work *= sensitivity
            work[np.abs(work) < gate] = 0.0
            work = np.sign(work) * np.power(
                np.clip(np.abs(work), 0.0, 1.0), curve,
            ) * maximum
        else:
            if count > 1:
                positions = np.linspace(0.0, 1.0, count, dtype=np.float32)
                tilt = np.power(
                    np.float32(SPECTRUM_TILT_FREQ_RATIO),
                    np.float32(SPECTRUM_TILT_EXPONENT) * positions,
                ).astype(np.float32, copy=False)
                work *= tilt
            min_ref = np.float32(SPECTRUM_AGC_MIN_REF)
            init_ref = np.float32(SPECTRUM_AGC_INIT_REF)
            target_gain = np.float32(SPECTRUM_AGC_TARGET_GAIN)
            comp = np.float32(SPECTRUM_LOG_COMPRESSION)
            inv_log = np.float32(1.0 / math.log(1.0 + SPECTRUM_LOG_COMPRESSION))
            sens_f32 = np.float32(sensitivity)
            gate_f32 = np.float32(gate)
            agc_up_f32 = np.float32(agc_up_alpha)
            agc_down_f32 = np.float32(agc_down_alpha)

            first_peak = np.float32(np.max(work[0]))
            agc_ref = np.maximum(min_ref, first_peak) if first_peak > gate_f32 else init_ref
            for frame_index in range(len(work)):
                row = work[frame_index]
                frame_peak = np.float32(np.max(row))
                if frame_peak > gate_f32:
                    target_ref = np.maximum(min_ref, frame_peak)
                    agc_alpha = agc_up_f32 if target_ref > agc_ref else agc_down_f32
                    agc_ref = np.float32(agc_ref + (target_ref - agc_ref) * agc_alpha)
                scale = np.float32((sens_f32 * target_gain) / agc_ref)
                gated = np.where(np.abs(row * sens_f32) < gate_f32, np.float32(0.0), row)
                norm = np.maximum(gated * scale, np.float32(0.0))
                val = np.log1p(norm * comp) * inv_log
                val = np.power(np.clip(val, np.float32(0.0), np.float32(1.0)), np.float32(curve))
                work[frame_index] = np.float32(minimum) + val * np.float32(maximum - minimum)
        if spatial > 0.0 and count > 2:
            padded = np.pad(work, ((0, 0), (1, 1)), mode="edge")
            neighbours = (padded[:, :-2] + 2.0 * padded[:, 1:-1] + padded[:, 2:]) * 0.25
            work = work * (1.0 - spatial) + neighbours * spatial

        result = np.zeros((len(work), count), dtype=np.float32)
        previous = np.zeros(count, dtype=np.float32)
        if not waveform:
            previous.fill(minimum)
        attack_f32 = np.float32(attack_alpha)
        release_f32 = np.float32(release_alpha)
        for frame_index, values in enumerate(work):
            rising = np.abs(values) > np.abs(previous) if waveform else values > previous
            alpha = np.where(rising, attack_f32, release_f32)
            previous = previous + (values - previous) * alpha
            result[frame_index] = previous
        return result

    @staticmethod
    def process_meter_sequence(raw_levels: np.ndarray, overlay: object,
                               fps: int) -> tuple[np.ndarray, np.ndarray]:
        """Apply true RMS gain, ballistics, and peak hold to meter channels."""
        raw = np.asarray(raw_levels, dtype=np.float32)
        if raw.ndim == 1:
            raw = raw.reshape(-1, 1)
        mode = str(getattr(overlay, "level_meter_mode", "stereo"))
        if mode == "mono" and raw.shape[1] > 1:
            raw = np.mean(raw, axis=1, keepdims=True)
        elif mode != "mono" and raw.shape[1] == 1:
            raw = np.repeat(raw, 2, axis=1)
        sensitivity = max(
            0.25, min(4.0, float(getattr(overlay, "level_meter_sensitivity", 1.2)))
        )
        minimum = max(
            0.0, min(0.5, float(getattr(overlay, "level_meter_min_level", 0.0)))
        )
        maximum = max(
            minimum, min(1.0, float(getattr(overlay, "level_meter_max_level", 1.0)))
        )
        target = np.sqrt(np.clip(raw * sensitivity * 1.8, 0.0, 1.0))
        target = minimum + target * (maximum - minimum)
        fps_scale = 60.0 / max(1.0, float(fps))
        attack = max(0.01, min(1.0, float(getattr(overlay, "level_meter_attack", 0.65))))
        release = max(0.01, min(1.0, float(getattr(overlay, "level_meter_release", 0.18))))
        if fps_scale == 1.0:
            attack_alpha = attack
            release_alpha = release
        else:
            attack_alpha = 1.0 if attack >= 1.0 else 1.0 - (1.0 - attack) ** fps_scale
            release_alpha = 1.0 if release >= 1.0 else 1.0 - (1.0 - release) ** fps_scale
        hold_frames = max(
            0, round(float(getattr(overlay, "level_meter_peak_hold", 0.35)) * max(1, fps))
        )
        peak_decay = max(
            0.05, min(3.0, float(getattr(overlay, "level_meter_peak_decay", 0.7)))
        ) / max(1, fps)
        native_result = process_meter_sequence_native(
            target,
            minimum=minimum,
            attack=attack_alpha,
            release=release_alpha,
            hold_frames=hold_frames,
            peak_decay=peak_decay,
        )
        if native_result is not None:
            return native_result
        levels = np.zeros_like(target, dtype=np.float32)
        peaks = np.zeros_like(target, dtype=np.float32)
        previous = np.full(target.shape[1], minimum, dtype=np.float32)
        peak = previous.copy()
        hold = np.zeros(target.shape[1], dtype=np.int32)
        for frame_index, values in enumerate(target):
            alpha = np.where(values > previous, attack_alpha, release_alpha).astype(np.float32)
            previous = previous + (values - previous) * alpha
            levels[frame_index] = previous
            raised = previous >= peak
            peak = np.where(raised, previous, peak)
            hold = np.where(raised, hold_frames, np.maximum(0, hold - 1))
            peak = np.where(hold > 0, peak, np.maximum(previous, peak - peak_decay))
            peaks[frame_index] = peak
        return levels, peaks

    @staticmethod
    def _draw_frame(width: int, height: int, overlay: object, levels: np.ndarray,
                    frame_index: int = 0, channel_values: tuple[float, ...] | None = None,
                    image_buffer: QImage | None = None, frame_rate: int = 60,
                    peak_values: tuple[float, ...] | None = None,
                    image_format: QImage.Format = QImage.Format.Format_RGBA8888,
                    logical_size: tuple[float, float] | None = None,
                    time_seconds: float | None = None) -> QImage:
        if (image_buffer is not None and image_buffer.width() == width
                and image_buffer.height() == height and image_buffer.format() == image_format):
            image = image_buffer
        else:
            image = QImage(width, height, image_format)
        image.fill(0)
        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if logical_size is not None:
            logical_width = max(1.0, float(logical_size[0]))
            logical_height = max(1.0, float(logical_size[1]))
            if logical_width != width or logical_height != height:
                painter.scale(width / logical_width, height / logical_height)
            rect = QRectF(0, 0, logical_width, logical_height)
        else:
            rect = QRectF(0, 0, width, height)
        mirror_content(painter, rect, overlay)
        color = QColor(str(getattr(overlay, "color", "#FFFFFF")))
        style = str(getattr(overlay, "style", "bars"))
        kind = str(getattr(overlay, "kind", "visualizer"))
        effect_style = str(getattr(overlay, "effect_style", style))
        line_width = max(1.0, float(getattr(overlay, "line_width", 3.0)))
        count = len(levels)
        gap = max(1.0, rect.width() * 0.012 / count)
        bar_width = max(1.0, (rect.width() - gap * (count - 1)) / count)
        painter.setPen(QPen(color, line_width))
        mask_shape = str(getattr(overlay, "mask_shape", "none"))
        if mask_shape != "none":
            painter.setClipPath(mask_path(rect, mask_shape))
        if kind == "waveform":
            paint_waveform(
                painter, rect, levels, style=effect_style,
                color=color, line_width=line_width,
            )
        elif kind == "level_meter":
            meter_values = channel_values or (
                (float(np.percentile(levels, 80)),)
                if str(getattr(overlay, "level_meter_mode", "stereo")) == "mono" else
                (float(np.percentile(levels[::2], 80)), float(np.percentile(levels[1::2], 80)))
            )
            painter.save()
            paint_level_meter(
                painter,
                rect,
                meter_values,
                peak_values,
                style=str(getattr(overlay, "level_meter_style", effect_style)),
                orientation=str(getattr(overlay, "level_meter_orientation", "vertical")),
                segments=int(getattr(overlay, "level_meter_segments", 16)),
                gap=float(getattr(overlay, "level_meter_gap", 4.0)),
                track_color=str(getattr(overlay, "level_meter_track_color", "#263244")),
                low_color=str(getattr(overlay, "level_meter_low_color", "#22C55E")),
                mid_color=str(getattr(overlay, "level_meter_mid_color", "#FACC15")),
                high_color=str(getattr(overlay, "level_meter_high_color", "#EF4444")),
                show_peak=bool(getattr(overlay, "level_meter_show_peak", True)),
            )
            painter.restore()
        elif kind == "particles":
            paint_particles(
                painter,
                rect,
                style=effect_style,
                color=str(getattr(overlay, "color", "#FFFFFF")),
                secondary_color=str(getattr(overlay, "particle_secondary_color", "#7DD3FC")),
                density=int(getattr(overlay, "density", 42)),
                speed=float(getattr(overlay, "speed", 1.0)),
                minimum_size=float(getattr(overlay, "particle_min_size", 1.0)),
                maximum_size=float(getattr(overlay, "particle_max_size", 4.0)),
                particle_opacity=float(getattr(overlay, "particle_opacity", 0.62)),
                direction=float(getattr(overlay, "particle_direction", -90.0)),
                drift=float(getattr(overlay, "particle_drift", 0.25)),
                twinkle=float(getattr(overlay, "particle_twinkle", 0.25)),
                glow=float(getattr(overlay, "particle_glow", 0.2)),
                seed=int(getattr(overlay, "particle_seed", 17)),
                time_seconds=(
                    float(time_seconds) if time_seconds is not None
                    else frame_index / max(1, frame_rate)
                ),
            )
        else:
            # Editor, preview and video encoder use the same local bar geometry.
            # mirror_content already applied the source's flip exactly once.
            draw_visualizer_content(
                painter, rect, levels,
                style=style, color=color, line_width=line_width,
                inner_radius=float(getattr(overlay, "inner_radius", 0.55)),
                roundness=float(getattr(overlay, "roundness", 1.0)),
            )
        painter.save()
        paint_frame(painter, rect, overlay)
        painter.restore()
        # Source opacity belongs to the completed layer, not to each brush.
        # Per-primitive alpha let spectrum ignore it, imposed minimum alpha on
        # LED/arc/filled styles, and accumulated opacity at overlapping edges.
        opacity = max(0.0, min(1.0, float(getattr(overlay, "opacity", 1.0))))
        if opacity < 1:
            painter.resetTransform()
            painter.setClipping(False)
            painter.setOpacity(1)
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
            painter.fillRect(image.rect(), QColor(0, 0, 0, round(255 * opacity)))
        painter.end()
        return image
