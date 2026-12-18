"""Moved preview workers retain background safety and public import names."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import numpy as np
import soundfile

from app.dialogs.export_preview_dialog import AudioAnalysisWorker, VideoDurationProbeWorker
from app.dialogs.export_preview_dialog import OverlayFrameWorker
from app.dialogs.export_preview_dialog import PreviewCoverWorker
from app.models.playlist import PlaylistTrack
from app.preview.cover_worker import PreviewCoverWorker as IsolatedPreviewCoverWorker
from app.preview.overlay_frame_worker import OverlayFrameWorker as IsolatedOverlayFrameWorker
from app.preview.audio_analysis_worker import AudioAnalysisWorker as IsolatedAudioWorker
from app.renderer.ffmpeg_renderer import VisualizerOverlay
from app.renderer.python_visualizer import PythonVisualizerRenderer
from app.video.duration_probe_worker import VideoDurationProbeWorker as IsolatedVideoWorker


class PreviewWorkerModuleTests(TestCase):
    def test_enabling_canvas_reaction_discards_overlay_only_spectrum(self):
        from types import SimpleNamespace
        from app.dialogs.export_preview_dialog import ExportPreviewDialog

        track = PlaylistTrack("song.wav", "Song")
        preview = SimpleNamespace(
            _cached_music_reaction_items=(), _bass_reactive=True, _tempo_sync=True,
            overlays=[SimpleNamespace(kind="visualizer", bar_count=64)],
            _track_levels={track.id: {"levels": np.ones((10, 64)), "tempo": None}},
            visualizer_renderer=PythonVisualizerRenderer(None), preview_fps=60,
            _closing=False, _analysis_worker=None, _sync_background_activity=Mock(),
            _store_track_levels=Mock(), _preview_worker_failed=Mock(), _analysis_finished=Mock(),
        )
        with patch("app.dialogs.export_preview_dialog.AudioAnalysisWorker") as worker:
            ExportPreviewDialog._ensure_track_analysis(preview, track, 24)
        self.assertNotIn(track.id, preview._track_levels)
        self.assertEqual(worker.call_args.args[2], 64)
        self.assertTrue(worker.call_args.kwargs["canvas_reactive"])
        self.assertIsNone(worker.call_args.kwargs["cached_analysis"])

    def test_canvas_reaction_uses_export_bands_without_repeating_fft(self):
        renderer = PythonVisualizerRenderer(None)
        profile = ("bass", .1, .3, 1.0, .05, "linear")
        t = np.arange(renderer.sample_rate) / renderer.sample_rate
        tone = .4 * np.sin(2 * np.pi * (55 * t + 90 * t ** 2))
        with TemporaryDirectory() as directory:
            path = Path(directory) / "sweep.wav"
            soundfile.write(path, tone, renderer.sample_rate, subtype="PCM_16")
            samples, _ = soundfile.read(path, dtype="float32")
            for fps in (24, 30, 60, 120):
                for count in (8, 24, 96):
                    with self.subTest(fps=fps, bars=count):
                        track = PlaylistTrack(str(path), "Sweep")
                        worker = AudioAnalysisWorker(renderer, track, count, fps, music_profiles=(profile,))
                        results = []
                        worker.ready.connect(lambda _id, _fps, data: results.append(data))
                        with patch.object(np.fft, "rfft", wraps=np.fft.rfft) as fft:
                            worker.run()
                        self.assertEqual(fft.call_count, 1)
                        data, = results
                        expected = renderer._analyze_levels(samples, fps, 24, worker.cancel_event)
                        overlay = renderer._analyze_levels(samples, fps, count, worker.cancel_event)
                        np.testing.assert_array_equal(data["levels"], overlay)
                        np.testing.assert_array_equal(data["bass"], renderer.bass_envelope(expected, fps))
                        np.testing.assert_array_equal(data["music_envelopes"][profile],
                                                      renderer.music_envelope(expected, fps, profile))
                        if count != 24:
                            self.assertFalse(np.array_equal(data["bass"], renderer.bass_envelope(overlay, fps)))

    def test_existing_dialog_imports_reexport_identical_worker_types(self):
        self.assertIs(AudioAnalysisWorker, IsolatedAudioWorker)
        self.assertIs(VideoDurationProbeWorker, IsolatedVideoWorker)
        self.assertIs(PreviewCoverWorker, IsolatedPreviewCoverWorker)

    def test_overlay_worker_reexports_same_class_and_cancel_is_nonblocking(self):
        self.assertIs(OverlayFrameWorker, IsolatedOverlayFrameWorker)
        self.assertEqual(OverlayFrameWorker.__module__, "app.preview.overlay_frame_worker")
        overlay = Mock(kind="waveform", width=4, height=4)
        analysis = {"levels": [[0.0]], "waveform": [[0.0]]}
        worker = OverlayFrameWorker(
            "track", 30, 5, 0, 1, (overlay,), (0,), analysis,
        )
        ready = []
        worker.ready.connect(lambda *_args: ready.append(True))
        worker.cancel()
        self.assertTrue(worker.cancel_event.is_set())
        worker.run()  # A cancelled batch must not emit late results.
        self.assertEqual(ready, [])

    def test_cancel_audio_analysis_sets_shared_event(self):
        renderer = Mock()
        track = Mock(id="test", file_path="not-read-in-this-test.wav")
        worker = AudioAnalysisWorker(renderer, track, 10)
        self.assertFalse(worker.cancel_event.is_set())
        worker.cancel()
        self.assertTrue(worker.cancel_event.is_set())

    def test_preview_builds_spectrum_waveform_and_stereo_meter_without_ffmpeg(self):
        renderer = PythonVisualizerRenderer(None)
        rate = renderer.sample_rate
        tone = 0.25 * np.sin(2 * np.pi * 400 * np.arange(rate) / rate)
        overlay = VisualizerOverlay(
            kind="level_meter", width=100, height=100, x=0, y=0, style="bars", color="#ffffff",
        )
        with TemporaryDirectory() as directory:
            source = Path(directory) / "stereo.wav"
            soundfile.write(source, np.column_stack((tone, tone / 4)), rate)
            worker = AudioAnalysisWorker(
                renderer, PlaylistTrack(str(source), "Tone"), 32,
                overlays=(overlay,), needs_waveform=True,
            )
            with patch("app.renderer.python_visualizer.subprocess.Popen") as process:
                result = worker._analyze_audio()
            process.assert_not_called()

        self.assertEqual(result["levels"].shape, (30, 32))
        self.assertGreater(float(np.max(result["levels"])), 0)
        self.assertEqual(result["waveform"].shape, (30, 32))
        self.assertGreater(float(np.max(np.abs(result["waveform"]))), 0)
        levels, _peaks = result["meters"][0]
        self.assertGreater(float(np.max(levels[:, 0])), float(np.max(levels[:, 1])))

    def test_reactive_preview_uses_export_mono_even_with_stereo_meter(self):
        renderer = PythonVisualizerRenderer(Path("ffmpeg"))
        profile = ("bass", .1, .3, 1.0, .05, "linear")
        mono = np.zeros(8000, dtype=np.float32)
        mono[2000:4000] = .5 * np.sin(2 * np.pi * 90 * np.arange(2000) / 8000)
        stereo = np.column_stack((np.ones(8000) * .25, np.ones(8000) * .125)).astype(np.float32)
        overlay = VisualizerOverlay(
            kind="level_meter", width=100, height=100, x=0, y=0, style="bars", color="#ffffff",
        )
        for needs_meter in (False, True):
            with self.subTest(stereo=needs_meter):
                track = PlaylistTrack("track.wav", "Track")
                worker = AudioAnalysisWorker(renderer, track, 24, 60,
                    music_profiles=(profile,), overlays=(overlay,) if needs_meter else ())
                results = []
                worker.ready.connect(lambda _id, _fps, data: results.append(data))
                with patch.object(renderer, "_decode_mono_audio", return_value=mono.copy()) as decode, \
                     patch("app.preview.audio_analysis_worker.read_pcm", return_value=stereo.copy()) as local:
                    worker.run()
                decode.assert_called_once_with(Path(track.file_path), worker.cancel_event)
                self.assertEqual(local.call_count, int(needs_meter))
                data, = results
                self.assertTrue(data["reaction_ffmpeg_mono"])
                expected = renderer._analyze_levels(mono, 60, 24, worker.cancel_event)
                np.testing.assert_array_equal(data["reaction_levels"], expected)
                np.testing.assert_array_equal(data["bass"], renderer.bass_envelope(expected, 60))
                np.testing.assert_array_equal(data["music_envelopes"][profile],
                    renderer.music_envelope(expected, 60, profile))
                if needs_meter:
                    self.assertEqual(len(data["meters"]), 1)
                    self.assertIsNotNone(data["meters"][0])
                    self.assertFalse(np.array_equal(data["levels"], expected))

    def test_preview_falls_back_to_ffmpeg_for_audio_the_local_decoder_rejects(self):
        renderer = PythonVisualizerRenderer(Path("ffmpeg"))
        source = Path("track.m4a")
        worker = AudioAnalysisWorker(renderer, PlaylistTrack(str(source), "Track"), 32)
        with patch.object(renderer, "_decode_mono_audio", return_value=np.zeros(800, dtype=np.float32)) as decode:
            result = worker._analyze_audio()
        decode.assert_called_once_with(source, worker.cancel_event)
        self.assertEqual(result["levels"].shape, (3, 32))

    def test_prepared_master_uses_export_analysis_and_overlay_controls(self):
        renderer = PythonVisualizerRenderer(Path("ffmpeg"))
        overlay = VisualizerOverlay(kind="visualizer", width=100, height=100,
                                    x=0, y=0, style="bars", color="#ffffff",
                                    sensitivity=2.3, attack=0.4, release=0.2,
                                    bar_count=8)
        raw = np.full((12, 8), 0.08, dtype=np.float32)
        worker = AudioAnalysisWorker(renderer, PlaylistTrack("master.flac", "Mix"),
                                     8, 60, overlays=(overlay,), prepared_mix=True)
        with patch.object(renderer, "_audio_levels", return_value=(raw, None, None)) as analyze:
            result = worker._analyze_audio()
        analyze.assert_called_once_with(Path("master.flac"), (overlay,), 60,
                                        worker.cancel_event, None)
        np.testing.assert_allclose(
            result["processed"][0],
            renderer.process_level_sequence(raw, overlay, 8, fps=60),
        )

    def test_attack_release_have_same_wall_clock_response_at_multiple_fps(self):
        from types import SimpleNamespace
        overlay = SimpleNamespace(kind="visualizer", sensitivity=1.8, attack=0.21,
                                  release=0.12, reactivity=0.31, smoothing=0.4)
        def response(fps):
            raw = np.concatenate((np.full((fps, 8), 0.1), np.zeros((fps, 8))))
            return PythonVisualizerRenderer.process_level_sequence(raw, overlay, 8, fps=fps)
        reference = response(60)
        np.testing.assert_allclose(response(30), reference[1::2], atol=2e-6, rtol=2e-6)
        np.testing.assert_allclose(response(120)[1::2], reference, atol=2e-6, rtol=2e-6)

    def test_preview_overlay_uses_absolute_master_time_and_keeps_track_fallback(self):
        from types import SimpleNamespace
        from app.dialogs.export_preview_dialog import ExportPreviewDialog
        path = Path("master.flac")
        track = PlaylistTrack("original.wav", "Track")
        master, original, idle = object(), object(), object()
        preview = SimpleNamespace(
            _blended_audio_path=path, _blended_audio_until=float("inf"),
            _mixed_overlay_analysis=(path, master), _mixed_overlay_failed_path=None,
            _track_levels={track.id: original}, preview_fps=60,
            _ensure_track_analysis=Mock(), _ensure_mixed_overlay_analysis=Mock(),
            _idle_overlay_analysis=Mock(return_value=idle),
        )
        preview._final_overlay_mix_path = lambda: ExportPreviewDialog._final_overlay_mix_path(preview)
        at = lambda: ExportPreviewDialog._overlay_audio_at(preview, track, 2, 12, 8)
        self.assertEqual(at(), (master, 720))
        preview._ensure_track_analysis.assert_not_called()
        preview._mixed_overlay_analysis = None
        self.assertEqual(at(), (idle, 720))
        preview._ensure_mixed_overlay_analysis.assert_called_once_with(path, 8)
        preview._blended_audio_until = 20
        self.assertEqual(at(), (original, 120))
        preview._ensure_track_analysis.assert_called_once_with(track, 8)

    def test_video_probe_runs_container_probe_before_ffprobe(self):
        worker = VideoDurationProbeWorker("video.mp4")
        received = []
        worker.ready.connect(lambda path, duration: received.append((path, duration)))
        with patch("app.video.duration_probe_worker.mp4_container_duration", return_value=2.75) as container, \
                patch("app.video.duration_probe_worker.PlaylistService._probe_duration") as slow:
            worker.run()
        self.assertEqual(received, [("video.mp4", 2.75)])
        container.assert_called_once()
        slow.assert_not_called()

    def test_video_probe_falls_back_to_ffprobe(self):
        worker = VideoDurationProbeWorker("incomplete.mp4")
        received = []
        worker.ready.connect(lambda path, duration: received.append((path, duration)))
        with patch("app.video.duration_probe_worker.mp4_container_duration", return_value=None), \
                patch("app.video.duration_probe_worker.PlaylistService._probe_duration", return_value=3.5):
            worker.run()
        self.assertEqual(received, [("incomplete.mp4", 3.5)])

    def test_prepared_mix_analysis_reuses_raw_cache_across_reopens(self):
        from app.preview.audio_reaction_cache import MIXED_ANALYSIS_CACHE

        renderer = PythonVisualizerRenderer(None)
        overlay_a = VisualizerOverlay(
            kind="visualizer", width=100, height=100, x=0, y=0,
            style="bars", color="#ffffff", bar_count=16, sensitivity=1.0,
        )
        overlay_b = VisualizerOverlay(
            kind="visualizer", width=100, height=100, x=0, y=0,
            style="bars", color="#ffffff", bar_count=16, sensitivity=2.0,
        )
        raw_levels = np.full((60, 16), 0.2, dtype=np.float32)
        MIXED_ANALYSIS_CACHE.clear()
        with TemporaryDirectory() as directory:
            mix_path = Path(directory) / "playlist_audio.flac"
            mix_path.write_bytes(b"fake-lossless-mix")
            with patch.object(
                renderer, "_audio_levels", return_value=(raw_levels.copy(), None, None),
            ) as decode_and_fft:
                worker_a = AudioAnalysisWorker(
                    renderer, PlaylistTrack(str(mix_path), "Mix"), 16, 60,
                    overlays=(overlay_a,), prepared_mix=True,
                )
                result_a = worker_a._analyze_audio()

                worker_b = AudioAnalysisWorker(
                    renderer, PlaylistTrack(str(mix_path), "Mix"), 16, 60,
                    overlays=(overlay_b,), prepared_mix=True,
                )
                result_b = worker_b._analyze_audio()

            decode_and_fft.assert_called_once()
            self.assertGreater(
                float(np.mean(result_b["processed"][0])),
                float(np.mean(result_a["processed"][0])),
            )
        MIXED_ANALYSIS_CACHE.clear()

    def test_per_track_preview_applies_track_volume_db(self):
        renderer = PythonVisualizerRenderer(None)
        pcm = np.full((800, 1), 0.1, dtype=np.float32)
        overlay = VisualizerOverlay(
            kind="visualizer", width=100, height=100, x=0, y=0,
            style="bars", color="#ffffff", bar_count=8,
        )
        track_unity = PlaylistTrack("song.wav", "Song", volume_db=0.0)
        track_boost = PlaylistTrack("song.wav", "Song", volume_db=6.0)
        with patch("app.preview.audio_analysis_worker.read_pcm", side_effect=lambda *a, **k: pcm.copy()):
            res_unity = AudioAnalysisWorker(renderer, track_unity, 8, 30, overlays=(overlay,))._analyze_audio()
            res_boost = AudioAnalysisWorker(renderer, track_boost, 8, 30, overlays=(overlay,))._analyze_audio()
        np.testing.assert_allclose(
            res_boost["levels"],
            res_unity["levels"] * np.float32(10.0 ** (6.0 / 20.0)),
            rtol=1e-4, atol=1e-5,
        )


if __name__ == "__main__":
    import unittest
    unittest.main()
