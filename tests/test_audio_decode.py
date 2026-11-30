from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import nullcontext
import json
from pathlib import Path
import os
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch

import numpy as np
import soundfile

from app.services import audio_decode
from app.services.audio_decode import (
    AudioDecodeError, _AAC_RECOVERY_FORMATS, _decode_windows, _restore_m4a_startup, read_pcm,
)


def startup_waveform_metrics(source, native, reference, block_size=1024):
    """Compare aligned frames, not a shifted or trimmed startup reference."""
    if (source.shape != native.shape or source.shape != reference.shape
            or len(source) < block_size * 3
            or not all(np.isfinite(data).all() for data in (source, native, reference))):
        raise ValueError("Startup diagnostic needs equal finite PCM arrays")
    rows = []
    for first, stop in ((0, block_size), (block_size, 2 * block_size),
                        (2 * block_size, 3 * block_size), (3 * block_size, len(source))):
        if stop <= first:
            continue
        a, b, c = (data[first:stop] for data in (source, native, reference))
        rows.append({
            "first_frame": first, "stop_frame": stop,
            "native_reference_mae": float(np.mean(np.abs(b - c))),
            "native_source_mae": float(np.mean(np.abs(b - a))),
            "reference_source_mae": float(np.mean(np.abs(c - a))),
            "source_rms": float(np.sqrt(np.mean(a * a))),
            "native_rms": float(np.sqrt(np.mean(b * b))),
            "reference_rms": float(np.sqrt(np.mean(c * c))),
            "native_peak_error": float(np.max(np.abs(b - a))),
            "reference_peak_error": float(np.max(np.abs(c - a))),
        })
    return rows


def priming_candidate_metrics(reference, native, remux_reference, offset):
    """Evaluate the known media offset, never search for a favorable alignment."""
    count = len(reference)
    row = {"offset_frames": offset, "native_frames": len(native),
           "reference_frames": len(remux_reference), "comparable": False}
    if (offset < 0 or count <= 1024
            or len(native) < offset + count or len(remux_reference) < offset + count):
        return row
    expected = remux_reference[offset:offset + count]
    actual = native[offset:offset + count]
    if (actual.shape != reference.shape or expected.shape != reference.shape
            or not all(np.isfinite(data).all() for data in (reference, actual, expected))):
        return row
    error = lambda a, b: float(np.mean(np.abs(a - b)))
    row.update(
        reference_first_mae=error(expected[:1024], reference[:1024]),
        reference_tail_mae=error(expected[1024:], reference[1024:]),
        native_first_mae=error(actual[:1024], reference[:1024]),
        native_tail_mae=error(actual[1024:], reference[1024:]),
    )
    row["comparable"] = max(row["reference_first_mae"], row["reference_tail_mae"]) < 0.002
    row["recovered"] = row["comparable"] and max(
        row["native_first_mae"], row["native_tail_mae"]) < 0.002
    return row


def diagnose_priming_remux(ffmpeg, source, reference, rate, offset):
    """Test-only stream copies; the original source and production decoder stay unchanged."""
    from music_motion_native import decode_windows_audio
    rows = []
    for kind, suffix, format_args in (
        ("no-edit-m4a", ".m4a", ["-use_editlist", "0"]),
        ("adts", ".aac", ["-f", "adts"]),
    ):
        candidate = source.with_name(source.stem + "-" + kind + suffix)
        row = {"container": kind}
        try:
            subprocess.run([
                ffmpeg, "-v", "error", "-ignore_editlist", "1", "-i", str(source),
                "-map", "0:a:0", "-c:a", "copy", *format_args, str(candidate),
            ], check=True, capture_output=True, timeout=30)
            remux_reference = np.frombuffer(subprocess.check_output([
                ffmpeg, "-v", "error", "-i", str(candidate), "-f", "f32le", "-",
            ], timeout=30), dtype="<f4").reshape(-1, 2)
            with patch("subprocess.Popen", side_effect=AssertionError("unexpected external decoder")):
                native_rate, channels, _, raw = decode_windows_audio(
                    candidate.resolve(), 0.0, None, None)
            if (native_rate, channels) != (rate, 2):
                row["status"] = "format-mismatch"
            else:
                native = np.frombuffer(raw, dtype="<f4").reshape(-1, 2)
                row.update(priming_candidate_metrics(reference, native, remux_reference, offset))
                row["status"] = "measured"
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            # Candidate failure is diagnostic, not a passing recovery. Do not
            # capture arbitrary paths or exception payloads in structured data.
            row["status"] = "candidate-error"
            row["error_type"] = type(exc).__name__
        rows.append(row)
    return rows


