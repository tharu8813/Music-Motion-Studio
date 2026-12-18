"""A/B parity and fallback coverage for the optional Rust export FFT reducer."""

from __future__ import annotations

import importlib.util
import os
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from app.renderer.native_export import ENABLE_ENV, reduce_frequency_bands
from app.renderer.python_visualizer import PythonVisualizerRenderer


class RustExportAnalysisTests(unittest.TestCase):
    def setUp(self) -> None:
        self.renderer = PythonVisualizerRenderer(Path("ffmpeg"))
        self.samples = np.random.default_rng(20261109).normal(
            0.0, 0.15, size=8_000 * 3,
        ).astype(np.float32)

    def test_disabled_returns_python_fallback(self) -> None:
        spectrum = np.ones((1, 257), dtype=np.float64)
        with patch.dict(os.environ, {ENABLE_ENV: "0"}):
            self.assertIsNone(reduce_frequency_bands(
                spectrum,
                np.arange(257, dtype=np.float64),
                (np.array([3, 4]),),
                np.array([[1, 2, 3, 4, 5]], dtype=np.float32),
            ))

    def test_missing_extension_falls_back_without_crashing(self) -> None:
        with patch.dict(os.environ, {ENABLE_ENV: "1"}), patch(
            "app.renderer.native_export.importlib.import_module",
            side_effect=ImportError("module unavailable"),
        ):
            self.assertIsNone(reduce_frequency_bands(
                np.ones((1, 257)), np.arange(257, dtype=np.float64),
                (np.array([1]),), np.ones((1, 5), dtype=np.float32),
            ))

    def test_native_and_numpy_analyses_match(self) -> None:
        if importlib.util.find_spec("music_motion_native") is None:
            self.skipTest("Rust extension not built (optional in Python-only development)")
        # Fail if the native path silently fell back. A/B parity alone could
        # otherwise pass even when the extension is broken.
        test_spectrum = np.ones((2, 257), dtype=np.float64)
        test_frequencies = np.arange(257, dtype=np.float64)
        test_probes = np.array([[2.0, 2.5, 3.0, 3.5, 4.0]], dtype=np.float32)
        with patch.dict(os.environ, {ENABLE_ENV: "1"}):
            direct = reduce_frequency_bands(
                test_spectrum, test_frequencies,
                (np.array([2, 3, 4]),), test_probes,
            )
        self.assertIsNotNone(direct, "Rust reduction failed and fell back to NumPy")
        np.testing.assert_array_equal(direct, np.ones((2, 1), dtype=np.float32))
        for bands in (4, 32, 96):
            for fps in (12, 60):
                with self.subTest(bands=bands, fps=fps):
                    with patch.dict(os.environ, {ENABLE_ENV: "0"}):
                        reference = self.renderer._analyze_levels(
                            self.samples, fps, bands, threading.Event(),
                        )
                    with patch.dict(os.environ, {ENABLE_ENV: "1"}):
                        result = self.renderer._analyze_levels(
                            self.samples, fps, bands, threading.Event(),
                        )
                    self.assertEqual(result.shape, reference.shape)
                    self.assertEqual(result.dtype, np.dtype("float32"))
                    np.testing.assert_allclose(result, reference, rtol=0, atol=1e-6)

    def test_cancelled_analysis_still_raises(self) -> None:
        cancelled = threading.Event()
        cancelled.set()
        with patch.dict(os.environ, {ENABLE_ENV: "1"}):
            with self.assertRaisesRegex(Exception, "cancelled"):
                self.renderer._analyze_levels(self.samples, 30, 32, cancelled)

    def test_native_sequence_and_meter_parity(self) -> None:
        if importlib.util.find_spec("music_motion_native") is None:
            self.skipTest("Rust extension not built (optional in Python-only development)")
        from types import SimpleNamespace
        from app.renderer.native_export import (
            process_level_sequence_native,
            process_meter_sequence_native,
        )

        rng = np.random.default_rng(20261218)
        raw_vis = rng.uniform(0.0, 0.8, size=(120, 24)).astype(np.float32)
        raw_wf = rng.uniform(-0.9, 0.9, size=(120, 32)).astype(np.float32)
        raw_meter = rng.uniform(0.0, 0.7, size=(120, 2)).astype(np.float32)

        with patch.dict(os.environ, {ENABLE_ENV: "0"}):
            self.assertIsNone(process_level_sequence_native(
                raw_vis, 24, waveform=False, sensitivity=1.2, gate=0.003,
                minimum=0.0, maximum=0.96, curve=0.9, spatial=0.18,
                attack_alpha=0.5, release_alpha=0.15,
            ))
            self.assertIsNone(process_meter_sequence_native(
                raw_meter, minimum=0.0, attack=0.65, release=0.18,
                hold_frames=20, peak_decay=0.01,
            ))

        for kind, raw, src_counts in (
            ("visualizer", raw_vis, (8, 24, 48)),
            ("waveform", raw_wf, (16, 32, 64)),
        ):
            for count in src_counts:
                for spatial in (0.0, 0.25):
                    overlay = SimpleNamespace(
                        kind=kind, sensitivity=1.35, noise_gate=0.01,
                        min_level=0.05, max_level=0.92, curve=0.85,
                        smoothing=spatial, reactivity=0.28, attack=0.52, release=0.14,
                    )
                    with self.subTest(kind=kind, count=count, spatial=spatial):
                        with patch.dict(os.environ, {ENABLE_ENV: "0"}):
                            expected = self.renderer.process_level_sequence(raw, overlay, count, fps=60)
                        with patch.dict(os.environ, {ENABLE_ENV: "1"}):
                            actual = self.renderer.process_level_sequence(raw, overlay, count, fps=60)
                        self.assertEqual(actual.dtype, np.dtype("float32"))
                        self.assertEqual(actual.shape, expected.shape)
                        np.testing.assert_allclose(actual, expected, rtol=0, atol=1e-5)

        for mode in ("stereo", "mono"):
            overlay = SimpleNamespace(
                kind="level_meter", level_meter_mode=mode,
                level_meter_sensitivity=1.3, level_meter_min_level=0.02,
                level_meter_max_level=0.98, level_meter_attack=0.6,
                level_meter_release=0.15, level_meter_peak_hold=0.3,
                level_meter_peak_decay=0.8,
            )
            with self.subTest(mode=mode):
                with patch.dict(os.environ, {ENABLE_ENV: "0"}):
                    exp_lvl, exp_pk = self.renderer.process_meter_sequence(raw_meter, overlay, 60)
                with patch.dict(os.environ, {ENABLE_ENV: "1"}):
                    act_lvl, act_pk = self.renderer.process_meter_sequence(raw_meter, overlay, 60)
                np.testing.assert_allclose(act_lvl, exp_lvl, rtol=0, atol=1e-6)
                np.testing.assert_allclose(act_pk, exp_pk, rtol=0, atol=1e-6)

    def test_spectrum_tilt_lifts_mid_and_high_bands_without_breaking_silence_or_waveform(self) -> None:
        from types import SimpleNamespace

        sr = self.renderer.sample_rate
        n = sr * 2
        rng = np.random.default_rng(20261218)
        white = rng.normal(0.0, 1.0, n)
        freqs = np.fft.rfftfreq(n, 1.0 / sr)
        scale = np.ones_like(freqs)
        scale[1:] = 1.0 / (freqs[1:] ** 0.75)  # typical -4.5 dB/oct music slope
        music = np.fft.irfft(np.fft.rfft(white) * scale, n=n).astype(np.float32)
        music = music / float(np.sqrt(np.mean(music * music))) * 0.2

        raw = self.renderer._analyze_levels(music, 30, 32, threading.Event())
        overlay = SimpleNamespace(
            kind="visualizer", sensitivity=1.2, noise_gate=0.003,
            min_level=0.0, max_level=0.96, curve=0.9, smoothing=0.18,
            reactivity=0.22, attack=0.55, release=0.16,
        )
        for env_flag in ("0", "1"):
            with self.subTest(rust=env_flag), patch.dict(os.environ, {ENABLE_ENV: env_flag}):
                processed = self.renderer.process_level_sequence(raw, overlay, 32, fps=30)
                mean_bands = processed.mean(axis=0)
                bass = float(mean_bands[:8].mean())
                mid = float(mean_bands[8:20].mean())
                high = float(mean_bands[20:].mean())
                self.assertGreater(bass, 0.12)
                self.assertGreater(mid, bass * 0.65)
                self.assertGreater(high, bass * 0.65)

                # Silence stays completely flat at min_level.
                silent = self.renderer.process_level_sequence(
                    np.zeros((10, 32), dtype=np.float32), overlay, 32, fps=30,
                )
                np.testing.assert_array_equal(silent, np.zeros((10, 32), dtype=np.float32))

                # Waveform mode must remain symmetric and untitled across samples.
                wf_overlay = SimpleNamespace(
                    kind="waveform", sensitivity=1.0, noise_gate=0.0,
                    min_level=0.0, max_level=1.0, curve=1.0, smoothing=0.0,
                    reactivity=0.22, attack=1.0, release=1.0,
                )
                wf = self.renderer.process_level_sequence(
                    np.full((4, 16), 0.25, dtype=np.float32), wf_overlay, 16, fps=60,
                )
                np.testing.assert_allclose(wf, 0.25, rtol=0, atol=1e-6)

    def test_agc_normalizes_loud_and_quiet_tracks_and_reaches_full_max_level(self) -> None:
        from types import SimpleNamespace

        sr = self.renderer.sample_rate
        n = sr * 4
        t = np.arange(n, dtype=np.float32) / sr
        mod = 0.35 + 0.95 * np.maximum(0.0, np.sin(2 * np.pi * 2.0 * t)) ** 2

        def make_track(rms: float) -> np.ndarray:
            rng = np.random.default_rng(20261219)
            white = rng.normal(0.0, 1.0, n)
            freqs = np.fft.rfftfreq(n, 1.0 / sr)
            scale = np.ones_like(freqs)
            scale[1:] = 1.0 / (freqs[1:] ** 0.75)
            sig = np.fft.irfft(np.fft.rfft(white) * scale, n=n).astype(np.float32) * mod
            return sig / float(np.sqrt(np.mean(sig * sig))) * rms

        raw_quiet = self.renderer._analyze_levels(make_track(0.063), 30, 32, threading.Event())
        raw_normal = self.renderer._analyze_levels(make_track(0.20), 30, 32, threading.Event())
        raw_loud = self.renderer._analyze_levels(make_track(0.50), 30, 32, threading.Event())
        raw_noise = self.renderer._analyze_levels(make_track(0.001), 30, 32, threading.Event())
        overlay = SimpleNamespace(
            kind="visualizer", sensitivity=1.2, noise_gate=0.003,
            min_level=0.0, max_level=1.0, curve=0.9, smoothing=0.18,
            reactivity=0.22, attack=0.55, release=0.16,
        )
        for env_flag in ("0", "1"):
            with self.subTest(rust=env_flag), patch.dict(os.environ, {ENABLE_ENV: env_flag}):
                quiet = self.renderer.process_level_sequence(raw_quiet, overlay, 32, fps=30)[15:]
                normal = self.renderer.process_level_sequence(raw_normal, overlay, 32, fps=30)[15:]
                loud = self.renderer.process_level_sequence(raw_loud, overlay, 32, fps=30)[15:]
                noise = self.renderer.process_level_sequence(raw_noise, overlay, 32, fps=30)

                # Loud and normal tracks produce nearly identical intensity; quiet track reaches full peaks too.
                self.assertAlmostEqual(float(normal.mean()), float(loud.mean()), delta=0.03)
                self.assertGreater(float(quiet.max()), 0.95)
                self.assertGreater(float(normal.max()), 0.95)
                self.assertGreater(float(loud.max()), 0.95)
                # Very quiet noise floor stays gated at silence.
                self.assertEqual(float(noise.max()), 0.0)


if __name__ == "__main__":
    unittest.main()