class AudioDecodeTests(TestCase):
    def test_full_pcm_cache_reuses_only_complete_stable_native_windows(self):
        rate, count = 24000, 48000
        raw = np.arange(count * 2, dtype=np.float32).tobytes()
        cache = audio_decode.M4aFullPcmCache(max_bytes=len(raw))
        cancel = Event()
        with TemporaryDirectory() as folder:
            source = Path(folder) / "source.m4a"
            source.write_bytes(b"original")
            decoder = Mock(return_value=(rate, 2, count, raw))
            with (
                patch.dict(sys.modules, {"music_motion_native": SimpleNamespace(decode_windows_audio=decoder)}),
                patch.object(audio_decode, "m4a_audio_edit", return_value=(1024 / rate, 2.0)),
            ):
                # Held-back stereo deliberately bypasses startup recovery.
                self.assertEqual(_decode_windows(source, 0, None, cancel, full_pcm_cache=cache),
                                 (rate, 2, count, raw))
                self.assertEqual(decoder.call_count, 1)
                first, stop = 12000, 12100
                expected = raw[first*8:stop*8]
                self.assertEqual(_decode_windows(source, first/rate, (stop-first)/rate, cancel,
                                                 full_pcm_cache=cache),
                                 (rate, 2, count, expected))
                self.assertEqual(decoder.call_count, 1)
                # No opt-in, metadata-only, startup and non-integral frames
                # must continue to call the original decoder.
                for start, duration, opt_in in (
                    (first/rate, 100/rate, False), (0, 0, True),
                    (100/rate, 100/rate, True), ((first+0.5)/rate, 100/rate, True),
                ):
                    decoder.return_value = (rate, 2, count, bytes(0 if duration == 0 else 800))
                    _decode_windows(source, start, duration, cancel,
                                    full_pcm_cache=cache if opt_in else None)
                self.assertEqual(decoder.call_count, 5)
                cancel.set()
                with self.assertRaises(CancelledError):
                    _decode_windows(source, first/rate, 100/rate, cancel, full_pcm_cache=cache)
                self.assertEqual(decoder.call_count, 5)
                cancel.clear()
                source.write_bytes(b"changed source generation")
                decoder.return_value = (rate, 2, count, bytes(800))
                self.assertEqual(_decode_windows(source, first/rate, 100/rate, cancel,
                                                 full_pcm_cache=cache)[3], bytes(800))
                self.assertEqual(decoder.call_count, 6)
                cache.clear()
                self.assertIsNone(cache._entry)

    def test_full_pcm_cache_head_requires_complete_startup_validation(self):
        rate, count = 48000, 96000
        raw = np.arange(count * 2, dtype="<f4").tobytes()
        cache = audio_decode.M4aFullPcmCache()
        cancel = Event()
        with TemporaryDirectory() as folder:
            source = Path(folder) / "source.m4a"
            source.write_bytes(b"original")
            decoder = Mock(return_value=(rate, 2, count, raw))
            # Intercept the recovery policy, not the cached PCM lookup.
            def recover(path, start, length, offset, sr, channels, pcm, *args, **kwargs):
                return pcm

            with (
                patch.dict(sys.modules, {"music_motion_native": SimpleNamespace(decode_windows_audio=decoder)}),
                patch.object(audio_decode, "m4a_audio_edit", return_value=(1024 / rate, 2.0)),
                patch.object(audio_decode, "_restore_m4a_startup", side_effect=recover) as restore,
            ):
                _decode_windows(source, 0, None, cancel, full_pcm_cache=cache)
                self.assertEqual(decoder.call_count, 1)
                for stop in (3072, 4096, count):
                    result = _decode_windows(source, 0, stop/rate, cancel, full_pcm_cache=cache)
                    self.assertEqual(result, (rate, 2, count, raw[:stop*8]))
                    self.assertEqual(restore.call_args.args[6], raw[:stop*8])
                self.assertEqual(decoder.call_count, 1)
                self.assertEqual(restore.call_count, 4)
                for first, stop in ((0, 3071), (1, 4096), (512, 4096)):
                    decoder.return_value = (rate, 2, count, raw[first*8:stop*8])
                    _decode_windows(source, first/rate, (stop-first)/rate, cancel,
                                    full_pcm_cache=cache)
                self.assertEqual(decoder.call_count, 4)
                self.assertEqual(restore.call_count, 7)

    def test_short_startup_reuses_complete_cached_tail_without_bypassing_overlap(self):
        rate, count = 48000, 96000
        offset = 1024/rate
        baseline = np.full((count, 2), 0.125, dtype="<f4")
        baseline[:1024] = 0
        recovered = baseline[:3072].copy()
        recovered[:1024] = 0.25
        cache = audio_decode.M4aFullPcmCache()
        cancel = Event()
        with (
            TemporaryDirectory() as folder,
            patch.object(audio_decode, "_AAC_CACHE", audio_decode.OrderedDict()),
            patch.object(audio_decode, "_AAC_INFLIGHT", {}),
        ):
            source = Path(folder) / "source.m4a"
            source.write_bytes(b"source")
            candidate = Path(folder) / "candidate.m4a"
            corrupt = False

            def decode(path, start, duration, *_):
                if path == candidate.resolve():
                    return rate, 2, None, recovered.tobytes()
                first = round(start*rate)
                stop = round((start+duration)*rate)
                result = baseline[first:stop].copy()
                if corrupt and first == 512:
                    result[512:, 1] += 0.003
                return rate, 2, count, result.tobytes()

            decoder = Mock(side_effect=decode)
            with (
                patch.dict(sys.modules, {"music_motion_native": SimpleNamespace(decode_windows_audio=decoder)}),
                patch.object(audio_decode, "m4a_audio_edit", return_value=(offset, 2.0)),
                patch.object(audio_decode, "no_edit_copy", return_value=nullcontext((candidate, offset, 2.0))) as copy,
            ):
                full = _decode_windows(source, 0, None, cancel, full_pcm_cache=cache)[3]
                self.assertIsNotNone(cache._entry)
                self.assertEqual(decoder.call_count, 2)
                self.assertEqual(copy.call_count, 1)
                for first, stop in ((0, 100), (512, 1536), (1023, 2100)):
                    with self.subTest(first=first, stop=stop):
                        calls = decoder.call_count
                        report = {}
                        part = _decode_windows(source, first/rate, (stop-first)/rate, cancel,
                                               recovery_report=report, full_pcm_cache=cache)[3]
                        self.assertEqual(part, full[first*8:stop*8])
                        self.assertEqual(decoder.call_count-calls, 1)
                        self.assertEqual(report["status"], "applied")
                        self.assertTrue(report["cache_hit"])
                # Cached full tail alone cannot authorize an inconsistent
                # separately decoded window at the splice.
                corrupt = True
                report = {}
                calls = decoder.call_count
                part = _decode_windows(source, 512/rate, 1024/rate, cancel,
                                       recovery_report=report, full_pcm_cache=cache)[3]
                self.assertEqual(decoder.call_count-calls, 1)
                self.assertEqual(report["status"], "tail-mismatch")
                self.assertFalse(audio_decode._AAC_CACHE)
                self.assertEqual(part[:512*8], baseline[512:1024].tobytes())
                corrupt = False
                # Rebuild the candidate, then clear only the full cache.
                _decode_windows(source, 0, 100/rate, cancel, full_pcm_cache=cache)
                cache.clear()
                calls = decoder.call_count
                part = _decode_windows(source, 0, 100/rate, cancel, full_pcm_cache=cache)[3]
                self.assertEqual(part, full[:800])
                self.assertEqual(decoder.call_count-calls, 2)
                self.assertEqual(copy.call_count, 2)
                self.assertFalse(audio_decode._AAC_INFLIGHT)

    def test_full_pcm_cache_aggregate_budget_is_atomic_and_reusable(self):
        from threading import Barrier
        from weakref import ref
        import gc

        budget = audio_decode._FullPcmBudget(max_bytes=32)
        with patch.object(audio_decode, "_FULL_PCM_BUDGET", budget):
            caches = [audio_decode.M4aFullPcmCache(max_bytes=32) for _ in range(3)]
            barrier = Barrier(3)

            def store(cache):
                # Synchronize the final validation check, before publication.
                checks = 0

                def check():
                    nonlocal checks
                    checks += 1
                    if checks == 2:
                        barrier.wait(timeout=5)

                cache._remember(("test",), 24000, 2, 2, bytes(16), check)

            with ThreadPoolExecutor(max_workers=3) as pool:
                futures = [pool.submit(store, cache) for cache in caches]
                for future in futures:
                    future.result(timeout=10)
            self.assertEqual(sum(budget.entries.values()), 32)
            admitted = [cache for cache in caches if cache._entry is not None]
            denied = [cache for cache in caches if cache._entry is None]
            self.assertEqual((len(admitted), len(denied)), (2, 1))
            # Replacement counts only the new entry. A larger replacement
            # that cannot fit releases the old one instead of waiting.
            admitted[0]._remember(("replacement",), 24000, 2, 2, bytes(16), lambda: None)
            self.assertEqual(sum(budget.entries.values()), 32)
            admitted[0]._remember(("oversized-total",), 24000, 2, 3, bytes(24), lambda: None)
            self.assertIsNone(admitted[0]._entry)
            self.assertEqual(sum(budget.entries.values()), 16)
            denied[0]._remember(("retry",), 24000, 2, 2, bytes(16), lambda: None)
            self.assertIsNotNone(denied[0]._entry)
            self.assertEqual(sum(budget.entries.values()), 32)
            for cache in caches:
                cache.clear()
                cache.clear()
            self.assertEqual(sum(budget.entries.values()), 0)

            dropped = audio_decode.M4aFullPcmCache()
            dropped._remember(("temporary",), 24000, 2, 2, bytes(16), lambda: None)
            weak = ref(dropped)
            self.assertEqual(sum(budget.entries.values()), 16)
            del dropped
            gc.collect()
            self.assertIsNone(weak())
            self.assertEqual(sum(budget.entries.values()), 0)

    def test_full_pcm_cache_budget_denial_preserves_normal_decode(self):
        rate, count = 24000, 48000
        raw = bytes(count * 8)
        budget = audio_decode._FullPcmBudget(max_bytes=len(raw))
        cancel = Event()
        with TemporaryDirectory() as folder, patch.object(audio_decode, "_FULL_PCM_BUDGET", budget):
            first = Path(folder) / "first.m4a"
            second = Path(folder) / "second.m4a"
            first.touch()
            second.touch()
            cache_a = audio_decode.M4aFullPcmCache()
            cache_b = audio_decode.M4aFullPcmCache()
            decoder = Mock(return_value=(rate, 2, count, raw))
            with (
                patch.dict(sys.modules, {"music_motion_native": SimpleNamespace(decode_windows_audio=decoder)}),
                patch.object(audio_decode, "m4a_audio_edit", return_value=(1024 / rate, 2.0)),
            ):
                for path, cache in ((first, cache_a), (second, cache_b)):
                    self.assertEqual(_decode_windows(path, 0, None, cancel, full_pcm_cache=cache),
                                     (rate, 2, count, raw))
                self.assertEqual(decoder.call_count, 2)
                self.assertIsNotNone(cache_a._entry)
                self.assertIsNone(cache_b._entry)
                self.assertEqual(sum(budget.entries.values()), len(raw))
                decoder.return_value = (rate, 2, count, bytes(800))
                self.assertEqual(_decode_windows(second, 0.5, 100/rate, cancel, full_pcm_cache=cache_b),
                                 (rate, 2, count, bytes(800)))
                self.assertEqual(decoder.call_count, 3)
                cache_a.clear()
                decoder.return_value = (rate, 2, count, raw)
                _decode_windows(second, 0, None, cancel, full_pcm_cache=cache_b)
                self.assertEqual(decoder.call_count, 4)
                self.assertIsNotNone(cache_b._entry)
                self.assertEqual(_decode_windows(second, 0.5, 100/rate, cancel, full_pcm_cache=cache_b),
                                 (rate, 2, count, bytes(800)))
                self.assertEqual(decoder.call_count, 4)
                cache_b.clear()
                self.assertEqual(sum(budget.entries.values()), 0)

    def test_full_pcm_cache_clear_during_validation_prevents_republication(self):
        budget = audio_decode._FullPcmBudget(max_bytes=32)
        with patch.object(audio_decode, "_FULL_PCM_BUDGET", budget):
            cache = audio_decode.M4aFullPcmCache()
            entered, resume = Event(), Event()

            def check():
                entered.set()
                if not resume.wait(5):
                    raise RuntimeError("validation did not resume")

            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(cache._remember, ("test",), 24000, 2, 2, bytes(16), check)
                try:
                    self.assertTrue(entered.wait(5))
                    cache.clear()
                finally:
                    resume.set()
                future.result(timeout=10)
            self.assertIsNone(cache._entry)
            self.assertEqual(sum(budget.entries.values()), 0)
            cache._remember(("fresh",), 24000, 2, 2, bytes(16), lambda: None)
            self.assertEqual(sum(budget.entries.values()), 16)
            cache.clear()

    def test_full_pcm_cache_rejects_invalid_payloads_and_honors_capacity(self):
        cache = audio_decode.M4aFullPcmCache(max_bytes=16)
        check = Mock()
        key = ("generation",)
        for raw, count in ((bytes(8), 2), (bytes(24), 3),
                           (np.array([float("nan"), 0, 0, 0], dtype="<f4").tobytes(), 2),
                           (bytearray(16), 2)):
            cache._remember(key, 24000, 2, count, raw, check)
            self.assertIsNone(cache._entry)
        valid = bytes(16)
        cache._remember(key, 24000, 2, 2, valid, check)
        self.assertIs(cache._entry[-1], valid)
        cache._remember(("new generation",), 24000, 2, 2, valid, check)
        self.assertEqual(cache._entry[0], ("new generation",))
        for cap in (0, -1, True, 64*1024*1024+1):
            with self.assertRaises(ValueError):
                audio_decode.M4aFullPcmCache(cap)
        cache.clear()
        check.side_effect = CancelledError
        with self.assertRaises(CancelledError):
            cache._remember(key, 24000, 2, 2, valid, check)
        self.assertIsNone(cache._entry)

    def test_m4a_timeline_rejects_source_change_during_edit_or_native_decode(self):
        rate = 48000
        for phase in ("edit", "native"):
            for start, duration in ((0.0, None), (1.0, 0.2), (0.0, 0.0)):
                with self.subTest(phase=phase, start=start, duration=duration), TemporaryDirectory() as folder:
                    source = Path(folder) / "source.m4a"
                    source.write_bytes(b"original")
                    raw = bytes(100 * 2 * 4)
                    report = {}

                    def edit(path):
                        if phase == "edit":
                            path.write_bytes(b"changed source during metadata")
                        return 1024 / rate, 2.0

                    def decode(*args):
                        if phase == "native":
                            source.write_bytes(b"changed source during native decode")
                        return rate, 2, 96000, raw

                    decoder = Mock(side_effect=decode)
                    with (
                        patch.dict(sys.modules, {"music_motion_native": SimpleNamespace(decode_windows_audio=decoder)}),
                        patch.object(audio_decode, "m4a_audio_edit", side_effect=edit),
                        patch.object(audio_decode, "_restore_m4a_startup") as restore,
                    ):
                        with self.assertRaisesRegex(AudioDecodeError, "source changed"):
                            _decode_windows(source, start, duration, Event(), recovery_report=report)
                    self.assertEqual(decoder.call_count, 0 if phase == "edit" else 1)
                    restore.assert_not_called()
                    self.assertEqual(report, {"status": "source-changed", "replaced_frames": 0,
                                              "cache_hit": False})

    def test_m4a_final_integrity_rejects_mutation_and_cancellation_after_recovery(self):
        rate, count = 48000, 96000
        raw = bytes(count * 8)
        for cache_enabled in (False, True):
            for mode in ("changed", "deleted", "cancelled", "both", "stable"):
                with self.subTest(cache=cache_enabled, mode=mode), TemporaryDirectory() as folder:
                    source = Path(folder) / "source.m4a"
                    source.write_bytes(b"original")
                    cancel = Event()
                    report = {}
                    cache = audio_decode.M4aFullPcmCache() if cache_enabled else None
                    decoder = Mock(return_value=(rate, 2, count, raw))

                    def restore(*args, **kwargs):
                        if mode in ("changed", "both"):
                            source.write_bytes(b"new generation")
                        elif mode == "deleted":
                            source.unlink()
                        if mode in ("cancelled", "both"):
                            cancel.set()
                        kwargs["recovery_report"].update(status="applied", replaced_frames=1024)
                        return args[6]

                    with (
                        patch.dict(sys.modules, {"music_motion_native": SimpleNamespace(decode_windows_audio=decoder)}),
                        patch.object(audio_decode, "m4a_audio_edit", return_value=(1024/rate, 2.0)),
                        patch.object(audio_decode, "_restore_m4a_startup", side_effect=restore),
                    ):
                        if mode in ("cancelled", "both"):
                            with self.assertRaises(CancelledError):
                                _decode_windows(source, 0, None, cancel, recovery_report=report,
                                                full_pcm_cache=cache)
                        elif mode in ("changed", "deleted"):
                            with self.assertRaisesRegex(AudioDecodeError, "source changed"):
                                _decode_windows(source, 0, None, cancel, recovery_report=report,
                                                full_pcm_cache=cache)
                            self.assertEqual(report, {"status": "source-changed", "replaced_frames": 0,
                                                      "cache_hit": False})
                        else:
                            self.assertEqual(_decode_windows(source, 0, None, cancel, recovery_report=report,
                                                             full_pcm_cache=cache),
                                             (rate, 2, count, raw))
                    if cache is not None:
                        self.assertEqual(cache._entry is not None, mode == "stable")
                        cache.clear()

    def test_m4a_failed_operation_checks_source_and_cancel_before_reporting_error(self):
        for phase in ("edit", "native"):
            for mode in ("changed", "deleted", "cancelled", "both", "stable"):
                with self.subTest(phase=phase, mode=mode), TemporaryDirectory() as folder:
                    source = Path(folder) / "source.m4a"
                    source.write_bytes(b"original")
                    cancel = Event()
                    report = {}

                    def fail():
                        if mode in ("changed", "both"):
                            source.write_bytes(b"new generation")
                        elif mode == "deleted":
                            source.unlink()
                        if mode in ("cancelled", "both"):
                            cancel.set()
                        raise RuntimeError("decoder operation failed")

                    def edit(_):
                        if phase == "edit":
                            fail()
                        return 1024/48000, 2.0

                    def decode(*_):
                        fail()

                    with (
                        patch.dict(sys.modules, {"music_motion_native": SimpleNamespace(decode_windows_audio=decode)}),
                        patch.object(audio_decode, "m4a_audio_edit", side_effect=edit),
                        patch.object(audio_decode, "_restore_m4a_startup") as restore,
                    ):
                        if mode in ("cancelled", "both"):
                            with self.assertRaises(CancelledError):
                                _decode_windows(source, 0, None, cancel, recovery_report=report)
                        else:
                            expected = "decoder operation failed" if mode == "stable" else "source changed"
                            with self.assertRaisesRegex(AudioDecodeError, expected):
                                _decode_windows(source, 0, None, cancel, recovery_report=report)
                            self.assertEqual(report["status"],
                                             "not-attempted" if mode == "stable" else "source-changed")
                        restore.assert_not_called()

    def test_m4a_timeline_cancellation_wins_over_source_change(self):
        rate = 48000
        for phase in ("edit", "native"):
            with self.subTest(phase=phase), TemporaryDirectory() as folder:
                source = Path(folder) / "source.m4a"
                source.write_bytes(b"original")
                cancel = Event()

                def change():
                    source.write_bytes(b"changed source")
                    cancel.set()

                def edit(_):
                    if phase == "edit":
                        change()
                    return 1024 / rate, 2.0

                def decode(*_):
                    change()
                    return rate, 2, 96000, b""

                decoder = Mock(side_effect=decode)
                with (
                    patch.dict(sys.modules, {"music_motion_native": SimpleNamespace(decode_windows_audio=decoder)}),
                    patch.object(audio_decode, "m4a_audio_edit", side_effect=edit),
                    patch.object(audio_decode, "_restore_m4a_startup") as restore,
                ):
                    with self.assertRaises(CancelledError):
                        _decode_windows(source, 0.0, None, cancel)
                self.assertEqual(decoder.call_count, 0 if phase == "edit" else 1)
                restore.assert_not_called()

    def test_m4a_exact_presentation_rejects_short_or_excess_pcm_before_recovery(self):
        rate, count = 24000, 48000
        cancel = Event()
        cache = audio_decode.M4aFullPcmCache()
        with TemporaryDirectory() as folder:
            source = Path(folder) / "source.m4a"
            source.write_bytes(b"source")
            decoder = Mock()
            with (
                patch.dict(sys.modules, {"music_motion_native": SimpleNamespace(decode_windows_audio=decoder)}),
                patch.object(audio_decode, "m4a_audio_edit", return_value=(1024/rate, 2.0)),
                patch.object(audio_decode, "_restore_m4a_startup", side_effect=lambda *args, **kwargs: args[6]) as restore,
            ):
                for start, duration, expected in (
                    (0, None, count), (1, 100/rate, 100),
                    ((count-100)/rate, 200/rate, 100), (3, None, 0), (0, 0, 0),
                ):
                    with self.subTest(start=start, duration=duration):
                        for invalid in {max(0, expected-1)*8, (expected+1)*8, expected*8+1} - {expected*8}:
                            decoder.return_value = (rate, 2, count+1024, bytes(invalid))
                            restore.reset_mock()
                            with self.assertRaisesRegex(AudioDecodeError, "M4A.*PCM"):
                                _decode_windows(source, start, duration, cancel, full_pcm_cache=cache)
                            restore.assert_not_called()
                            self.assertIsNone(cache._entry)
                        decoder.return_value = (rate, 2, count+1024, bytes(expected*8))
                        self.assertEqual(_decode_windows(source, start, duration, cancel),
                                         (rate, 2, count, bytes(expected*8)))
                # A non-frame-aligned edit or request may legitimately round
                # differently. Do not enforce an unproven exact frame count.
                decoder.return_value = (rate, 2, count, bytes(8))
                self.assertEqual(_decode_windows(source, 0.5/rate, 2/rate, cancel)[3], bytes(8))
                with patch.object(audio_decode, "m4a_audio_edit", return_value=(0, (count+0.5)/rate)):
                    self.assertEqual(_decode_windows(source, 0, None, cancel)[3], bytes(8))
                with patch.object(audio_decode, "m4a_audio_edit", return_value=(0, None)):
                    self.assertEqual(_decode_windows(source, 0, None, cancel)[3], bytes(8))
                self.assertIsNone(cache._entry)

    def test_m4a_stable_source_preserves_later_window_and_metadata_only(self):
        rate = 48000
        with TemporaryDirectory() as folder:
            source = Path(folder) / "source.m4a"
            source.write_bytes(b"stable")
            decoder = Mock()
            report = {}
            with (
                patch.dict(sys.modules, {"music_motion_native": SimpleNamespace(decode_windows_audio=decoder)}),
                patch.object(audio_decode, "m4a_audio_edit", return_value=(1024 / rate, 2.0)),
                patch.object(audio_decode, "no_edit_copy") as copy,
            ):
                for start, duration, raw, status in (
                    (1.9, 0.2, bytes(4800 * 2 * 4), "outside-startup"),
                    (0.0, 0.0, b"", "empty"),
                ):
                    with self.subTest(start=start, duration=duration):
                        decoder.return_value = (rate, 2, 97000, raw)
                        self.assertEqual(_decode_windows(source, start, duration, Event(), recovery_report=report),
                                         (rate, 2, 96000, raw))
                        self.assertEqual(report["status"], status)
                copy.assert_not_called()

    def test_windows_startup_recovery_requires_predecode_source_snapshot(self):
        rate = 48000
        offset = 1024 / rate
        raw = bytes(3072 * 2 * 4)
        decoder = Mock(return_value=(rate, 2, 96000, raw))
        report = {}
        with (
            TemporaryDirectory() as folder,
            patch.object(audio_decode, "_source_snapshot", return_value=None) as snapshot,
            patch.object(audio_decode, "m4a_audio_edit", return_value=(offset, 2.0)),
            patch.object(audio_decode, "_claim_startup") as claim,
            patch.object(audio_decode, "no_edit_copy") as copy,
            patch.dict(sys.modules, {"music_motion_native": SimpleNamespace(decode_windows_audio=decoder)}),
        ):
            source = Path(folder) / "source.m4a"
            source.write_bytes(b"source")
            result = _decode_windows(source, 0.0, 3072/rate, Event(), recovery_report=report)
            self.assertEqual(result, (rate, 2, 96000, raw))
            self.assertEqual(report, {"status": "source-unavailable", "replaced_frames": 0,
                                      "cache_hit": False})
            snapshot.assert_called_once_with(source)
            decoder.assert_called_once()
            claim.assert_not_called()
            copy.assert_not_called()

    def test_startup_missing_snapshot_preserves_cancellation_and_skips_recovery(self):
        rate = 48000
        raw = bytes(3072 * 2 * 4)
        cancel = Event()
        decoder = Mock()
        report = {}
        with (
            patch.object(audio_decode, "_claim_startup") as claim,
            patch.object(audio_decode, "no_edit_copy") as copy,
            patch.object(audio_decode, "_source_snapshot") as snapshot,
        ):
            source = Path("missing.m4a")
            def restore():
                return _restore_m4a_startup(source, 0, 2.0, 1024 / rate, rate, 2,
                                            raw, decoder, cancel, None, recovery_report=report)
            self.assertIs(restore(), raw)
            self.assertEqual(report, {"status": "source-unavailable", "replaced_frames": 0,
                                      "cache_hit": False})
            cancel.set()
            with self.assertRaises(CancelledError):
                restore()
            claim.assert_not_called()
            copy.assert_not_called()
            snapshot.assert_not_called()
            decoder.assert_not_called()

    def test_native_decode_cancellation_before_and_after_baseline(self):
        rate = 48000
        raw = bytes(3072 * 2 * 4)
        for suffix in (".aac", ".m4a"):
            for precancel in (True, False):
                with self.subTest(suffix=suffix, precancel=precancel):
                    cancel = Event()
                    if precancel:
                        cancel.set()

                    def decode(*args):
                        cancel.set()
                        return rate, 2, 96000, raw

                    decoder = Mock(side_effect=decode)
                    with (
                        TemporaryDirectory() as folder,
                        patch.dict(sys.modules, {"music_motion_native": SimpleNamespace(decode_windows_audio=decoder)}),
                        patch.object(audio_decode, "m4a_audio_edit", return_value=(1024 / rate, 2.0)),
                        patch.object(audio_decode, "_restore_m4a_startup") as restore,
                    ):
                        source = Path(folder) / ("source" + suffix)
                        source.write_bytes(b"source")
                        with self.assertRaises(CancelledError):
                            _decode_windows(source, 0.0, None, cancel)
                        self.assertEqual(decoder.call_count, 0 if precancel else 1)
                        restore.assert_not_called()

    def test_startup_cancel_wins_over_invalid_candidate_and_tail(self):
        rate, offset = 48000, 1024 / 48000
        baseline = np.zeros((3072, 2), dtype="<f4")
        baseline[1024:] = 0.125
        recovered = baseline.copy()
        recovered[:1024] = 0.25
        raw = baseline[:100].tobytes()
        for phase in ("candidate", "tail"):
            with (
                self.subTest(phase=phase),
                TemporaryDirectory() as folder,
                patch.object(audio_decode, "_AAC_CACHE", audio_decode.OrderedDict()),
                patch.object(audio_decode, "_AAC_INFLIGHT", {}),
            ):
                source = Path(folder) / "original.m4a"
                source.write_bytes(b"source")
                candidate = Path(folder) / "candidate.m4a"
                snapshot = audio_decode._source_snapshot(source)
                cancel = Event()
                def decode(path, *_):
                    if phase == "candidate" or path == source.resolve():
                        cancel.set()
                        return rate, 1, None, b"invalid"
                    return rate, 2, None, recovered.tobytes()
                decoder = Mock(side_effect=decode)
                with patch.object(audio_decode, "no_edit_copy",
                                  return_value=nullcontext((candidate, offset, 2.0))):
                    with self.assertRaises(CancelledError):
                        _restore_m4a_startup(source, 0, 2.0, offset, rate, 2,
                                             raw, decoder, cancel, snapshot)
                self.assertEqual(decoder.call_count, 1 if phase == "candidate" else 2)
                self.assertFalse(audio_decode._AAC_CACHE)
                self.assertFalse(audio_decode._AAC_INFLIGHT)

    def test_startup_source_changed_during_candidate_skips_extra_probe(self):
        rate, offset = 48000, 1024 / 48000
        baseline = np.zeros((3072, 2), dtype="<f4")
        baseline[1024:] = 0.125
        recovered = baseline.copy()
        recovered[:1024] = 0.25
        raw = baseline[:100].tobytes()
        with (
            TemporaryDirectory() as folder,
            patch.object(audio_decode, "_AAC_CACHE", audio_decode.OrderedDict()),
            patch.object(audio_decode, "_AAC_INFLIGHT", {}),
        ):
            source = Path(folder) / "original.m4a"
            source.write_bytes(b"source")
            candidate = Path(folder) / "candidate.m4a"
            snapshot = audio_decode._source_snapshot(source)
            def decode(*_):
                source.write_bytes(b"changed source generation")
                return rate, 2, None, recovered.tobytes()
            decoder = Mock(side_effect=decode)
            report = {}
            with patch.object(audio_decode, "no_edit_copy",
                              return_value=nullcontext((candidate, offset, 2.0))):
                result = _restore_m4a_startup(source, 0, 2.0, offset, rate, 2,
                                               raw, decoder, Event(), snapshot,
                                               recovery_report=report)
            self.assertIs(result, raw)
            self.assertEqual(report, {"status": "source-changed", "replaced_frames": 0,
                                      "cache_hit": False})
            decoder.assert_called_once()
            self.assertFalse(audio_decode._AAC_CACHE)
            self.assertFalse(audio_decode._AAC_INFLIGHT)

    def test_startup_recovery_replaces_only_intersecting_frames(self):
        rate = 48_000
        offset = 1024 / rate
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        source = Path(folder.name) / "original.m4a"
        source.write_bytes(b"source")
        snapshot = audio_decode._source_snapshot(source)
        self.assertIsNotNone(snapshot)
        candidate = Path(folder.name) / "candidate.m4a"
        cache_patch = patch.object(audio_decode, "_AAC_CACHE", audio_decode.OrderedDict())
        cache_patch.start()
        self.addCleanup(cache_patch.stop)
        inflight_patch = patch.object(audio_decode, "_AAC_INFLIGHT", {})
        inflight_patch.start()
        self.addCleanup(inflight_patch.stop)
        baseline = np.zeros((3072, 2), dtype="<f4")
        baseline[1024:] = 0.125
        recovered = baseline.copy()
        recovered[:1024] = 0.25
        for first, stop in ((0, 3072), (0, 100), (512, 1500), (1023, 1024), (1024, 2048)):
            decoder = Mock(return_value=(rate, 2, None, recovered.tobytes()))
            with self.subTest(first=first, stop=stop), patch(
                "app.services.audio_decode.no_edit_copy",
                return_value=nullcontext((candidate, offset, 2.0)),
            ) as copy:
                actual = _restore_m4a_startup(
                    source, first / rate, 2.0, offset, rate, 2,
                    baseline[first:stop].tobytes(), decoder, Event(), snapshot,
                )
                self.assertEqual(actual, recovered[first:stop].tobytes())
                self.assertEqual(copy.call_count, int(first < 1024))

    def test_recovery_report_does_not_change_pcm_or_cache_validation(self):
        rate, offset = 48000, 1024 / 48000
        baseline = np.zeros((3072, 2), dtype="<f4")
        baseline[1024:] = 0.125
        recovered = baseline.copy()
        recovered[:1024] = 0.25
        with TemporaryDirectory() as folder, patch.object(
                audio_decode, "_AAC_CACHE", audio_decode.OrderedDict()), patch.object(
                audio_decode, "_AAC_INFLIGHT", {}):
            source = Path(folder) / "original.m4a"
            source.write_bytes(b"test")
            candidate = Path(folder) / "candidate.m4a"
            snapshot = audio_decode._source_snapshot(source)
            decoder = Mock(return_value=(rate, 2, None, recovered.tobytes()))
            report = {}

            def restore(raw, start=0.0, sample_rate=rate):
                return _restore_m4a_startup(
                    source, start, 2.0, offset, sample_rate, 2, raw, decoder, Event(),
                    snapshot, recovery_report=report)

            with patch("app.services.audio_decode.no_edit_copy",
                       return_value=nullcontext((candidate, offset, 2.0))) as copy:
                self.assertEqual(restore(baseline.tobytes()), recovered.tobytes())
                self.assertEqual(report, {"status": "applied", "replaced_frames": 1024, "cache_hit": False})
                self.assertEqual(restore(baseline.tobytes()), recovered.tobytes())
                self.assertEqual(report, {"status": "applied", "replaced_frames": 1024, "cache_hit": True})
                self.assertEqual(copy.call_count, 1)
                changed_tail = baseline.copy()
                changed_tail[1024:] = 0.5
                self.assertEqual(restore(changed_tail.tobytes()), changed_tail.tobytes())
                self.assertEqual(report, {"status": "tail-mismatch", "replaced_frames": 0, "cache_hit": True})
                self.assertEqual(restore(baseline[1024:].tobytes(), 1024 / rate), baseline[1024:].tobytes())
                self.assertEqual(report, {"status": "outside-startup", "replaced_frames": 0, "cache_hit": False})
                self.assertEqual(restore(baseline.tobytes(), sample_rate=32000), baseline.tobytes())
                self.assertEqual(report, {"status": "unsupported-format", "replaced_frames": 0, "cache_hit": False})
                self.assertEqual(copy.call_count, 1)
            with patch("app.services.audio_decode.no_edit_copy", side_effect=OSError("private path")):
                self.assertEqual(restore(baseline.tobytes()), baseline.tobytes())
                self.assertEqual(report, {"status": "unavailable", "replaced_frames": 0, "cache_hit": False})
            self.assertFalse(audio_decode._AAC_INFLIGHT)

    def test_recovery_tail_guard_rejects_localized_channel_and_block_errors(self):
        rate, offset = 48000, 1024 / 48000
        baseline = np.zeros((3072, 2), dtype="<f4")
        baseline[1024:] = 0.125
        candidate_pcm = baseline.copy()
        candidate_pcm[:1024] = 0.25
        with TemporaryDirectory() as folder, patch.object(
                audio_decode, "_AAC_CACHE", audio_decode.OrderedDict()), patch.object(
                audio_decode, "_AAC_INFLIGHT", {}):
            source = Path(folder) / "original.m4a"
            candidate = Path(folder) / "candidate.m4a"
            source.write_bytes(b"test")
            snapshot = audio_decode._source_snapshot(source)
            report = {}
            for first, stop, channel in ((1024, 3072, 1), (1024, 2048, 0), (2048, 3072, 1)):
                with self.subTest(first=first, stop=stop, channel=channel):
                    changed = candidate_pcm.copy()
                    changed[first:stop, channel] += 0.003
                    # The former aggregate guard would accept every case.
                    self.assertLess(float(np.mean(np.abs(changed[1024:] - baseline[1024:]))), 0.002)
                    decoder = Mock(return_value=(rate, 2, None, changed.tobytes()))
                    with patch("app.services.audio_decode.no_edit_copy",
                               return_value=nullcontext((candidate, offset, 2.0))) as copy:
                        result = _restore_m4a_startup(
                            source, 0.0, 2.0, offset, rate, 2, baseline.tobytes(),
                            decoder, Event(), snapshot, recovery_report=report)
                        self.assertEqual(result, baseline.tobytes())
                        self.assertEqual(report["status"], "tail-mismatch")
                        self.assertEqual(report["replaced_frames"], 0)
                        self.assertEqual(copy.call_count, 1)
                        self.assertFalse(audio_decode._AAC_CACHE)
                        self.assertFalse(audio_decode._AAC_INFLIGHT)
            # The complete tail remains within tolerance in every block and channel.
            accepted = candidate_pcm.copy()
            accepted[1024:] += 0.0019
            decoder = Mock(return_value=(rate, 2, None, accepted.tobytes()))
            with patch("app.services.audio_decode.no_edit_copy",
                       return_value=nullcontext((candidate, offset, 2.0))) as copy:
                result = _restore_m4a_startup(
                    source, 0.0, 2.0, offset, rate, 2, baseline.tobytes(),
                    decoder, Event(), snapshot, recovery_report=report)
                expected = candidate_pcm.tobytes()
                self.assertEqual(result, expected)
                self.assertEqual(report["status"], "applied")
                # A localized mismatch on a subsequent cache hit must also fail.
                changed_baseline = baseline.copy()
                changed_baseline[2048:, 1] -= 0.001
                result = _restore_m4a_startup(
                    source, 0.0, 2.0, offset, rate, 2, changed_baseline.tobytes(),
                    decoder, Event(), snapshot, recovery_report=report)
                self.assertEqual(result, changed_baseline.tobytes())
                self.assertEqual(report, {"status": "tail-mismatch", "replaced_frames": 0, "cache_hit": True})
                self.assertFalse(audio_decode._AAC_CACHE)
                self.assertEqual(copy.call_count, 1)

    def test_short_startup_recovery_checks_complete_original_tail(self):
        rate = 24_000
        offset = 1024 / rate
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        source = Path(folder.name) / "original.m4a"
        source.write_bytes(b"source")
        snapshot = audio_decode._source_snapshot(source)
        self.assertIsNotNone(snapshot)
        candidate = Path(folder.name) / "candidate.m4a"
        cache_patch = patch.object(audio_decode, "_AAC_CACHE", audio_decode.OrderedDict())
        cache_patch.start()
        self.addCleanup(cache_patch.stop)
        inflight_patch = patch.object(audio_decode, "_AAC_INFLIGHT", {})
        inflight_patch.start()
        self.addCleanup(inflight_patch.stop)
        baseline = np.zeros((3072, 1), dtype="<f4")
        baseline[1024:] = 0.125
        restored = baseline.copy()
        restored[:1024] = 0.25
        for mismatch in (False, True):
            with self.subTest(mismatch=mismatch):
                candidate_pcm = restored.copy()
                if mismatch:
                    # The requested prefix contains no evidence of this mismatch.
                    candidate_pcm[1024:] = 0.5
                decoder = Mock(side_effect=[
                    (rate, 1, None, candidate_pcm.tobytes()),
                    (rate, 1, None, baseline.tobytes()),
                ])
                with patch("app.services.audio_decode.no_edit_copy",
                           return_value=nullcontext((candidate, offset, 2.0))):
                    result = _restore_m4a_startup(
                        source, 0.0, 2.0, offset, rate, 1,
                        baseline[:100].tobytes(), decoder, Event(), snapshot)
                self.assertEqual(result, (baseline if mismatch else restored)[:100].tobytes())
                self.assertEqual(decoder.call_count, 2)
                self.assertEqual(decoder.call_args.args[:3],
                                 (source.resolve(), 0.0, 3072 / rate))

    def test_short_startup_window_validates_its_own_tail_as_well_as_probe(self):
        rate, offset = 48000, 1024 / 48000
        baseline = np.zeros((3072, 2), dtype="<f4")
        baseline[1024:] = 0.125
        recovered = baseline.copy()
        recovered[:1024] = 0.25
        with TemporaryDirectory() as folder, patch.object(
                audio_decode, "_AAC_CACHE", audio_decode.OrderedDict()), patch.object(
                audio_decode, "_AAC_INFLIGHT", {}):
            source = Path(folder) / "original.m4a"
            source.write_bytes(b"test")
            candidate = Path(folder) / "candidate.m4a"
            snapshot = audio_decode._source_snapshot(source)

            def decode(path, *_):
                pcm = baseline if path == source.resolve() else recovered
                return rate, 2, None, pcm.tobytes()

            decoder = Mock(side_effect=decode)
            for first, stop, corrupt_start in ((0, 1025, 1024),
                                               (512, 1500, 1024),
                                               (1023, 2100, 2048)):
                with self.subTest(first=first, stop=stop), patch.object(
                        audio_decode, "no_edit_copy",
                        return_value=nullcontext((candidate, offset, 2.0))) as copy:
                    report = {}
                    original = baseline[first:stop].copy()
                    bad = original.copy()
                    bad[corrupt_start-first:, 1] += 0.003

                    def restore(pcm):
                        return _restore_m4a_startup(
                            source, first / rate, 2.0, offset, rate, 2, pcm.tobytes(),
                            decoder, Event(), snapshot, recovery_report=report)

                    # Even a valid independent full probe must not authorize
                    # a splice into an inconsistent short-window tail.
                    self.assertEqual(restore(bad), bad.tobytes())
                    self.assertEqual(report["status"], "tail-mismatch")
                    self.assertEqual(report["replaced_frames"], 0)
                    self.assertFalse(audio_decode._AAC_CACHE)
                    self.assertEqual(restore(original), recovered[first:stop].tobytes())
                    self.assertEqual(report["status"], "applied")
                    self.assertEqual(report["replaced_frames"], 1024-first)
                    self.assertEqual(restore(bad), bad.tobytes())
                    self.assertEqual(report, {"status": "tail-mismatch", "replaced_frames": 0,
                                              "cache_hit": True})
                    self.assertFalse(audio_decode._AAC_CACHE)
                    self.assertFalse(audio_decode._AAC_INFLIGHT)
                    self.assertEqual(copy.call_count, 2)

    def test_short_startup_recovery_rejects_invalid_tail_probe(self):
        rate = 24_000
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        source = Path(folder.name) / "original.m4a"
        source.write_bytes(b"source")
        snapshot = audio_decode._source_snapshot(source)
        self.assertIsNotNone(snapshot)
        candidate = Path(folder.name) / "candidate.m4a"
        cache_patch = patch.object(audio_decode, "_AAC_CACHE", audio_decode.OrderedDict())
        cache_patch.start()
        self.addCleanup(cache_patch.stop)
        inflight_patch = patch.object(audio_decode, "_AAC_INFLIGHT", {})
        inflight_patch.start()
        self.addCleanup(inflight_patch.stop)
        offset = 1024 / rate
        raw = bytes(100 * 4)
        recovered = np.full((3072, 1), 0.125, dtype="<f4").tobytes()
        for probe in (
            (48_000, 1, None, recovered),
            (rate, 2, None, recovered),
            (rate, 1, None, recovered[:-4]),
            (rate, 1, None, np.full((3072, 1), np.nan, dtype="<f4").tobytes()),
        ):
            with self.subTest(probe_format=probe[:3]), patch(
                "app.services.audio_decode.no_edit_copy",
                return_value=nullcontext((candidate, offset, 2.0)),
            ):
                decoder = Mock(side_effect=[(rate, 1, None, recovered), probe])
                self.assertEqual(_restore_m4a_startup(
                    source, 0.0, 2.0, offset, rate, 1, raw, decoder, Event(), snapshot), raw)
        with patch("app.services.audio_decode.no_edit_copy",
                   return_value=nullcontext((candidate, offset, 2.0))):
            decoder = Mock(side_effect=[(rate, 1, None, recovered), InterruptedError()])
            with self.assertRaises(CancelledError):
                _restore_m4a_startup(source, 0.0, 2.0, offset, rate, 1, raw, decoder, Event(), snapshot)

    def test_startup_cache_reuses_candidate_but_revalidates_current_tail(self):
        rate = 48_000
        offset = 1024 / rate
        baseline = np.zeros((3072, 2), dtype="<f4")
        baseline[1024:] = 0.125
        recovered = baseline.copy()
        recovered[:1024] = 0.25
        with TemporaryDirectory() as folder, patch.object(
                audio_decode, "_AAC_CACHE", audio_decode.OrderedDict()):
            source = Path(folder) / "original.m4a"
            candidate = Path(folder) / "candidate.m4a"
            source.write_bytes(b"first generation")
            snapshot = audio_decode._source_snapshot(source)
            decoder = Mock(return_value=(rate, 2, None, recovered.tobytes()))
            with patch("app.services.audio_decode.no_edit_copy",
                       return_value=nullcontext((candidate, offset, 2.0))) as copy:
                def restore(raw, current_snapshot=snapshot, event=None):
                    return _restore_m4a_startup(
                        source, 0.0, 2.0, offset, rate, 2, raw, decoder,
                        event if event is not None else Event(), current_snapshot)
                self.assertEqual(restore(baseline.tobytes()), recovered.tobytes())
                self.assertEqual(restore(baseline.tobytes()), recovered.tobytes())
                self.assertEqual(copy.call_count, 1)
                self.assertEqual(decoder.call_count, 1)
                # Short cache hit still probes the original known-good tail.
                decoder.return_value = (rate, 2, None, baseline.tobytes())
                self.assertEqual(restore(baseline[:100].tobytes()),
                                 recovered[:100].tobytes())
                self.assertEqual(copy.call_count, 1)
                self.assertEqual(decoder.call_count, 2)
                changed_tail = baseline.copy()
                changed_tail[1024:] = 0.5
                self.assertEqual(restore(changed_tail.tobytes()), changed_tail.tobytes())
                self.assertFalse(audio_decode._AAC_CACHE)
                decoder.return_value = (rate, 2, None, recovered.tobytes())
                self.assertEqual(restore(baseline.tobytes()), recovered.tobytes())
                self.assertEqual(copy.call_count, 2)
                cancelled = Event()
                cancelled.set()
                with self.assertRaises(CancelledError):
                    restore(baseline.tobytes(), event=cancelled)
                source.write_bytes(b"a different sized generation")
                self.assertEqual(restore(baseline.tobytes()), baseline.tobytes())
                self.assertEqual(copy.call_count, 2)
                self.assertEqual(restore(baseline.tobytes(), audio_decode._source_snapshot(source)),
                                 recovered.tobytes())
                self.assertEqual(copy.call_count, 3)

    def test_concurrent_startup_recovery_shares_one_copy(self):
        rate = 48_000
        offset = 1024 / rate
        baseline = np.zeros((3072, 2), dtype="<f4")
        baseline[1024:] = 0.125
        recovered = baseline.copy()
        recovered[:1024] = 0.25
        entered, release, waiting = Event(), Event(), Event()
        real_wait = audio_decode._wait_startup

        def observe_wait(token, timeout):
            waiting.set()
            return real_wait(token, timeout)

        def decode(*args):
            entered.set()
            if not release.wait(5):
                raise AssertionError("test did not release owner")
            return rate, 2, None, recovered.tobytes()

        with (
            TemporaryDirectory() as folder,
            patch.object(audio_decode, "_AAC_CACHE", audio_decode.OrderedDict()),
            patch.object(audio_decode, "_AAC_INFLIGHT", {}),
            patch.object(audio_decode, "_wait_startup", side_effect=observe_wait),
        ):
            source = Path(folder) / "source.m4a"
            source.write_bytes(b"source")
            candidate = Path(folder) / "candidate.m4a"
            snapshot = audio_decode._source_snapshot(source)
            decoder = Mock(side_effect=decode)

            def restore(cancel, raw):
                return _restore_m4a_startup(
                    source, 0.0, 2.0, offset, rate, 2, raw, decoder, cancel, snapshot)

            with (
                patch.object(audio_decode, "no_edit_copy",
                             return_value=nullcontext((candidate, offset, 2.0))) as copy,
                ThreadPoolExecutor(max_workers=3) as pool,
            ):
                owner = pool.submit(restore, Event(), baseline.tobytes())
                try:
                    self.assertTrue(entered.wait(3))
                    cancelled = Event()
                    waiter = pool.submit(restore, cancelled, baseline.tobytes())
                    self.assertTrue(waiting.wait(3))
                    cancelled.set()
                    with self.assertRaises(CancelledError):
                        waiter.result(timeout=3)
                    waiting.clear()
                    follower = pool.submit(restore, Event(), baseline.tobytes())
                    self.assertTrue(waiting.wait(3))
                finally:
                    release.set()
                self.assertEqual(owner.result(timeout=3), recovered.tobytes())
                self.assertEqual(follower.result(timeout=3), recovered.tobytes())
                # Every caller validates its own tail, even after coalescing.
                different_tail = baseline.copy()
                different_tail[1024:] = 0.5
                self.assertEqual(restore(Event(), different_tail.tobytes()),
                                 different_tail.tobytes())
                self.assertEqual(copy.call_count, 1)
                self.assertEqual(decoder.call_count, 1)
                self.assertFalse(audio_decode._AAC_INFLIGHT)

    def test_validating_cache_hit_cannot_resurrect_invalidated_candidate(self):
        rate, offset = 48000, 1024 / 48000
        baseline = np.zeros((3072, 2), dtype="<f4")
        baseline[1024:] = 0.125
        recovered = baseline.copy()
        recovered[:1024] = 0.25
        replacement = recovered.copy()
        replacement[:1024] = 0.375
        entered, release = Event(), Event()
        accept = audio_decode._accept_cached_startup

        def delayed_accept(key, pcm):
            entered.set()
            if not release.wait(5):
                raise AssertionError("test did not release cache hit")
            return accept(key, pcm)

        with (
            TemporaryDirectory() as folder,
            patch.object(audio_decode, "_AAC_CACHE", audio_decode.OrderedDict()),
            patch.object(audio_decode, "_AAC_INFLIGHT", {}),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            source = Path(folder) / "source.m4a"
            source.write_bytes(b"source")
            snapshot = audio_decode._source_snapshot(source)
            decoder = Mock(return_value=(rate, 2, None, recovered.tobytes()))

            def restore(raw, report=None):
                return _restore_m4a_startup(
                    source, 0.0, 2.0, offset, rate, 2, raw, decoder, Event(),
                    snapshot, recovery_report=report)

            with patch.object(audio_decode, "no_edit_copy",
                              return_value=nullcontext((Path(folder) / "candidate.m4a", offset, 2.0))) as copy:
                self.assertEqual(restore(baseline.tobytes()), recovered.tobytes())
                report = {}
                with patch.object(audio_decode, "_accept_cached_startup", side_effect=delayed_accept):
                    waiter = pool.submit(restore, baseline.tobytes(), report)
                    try:
                        self.assertTrue(entered.wait(3))
                        # Reject the same cached candidate using a conflicting tail.
                        mismatch = baseline.copy()
                        mismatch[2048:, 1] = 0.5
                        self.assertEqual(restore(mismatch.tobytes()), mismatch.tobytes())
                        self.assertFalse(audio_decode._AAC_CACHE)
                        # A new owner may publish a fresh candidate before the
                        # original hit completes its validation.
                        decoder.return_value = (rate, 2, None, replacement.tobytes())
                        self.assertEqual(restore(baseline.tobytes()), replacement.tobytes())
                    finally:
                        release.set()
                    self.assertEqual(waiter.result(timeout=3), baseline.tobytes())
                self.assertEqual(report, {"status": "cache-invalidated", "replaced_frames": 0,
                                          "cache_hit": True})
                self.assertEqual(restore(baseline.tobytes()), replacement.tobytes())
                self.assertEqual(copy.call_count, 2)
                self.assertFalse(audio_decode._AAC_INFLIGHT)

    def test_stale_cache_rejection_cannot_remove_new_candidate(self):
        with patch.object(audio_decode, "_AAC_CACHE", audio_decode.OrderedDict()):
            old = bytes(bytearray(b"candidate"))
            new = bytes(bytearray(b"candidate"))
            self.assertIsNot(old, new)
            self.assertEqual(old, new)
            audio_decode._store_startup("key", old)
            audio_decode._discard_startup("key", old)
            audio_decode._store_startup("key", new)
            audio_decode._discard_startup("key", old)
            self.assertIs(audio_decode._cached_startup("key"), new)
            self.assertFalse(audio_decode._accept_cached_startup("key", old))
            self.assertTrue(audio_decode._accept_cached_startup("key", new))
            audio_decode._discard_startup("key", new)
            self.assertIsNone(audio_decode._cached_startup("key"))

    def test_startup_owner_failure_releases_claim_and_timeout_preserves_owner(self):
        with (
            patch.object(audio_decode, "_AAC_CACHE", audio_decode.OrderedDict()),
            patch.object(audio_decode, "_AAC_INFLIGHT", {}),
            patch.object(audio_decode, "_AAC_WAIT_SECONDS", 0.0),
        ):
            value, token = audio_decode._claim_startup("a", Event())
            self.assertIsNone(value)
            self.assertIsNotNone(token)
            self.assertEqual(audio_decode._claim_startup("a", Event()), (None, None))
            self.assertIs(audio_decode._AAC_INFLIGHT["a"], token)
            # Failure must release ownership without publishing an entry.
            audio_decode._release_startup("a", token)
            self.assertTrue(token.is_set())
            value, retry = audio_decode._claim_startup("a", Event())
            self.assertIsNone(value)
            self.assertIsNotNone(retry)
            self.assertIsNot(retry, token)
            audio_decode._release_startup("a", retry)
            self.assertFalse(audio_decode._AAC_INFLIGHT)

    def test_startup_copy_failure_does_not_leave_inflight_entry(self):
        rate = 48_000
        offset = 1024 / rate
        baseline = np.zeros((3072, 2), dtype="<f4")
        recovered = baseline.copy()
        recovered[:1024] = 0.25
        with (
            TemporaryDirectory() as folder,
            patch.object(audio_decode, "_AAC_CACHE", audio_decode.OrderedDict()),
            patch.object(audio_decode, "_AAC_INFLIGHT", {}),
        ):
            source = Path(folder) / "source.m4a"
            source.write_bytes(b"source")
            candidate = Path(folder) / "candidate.m4a"
            snapshot = audio_decode._source_snapshot(source)
            decoder = Mock(return_value=(rate, 2, None, recovered.tobytes()))

            def restore():
                return _restore_m4a_startup(
                    source, 0.0, 2.0, offset, rate, 2, baseline.tobytes(),
                    decoder, Event(), snapshot)

            with patch.object(audio_decode, "no_edit_copy", side_effect=OSError("no storage")):
                self.assertEqual(restore(), baseline.tobytes())
            self.assertFalse(audio_decode._AAC_INFLIGHT)
            self.assertFalse(audio_decode._AAC_CACHE)
            with patch.object(audio_decode, "no_edit_copy", side_effect=CancelledError):
                with self.assertRaises(CancelledError):
                    restore()
            self.assertFalse(audio_decode._AAC_INFLIGHT)
            with patch.object(audio_decode, "no_edit_copy",
                              return_value=nullcontext((candidate, offset, 2.0))):
                self.assertEqual(restore(), recovered.tobytes())
            self.assertFalse(audio_decode._AAC_INFLIGHT)

    def test_startup_cache_is_bounded_lru(self):
        with (
            patch.object(audio_decode, "_AAC_CACHE", audio_decode.OrderedDict()),
            patch.object(audio_decode, "_AAC_CACHE_ENTRIES", 2),
        ):
            audio_decode._store_startup("a", b"a")
            audio_decode._store_startup("b", b"b")
            self.assertEqual(audio_decode._cached_startup("a"), b"a")
            audio_decode._store_startup("c", b"c")
            self.assertIsNone(audio_decode._cached_startup("b"))
            self.assertEqual(list(audio_decode._AAC_CACHE), ["a", "c"])

    def test_startup_recovery_keeps_unverified_formats_disabled(self):
        with patch("app.services.audio_decode.no_edit_copy") as copy:
            for rate, channels in ((24000, 2), (32000, 2), (96000, 2), (48000, 6)):
                with self.subTest(rate=rate, channels=channels):
                    raw = bytes(3072 * channels * 4)
                    self.assertEqual(_restore_m4a_startup(
                        Path("source.m4a"), 0.0, 2.0, 1024 / rate, rate, channels,
                        raw, Mock(), Event(), None), raw)
            copy.assert_not_called()

    def test_startup_recovery_rejects_mismatch_and_preserves_cancellation(self):
        rate = 48_000
        offset = 1024 / rate
        baseline = np.zeros((3072, 2), dtype="<f4").tobytes()
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        source = Path(folder.name) / "original.m4a"
        source.write_bytes(b"source")
        snapshot = audio_decode._source_snapshot(source)
        self.assertIsNotNone(snapshot)
        candidate = Path(folder.name) / "candidate.m4a"
        cache_patch = patch.object(audio_decode, "_AAC_CACHE", audio_decode.OrderedDict())
        cache_patch.start()
        self.addCleanup(cache_patch.stop)
        inflight_patch = patch.object(audio_decode, "_AAC_INFLIGHT", {})
        inflight_patch.start()
        self.addCleanup(inflight_patch.stop)
        decoder = Mock()
        for value in ((rate, 1, None, baseline),
                      (rate, 2, None, baseline[:-8]),
                      (rate, 2, None, np.full((3072, 2), np.nan, dtype="<f4").tobytes()),
                      (rate, 2, None, np.full((3072, 2), 0.25, dtype="<f4").tobytes())):
            decoder.return_value = value
            with patch("app.services.audio_decode.no_edit_copy",
                       return_value=nullcontext((candidate, offset, 2.0))):
                self.assertEqual(_restore_m4a_startup(
                    source, 0, 2.0, offset, rate, 2, baseline, decoder, Event(), snapshot), baseline)
        with patch("app.services.audio_decode.no_edit_copy", side_effect=OSError("no storage")):
            self.assertEqual(_restore_m4a_startup(
                source, 0, 2.0, offset, rate, 2, baseline, decoder, Event(), snapshot), baseline)
        with patch("app.services.audio_decode.no_edit_copy", side_effect=CancelledError):
            with self.assertRaises(CancelledError):
                _restore_m4a_startup(source, 0, 2.0, offset, rate, 2, baseline, decoder, Event(), snapshot)
        with patch("app.services.audio_decode.no_edit_copy") as copy:
            for raw, edit in ((b"", offset), (baseline, 0.0)):
                self.assertEqual(_restore_m4a_startup(
                    source, 0, 2.0, edit, rate, 2, raw, decoder, Event(), snapshot), raw)
            copy.assert_not_called()

    def test_priming_candidate_uses_exact_offset_and_checks_reference(self):
        reference = np.tile(np.array([[0.2, -0.1]], dtype=np.float32), (4096, 1))
        priming = np.zeros((1024, 2), dtype=np.float32)
        padded = np.concatenate((priming, reference))
        row = priming_candidate_metrics(reference, padded, padded, 1024)
        self.assertTrue(row["comparable"])
        self.assertTrue(row["recovered"])
        lost = padded.copy()
        lost[1024:2048] = 0
        self.assertFalse(priming_candidate_metrics(reference, lost, padded, 1024)["recovered"])
        self.assertFalse(priming_candidate_metrics(reference, padded, lost, 1024)["comparable"])
        self.assertFalse(priming_candidate_metrics(reference, padded[:-1], padded, 1024)["comparable"])


    def test_startup_metrics_distinguish_silent_native_from_reference(self):
        source = np.full((4096, 2), 0.25, dtype=np.float32)
        native = source.copy()
        native[:1024] = 0
        reference = source.copy()
        rows = startup_waveform_metrics(source, native, reference)
        self.assertEqual(rows[0]["native_rms"], 0)
        self.assertEqual(rows[0]["reference_rms"], 0.25)
        self.assertEqual(rows[0]["native_source_mae"], 0.25)
        self.assertEqual(rows[0]["reference_source_mae"], 0)
        self.assertTrue(all(row["native_reference_mae"] == 0 for row in rows[1:]))
        with self.assertRaises(ValueError):
            startup_waveform_metrics(source, native[:-1], reference)

    def test_m4a_edit_duration_caps_presentation_window_without_second_offset(self):
        rate = 44_100
        decoder = Mock(return_value=(rate, 2, 133_120, b""))
        native = SimpleNamespace(decode_windows_audio=decoder)
        source = Path("audio.m4a")
        with patch.dict(sys.modules, {"music_motion_native": native}), \
                patch("app.services.audio_decode.m4a_audio_edit", return_value=(1024 / rate, 3.0)):
            for start, requested, bounded in ((0.0, None, 3.0), (1.2, 0.8, 0.8),
                                              (2.75, 0.5, 0.25), (3.5, None, 0.0),
                                              (0.0, 0.0, 0.0)):
                with self.subTest(start=start, requested=requested):
                    decoder.reset_mock()
                    decoder.return_value = (rate, 2, 133_120,
                                            bytes(max(0, round((start+bounded)*rate)-round(start*rate))*8))
                    _, _, frames, _ = _decode_windows(source, start, requested)
                    decoder.assert_called_once_with(source.resolve(), start, bounded, None)
                    self.assertEqual(frames, 132_300)

    def test_reads_only_requested_frames_and_converts_channels(self):
        rate = 8_000
        original = np.tile([[0.5, 0.25]], (rate, 1)).astype(np.float32)
        original[:rate // 2] = -0.5
        with TemporaryDirectory() as directory:
            source = Path(directory) / "음원.wav"
            soundfile.write(source, original, rate)
            pcm = read_pcm(
                source, Event(), sample_rate=rate, channels=1, start=0.75, duration=1.0,
            )
            end = read_pcm(source, Event(), sample_rate=rate, channels=2, start=2.0)

        self.assertEqual(pcm.shape, (2_000, 1))
        self.assertEqual(pcm.dtype, np.float32)
        np.testing.assert_array_equal(pcm, 0.375)
        self.assertEqual(end.shape, (0, 2))

    def test_resamples_long_mono_input_and_preserves_stereo_mix_level(self):
        rate = 48_000
        with TemporaryDirectory() as directory:
            source = Path(directory) / "mono.flac"
            soundfile.write(source, np.full(rate * 2, 0.25, dtype=np.float32), rate)
            pcm = read_pcm(source, Event(), sample_rate=8_000, channels=2)

        self.assertEqual(pcm.shape, (16_000, 2))
        np.testing.assert_array_equal(pcm[:, 0], pcm[:, 1])
        np.testing.assert_allclose(pcm[200:-200], 0.25 / np.sqrt(2), atol=1e-5)

    def test_stereo_mix_of_finite_float_peaks_stays_finite(self):
        rate = 8000
        peak = np.finfo(np.float32).max
        original = np.array([[peak, peak], [-peak, -peak], [peak, -peak]],
                            dtype=np.float32)
        expected = np.array([[peak], [-peak], [0]], dtype=np.float32)
        with TemporaryDirectory() as directory:
            source = Path(directory) / "float.wav"
            soundfile.write(source, original, rate, subtype="FLOAT")
            with np.errstate(over="raise", invalid="raise"):
                pcm = read_pcm(source, Event(), sample_rate=rate, channels=1)
            self.assertEqual(pcm.dtype, np.float32)
            np.testing.assert_array_equal(pcm, expected)
            with patch.object(audio_decode, "_decode_windows",
                              return_value=(rate, 2, len(original), original.astype("<f4").tobytes())):
                with np.errstate(over="raise", invalid="raise"):
                    native = audio_decode._read_windows_pcm(
                        source, Event(), rate, 1, 0.0, None)
            np.testing.assert_array_equal(native, expected)

    def test_resampler_invalid_output_rejected_by_both_pcm_paths(self):
        rate = 8000
        original = np.full((rate, 1), 0.125, dtype=np.float32)
        with TemporaryDirectory() as directory:
            source = Path(directory) / "mono.wav"
            soundfile.write(source, original, rate, subtype="FLOAT")
            for invalid in (np.nan, np.inf, -np.inf):
                with self.subTest(invalid=invalid):
                    result = np.full((4000, 1), invalid, dtype=np.float32)
                    with patch("soxr.ResampleStream") as stream:
                        stream.return_value.resample_chunk.return_value = result
                        with self.assertRaisesRegex(AudioDecodeError, "conversion produced invalid samples"):
                            read_pcm(source, Event(), sample_rate=4000, channels=1)
                    with (
                        patch.object(audio_decode, "_decode_windows",
                                     return_value=(rate, 1, len(original), original.astype("<f4").tobytes())),
                        patch("soxr.resample", return_value=result),
                    ):
                        with self.assertRaisesRegex(AudioDecodeError, "conversion produced invalid samples"):
                            audio_decode._read_windows_pcm(source, Event(), 4000, 1, 0.0, None)

    def test_cancellation_during_resampling_takes_precedence_over_invalid_output(self):
        rate = 8000
        original = np.full((rate, 1), 0.125, dtype=np.float32)
        cancel = Event()

        def interrupted(*args, **kwargs):
            cancel.set()
            return np.full((4000, 1), np.nan, dtype=np.float32)

        with TemporaryDirectory() as directory:
            source = Path(directory) / "mono.wav"
            soundfile.write(source, original, rate, subtype="FLOAT")
            with patch("soxr.ResampleStream") as stream:
                stream.return_value.resample_chunk.side_effect = interrupted
                with self.assertRaises(CancelledError):
                    read_pcm(source, cancel, sample_rate=4000, channels=1)
            cancel.clear()
            with (
                patch.object(audio_decode, "_decode_windows",
                             return_value=(rate, 1, len(original), original.astype("<f4").tobytes())),
                patch("soxr.resample", side_effect=interrupted),
            ):
                with self.assertRaises(CancelledError):
                    audio_decode._read_windows_pcm(source, cancel, 4000, 1, 0.0, None)

    def test_preview_quantization_clips_extreme_pcm_before_scaling(self):
        from app.models.playlist import PlaylistTrack
        from app.preview.audio_analysis_worker import AudioAnalysisWorker
        from app.renderer.ffmpeg_renderer import VisualizerOverlay
        from app.renderer.python_visualizer import PythonVisualizerRenderer

        renderer = PythonVisualizerRenderer(None)
        rate = renderer.sample_rate
        peak = np.finfo(np.float32).max
        # Distinct channels also exercise the real stereo meter path.
        pattern = np.array([[peak, 0.125], [-peak, -0.125],
                            [1.0, 0.5], [-1.0, -0.5],
                            [0.25, 0.0], [-0.25, 0.0]], dtype=np.float32)
        original = np.tile(pattern, (rate // len(pattern) + 1, 1))[:rate]
        # Independent float64 reference for the existing signed PCM16 contract.
        expected = (np.clip(np.rint(original.astype(np.float64) * 32768),
                            -32768, 32767) / 32768).astype(np.float32)
        overlay = VisualizerOverlay(x=0, y=0, width=100, height=100,
                                    style="bars", color="#FFFFFF", kind="level_meter")
        with TemporaryDirectory() as directory:
            source = Path(directory) / "extreme.wav"
            reference = Path(directory) / "reference.wav"
            soundfile.write(source, original, rate, subtype="FLOAT")
            soundfile.write(reference, expected, rate, subtype="FLOAT")

            def analyze(path):
                worker = AudioAnalysisWorker(
                    renderer, PlaylistTrack(str(path), "Tone", duration_seconds=1.0),
                    24, fps=30, needs_waveform=True, overlays=(overlay,),
                )
                with np.errstate(over="raise", invalid="raise"):
                    return worker._analyze_audio()

            with patch("subprocess.Popen", side_effect=AssertionError("unexpected external decoder")):
                actual, control = analyze(source), analyze(reference)
            for name in ("levels", "waveform", "bass"):
                self.assertTrue(np.isfinite(actual[name]).all())
                np.testing.assert_array_equal(actual[name], control[name])
            self.assertEqual(actual["waveform"].shape, (30, 32))
            self.assertEqual(actual["levels"].shape, (30, 24))
            levels, peaks = actual["meters"][0]
            self.assertEqual(levels.shape, (30, 2))
            self.assertEqual(peaks.shape, (30, 2))
            self.assertTrue(np.isfinite(levels).all())
            self.assertTrue(np.isfinite(peaks).all())
            self.assertTrue(np.all(levels[:, 0] > levels[:, 1]))
            np.testing.assert_array_equal(levels, control["meters"][0][0])
            np.testing.assert_array_equal(peaks, control["meters"][0][1])

    def test_reports_corrupt_files_and_cancellation_separately(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "damaged.wav"
            source.write_bytes(b"not PCM")
            cancel = Event()
            with self.assertRaises(AudioDecodeError):
                read_pcm(source, cancel, sample_rate=8_000, channels=1)
            cancel.set()
            with self.assertRaises(CancelledError):
                read_pcm(source, cancel, sample_rate=8_000, channels=1)


def native_error_fields(exc):
    """Bounded diagnostics for synthetic native decoder failures."""
    import re

    fields = {"error_type": type(exc).__name__}
    stage = re.search(r"\[stage=([a-z-]+)\]", str(exc))
    code = re.search(r"\b0x[0-9a-fA-F]{8}\b", str(exc))
    if stage is not None:
        fields["native_stage"] = stage.group(1)
    if code is not None:
        fields["hresult"] = code.group(0).upper()
    return fields


def fixture_ffmpeg():
    return os.environ.get("PLAYLIST_CANVAS_TEST_FFMPEG") or shutil.which("ffmpeg")


@skipUnless(sys.platform == "win32" and fixture_ffmpeg(),
            "Requires Windows audio decoding and FFmpeg for test fixture generation.")
class WindowsAudioDecodeTests(TestCase):
    def test_stereo_startup_encoder_tool_isolation(self):
        """Change encoder tools only; do not infer the bitstream's actual tool use."""
        from scipy.signal import chirp
        from app.services.m4a_priming import no_edit_copy
        from music_motion_native import decode_windows_audio

        ffmpeg = fixture_ffmpeg()
        cancel = Event()
        modes = (
            ("default", []),
            ("no-pns", ["-aac_pns", "0"]),
            ("no-is", ["-aac_is", "0"]),
            ("no-pns-is", ["-aac_pns", "0", "-aac_is", "0"]),
        )
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for rate, bitrate in ((24000, 128), (32000, 128), (48000, 192)):
                t = np.arange(rate * 2) / rate
                signal = np.column_stack((0.15 * chirp(t, 100, 2, 2200),
                                          0.2 * chirp(t, 2000, 2, 250)))
                wav = root / f"{rate}.wav"
                soundfile.write(wav, signal, rate, subtype="PCM_16")
                original, original_rate = soundfile.read(wav, dtype="float32", always_2d=True)
                self.assertEqual(original_rate, rate)
                for mode, options in modes:
                    with self.subTest(rate=rate, mode=mode):
                        source = root / f"{rate}-{mode}.m4a"
                        subprocess.run([
                            ffmpeg, "-v", "error", "-i", str(wav), "-c:a", "aac",
                            "-profile:a", "aac_low", "-b:a", f"{bitrate}k",
                            *options, str(source),
                        ], check=True, capture_output=True, timeout=30)
                        reference = np.frombuffer(subprocess.check_output([
                            ffmpeg, "-v", "error", "-i", str(source), "-f", "f32le", "-",
                        ], timeout=30), dtype="<f4").reshape(-1, 2)
                        self.assertGreaterEqual(len(reference), rate * 2)
                        before = source.read_bytes()
                        with patch("subprocess.Popen", side_effect=AssertionError("unexpected external decoder")):
                            with no_edit_copy(source, cancel) as (candidate, offset, duration):
                                self.assertAlmostEqual(offset * rate, 1024)
                                self.assertEqual(round(duration * rate), rate * 2)
                                nr, nc, _, raw = decode_windows_audio(
                                    candidate.resolve(), offset, 3072 / rate, cancel.is_set)
                                self.assertEqual((nr, nc), (rate, 2))
                        self.assertFalse(candidate.exists())
                        restored = np.frombuffer(raw, dtype="<f4").reshape(-1, 2)
                        self.assertEqual(restored.shape, (3072, 2))
                        self.assertTrue(all(np.isfinite(x).all() for x in (restored, reference, original)))
                        self.assertEqual(source.read_bytes(), before)
                        windows = []
                        for first, stop in ((0, 100), (0, 1024), (1024, 3072)):
                            a, b, c = (x[first:stop] for x in (original, reference, restored))
                            windows.append({
                                "first_frame": first, "stop_frame": stop,
                                "reference_source_mae": float(np.mean(np.abs(b-a))),
                                "restored_source_mae": float(np.mean(np.abs(c-a))),
                                "restored_reference_mae": float(np.mean(np.abs(c-b))),
                            })
                        print("AAC_CODING_TOOL_DIAGNOSTIC " + json.dumps({
                            "sample_rate": rate, "bitrate_kbps": bitrate,
                            "mode": mode, "windows": windows,
                        }, sort_keys=True), flush=True)

    def test_identical_aac_packets_across_native_container_paths(self):
        """Isolate container/reader effects without changing AAC payloads."""
        from scipy.signal import chirp
        from app.services.m4a_priming import no_edit_copy
        from music_motion_native import decode_windows_audio

        ffmpeg = fixture_ffmpeg()
        cancel = Event()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for rate in (24000, 32000, 44100):
                count = rate * 2
                t = np.arange(count) / rate
                signal = np.column_stack((0.15 * chirp(t, 100, 2, 2200),
                                          0.2 * chirp(t, 2000, 2, 250)))
                wav = root / f"{rate}.wav"
                soundfile.write(wav, signal, rate, subtype="PCM_16")
                for mode, options in (("default", []), ("no-pns", ["-aac_pns", "0"])):
                    with self.subTest(rate=rate, mode=mode):
                        source = root / f"{rate}-{mode}.m4a"
                        adts = source.with_suffix(".aac")
                        subprocess.run([
                            ffmpeg, "-v", "error", "-i", str(wav), "-c:a", "aac",
                            "-profile:a", "aac_low", "-b:a", "128k", *options, str(source),
                        ], check=True, capture_output=True, timeout=30)
                        before = source.read_bytes()
                        subprocess.run([
                            ffmpeg, "-v", "error", "-ignore_editlist", "1", "-i", str(source),
                            "-map", "0:a:0", "-c:a", "copy", "-f", "adts", str(adts),
                        ], check=True, capture_output=True, timeout=30)

                        def packet_digest(path, is_adts=False):
                            input_opts = [] if is_adts else ["-ignore_editlist", "1"]
                            filter_opts = ["-bsf:a", "aac_adtstoasc"] if is_adts else []
                            digest = subprocess.check_output([
                                ffmpeg, "-v", "error", *input_opts, "-i", str(path),
                                "-map", "0:a:0", "-c:a", "copy", *filter_opts,
                                "-f", "hash", "-hash", "sha256", "-",
                            ], timeout=30).strip()
                            self.assertRegex(digest, rb"^SHA256=[0-9a-f]{64}$")
                            return digest

                        def reference(path, is_adts=False):
                            input_opts = [] if is_adts else ["-ignore_editlist", "1"]
                            return np.frombuffer(subprocess.check_output([
                                ffmpeg, "-v", "error", *input_opts, "-i", str(path),
                                "-f", "f32le", "-",
                            ], timeout=30), dtype="<f4").reshape(-1, 2)

                        # ADTS framing is removed before hashing. No hashes or
                        # encoded payloads are emitted to CI diagnostics.
                        digest = packet_digest(source)
                        self.assertEqual(packet_digest(adts, True), digest)
                        adts_reference = reference(adts, True)
                        with no_edit_copy(source, cancel) as (candidate, offset, length):
                            self.assertEqual(round(offset * rate), 1024)
                            self.assertEqual(round(length * rate), count)
                            self.assertEqual(packet_digest(candidate), digest)
                            m4a_reference = reference(candidate)
                            with patch("subprocess.Popen", side_effect=AssertionError("unexpected external decoder")):
                                outputs = []
                                for path in (candidate, adts):
                                    nr, nc, _, raw = decode_windows_audio(
                                        path.resolve(), 0.0, (count+1024)/rate,
                                        cancel.is_set, from_origin=True)
                                    self.assertEqual((nr, nc), (rate, 2))
                                    outputs.append(np.frombuffer(raw, dtype="<f4").reshape(-1, 2))
                        self.assertFalse(candidate.exists())
                        self.assertEqual(source.read_bytes(), before)
                        arrays = (*outputs, m4a_reference, adts_reference)
                        self.assertTrue(all(len(x) >= count+1024 and np.isfinite(x).all()
                                            for x in arrays))
                        # Remove the known edit offset from all four decodes,
                        # not a correlation-derived or decoder-specific shift.
                        windows = []
                        for first, stop in ((0, 100), (0, 1024), (1024, 3072),
                                            (count-100, count)):
                            a, b, c, d = (x[1024+first:1024+stop].astype(np.float64)
                                          for x in arrays)
                            def mae(left, right):
                                return np.abs(left-right).mean(axis=0).tolist()
                            windows.append({
                                "first_frame": first, "stop_frame": stop,
                                "native_container_mae": mae(a, b),
                                "reference_container_mae": mae(c, d),
                                "m4a_reference_mae": mae(a, c),
                                "adts_reference_mae": mae(b, d),
                            })
                        print("AAC_PACKET_CONTAINER_DIAGNOSTIC " + json.dumps({
                            "sample_rate": rate, "mode": mode,
                            "presentation_frames": count, "packet_payload_equal": True,
                            "windows": windows,
                        }, sort_keys=True, allow_nan=False), flush=True)

    def test_stereo_tail_padding_and_encoder_pns_isolation(self):
        """Measure terminal decoder disagreement against the same original suffix."""
        from scipy.signal import chirp

        ffmpeg = fixture_ffmpeg()
        cancel = Event()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for rate in (24000, 32000, 44100):
                t = np.arange(rate * 2) / rate
                signal = np.column_stack((0.15 * chirp(t, 100, 2, 2200),
                                          0.2 * chirp(t, 2000, 2, 250)))
                for length_mode in ("two-seconds", "aligned"):
                    # Prepend silence rather than change the final PCM samples.
                    # This changes the terminal access-unit alignment, not the
                    # source suffix. Encoder decisions can still change.
                    pad = (-len(signal)) % 1024 if length_mode == "aligned" else 0
                    pcm = np.pad(signal, ((pad, 0), (0, 0)))
                    count = len(pcm)
                    wav = root / f"{rate}-{length_mode}.wav"
                    soundfile.write(wav, pcm, rate, subtype="PCM_16")
                    original, source_rate = soundfile.read(wav, dtype="float32", always_2d=True)
                    self.assertEqual((source_rate, original.shape), (rate, (count, 2)))
                    for mode, options in (("default", []), ("no-pns", ["-aac_pns", "0"])):
                        with self.subTest(rate=rate, length=length_mode, mode=mode):
                            source = root / f"{rate}-{length_mode}-{mode}.m4a"
                            subprocess.run([
                                ffmpeg, "-v", "error", "-i", str(wav), "-c:a", "aac",
                                "-profile:a", "aac_low", "-b:a", "128k", *options, str(source),
                            ], check=True, capture_output=True, timeout=30)
                            reference = np.frombuffer(subprocess.check_output([
                                ffmpeg, "-v", "error", "-i", str(source), "-f", "f32le", "-",
                            ], timeout=30), dtype="<f4").reshape(-1, 2)
                            extra_frames = len(reference) - count
                            self.assertGreaterEqual(extra_frames, 0)
                            self.assertLessEqual(extra_frames, 2048)
                            reference = reference[:count]
                            before = source.read_bytes()
                            windows = []
                            with (
                                patch.object(audio_decode, "_AAC_CACHE", audio_decode.OrderedDict()),
                                patch.object(audio_decode, "_AAC_INFLIGHT", {}),
                                patch("subprocess.Popen", side_effect=AssertionError("unexpected external decoder")),
                            ):
                                nr, nc, frames, raw = _decode_windows(source, 0.0, None, cancel)
                                self.assertEqual((nr, nc, frames), (rate, 2, count))
                                full = np.frombuffer(raw, dtype="<f4").reshape(-1, 2)
                                self.assertEqual(full.shape, original.shape)
                                self.assertTrue(all(np.isfinite(x).all()
                                                    for x in (full, reference, original)))
                                for first, stop in ((count // 2, count // 2 + 1024),
                                                    (count - 1024, count),
                                                    (count - 200, count - 100),
                                                    (count - 100, count)):
                                    nr, nc, frames, raw = _decode_windows(
                                        source, first / rate, (stop-first) / rate, cancel)
                                    self.assertEqual((nr, nc, frames), (rate, 2, count))
                                    part = np.frombuffer(raw, dtype="<f4").reshape(-1, 2)
                                    self.assertEqual(part.shape, (stop-first, 2))
                                    self.assertTrue(np.isfinite(part).all())
                                    a, b, c = (x[first:stop].astype(np.float64)
                                               for x in (original, full, reference))
                                    part = part.astype(np.float64)
                                    windows.append({
                                        "first_frame": first, "stop_frame": stop,
                                        "native_source_mae": np.abs(b-a).mean(axis=0).tolist(),
                                        "reference_source_mae": np.abs(c-a).mean(axis=0).tolist(),
                                        "native_reference_mae": np.abs(b-c).mean(axis=0).tolist(),
                                        "window_full_mae": np.abs(part-b).mean(axis=0).tolist(),
                                    })
                                self.assertFalse(audio_decode._AAC_INFLIGHT)
                            self.assertEqual(source.read_bytes(), before)
                            print("AAC_TAIL_DIAGNOSTIC " + json.dumps({
                                "sample_rate": rate, "length_mode": length_mode, "mode": mode,
                                "presentation_frames": count, "reference_extra_frames": extra_frames,
                                "windows": windows,
                            }, sort_keys=True, allow_nan=False), flush=True)
                            # All 48 sampled windows passed #421. Keep this
                            # native timeline criterion for every fixture;
                            # cross-decoder differences remain diagnostic.
                            for window in windows:
                                self.assertLess(max(window["window_full_mae"]), 0.002,
                                                (rate, count, mode, window))

    def test_long_stereo_tail_seek_history_isolation(self):
        """Compare the same encoded suffix using different native seek histories."""
        from scipy.signal import chirp

        ffmpeg = fixture_ffmpeg()
        cancel = Event()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for rate in (32000, 44100):
                count = rate * 6
                t = np.arange(count) / rate
                signal = np.column_stack((0.15 * chirp(t, 100, 6, 2200),
                                          0.2 * chirp(t, 2000, 6, 250)))
                wav = root / f"{rate}.wav"
                soundfile.write(wav, signal, rate, subtype="PCM_16")
                for mode, options in (("default", []), ("no-pns", ["-aac_pns", "0"])):
                    with self.subTest(rate=rate, mode=mode):
                        source = root / f"{rate}-{mode}.m4a"
                        subprocess.run([
                            ffmpeg, "-v", "error", "-i", str(wav), "-c:a", "aac",
                            "-profile:a", "aac_low", "-b:a", "128k", *options, str(source),
                        ], check=True, capture_output=True, timeout=30)
                        reference = np.frombuffer(subprocess.check_output([
                            ffmpeg, "-v", "error", "-i", str(source), "-f", "f32le", "-",
                        ], timeout=30), dtype="<f4").reshape(-1, 2)
                        self.assertGreaterEqual(len(reference), count)
                        before = source.read_bytes()
                        windows = []
                        with (
                            patch.object(audio_decode, "_AAC_CACHE", audio_decode.OrderedDict()),
                            patch.object(audio_decode, "_AAC_INFLIGHT", {}),
                            patch("subprocess.Popen", side_effect=AssertionError("unexpected external decoder")),
                        ):
                            nr, nc, frames, raw = _decode_windows(source, 0.0, None, cancel)
                            self.assertEqual((nr, nc, frames), (rate, 2, count))
                            full = np.frombuffer(raw, dtype="<f4").reshape(-1, 2)
                            self.assertEqual(full.shape, (count, 2))
                            self.assertTrue(np.isfinite(full).all() and np.isfinite(reference).all())
                            for first, stop in ((count-200, count-100), (count-100, count)):
                                a = full[first:stop].astype(np.float64)
                                b = reference[first:stop].astype(np.float64)
                                for prefix in (0, rate, 3*rate):
                                    request = first - prefix
                                    nr, nc, frames, raw = _decode_windows(
                                        source, request/rate, (stop-request)/rate, cancel)
                                    self.assertEqual((nr, nc, frames), (rate, 2, count))
                                    part = np.frombuffer(raw, dtype="<f4").reshape(-1, 2)
                                    self.assertEqual(part.shape, (stop-request, 2))
                                    self.assertTrue(np.isfinite(part).all())
                                    c = part[prefix:].astype(np.float64)
                                    self.assertEqual(c.shape, a.shape)
                                    windows.append({
                                        "first_frame": first, "stop_frame": stop,
                                        "request_first_frame": request,
                                        "full_reference_mae": np.abs(a-b).mean(axis=0).tolist(),
                                        "window_full_mae": np.abs(c-a).mean(axis=0).tolist(),
                                        "window_reference_mae": np.abs(c-b).mean(axis=0).tolist(),
                                    })
                            self.assertFalse(audio_decode._AAC_INFLIGHT)
                        self.assertEqual(source.read_bytes(), before)
                        print("AAC_SEEK_HISTORY_DIAGNOSTIC " + json.dumps({
                            "sample_rate": rate, "mode": mode,
                            "presentation_frames": count, "windows": windows,
                        }, sort_keys=True, allow_nan=False), flush=True)
                        # The short-file origin policy must make the same
                        # encoded target consistent across all request starts.
                        # FFmpeg disagreement is still measured, not waived
                        # or treated as a native timeline failure.
                        self.assertEqual(len(windows), 6)
                        for window in windows:
                            self.assertLess(max(window["window_full_mae"]), 0.002,
                                            (rate, mode, window))

    def test_m4a_origin_history_cost_on_music_length_streams(self):
        """Measure an opt-in origin scan without retaining the discarded prefix."""
        from time import perf_counter
        from scipy.signal import chirp
        from music_motion_native import decode_windows_audio

        ffmpeg = fixture_ffmpeg()
        rate = 44100
        t = np.arange(rate * 6) / rate
        motif = np.column_stack((0.15 * chirp(t, 100, 6, 2200),
                                 0.2 * chirp(t, 2000, 6, 250)))
        cancel = Event()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for seconds in (30, 180):
                count = rate * seconds
                wav = root / f"{seconds}.wav"
                soundfile.write(wav, np.tile(motif, (seconds // 6, 1)), rate, subtype="PCM_16")
                for mode, options in (("default", []), ("no-pns", ["-aac_pns", "0"])):
                    with self.subTest(seconds=seconds, mode=mode):
                        source = root / f"{seconds}-{mode}.m4a"
                        subprocess.run([
                            ffmpeg, "-v", "error", "-i", str(wav), "-c:a", "aac",
                            "-profile:a", "aac_low", "-b:a", "128k", *options, str(source),
                        ], check=True, capture_output=True, timeout=60)
                        before = source.read_bytes()
                        windows = []
                        with patch("subprocess.Popen", side_effect=AssertionError("unexpected external decoder")):
                            started = perf_counter()
                            nr, nc, _, raw = decode_windows_audio(
                                source.resolve(), 0.0, float(seconds), cancel.is_set)
                            full_ms = (perf_counter() - started) * 1000
                            self.assertEqual((nr, nc, len(raw)), (rate, 2, count * 8))
                            full = np.frombuffer(raw, dtype="<f4").reshape(-1, 2)
                            self.assertTrue(np.isfinite(full).all())
                            for first, stop in ((count//2, count//2+100),
                                                (count-200, count-100), (count-100, count)):
                                expected = full[first:stop].astype(np.float64)
                                row = {"first_frame": first, "stop_frame": stop}
                                for name, origin in (("seek", False), ("origin", True)):
                                    started = perf_counter()
                                    nr, nc, _, part = decode_windows_audio(
                                        source.resolve(), first/rate, (stop-first)/rate,
                                        cancel.is_set, from_origin=origin)
                                    row[name + "_ms"] = (perf_counter() - started) * 1000
                                    self.assertEqual((nr, nc, len(part)), (rate, 2, (stop-first)*8))
                                    actual = np.frombuffer(part, dtype="<f4").reshape(-1, 2)
                                    self.assertTrue(np.isfinite(actual).all())
                                    row[name + "_full_mae"] = np.abs(
                                        actual.astype(np.float64)-expected).mean(axis=0).tolist()
                                windows.append(row)
                            # Cancellation must also interrupt the discarded-prefix scan.
                            checks = 0
                            def cancel_during_scan():
                                nonlocal checks
                                checks += 1
                                return checks >= 5

                            with self.assertRaises(InterruptedError):
                                decode_windows_audio(source.resolve(), (count-100)/rate,
                                                     100/rate, cancel_during_scan, from_origin=True)
                            self.assertGreaterEqual(checks, 5)
                        self.assertEqual(source.read_bytes(), before)
                        print("AAC_ORIGIN_COST_DIAGNOSTIC " + json.dumps({
                            "sample_rate": rate, "seconds": seconds, "mode": mode,
                            "full_ms": full_ms, "windows": windows,
                        }, sort_keys=True, allow_nan=False), flush=True)
                        for row in windows:
                            self.assertLess(max(row["origin_full_mae"]), 0.002, row)
                        del full, raw

    def test_music_length_m4a_full_pcm_cache_reuses_native_baseline(self):
        """Reuse an already requested full decode without re-seeking."""
        from scipy.signal import chirp
        from music_motion_native import decode_windows_audio

        rate, seconds = 44100, 180
        count = rate * seconds
        t = np.arange(rate * 6) / rate
        motif = np.column_stack((0.15 * chirp(t, 100, 6, 2200),
                                 0.2 * chirp(t, 2000, 6, 250)))
        cache = audio_decode.M4aFullPcmCache()
        cancel = Event()
        with TemporaryDirectory() as directory:
            wav = Path(directory) / "source.wav"
            source = wav.with_suffix(".m4a")
            soundfile.write(wav, np.tile(motif, (seconds // 6, 1)), rate, subtype="PCM_16")
            subprocess.run([fixture_ffmpeg(), "-v", "error", "-i", str(wav),
                            "-c:a", "aac", "-profile:a", "aac_low", "-b:a", "128k",
                            str(source)], check=True, capture_output=True, timeout=60)
            before = source.read_bytes()
            with (
                patch.dict(sys.modules, {"music_motion_native": SimpleNamespace(
                    decode_windows_audio=Mock(wraps=decode_windows_audio))}),
                patch.object(audio_decode, "_AAC_CACHE", audio_decode.OrderedDict()),
                patch.object(audio_decode, "_AAC_INFLIGHT", {}),
                patch("subprocess.Popen", side_effect=AssertionError("unexpected external decoder")),
            ):
                native = sys.modules["music_motion_native"].decode_windows_audio
                nr, nc, frames, raw = _decode_windows(
                    source, 0, None, cancel, full_pcm_cache=cache)
                self.assertEqual((nr, nc, frames, len(raw)), (rate, 2, count, count*8))
                calls = native.call_count
                self.assertIsNotNone(cache._entry)
                self.assertLessEqual(len(cache._entry[-1]), cache.max_bytes)
                for first, stop in ((count//2, count//2+100), (count-200, count-100),
                                    (count-100, count)):
                    self.assertEqual(_decode_windows(source, first/rate, (stop-first)/rate,
                                                     cancel, full_pcm_cache=cache),
                                     (rate, 2, count, raw[first*8:stop*8]))
                self.assertEqual(native.call_count, calls)
                # Real AAC: measure paired short-window requests, keeping
                # the same candidate warm. Alternate order to reduce warm-up
                # bias. Timings are diagnostic, never a flaky speed gate.
                from time import perf_counter

                startup_observations = []
                for first, stop in ((0, 100), (512, 1536)):
                    timings = {False: [], True: []}
                    for repeat in range(4):
                        for reuse in ((False, True) if repeat % 2 == 0 else (True, False)):
                            calls = native.call_count
                            report = {}
                            started = perf_counter()
                            part = _decode_windows(
                                source, first/rate, (stop-first)/rate, cancel,
                                recovery_report=report, full_pcm_cache=cache if reuse else None)[3]
                            elapsed = (perf_counter()-started)*1000
                            self.assertEqual(report["status"], "applied")
                            self.assertTrue(report["cache_hit"])
                            self.assertEqual(native.call_count-calls, 1 if reuse else 2)
                            self.assertEqual(part, raw[first*8:stop*8])
                            timings[reuse].append(elapsed)
                    startup_observations.append({
                        "first_frame": first, "stop_frame": stop,
                        "observations": [{
                            "cache": reuse, "native_calls": 1 if reuse else 2,
                            "decode_ms": timings[reuse],
                        } for reuse in (False, True)],
                    })
                print("AAC_STARTUP_PROBE_DIAGNOSTIC " + json.dumps({
                    "sample_rate": rate, "seconds": seconds, "windows": startup_observations,
                }, sort_keys=True, allow_nan=False), flush=True)
                calls = native.call_count
                cache.clear()
                _decode_windows(source, (count-100)/rate, 100/rate, cancel, full_pcm_cache=cache)
                self.assertEqual(native.call_count, calls + 1)
                # Exercise the actual AutoMix provider's full rhythm read
                # and later vocal-style stereo read through public read_pcm.
                from app.automix.analysis.basic import BasicAnalysisProvider

                provider = BasicAnalysisProvider(None)
                with provider.scoped_pcm_reuse():
                    mono = provider._decode_mono_pcm(source, cancel, sample_rate=rate)
                    self.assertEqual(mono.shape, (count,))
                    calls = native.call_count
                    stereo = provider._decode_mono_pcm(
                        source, cancel, sample_rate=rate, channels=2,
                        start=(count-100)/rate, duration=100/rate)
                    expected = np.frombuffer(raw[-800:], dtype="<f4")
                    np.testing.assert_array_equal(stereo, expected)
                    self.assertEqual(native.call_count, calls)
                    del mono
                provider._decode_mono_pcm(source, cancel, sample_rate=rate, channels=2,
                                          start=(count-100)/rate, duration=100/rate)
                self.assertEqual(native.call_count, calls + 1)
                # Exercise the real detector's head/tail scheduling and PCM
                # consumer while replacing only neural inference with silence.
                from app.automix.analysis.vocals import OnnxVocalDetector, mix_regions
                from time import perf_counter

                regions = mix_regions(float(seconds))
                self.assertEqual(regions, [(0.0, 45.0), (135.0, 45.0)])
                observations = []
                for reuse in (False, True):
                    windows = []
                    def measured_decode(path, event, **kwargs):
                        started = perf_counter()
                        calls_before = native.call_count
                        result = provider._decode_mono_pcm(path, event, **kwargs)
                        elapsed = (perf_counter() - started) * 1000
                        first = round(kwargs["start"] * rate)
                        stop = round((kwargs["start"] + kwargs["duration"]) * rate)
                        expected = np.frombuffer(raw[first*8:stop*8], dtype="<f4")
                        self.assertEqual(result.shape, expected.shape)
                        self.assertTrue(np.isfinite(result).all())
                        if reuse:
                            np.testing.assert_array_equal(result, expected)
                        windows.append({
                            "first_frame": first, "stop_frame": stop,
                            "native_calls": native.call_count - calls_before,
                            "decode_ms": elapsed,
                        })
                        return result

                    detector = OnnxVocalDetector(measured_decode, Path("unused.onnx"))
                    with (
                        provider.scoped_pcm_reuse() if reuse else nullcontext(),
                        patch.object(detector, "_separate_vocals", side_effect=np.zeros_like) as separate,
                    ):
                        signal = provider._decode_mono_pcm(source, cancel)
                        del signal
                        self.assertEqual(detector.detect(source, float(seconds), cancel), ())
                        self.assertEqual(separate.call_count, 2)
                    self.assertEqual(len(windows), 2)
                    self.assertEqual([w["native_calls"] for w in windows], [0, 0] if reuse else [1, 1])
                    observations.append({"cache": reuse, "windows": windows})
                print("AAC_VOCAL_REUSE_DIAGNOSTIC " + json.dumps({
                    "sample_rate": rate, "seconds": seconds, "observations": observations,
                }, sort_keys=True, allow_nan=False), flush=True)
                self.assertFalse(audio_decode._AAC_INFLIGHT)
            self.assertEqual(source.read_bytes(), before)

    def test_held_back_stereo_recovery_against_original_pcm(self):
        """Distinguish decoder disagreement from loss of the original signal."""
        from scipy.signal import chirp
        from app.services.m4a_priming import no_edit_copy
        from music_motion_native import decode_windows_audio

        ffmpeg = fixture_ffmpeg()
        cancel = Event()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for rate in (24000, 32000):
                for bitrate in (96, 192):
                    for fixture_kind in ("immediate", "silence-then-tone"):
                        with self.subTest(rate=rate, bitrate=bitrate, fixture=fixture_kind):
                            t = np.arange(rate * 2) / rate
                            signal = np.column_stack((
                                0.15 * chirp(t, 100, 2, 2200),
                                0.2 * chirp(t, 2000, 2, 250),
                            ))
                            if fixture_kind == "silence-then-tone":
                                signal[:1024] = 0
                            wav = root / f"{rate}-{bitrate}-{fixture_kind}.wav"
                            source = wav.with_suffix(".m4a")
                            soundfile.write(wav, signal, rate, subtype="PCM_16")
                            original, original_rate = soundfile.read(wav, dtype="float32", always_2d=True)
                            self.assertEqual(original_rate, rate)
                            subprocess.run([
                                ffmpeg, "-v", "error", "-i", str(wav), "-c:a", "aac",
                                "-profile:a", "aac_low", "-b:a", f"{bitrate}k", str(source),
                            ], check=True, capture_output=True, timeout=30)
                            reference = np.frombuffer(subprocess.check_output([
                                ffmpeg, "-v", "error", "-i", str(source), "-f", "f32le", "-",
                            ], timeout=30), dtype="<f4").reshape(-1, 2)
                            self.assertGreaterEqual(len(reference), rate * 2)
                            self.assertEqual(original.shape, (rate * 2, 2))
                            before = source.read_bytes()
                            with patch("subprocess.Popen", side_effect=AssertionError("unexpected external decoder")):
                                nr, nc, _, raw = decode_windows_audio(
                                    source.resolve(), 0.0, 3072 / rate, cancel.is_set)
                                self.assertEqual((nr, nc), (rate, 2))
                                native = np.frombuffer(raw, dtype="<f4").reshape(-1, 2)
                                with no_edit_copy(source, cancel) as (candidate, offset, length):
                                    self.assertAlmostEqual(offset * rate, 1024)
                                    self.assertEqual(round(length * rate), rate * 2)
                                    nr, nc, _, raw = decode_windows_audio(
                                        candidate.resolve(), offset, 3072 / rate, cancel.is_set)
                                    self.assertEqual((nr, nc), (rate, 2))
                                    restored = np.frombuffer(raw, dtype="<f4").reshape(-1, 2)
                                self.assertFalse(candidate.exists())
                            self.assertEqual(native.shape, (3072, 2))
                            self.assertEqual(restored.shape, native.shape)
                            self.assertTrue(all(np.isfinite(x).all() for x in
                                                (original, reference, native, restored)))
                            self.assertEqual(source.read_bytes(), before)
                            windows = []
                            for first, stop in ((0, 100), (0, 1024), (1024, 3072)):
                                a, b, c, d = (pcm[first:stop] for pcm in
                                              (original, reference, native, restored))
                                def mae(left, right):
                                    return float(np.mean(np.abs(left - right)))
                                windows.append({
                                    "first_frame": first, "stop_frame": stop,
                                    "reference_source_mae": mae(b, a),
                                    "native_source_mae": mae(c, a),
                                    "restored_source_mae": mae(d, a),
                                    "native_reference_mae": mae(c, b),
                                    "restored_reference_mae": mae(d, b),
                                    "restored_native_mae": mae(d, c),
                                })
                            # This experiment records disagreement rather than
                            # relaxing the existing production qualification.
                            self.assertNotIn((rate, 2), _AAC_RECOVERY_FORMATS)
                            # Exercise request-local qualification without a
                            # process-wide allowlist override.
                            with (
                                patch.object(audio_decode, "_AAC_CACHE", audio_decode.OrderedDict()),
                                patch.object(audio_decode, "_AAC_INFLIGHT", {}),
                                patch.object(audio_decode, "no_edit_copy",
                                             wraps=audio_decode.no_edit_copy) as copy,
                                patch("subprocess.Popen", side_effect=AssertionError("unexpected external decoder")),
                            ):
                                report = {}
                                nr, nc, frames, raw = _decode_windows(
                                    source, 0.0, None, cancel, recovery_report=report,
                                    experimental_stereo=True)
                                self.assertEqual((nr, nc, frames), (rate, 2, rate * 2))
                                full = np.frombuffer(raw, dtype="<f4").reshape(-1, 2)
                                self.assertEqual(full.shape, original.shape)
                                self.assertTrue(np.isfinite(full).all())
                                self.assertEqual(report["status"], "applied")
                                self.assertEqual(report["replaced_frames"], 1024)
                                self.assertFalse(report["cache_hit"])
                                np.testing.assert_array_equal(full[:1024], restored[:1024])
                                np.testing.assert_array_equal(full[1024:3072], native[1024:3072])
                                qualified = []
                                count = len(full)
                                for first, stop in ((0, 100), (0, 1024), (512, 1536),
                                                    (1024, 3072), (count-100, count)):
                                    part_report = {}
                                    nr, nc, frames, part_raw = _decode_windows(
                                        source, first / rate, (stop-first) / rate, cancel,
                                        recovery_report=part_report, experimental_stereo=True)
                                    self.assertEqual((nr, nc, frames), (rate, 2, count))
                                    part = np.frombuffer(part_raw, dtype="<f4").reshape(-1, 2)
                                    self.assertEqual(part.shape, (stop-first, 2))
                                    self.assertTrue(np.isfinite(part).all())
                                    expected_status = "applied" if first < 1024 else "outside-startup"
                                    self.assertEqual(part_report["status"], expected_status)
                                    if first < 1024:
                                        self.assertTrue(part_report["cache_hit"])
                                        self.assertEqual(part_report["replaced_frames"],
                                                         min(stop, 1024)-first)

                                    def channel_mae(left, right):
                                        return np.abs(np.subtract(left, right, dtype=np.float64)).mean(axis=0).tolist()

                                    row = {
                                        "first_frame": first, "stop_frame": stop,
                                        "window_full_mae": channel_mae(part, full[first:stop]),
                                        "window_reference_mae": channel_mae(part, reference[first:stop]),
                                        "window_source_mae": channel_mae(part, original[first:stop]),
                                    }
                                    self.assertLess(max(row["window_full_mae"]), 0.002)
                                    qualified.append(row)
                                # Even a warm experimental candidate cannot enable
                                # recovery for an ordinary concurrent/default caller.
                                default_report = {}
                                nr, nc, frames, default_raw = _decode_windows(
                                    source, 0, 3072/rate, cancel, recovery_report=default_report)
                                self.assertEqual((nr, nc, frames), (rate, 2, count))
                                np.testing.assert_array_equal(
                                    np.frombuffer(default_raw, dtype="<f4").reshape(-1, 2), native)
                                self.assertEqual(default_report["status"], "unsupported-format")
                                self.assertEqual(default_report["replaced_frames"], 0)
                                self.assertEqual(copy.call_count, 1)
                                self.assertFalse(audio_decode._AAC_INFLIGHT)
                            self.assertNotIn((rate, 2), audio_decode._AAC_RECOVERY_FORMATS)
                            # Run the real local verifier on one immediate-onset
                            # fixture per rate. Its extra prefix must be the
                            # default policy, not a cached restored prefix.
                            if bitrate == 192 and fixture_kind == "immediate":
                                from scripts.verify_m4a_timeline import verify
                                verification = verify(source, ffmpeg, experimental_stereo=True)
                                self.assertTrue(verification["experimental_recovery_applied"])
                                self.assertTrue(verification["experimental_baseline_tail_passed"])
                                self.assertFalse(verification["startup_recovery_enabled"])
                                for row in verification["experimental_baseline_comparison"]:
                                    first, stop = row["first_frame"], row["stop_frame"]
                                    expected = reference[first:stop]
                                    for key, left, right in (
                                        ("baseline_reference_channel_mae", native[first:stop], expected),
                                        ("experimental_reference_channel_mae", restored[first:stop], expected),
                                        ("baseline_experimental_channel_mae", native[first:stop], restored[first:stop]),
                                    ):
                                        np.testing.assert_allclose(
                                            row[key],
                                            np.abs(np.subtract(left, right, dtype=np.float64)).mean(axis=0),
                                            rtol=0, atol=1e-8)
                                self.assertFalse(verification["qualification_passed"])
                            self.assertEqual(source.read_bytes(), before)
                            print("AAC_HELD_BACK_QUALIFICATION " + json.dumps({
                                "sample_rate": rate, "bitrate_kbps": bitrate,
                                "fixture": fixture_kind, "recovery_applied": True,
                                "copy_count": 1,
                                "windows": qualified,
                            }, sort_keys=True, allow_nan=False), flush=True)
                            print("AAC_STEREO_DIAGNOSTIC " + json.dumps({
                                "sample_rate": rate, "bitrate_kbps": bitrate,
                                "fixture": fixture_kind, "windows": windows,
                            }, sort_keys=True), flush=True)

    def test_m4a_localized_verifier_format_matrix(self):
        """Qualify diagnostic math across production and held-back AAC formats."""
        from scipy.signal import chirp
        from scripts.verify_m4a_timeline import MAE_LIMIT, verify

        ffmpeg = fixture_ffmpeg()
        cancel = Event()
        formats = ((24000, 1), (32000, 1), (44100, 1), (48000, 1),
                   (44100, 2), (24000, 2), (32000, 2))
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for rate, channels in formats:
                with self.subTest(rate=rate, channels=channels):
                    count = rate * 2
                    t = np.arange(count) / rate
                    left = 0.15 * chirp(t, 100, 2, 2200)
                    signal = (left[:, None] if channels == 1 else np.column_stack((
                        left, 0.2 * chirp(t, 2000, 2, 250))))
                    wav = root / f"localized-{rate}-{channels}.wav"
                    source = wav.with_suffix(".m4a")
                    soundfile.write(wav, signal, rate, subtype="PCM_16")
                    subprocess.run([
                        ffmpeg, "-v", "error", "-i", str(wav), "-c:a", "aac",
                        "-profile:a", "aac_low", "-b:a",
                        "96k" if channels == 1 else "128k", str(source),
                    ], check=True, capture_output=True, timeout=30)
                    reference = np.frombuffer(subprocess.check_output([
                        ffmpeg, "-v", "error", "-i", str(source), "-f", "f32le", "-",
                    ], timeout=30), dtype="<f4").reshape(-1, channels)
                    self.assertGreaterEqual(len(reference), count)
                    reference = reference[:count]
                    before = source.read_bytes()
                    enabled = (rate, channels) in _AAC_RECOVERY_FORMATS
                    self.assertEqual(enabled, channels == 1 or rate == 44100)

                    def metrics(actual, expected):
                        self.assertEqual(actual.shape, expected.shape)
                        self.assertTrue(np.isfinite(actual).all())
                        self.assertTrue(np.isfinite(expected).all())
                        error = np.abs(actual.astype(np.float64) - expected.astype(np.float64))
                        blocks = [error[first:first + 1024].mean(axis=0)
                                  for first in range(0, len(error), 1024)]
                        return error.mean(axis=0), np.max(blocks, axis=0)

                    with (
                        patch.object(audio_decode, "_AAC_CACHE", audio_decode.OrderedDict()),
                        patch.object(audio_decode, "_AAC_INFLIGHT", {}),
                        patch.object(audio_decode, "no_edit_copy", wraps=audio_decode.no_edit_copy) as copy,
                    ):
                        report = verify(source, ffmpeg)
                        self.assertTrue(report["source_unchanged"])
                        self.assertEqual((report["sample_rate"], report["channels"],
                                          report["presentation_frames"]), (rate, channels, count))
                        self.assertEqual(report["startup_recovery_enabled"], enabled)
                        self.assertEqual(len(report["windows"]), 7)
                        with patch("subprocess.Popen", side_effect=AssertionError("unexpected external decoder")):
                            nr, nc, frames, raw = _decode_windows(source, 0.0, None, cancel)
                            self.assertEqual((nr, nc, frames), (rate, channels, count))
                            full = np.frombuffer(raw, dtype="<f4").reshape(-1, channels)
                            mean, peak = metrics(full, reference)
                            np.testing.assert_allclose(report["full_reference_channel_mae"], mean,
                                                       rtol=0, atol=1e-8)
                            np.testing.assert_allclose(report["full_reference_max_block_mae"], peak,
                                                       rtol=0, atol=1e-8)
                            regions = report["full_reference_regions"]
                            self.assertEqual([r["region"] for r in regions],
                                             ["first100", "startup", "interior", "tail", "last100"])
                            failed_regions = []
                            for row, (first, stop) in zip(regions, (
                                (0, 100), (0, 1024), (1024, count-1024),
                                (count-1024, count), (count-100, count),
                            )):
                                self.assertEqual((row["first_frame"], row["stop_frame"]), (first, stop))
                                region_mean, region_peak = metrics(full[first:stop], reference[first:stop])
                                np.testing.assert_allclose(row["reference_channel_mae"], region_mean,
                                                           rtol=0, atol=1e-8)
                                np.testing.assert_allclose(row["reference_max_block_mae"], region_peak,
                                                           rtol=0, atol=1e-8)
                                passed = bool(np.all(region_peak < MAE_LIMIT))
                                self.assertEqual(row["passed"], passed)
                                if not passed:
                                    failed_regions.append(row["region"])
                            self.assertEqual(report["full_reference_failed_regions"], failed_regions)
                            timeline_failures, reference_failures = [], []
                            for index, row in enumerate(report["windows"]):
                                first, stop = row["first_frame"], row["stop_frame"]
                                nr, nc, frames, raw = _decode_windows(
                                    source, first / rate, (stop-first) / rate, cancel)
                                self.assertEqual((nr, nc, frames), (rate, channels, count))
                                part = np.frombuffer(raw, dtype="<f4").reshape(-1, channels)
                                self.assertEqual(part.shape, (stop-first, channels))
                                for key, expected, failures in (
                                    ("full", full[first:stop], timeline_failures),
                                    ("reference", reference[first:stop], reference_failures),
                                ):
                                    window_mean, window_peak = metrics(part, expected)
                                    np.testing.assert_allclose(row[key + "_channel_mae"], window_mean,
                                                               rtol=0, atol=1e-8)
                                    np.testing.assert_allclose(row[key + "_max_block_mae"], window_peak,
                                                               rtol=0, atol=1e-8)
                                    if np.any(window_peak >= MAE_LIMIT):
                                        failures.append(index)
                        self.assertEqual(report["localized_timeline_failed_windows"], timeline_failures)
                        self.assertEqual(report["localized_reference_failed_windows"], reference_failures)
                        self.assertEqual(report["localized_timeline_passed"], not timeline_failures)
                        self.assertEqual(report["localized_reference_passed"],
                                         bool(np.all(peak < MAE_LIMIT)) and not reference_failures)
                        self.assertEqual(report["passed"],
                                         report["timeline_passed"] and report["reference_passed"])
                        if not enabled:
                            copy.assert_not_called()
                            self.assertEqual(report["recovery"]["status"], "unsupported-format")
                            self.assertEqual(report["recovery"]["replaced_frames"], 0)
                        self.assertFalse(audio_decode._AAC_INFLIGHT)
                    self.assertEqual(source.read_bytes(), before)
                    # Record measured evidence, not an assertion that all
                    # cross-decoder discrepancies must disappear.
                    print("AAC_LOCALIZED_MATRIX " + json.dumps({
                        "sample_rate": rate, "channels": channels,
                        "production_enabled": enabled,
                        "passed": report["passed"],
                        "localized_timeline_passed": report["localized_timeline_passed"],
                        "localized_reference_passed": report["localized_reference_passed"],
                        "full_reference_channel_mae": report["full_reference_channel_mae"],
                        "full_reference_max_block_mae": report["full_reference_max_block_mae"],
                        "timeline_failed_windows": timeline_failures,
                        "reference_failed_windows": reference_failures,
                        "windows": [
                            {key: row[key] for key in (
                                "first_frame", "stop_frame", "full_channel_mae",
                                "full_max_block_mae", "reference_channel_mae",
                                "reference_max_block_mae",
                            )}
                            for row in report["windows"]
                        ],
                    }, sort_keys=True, allow_nan=False), flush=True)

    def test_m4a_priming_additional_format_matrix(self):
        """Require verified formats in production; measure held-back formats separately."""
        from scipy.signal import chirp
        from app.services.m4a_priming import no_edit_copy
        from music_motion_native import decode_windows_audio

        ffmpeg = fixture_ffmpeg()
        cancel = Event()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for rate, channels in ((24000, 1), (24000, 2), (32000, 1),
                                   (32000, 2), (44100, 1), (48000, 1)):
                with self.subTest(rate=rate, channels=channels):
                    t = np.arange(rate * 2) / rate
                    left = 0.15 * chirp(t, 100, 2, 2200)
                    signal = (left[:, None] if channels == 1 else np.column_stack((
                        left, 0.2 * chirp(t, 2000, 2, 250))))
                    wav = root / f"{rate}-{channels}.wav"
                    source = wav.with_suffix(".m4a")
                    soundfile.write(wav, signal, rate, subtype="PCM_16")
                    subprocess.run([ffmpeg, "-v", "error", "-i", str(wav),
                                    "-c:a", "aac", "-profile:a", "aac_low",
                                    "-b:a", "96k" if channels == 1 else "128k", str(source)],
                                   check=True, capture_output=True, timeout=30)
                    reference = np.frombuffer(subprocess.check_output([
                        ffmpeg, "-v", "error", "-i", str(source), "-f", "f32le", "-",
                    ], timeout=30), dtype="<f4").reshape(-1, channels)
                    self.assertGreaterEqual(len(reference), rate * 2)
                    self.assertTrue(np.isfinite(reference).all())
                    before = source.read_bytes()
                    row = {"sample_rate": rate, "channels": channels, "status": "candidate-error"}
                    candidate = None
                    try:
                        with patch("subprocess.Popen", side_effect=AssertionError("unexpected external decoder")):
                            with no_edit_copy(source, cancel) as (candidate, offset, length):
                                row["offset_frames"] = round(offset * rate)
                                row["presentation_frames"] = round(length * rate)
                                if abs(offset * rate - 1024) > 1e-6 or row["presentation_frames"] != rate * 2:
                                    row["status"] = "edit-mismatch"
                                else:
                                    native_rate, native_channels, _, raw = decode_windows_audio(
                                        candidate.resolve(), offset, 3072 / rate, cancel.is_set)
                                    if (native_rate, native_channels) != (rate, channels):
                                        row["status"] = "format-mismatch"
                                    elif len(raw) != 3072 * channels * 4:
                                        row["status"] = "length-mismatch"
                                    else:
                                        pcm = np.frombuffer(raw, dtype="<f4").reshape(-1, channels)
                                        if not np.isfinite(pcm).all():
                                            row["status"] = "invalid-pcm"
                                        else:
                                            row["status"] = "measured"
                                            row["first_mae"] = float(np.mean(np.abs(pcm[:1024] - reference[:1024])))
                                            row["tail_mae"] = float(np.mean(np.abs(pcm[1024:] - reference[1024:3072])))
                                            row["recovered"] = max(row["first_mae"], row["tail_mae"]) < 0.002
                                            if channels == 2 and rate in (24000, 32000):
                                                row["startup_100_channel_mae"] = [
                                                    float(value) for value in np.mean(
                                                        np.abs(pcm[:100] - reference[:100]), axis=0)
                                                ]
                    except (OSError, RuntimeError, ValueError) as exc:
                        # Preserve stage and exception category, never raw paths/messages.
                        row["status"] = "candidate-error"
                        row["error_stage"] = ("native-decode" if candidate is not None
                                              else "copy")
                        row.update(native_error_fields(exc))
                    if candidate is not None:
                        self.assertFalse(candidate.exists())
                    self.assertEqual(source.read_bytes(), before)
                    if channels == 2 and rate in (24000, 32000) and row["status"] == "measured":
                        # Compare the exact same compressed packets and offset,
                        # with only the negotiated native output subtype changed.
                        result = {"status": "candidate-error"}
                        pcm16_candidate = None
                        try:
                            with patch("subprocess.Popen", side_effect=AssertionError("unexpected external decoder")):
                                with no_edit_copy(source, cancel) as (pcm16_candidate, offset, length):
                                    self.assertAlmostEqual(offset * rate, 1024)
                                    self.assertEqual(round(length * rate), rate * 2)
                                    nr, nc, _, raw = decode_windows_audio(
                                        pcm16_candidate.resolve(), offset, 3072 / rate,
                                        cancel.is_set, pcm16_only=True)
                                    result["status"] = "format-mismatch"
                                    if (nr, nc) == (rate, channels):
                                        result["status"] = "length-mismatch"
                                        if len(raw) == 3072 * channels * 4:
                                            actual = np.frombuffer(raw, dtype="<f4").reshape(-1, channels)
                                            result["status"] = "invalid-pcm"
                                            if np.isfinite(actual).all():
                                                # PCM16 conversion must preserve the quantization grid.
                                                self.assertTrue(np.all(actual * 32768 == np.round(actual * 32768)))
                                                result.update(
                                                    status="measured",
                                                    first_100_mae=float(np.mean(np.abs(actual[:100] - reference[:100]))),
                                                    first_1024_mae=float(np.mean(np.abs(actual[:1024] - reference[:1024]))),
                                                    tail_mae=float(np.mean(np.abs(actual[1024:] - reference[1024:3072]))),
                                                    default_mae=float(np.mean(np.abs(actual - pcm))),
                                                )
                        except (OSError, RuntimeError, ValueError) as exc:
                            result.update(native_error_fields(exc))
                        if pcm16_candidate is not None:
                            self.assertFalse(pcm16_candidate.exists())
                        row["pcm16_probe"] = result
                        self.assertEqual(source.read_bytes(), before)
                    if rate == 24000:
                        # Distinguish negotiation/metadata failure from sample
                        # decoding failure in the original unmodified container.
                        probes = []
                        for kind, duration in (("metadata", 0.0), ("original-window", 3072 / rate)):
                            probe = {"probe": kind, "status": "candidate-error"}
                            try:
                                with patch("subprocess.Popen", side_effect=AssertionError("unexpected external decoder")):
                                    nr, nc, nf, raw = decode_windows_audio(
                                        source.resolve(), 0.0, duration, cancel.is_set)
                                probe.update(native_rate=nr, native_channels=nc)
                                if nf is not None:
                                    probe["native_frames"] = nf
                                probe["status"] = "format-mismatch"
                                if (nr, nc) == (rate, channels):
                                    wanted = 0 if kind == "metadata" else 3072 * channels * 4
                                    if len(raw) != wanted:
                                        probe["status"] = "length-mismatch"
                                    elif not np.isfinite(np.frombuffer(raw, dtype="<f4")).all():
                                        probe["status"] = "invalid-pcm"
                                    else:
                                        probe["status"] = "measured"
                                        if kind == "original-window":
                                            samples = np.frombuffer(raw, dtype="<f4").reshape(-1, channels)
                                            probe["tail_mae"] = float(np.mean(np.abs(
                                                samples[1024:] - reference[1024:3072])))
                            except (OSError, RuntimeError, ValueError) as exc:
                                probe.update(native_error_fields(exc))
                            probes.append(probe)
                        row["native_probes"] = probes
                        self.assertEqual(source.read_bytes(), before)
                    if (rate, channels) == (32000, 2):
                        # Compare alternative containers without changing compressed
                        # packets. This is diagnostic only; never select a winner
                        # based on favorable offsets or use FFmpeg in production.
                        alternatives = []
                        for kind, suffix, args in (
                            ("no-edit-m4a", ".m4a", ["-use_editlist", "0"]),
                            ("adts", ".aac", ["-f", "adts"]),
                        ):
                            alt = root / ("32k-stereo-" + kind + suffix)
                            result = {"container": kind, "status": "candidate-error"}
                            try:
                                subprocess.run([
                                    ffmpeg, "-v", "error", "-ignore_editlist", "1",
                                    "-i", str(source), "-map", "0:a:0", "-c:a", "copy",
                                    *args, str(alt),
                                ], check=True, capture_output=True, timeout=30)
                                ref_raw = subprocess.check_output([
                                    ffmpeg, "-v", "error", "-i", str(alt), "-f", "f32le", "-",
                                ], timeout=30)
                                alt_ref = np.frombuffer(ref_raw, dtype="<f4").reshape(-1, 2)
                                with patch("subprocess.Popen", side_effect=AssertionError("unexpected external decoder")):
                                    alt_rate, alt_channels, _, alt_raw = decode_windows_audio(
                                        alt.resolve(), 1024 / rate, 3072 / rate, cancel.is_set)
                                if ((alt_rate, alt_channels) == (rate, 2)
                                        and len(alt_raw) == 3072 * 2 * 4 and len(alt_ref) >= 4096):
                                    actual = np.frombuffer(alt_raw, dtype="<f4").reshape(-1, 2)
                                    expected = reference[:3072]
                                    aligned = alt_ref[1024:4096]
                                    if all(np.isfinite(x).all() for x in (actual, expected, aligned)):
                                        result.update(
                                            status="measured",
                                            reference_mae=float(np.mean(np.abs(aligned - expected))),
                                            first_100_mae=float(np.mean(np.abs(actual[:100] - expected[:100]))),
                                            first_1024_mae=float(np.mean(np.abs(actual[:1024] - expected[:1024]))),
                                            tail_mae=float(np.mean(np.abs(actual[1024:] - expected[1024:]))),
                                        )
                            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                                pass
                            alternatives.append(result)
                        row["startup_alternatives"] = alternatives
                        self.assertEqual(source.read_bytes(), before)
                    # All six candidates now decode correctly. Measure 24 kHz
                    # through the real recovery path under the same test-local
                    # override as 32 kHz stereo until the short-window evidence
                    # justifies enabling either pair.
                    if row.get("recovered") or rate != 24000:
                        self.assertTrue(row.get("recovered"), row)
                        enabled = (rate, channels) in _AAC_RECOVERY_FORMATS
                        row["production_enabled"] = enabled
                        row["windows"] = []
                        # Exercise experimental pairs only under a test-local
                        # allowlist override. Never report them as production-ready.
                        scope = (nullcontext() if enabled else patch(
                            "app.services.audio_decode._AAC_RECOVERY_FORMATS",
                            _AAC_RECOVERY_FORMATS | {(rate, channels)}))
                        with scope, patch("subprocess.Popen", side_effect=AssertionError("unexpected external decoder")):
                            actual_rate, actual_channels, frames, raw = _decode_windows(
                                source, 0.0, None, cancel)
                            self.assertEqual((actual_rate, actual_channels, frames),
                                             (rate, channels, rate * 2))
                            full = np.frombuffer(raw, dtype="<f4").reshape(-1, channels)
                            self.assertEqual(full.shape, (rate * 2, channels))
                            self.assertTrue(np.isfinite(full).all())
                            for first, stop in ((0, 1024), (1024, 3072), (3072, rate * 2)):
                                error = float(np.mean(np.abs(full[first:stop] - reference[first:stop])))
                                self.assertLess(error, 0.002, f"full block {first}:{stop}")
                            for first, stop in ((0, 100), (512, 1536), (1024, 2048),
                                                (rate // 2 + 1, rate // 2 + 1025),
                                                (rate * 2 - 100, rate * 2)):
                                part = read_pcm(source, cancel, sample_rate=rate, channels=channels,
                                                start=first / rate, duration=(stop-first) / rate)
                                self.assertEqual(part.shape, (stop-first, channels))
                                self.assertTrue(np.isfinite(part).all())
                                row["windows"].append({
                                    "first_frame": first, "stop_frame": stop,
                                    "full_mae": float(np.mean(np.abs(part - full[first:stop]))),
                                    "reference_mae": float(np.mean(np.abs(part - reference[first:stop]))),
                                })
                        self.assertEqual(source.read_bytes(), before)
                    print("AAC_FORMAT_DIAGNOSTIC " + json.dumps(row, sort_keys=True), flush=True)
                    if rate == 24000:
                        for probe in row["native_probes"]:
                            with self.subTest(probe=probe["probe"]):
                                self.assertEqual(probe["status"], "measured", probe)
                                self.assertEqual((probe["native_rate"], probe["native_channels"]),
                                                 (rate, channels))
                                self.assertEqual(probe.get("native_frames"), rate * 2, probe)
                                if probe["probe"] == "original-window":
                                    self.assertLess(probe["tail_mae"], 0.002, probe)
                        self.assertTrue(row.get("recovered"), row)
                        self.assertEqual(len(row["windows"]), 5)
                        # Keep the candidate-only result distinct from readiness
                        # for production: the diagnostic parser derives
                        # windows_passed independently at the same 0.002 limit.
                    if row.get("production_enabled"):
                        for window in row["windows"]:
                            with self.subTest(first=window["first_frame"], stop=window["stop_frame"]):
                                self.assertLess(window["full_mae"], 0.002, window)
                                self.assertLess(window["reference_mae"], 0.002, window)


    def test_m4a_recovery_accepts_container_over_previous_copy_cap(self):
        """Real AAC in a valid >64 MiB container, with unchanged packet offsets."""
        import hashlib
        import struct
        from scipy.signal import chirp

        rate = 48_000
        cancel = Event()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            wav = root / "source.wav"
            source = wav.with_suffix(".m4a")
            t = np.arange(rate * 2) / rate
            signal = np.column_stack((
                0.15 * chirp(t, 100, 2, 2200),
                0.2 * chirp(t, 2000, 2, 250),
            ))
            soundfile.write(wav, signal, rate, subtype="PCM_16")
            subprocess.run([fixture_ffmpeg(), "-v", "error", "-i", str(wav),
                            "-c:a", "aac", "-profile:a", "aac_low", "-b:a", "128k",
                            str(source)], check=True, capture_output=True, timeout=30)
            reference = np.frombuffer(subprocess.check_output([
                fixture_ffmpeg(), "-v", "error", "-i", str(source), "-f", "f32le", "-",
            ], timeout=30), dtype="<f4").reshape(-1, 2)
            self.assertGreaterEqual(len(reference), 3072)
            with patch("subprocess.Popen", side_effect=AssertionError("unexpected external decoder")):
                normal = read_pcm(source, cancel, sample_rate=rate, channels=2,
                                  start=0.0, duration=3072 / rate)
            # Append a valid top-level free box. This tests container size,
            # not the decoding cost of a genuinely long audio stream.
            padding = 65 * 1024 * 1024
            with source.open("r+b") as stream:
                end = stream.seek(0, 2)
                stream.write(struct.pack(">I4s", padding, b"free"))
                stream.truncate(end + padding)
            self.assertGreater(source.stat().st_size, 64 * 1024 * 1024)
            with source.open("rb") as stream:
                before = hashlib.file_digest(stream, "sha256").digest()
            with (
                patch("subprocess.Popen", side_effect=AssertionError("unexpected external decoder")),
                patch.object(audio_decode, "no_edit_copy", wraps=audio_decode.no_edit_copy) as copy,
            ):
                actual = read_pcm(source, cancel, sample_rate=rate, channels=2,
                                  start=0.0, duration=3072 / rate)
                repeated = read_pcm(source, cancel, sample_rate=rate, channels=2,
                                    start=0.0, duration=100 / rate)
                self.assertEqual(copy.call_count, 1)
            np.testing.assert_array_equal(repeated, actual[:100])
            self.assertEqual(actual.shape, (3072, 2))
            self.assertTrue(np.isfinite(actual).all())
            for first, stop in ((0, 1024), (1024, 3072)):
                with self.subTest(first=first, stop=stop):
                    self.assertLess(float(np.mean(np.abs(
                        actual[first:stop] - reference[first:stop]))), 0.002)
                    self.assertLess(float(np.mean(np.abs(
                        actual[first:stop] - normal[first:stop]))), 0.002)
            # Compare identical short requests with the process-local PCM
            # cache cleared before every read versus retained between reads.
            # OS file caching is intentionally not controlled; elapsed time is
            # diagnostic only. Copy count and PCM equivalence are strict.
            from time import perf_counter

            measurements = {}
            for mode in ("cold", "warm"):
                timings = []
                with (
                    patch.object(audio_decode, "_AAC_CACHE", audio_decode.OrderedDict()),
                    patch.object(audio_decode, "_AAC_INFLIGHT", {}),
                    patch("subprocess.Popen", side_effect=AssertionError("unexpected external decoder")),
                    patch.object(audio_decode, "no_edit_copy", wraps=audio_decode.no_edit_copy) as copy,
                ):
                    for _ in range(3):
                        if mode == "cold":
                            with audio_decode._AAC_CACHE_LOCK:
                                audio_decode._AAC_CACHE.clear()
                        started = perf_counter()
                        samples = read_pcm(source, cancel, sample_rate=rate, channels=2,
                                           start=0.0, duration=100 / rate)
                        timings.append((perf_counter() - started) * 1000.0)
                        np.testing.assert_array_equal(samples, actual[:100])
                    self.assertEqual(copy.call_count, 3 if mode == "cold" else 1)
                    measurements[mode] = {"copy_count": copy.call_count, "elapsed_ms": timings}
            print("AAC_CACHE_DIAGNOSTIC " + json.dumps({
                "fixture": "large-padded-m4a", "source_bytes": source.stat().st_size,
                "sample_rate": rate, "channels": 2, "request_frames": 100,
                **measurements,
            }, sort_keys=True), flush=True)
            with source.open("rb") as stream:
                self.assertEqual(hashlib.file_digest(stream, "sha256").digest(), before)

    def test_m4a_long_stream_full_and_seek_windows(self):
        """Decode an actual five-minute AAC stream, not a padded short clip."""
        import hashlib
        from time import perf_counter
        from app.video.duration_probe import m4a_audio_edit

        rate, seconds, channels = 48_000, 300, 2
        count = rate * seconds
        cancel = Event()
        with TemporaryDirectory() as directory:
            source = Path(directory) / "long.m4a"
            ffmpeg = fixture_ffmpeg()
            # Continuous time-varying tones in both channels, with deterministic
            # amplitude/frequency modulation to expose shifted seek windows.
            subprocess.run([
                ffmpeg, "-v", "error", "-f", "lavfi", "-i",
                "aevalsrc=0.15*sin(2*PI*(440*t+0.025*t*t))|"
                "0.12*sin(2*PI*(880*t+0.035*t*t)):s=48000:d=300",
                "-c:a", "aac", "-profile:a", "aac_low", "-b:a", "192k",
                str(source),
            ], check=True, capture_output=True, timeout=90)
            offset, duration = m4a_audio_edit(source)
            self.assertAlmostEqual(offset * rate, 1024)
            self.assertEqual(round(duration * rate), count)
            with source.open("rb") as stream:
                before = hashlib.file_digest(stream, "sha256").digest()
            reference_path = source.with_suffix(".f32")
            subprocess.run([ffmpeg, "-v", "error", "-i", str(source),
                            "-f", "f32le", str(reference_path)],
                           check=True, capture_output=True, timeout=90)
            self.assertGreaterEqual(reference_path.stat().st_size, count * channels * 4)
            # Keep the reference file-backed; do not load the entire second
            # decoded stream into a Python bytes object.
            reference = np.memmap(reference_path, dtype="<f4", mode="r",
                                  shape=(count, channels))
            try:
                with (
                    patch.object(audio_decode, "_AAC_CACHE", audio_decode.OrderedDict()),
                    patch.object(audio_decode, "_AAC_INFLIGHT", {}),
                    patch("subprocess.Popen", side_effect=AssertionError("unexpected external decoder")),
                    patch.object(audio_decode, "no_edit_copy", wraps=audio_decode.no_edit_copy) as copy,
                ):
                    started = perf_counter()
                    nr, nc, frames, raw = _decode_windows(source, 0.0, None, cancel)
                    full_ms = (perf_counter() - started) * 1000
                    self.assertEqual((nr, nc, frames), (rate, channels, count))
                    self.assertEqual(len(raw), count * channels * 4)
                    full = np.frombuffer(raw, dtype="<f4").reshape(-1, channels)
                    self.assertEqual(copy.call_count, 1)
                    # Bound scratch memory while validating the whole stream.
                    total_error = 0.0
                    for first in range(0, count, 65536):
                        stop = min(count, first + 65536)
                        actual = full[first:stop]
                        expected = reference[first:stop]
                        self.assertTrue(np.isfinite(actual).all())
                        self.assertTrue(np.isfinite(expected).all())
                        total_error += float(np.sum(np.abs(actual - expected), dtype=np.float64))
                    del expected
                    full_mae = total_error / (count * channels)
                    self.assertLess(full_mae, 0.002)
                    windows = []
                    for first, stop in (
                        (0, 100), (0, 1024), (512, 1536),
                        (rate * 60 + 1, rate * 60 + 1025),
                        (rate * 150 + 17, rate * 150 + 1041),
                        (count - 4096, count - 3072), (count - 100, count),
                    ):
                        with self.subTest(first=first, stop=stop):
                            started = perf_counter()
                            part = read_pcm(source, cancel, sample_rate=rate, channels=channels,
                                            start=first / rate, duration=(stop-first) / rate)
                            elapsed_ms = (perf_counter() - started) * 1000
                            self.assertEqual(part.shape, (stop-first, channels))
                            self.assertTrue(np.isfinite(part).all())
                            row = {
                                "first_frame": first, "stop_frame": stop,
                                "full_mae": float(np.mean(np.abs(part - full[first:stop]))),
                                "reference_mae": float(np.mean(np.abs(part - reference[first:stop]))),
                                "elapsed_ms": elapsed_ms,
                            }
                            windows.append(row)
                            self.assertLess(max(row["full_mae"], row["reference_mae"]), 0.002, row)
                    # Exercise the native reader across many PCM buffers,
                    # including fractional AAC-unit boundaries and a request
                    # extending beyond the declared presentation end.
                    for first, requested_stop in (
                        (rate * 60 + 1, rate * 60 + 72_017),
                        (count - 2500, count + 500),
                    ):
                        with self.subTest(continuity=(first, requested_stop)):
                            stop = min(count, requested_stop)
                            nr, nc, frames, raw_window = _decode_windows(
                                source, first / rate, (requested_stop-first) / rate, cancel)
                            self.assertEqual((nr, nc, frames), (rate, channels, count))
                            part = np.frombuffer(raw_window, dtype="<f4").reshape(-1, channels)
                            self.assertEqual(part.shape, (stop-first, channels))
                            self.assertTrue(np.isfinite(part).all())
                            error = np.mean(np.abs(np.subtract(
                                part, full[first:stop], dtype=np.float64)), axis=0)
                            self.assertLess(float(np.max(error)), 0.002)
                    nr, nc, frames, empty = _decode_windows(
                        source, (count+100)/rate, 0.1, cancel)
                    self.assertEqual((nr, nc, frames, empty), (rate, channels, count, b""))
                    self.assertEqual(copy.call_count, 1)
                print("AAC_LONG_DIAGNOSTIC " + json.dumps({
                    "fixture": "five-minute-aac", "sample_rate": rate,
                    "channels": channels, "presentation_frames": count,
                    "source_bytes": source.stat().st_size, "full_ms": full_ms,
                    "full_mae": full_mae, "copy_count": copy.call_count,
                    "windows": windows,
                }, sort_keys=True), flush=True)
            finally:
                # Windows requires closing the mmap before the temp directory
                # can remove the backing file.
                del reference
            with source.open("rb") as stream:
                self.assertEqual(hashlib.file_digest(stream, "sha256").digest(), before)

    def test_m4a_longer_tail_seek_preserves_native_timeline(self):
        """Exercise a seek that still starts after zero with the longer preroll."""
        from scipy.signal import chirp
        from music_motion_native import decode_windows_audio

        rate = 44_100
        count = rate * 6
        t = np.arange(count) / rate
        signal = 0.15 * chirp(t, 100, 6, 2200)
        cancel = Event()
        with TemporaryDirectory() as directory:
            wav = Path(directory) / "source.wav"
            source = wav.with_suffix(".m4a")
            soundfile.write(wav, signal, rate, subtype="PCM_16")
            subprocess.run([fixture_ffmpeg(), "-v", "error", "-i", str(wav),
                            "-c:a", "aac", "-profile:a", "aac_low", "-b:a", "96k",
                            str(source)], check=True, capture_output=True, timeout=30)
            before = source.read_bytes()
            reference = np.frombuffer(subprocess.check_output([
                fixture_ffmpeg(), "-v", "error", "-i", str(source), "-f", "f32le", "-",
            ], timeout=30), dtype="<f4")
            self.assertGreaterEqual(len(reference), count)
            with patch("subprocess.Popen", side_effect=AssertionError("unexpected external decoder")):
                full_rate, full_channels, _, raw = decode_windows_audio(
                    source.resolve(), 0.0, 6.0, cancel.is_set)
                self.assertEqual((full_rate, full_channels), (rate, 1))
                full = np.frombuffer(raw, dtype="<f4")
                self.assertEqual(len(full), count)
                for first, stop in ((count - 4096, count - 3072), (count - 100, count)):
                    with self.subTest(first=first, stop=stop):
                        part_rate, part_channels, _, raw = decode_windows_audio(
                            source.resolve(), first / rate, (stop-first) / rate, cancel.is_set)
                        self.assertEqual((part_rate, part_channels), (rate, 1))
                        part = np.frombuffer(raw, dtype="<f4")
                        self.assertEqual(len(part), stop-first)
                        self.assertTrue(np.isfinite(part).all())
                        errors = (float(np.mean(np.abs(part - full[first:stop]))),
                                  float(np.mean(np.abs(part - reference[first:stop]))))
                        self.assertLess(max(errors), 0.002, (first, stop, errors))
            self.assertEqual(source.read_bytes(), before)

    def test_m4a_aac_lc_startup_waveform_against_original_pcm(self):
        from scipy.signal import chirp
        from app.video.duration_probe import m4a_audio_edit

        ffmpeg = fixture_ffmpeg()
        cancel = Event()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for rate in (44_100, 48_000):
                for kind in ("immediate", "silence-then-tone"):
                    with self.subTest(rate=rate, kind=kind):
                        seconds = np.arange(rate * 2) / rate
                        signal = np.column_stack((
                            0.15 * chirp(seconds, 100, 2, 2200),
                            0.2 * chirp(seconds, 2000, 2, 250),
                        )).astype(np.float32)
                        if kind == "silence-then-tone":
                            signal[:1024] = 0
                        wav = root / f"{rate}-{kind}.wav"
                        source = wav.with_suffix(".m4a")
                        soundfile.write(wav, signal, rate, subtype="PCM_16")
                        original, original_rate = soundfile.read(
                            wav, dtype="float32", always_2d=True,
                        )
                        self.assertEqual(original_rate, rate)
                        subprocess.run([
                            ffmpeg, "-v", "error", "-i", str(wav), "-c:a", "aac",
                            "-profile:a", "aac_low", "-b:a", "192k", str(source),
                        ], check=True, capture_output=True, timeout=30)
                        reference = np.frombuffer(subprocess.check_output([
                            ffmpeg, "-v", "error", "-i", str(source), "-f", "f32le", "-",
                        ], timeout=30), dtype="<f4").reshape(-1, 2)
                        with patch("subprocess.Popen", side_effect=AssertionError("unexpected external decoder")):
                            # Call the Windows wrapper explicitly so this test cannot
                            # silently switch to a future libsndfile AAC decoder.
                            native_rate, channels, frames, raw = _decode_windows(
                                source, 0.0, None, cancel,
                            )
                            self.assertEqual((native_rate, channels, frames), (rate, 2, len(original)))
                            native = np.frombuffer(raw, dtype="<f4").reshape(-1, 2)
                            self.assertEqual(native.shape, original.shape)
                            for first, stop in ((0, 1024), (512, 1536), (1024, 2048), (2048, 3072),
                                                (rate // 2 + 1, rate // 2 + 1025)):
                                actual = read_pcm(source, cancel, sample_rate=rate, channels=2,
                                                  start=first / rate, duration=(stop-first) / rate)
                                self.assertEqual(actual.shape, (stop-first, 2))
                                self.assertLess(float(np.mean(np.abs(actual-native[first:stop]))), 0.002)
                        # FFmpeg may retain encoder padding; keep the original
                        # presentation length and do not shift either decoder.
                        self.assertGreaterEqual(len(reference), len(original))
                        rows = startup_waveform_metrics(original, native, reference[:len(original)])
                        edit = m4a_audio_edit(source)
                        # Use only the actual simple edit offset, not an inferred
                        # cross-correlation shift. Stream-copy both alternatives.
                        self.assertEqual(round(edit[0] * rate), 1024)
                        original_bytes = source.read_bytes()
                        priming = diagnose_priming_remux(
                            ffmpeg, source, reference[:len(original)], rate,
                            round(edit[0] * rate),
                        )
                        self.assertEqual(source.read_bytes(), original_bytes)

                        # Prove the same recovery without external remuxing:
                        # hide the edit in a bounded temporary byte-for-byte
                        # copy and decode only a short presentation prefix.
                        from scripts.m4a_priming_candidate import no_edit_copy
                        from music_motion_native import decode_windows_audio
                        prefix_frames = 3072
                        with patch("subprocess.Popen", side_effect=AssertionError("unexpected external decoder")):
                            with no_edit_copy(source, cancel) as (candidate, offset, length):
                                self.assertEqual(round(offset * rate), 1024)
                                self.assertEqual(length, 2.0)
                                recovered_rate, recovered_channels, _, recovered_raw = decode_windows_audio(
                                    candidate.resolve(), offset, prefix_frames / rate, cancel.is_set,
                                )
                                self.assertEqual((recovered_rate, recovered_channels), (rate, 2))
                                recovered = np.frombuffer(recovered_raw, dtype="<f4").reshape(-1, 2)
                                self.assertEqual(recovered.shape, (prefix_frames, 2))
                            self.assertFalse(candidate.exists())
                        self.assertEqual(source.read_bytes(), original_bytes)
                        first_mae = float(np.mean(np.abs(recovered[:1024] - reference[:1024])))
                        tail_mae = float(np.mean(np.abs(recovered[1024:] - reference[1024:prefix_frames])))
                        print(f"In-process no-edit candidate {rate} {kind}: "
                              f"first_mae={first_mae:.8f} tail_mae={tail_mae:.8f}", flush=True)
                        self.assertLess(first_mae, 0.002)
                        self.assertLess(tail_mae, 0.002)
                        priming.append({
                            "container": "copy-no-edit", "status": "measured",
                            "offset_frames": 1024, "native_frames": prefix_frames,
                            "native_first_mae": first_mae, "native_tail_mae": tail_mae,
                            "recovered": True,
                        })
                        print("AAC_STARTUP_DIAGNOSTIC " + json.dumps({
                            "sample_rate": rate, "fixture": kind,
                            "edit": edit, "native_frames": len(native),
                            "reference_frames": len(reference), "blocks": rows,
                            "priming_candidates": priming,
                        }, sort_keys=True), flush=True)
                        # Production output must now meet the same threshold
                        # at frame zero as well as the steady-state tail.
                        for row in rows:
                            self.assertLess(row["native_reference_mae"], 0.002)

    def test_recovered_m4a_pcm_reaches_analysis_lyrics_and_eq_consumers(self):
        """Compare real consumer outputs with an independently decoded WAV."""
        from scipy.signal import chirp

        from app.automix.analysis.basic import BasicAnalysisProvider
        from app.models.playlist import PlaylistTrack
        from app.preview.audio_analysis_worker import AudioAnalysisWorker
        from app.renderer.python_visualizer import PythonVisualizerRenderer
        from app.services.eq_preview import EqPreviewAudio
        from app.services.lyrics_alignment_service import _extract_recognition_audio

        rate, seconds = 48_000, 2
        count = rate * seconds
        cancel = Event()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            wav, source = root / "original.wav", root / "음원.m4a"
            t = np.arange(count) / rate
            signal = np.column_stack((0.15 * chirp(t, 100, seconds, 2200),
                                      0.2 * chirp(t, 2000, seconds, 250)))
            soundfile.write(wav, signal, rate, subtype="PCM_16")
            ffmpeg = fixture_ffmpeg()
            subprocess.run([ffmpeg, "-v", "error", "-i", str(wav), "-c:a", "aac",
                            "-profile:a", "aac_low", "-b:a", "192k", str(source)],
                           check=True, capture_output=True, timeout=30)
            reference = np.frombuffer(subprocess.check_output([
                ffmpeg, "-v", "error", "-i", str(source), "-f", "f32le", "-",
            ], timeout=30), dtype="<f4").reshape(-1, 2)
            self.assertGreaterEqual(len(reference), count)
            reference = reference[:count]
            reference_wav = root / "reference.wav"
            soundfile.write(reference_wav, reference, rate, subtype="FLOAT")
            before = source.read_bytes()

            def compare(actual, expected):
                self.assertEqual(actual.shape, expected.shape)
                self.assertTrue(np.isfinite(actual).all())
                self.assertTrue(np.isfinite(expected).all())
                error = float(np.mean(np.abs(actual - expected)))
                self.assertLess(error, 0.002)
                return error

            with (
                patch.object(audio_decode, "_AAC_CACHE", audio_decode.OrderedDict()),
                patch.object(audio_decode, "_AAC_INFLIGHT", {}),
                patch.object(audio_decode, "no_edit_copy", wraps=audio_decode.no_edit_copy) as copy,
                patch("subprocess.Popen", side_effect=AssertionError("unexpected external decoder")),
            ):
                nr, nc, frames, raw = _decode_windows(source, 0.0, None, cancel)
                self.assertEqual((nr, nc, frames), (rate, 2, count))
                native = np.frombuffer(raw, dtype="<f4").reshape(-1, 2)
                self.assertEqual(native.shape, reference.shape)
                for first, stop in ((0, 1024), (1024, 3072), (3072, count)):
                    with self.subTest(block=(first, stop)):
                        compare(native[first:stop], reference[first:stop])
                # Exercise the AutoMix native-rate path and its real default
                # resampling path, including the restored presentation start.
                automix = BasicAnalysisProvider(None)
                mono = automix._decode_mono_pcm(source, cancel, sample_rate=rate)
                self.assertEqual(mono.shape, (count,))
                compare(mono[:1024], reference[:1024].mean(axis=1))
                compare(mono, reference.mean(axis=1))
                actual_mono = automix._decode_mono_pcm(source, cancel, start=0.0, duration=0.15)
                expected_mono = automix._decode_mono_pcm(reference_wav, cancel, start=0.0, duration=0.15)
                self.assertGreater(len(actual_mono), 0)
                compare(actual_mono, expected_mono)

                # Real visualizer worker, including its resampling and PCM16
                # quantization contract. Check signed waveform at frame zero.
                renderer = PythonVisualizerRenderer(None)
                def analyze(path):
                    return AudioAnalysisWorker(
                        renderer, PlaylistTrack(str(path), "Tone", duration_seconds=seconds),
                        24, fps=30, needs_waveform=True,
                    )._analyze_audio()

                actual, expected = analyze(source), analyze(reference_wav)
                self.assertEqual(actual["waveform"].shape, (60, 32))
                self.assertEqual(actual["levels"].shape, (60, 24))
                compare(actual["waveform"][:1], expected["waveform"][:1])
                compare(actual["waveform"], expected["waveform"])
                compare(actual["levels"], expected["levels"])

                # Compare extracted recognition WAV at frame zero and a later
                # position. PCM16 quantization is included in both paths.
                for start in (0.0, 0.75):
                    with self.subTest(lyrics_start=start):
                        actual_path, expected_path = root / "actual.wav", root / "expected.wav"
                        _extract_recognition_audio(source, actual_path, start, 0.15, None, cancel)
                        _extract_recognition_audio(reference_wav, expected_path, start, 0.15, None, cancel)
                        actual_pcm, ar = soundfile.read(actual_path, dtype="float32")
                        expected_pcm, er = soundfile.read(expected_path, dtype="float32")
                        self.assertEqual((ar, er, len(actual_pcm)), (16000, 16000, 2400))
                        compare(actual_pcm, expected_pcm)

                # Compare real EQ renders, reusing each dialog's unfiltered
                # PCM cache for the second filter. Preserve the intentional
                # limiter lookahead delay rather than trimming or shifting it.
                actual_eq, expected_eq = EqPreviewAudio(), EqPreviewAudio()
                for audio_filter in ("volume=-3.00dB", "equalizer=f=1000:t=o:w=2:g=3,volume=-6.00dB"):
                    with self.subTest(audio_filter=audio_filter):
                        actual_path, expected_path = root / "actual.flac", root / "expected.flac"
                        actual_eq.render(source, actual_path, audio_filter, 0.0, 0.15, cancel)
                        expected_eq.render(reference_wav, expected_path, audio_filter, 0.0, 0.15, cancel)
                        actual_pcm, ar = soundfile.read(actual_path, dtype="float32", always_2d=True)
                        expected_pcm, er = soundfile.read(expected_path, dtype="float32", always_2d=True)
                        self.assertEqual((ar, er, len(actual_pcm)), (rate, rate, 7200))
                        delay = rate // 200 - 1
                        self.assertTrue(np.all(actual_pcm[:delay] == 0))
                        compare(actual_pcm[delay:delay + 1024], expected_pcm[delay:delay + 1024])
                        compare(actual_pcm, expected_pcm)
                        if audio_filter == "volume=-3.00dB":
                            compare(actual_pcm[delay:], native[:len(actual_pcm)-delay] * 10 ** (-3 / 20))
                self.assertEqual(copy.call_count, 1)
            self.assertEqual(source.read_bytes(), before)
            # The stricter 100-frame gate exposed a real reference mismatch
            # on this immediate chirp in CI #1320. Do not declare it passing
            # or weaken the verifier. Check its exact classification instead.
            from scripts.verify_m4a_timeline import MAE_LIMIT, verify

            def independent_metrics(actual, expected):
                self.assertEqual(actual.shape, expected.shape)
                self.assertTrue(np.isfinite(actual).all())
                self.assertTrue(np.isfinite(expected).all())
                error = np.abs(actual.astype(np.float64) - expected.astype(np.float64))
                # Deliberately use explicit slices, not the verifier's
                # reduceat/chunk implementation.
                blocks = [error[first:first + 1024].mean(axis=0)
                          for first in range(0, len(error), 1024)]
                return error.mean(axis=0), np.max(blocks, axis=0)

            def check_localized(path, report, full, expected):
                mean, peak = independent_metrics(full, expected)
                np.testing.assert_allclose(report["full_reference_channel_mae"], mean,
                                           rtol=0, atol=1e-8)
                np.testing.assert_allclose(report["full_reference_max_block_mae"], peak,
                                           rtol=0, atol=1e-8)
                timeline_failures, reference_failures = [], []
                with patch("subprocess.Popen", side_effect=AssertionError("unexpected external decoder")):
                    for index, row in enumerate(report["windows"]):
                        first, stop = row["first_frame"], row["stop_frame"]
                        nr, nc, frames, raw = _decode_windows(
                            path, first / rate, (stop - first) / rate, cancel)
                        self.assertEqual((nr, nc, frames), (rate, 2, count))
                        part = np.frombuffer(raw, dtype="<f4").reshape(-1, 2)
                        for key, target, failures in (
                            ("full", full[first:stop], timeline_failures),
                            ("reference", expected[first:stop], reference_failures),
                        ):
                            window_mean, window_peak = independent_metrics(part, target)
                            np.testing.assert_allclose(row[key + "_channel_mae"], window_mean,
                                                       rtol=0, atol=1e-8)
                            np.testing.assert_allclose(row[key + "_max_block_mae"], window_peak,
                                                       rtol=0, atol=1e-8)
                            if np.any(window_peak >= MAE_LIMIT):
                                failures.append(index)
                self.assertEqual(report["localized_timeline_failed_windows"], timeline_failures)
                self.assertEqual(report["localized_reference_failed_windows"], reference_failures)
                self.assertEqual(report["localized_timeline_passed"], not timeline_failures)
                self.assertEqual(report["localized_reference_passed"],
                                 bool(np.all(peak < MAE_LIMIT)) and not reference_failures)
                # Native full/window consistency remains required; cross-decoder
                # localized parity is evidence, not yet a production gate.
                self.assertTrue(report["localized_timeline_passed"], report)
                self.assertEqual(report["passed"],
                                 report["timeline_passed"] and report["reference_passed"])

            report = verify(source, ffmpeg)
            self.assertEqual(report["presentation_frames"], count)
            self.assertEqual(len(report["windows"]), 7)
            self.assertTrue(report["source_unchanged"])
            self.assertLess(report["full_mae"], MAE_LIMIT)
            first, *remaining = report["windows"]
            self.assertEqual((first["first_frame"], first["stop_frame"]), (0, 100))
            self.assertLess(first["full_mae"], MAE_LIMIT)
            for row in remaining:
                self.assertLess(max(row["full_mae"], row["reference_mae"]), MAE_LIMIT, row)
            # If the decoder improves, this fixture can genuinely pass.
            # Otherwise the strict reference mismatch must still be reported.
            self.assertEqual(report["passed"], first["reference_mae"] < MAE_LIMIT)
            self.assertAlmostEqual(
                first["reference_mae"],
                float(np.mean(np.abs(native[:100] - reference[:100]), dtype=np.float64)),
                places=8,
            )
            check_localized(source, report, native, reference)
            print("Local verifier immediate chirp: " + json.dumps(report, sort_keys=True), flush=True)

            # Also require a genuinely passing real native/FFmpeg fixture.
            # Use a separate initial-silence fixture; never modify the failing
            # fixture or its reference to make its report pass.
            silence_wav = root / "silence.wav"
            silence_source = root / "silence.m4a"
            silent_signal = signal.copy()
            silent_signal[:1024] = 0
            soundfile.write(silence_wav, silent_signal, rate, subtype="PCM_16")
            subprocess.run([ffmpeg, "-v", "error", "-i", str(silence_wav), "-c:a", "aac",
                            "-profile:a", "aac_low", "-b:a", "192k", str(silence_source)],
                           check=True, capture_output=True, timeout=30)
            passing = verify(silence_source, ffmpeg)
            self.assertTrue(passing["passed"], passing)
            self.assertEqual(passing["presentation_frames"], count)
            self.assertEqual(len(passing["windows"]), 7)
            self.assertTrue(passing["source_unchanged"])
            self.assertEqual(passing["recovery"]["status"], "applied")
            self.assertEqual(passing["recovery"]["replaced_frames"], 1024)
            self.assertEqual(passing["windows"][0]["recovery"]["status"], "applied")
            self.assertEqual(passing["windows"][0]["recovery"]["replaced_frames"], 100)
            self.assertTrue(passing["windows"][0]["recovery"]["cache_hit"])
            self.assertEqual(passing["windows"][3]["recovery"]["status"], "outside-startup")
            silence_reference = np.frombuffer(subprocess.check_output([
                ffmpeg, "-v", "error", "-i", str(silence_source), "-f", "f32le", "-",
            ], timeout=30), dtype="<f4").reshape(-1, 2)[:count]
            with patch("subprocess.Popen", side_effect=AssertionError("unexpected external decoder")):
                nr, nc, frames, raw = _decode_windows(silence_source, 0.0, None, cancel)
            self.assertEqual((nr, nc, frames), (rate, 2, count))
            silence_native = np.frombuffer(raw, dtype="<f4").reshape(-1, 2)
            check_localized(silence_source, passing, silence_native, silence_reference)
            print("Local verifier initial silence: " + json.dumps(passing, sort_keys=True), flush=True)

    def test_aac_and_m4a_keep_the_timeline_through_local_analysis_and_eq(self):
        from scipy.signal import chirp

        from app.automix.analysis.basic import BasicAnalysisProvider
        from app.models.playlist import PlaylistTrack
        from app.preview.audio_analysis_worker import AudioAnalysisWorker
        from app.renderer.python_visualizer import PythonVisualizerRenderer
        from app.services.eq_preview import EqPreviewAudio
        from app.services.lyrics_alignment_service import _extract_recognition_audio

        rate = 44_100
        cancel = Event()
        time = np.arange(rate * 3) / rate
        signal = np.column_stack((0.15 * chirp(time, 100, 3, 2500), 0.2 * chirp(time, 2200, 3, 250)))
        ffmpeg = fixture_ffmpeg()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            wav = root / "source.wav"
            soundfile.write(wav, signal, rate)
            for extension in ("aac", "m4a"):
                with self.subTest(extension=extension):
                    source = root / f"음원.{extension}"
                    subprocess.run([ffmpeg, "-v", "error", "-i", str(wav), "-c:a", "aac",
                                    "-profile:a", "aac_low", str(source)],
                                   check=True, capture_output=True)
                    reference = subprocess.check_output(
                        [ffmpeg, "-v", "error", "-i", str(source), "-f", "f32le", "-"],
                    )
                    expected = np.frombuffer(reference, dtype="<f4").reshape(-1, 2)
                    with patch("subprocess.Popen", side_effect=AssertionError("unexpected external decoder")):
                        full = read_pcm(source, cancel, sample_rate=rate, channels=2)
                        window = read_pcm(source, cancel, sample_rate=rate, channels=2, start=1.2, duration=0.8)
                        track = PlaylistTrack(str(source), "Tone", duration_seconds=3.0)
                        analysis = AudioAnalysisWorker(PythonVisualizerRenderer(None), track, 24)._analyze_audio()
                        mono = BasicAnalysisProvider(None)._decode_mono_pcm(source, cancel)
                        lyrics = root / "recognition.wav"
                        _extract_recognition_audio(source, lyrics, 1.2, 0.8, None, cancel)
                        eq = root / "eq.flac"
                        EqPreviewAudio().render(source, eq, "volume=-3.00dB", 0, None, cancel)

                    start = round(1.2 * rate)
                    frames = len(signal) if extension == "m4a" else len(expected)
                    def common_mae(left, right):
                        count = min(len(left), len(right))
                        return float(np.mean(np.abs(left[:count] - right[:count]))) if count else float("inf")
                    full_error = common_mae(full, expected[:frames])
                    window_error = common_mae(window, expected[start:start + len(window)])
                    native_window_error = common_mae(window, full[start:start + len(window)])
                    if (len(full) != frames or window.shape != (35_280, 2)
                            or max(full_error, window_error, native_window_error) >= 0.002):
                        from scipy.signal import correlate
                        from app.video.duration_probe import m4a_audio_edit
                        # Search a bounded neighborhood for displacement relative
                        # to the reference and the local decoder's full output.
                        def best_alignment(reference, position, observed):
                            lo = max(0, position - rate // 4)
                            hi = min(len(reference), position + len(observed) + rate // 4)
                            if not len(observed) or hi - lo < len(observed):
                                return None
                            scores = correlate(reference[lo:hi, 0], observed[:, 0],
                                               mode="valid", method="fft")
                            index = lo + int(np.argmax(scores))
                            aligned = reference[index:index + len(observed)]
                            return index - position, float(np.mean(np.abs(aligned - observed)))
                        edit = m4a_audio_edit(source) if extension == "m4a" else None
                        print(f"PCM alignment {extension}: edit={edit}, "
                              f"frames={len(full)}/{frames}, reference_frames={len(expected)}, "
                              f"window_frames={len(window)}, "
                              f"full_mae={full_error:.6f}, window_mae={window_error:.6f}, "
                              f"window_vs_full_mae={native_window_error:.6f}, "
                              f"reference_shift={best_alignment(expected, start, window)}, "
                              f"native_shift={best_alignment(full, start, window)}", flush=True)
                    self.assertEqual(window.shape, (35_280, 2))
                    self.assertEqual(len(full), frames)
                    self.assertLess(full_error, 0.002)
                    self.assertLess(window_error, 0.002)
                    self.assertLess(native_window_error, 0.002)
                    if extension == "m4a":
                        for seek_start, seconds in ((0.0, 0.15), (0.25, 0.1),
                                                    (0.75, 0.2), (2.9, 0.2)):
                            with self.subTest(seek=seek_start, duration=seconds), \
                                    patch("subprocess.Popen", side_effect=AssertionError("unexpected external decoder")):
                                part = read_pcm(source, cancel, sample_rate=rate, channels=2,
                                                start=seek_start, duration=seconds)
                                first = round(seek_start * rate)
                                stop = min(frames, round((seek_start + seconds) * rate))
                                self.assertEqual(part.shape, (stop - first, 2))
                                self.assertLess(common_mae(part, full[first:stop]), 0.002)
                                # Window ownership is a presentation-time contract, independent
                                # of the reference decoder's AAC startup overlap. The same-native
                                # comparison above includes every frame, including frame zero.
                                # Keep full-track cross-decoder MAE unchanged and check the
                                # steady-state waveform at its original indices, with no shifting.
                                # AAC-LC uses 1024-sample access units: bound the startup diagnostic
                                # to two units, never exclude later waveform mismatches.
                                reference_part = expected[first:stop]
                                if first == 0:
                                    startup = 2 * 1024
                                    self.assertGreater(len(part), startup)
                                    block_errors = [
                                        common_mae(part[lo:hi], reference_part[lo:hi])
                                        for lo, hi in ((0, 1024), (1024, startup),
                                                       (startup, len(part)))
                                    ]
                                    print(f"M4A startup reference MAE by block: {block_errors}; "
                                          f"whole window={common_mae(part, reference_part):.6f}; "
                                          f"native window={common_mae(part, full[first:stop]):.6f}",
                                          flush=True)
                                    self.assertLess(block_errors[2], 0.002,
                                                    "Decoder difference extends beyond two AAC access units")
                                else:
                                    self.assertLess(common_mae(part, reference_part), 0.002)
                    self.assertGreater(analysis["levels"].max(), 0.0)
                    self.assertGreater(len(mono), 65_000)
                    self.assertEqual(soundfile.info(lyrics).frames, 12_800)
                    self.assertEqual(soundfile.info(eq).frames, frames)
