"""Acceptance verifier tests without requiring real user audio."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np

from scripts import verify_m4a_timeline as verifier


class M4ATimelineVerifierTests(unittest.TestCase):
    def test_exact_windows_and_invalid_pcm(self):
        bounds = verifier.window_bounds(3072)
        self.assertEqual(bounds[0], (0, 100))
        self.assertEqual(bounds[-1], (2972, 3072))
        self.assertTrue(all(0 <= first < stop <= 3072 for first, stop in bounds))
        with self.assertRaises(ValueError):
            verifier.window_bounds(3071)
        with self.assertRaises(ValueError):
            verifier._pcm(b"bad", 1, 2)
        with self.assertRaises(ValueError):
            verifier._mae(np.array([np.nan]), np.array([0.0]))

    def test_verifier_reports_failed_startup_without_private_data(self):
        rate, channels, count = 48000, 2, 96000
        reference = np.full((count, channels), 0.125, dtype="<f4")
        native = reference.copy()
        native[:1024] = 0.0
        with TemporaryDirectory() as folder:
            source = Path(folder) / "private-song.m4a"
            source.write_bytes(b"synthetic source")

            def decode(_path, start, duration, _cancel, *, recovery_report=None):
                if duration == 0:
                    return rate, channels, count, b""
                first = round(start * rate)
                stop = min(count, round((start + duration) * rate))
                if recovery_report is not None:
                    recovery_report.update(status="applied" if first < 1024 else "outside-startup",
                                           replaced_frames=max(0, min(stop, 1024) - first), cache_hit=False)
                return rate, channels, count, native[first:stop].tobytes()

            def make_reference(command, **kwargs):
                Path(command[-1]).write_bytes(reference.tobytes())

            with (
                patch.object(verifier.sys, "platform", "win32"),
                patch.object(verifier, "m4a_audio_edit", return_value=(1024 / rate, 2.0)),
                patch.object(verifier, "_decode_windows", side_effect=decode),
                patch.object(verifier.subprocess, "run", side_effect=make_reference),
            ):
                report = verifier.verify(source, "ffmpeg")
                self.assertFalse(report["passed"])
                self.assertEqual(report["status"], "startup-reference-mismatch")
                self.assertTrue(report["timeline_passed"])
                self.assertFalse(report["reference_passed"])
                self.assertFalse(report["strict_localized_passed"])
                self.assertIn("passed", report["strict_localized_failed_checks"])
                self.assertEqual(report["timeline_failed_windows"], [])
                self.assertEqual(report["reference_failed_windows"], [0, 1, 2])
                self.assertTrue(report["source_unchanged"])
                self.assertEqual(report["windows"][0]["reference_mae"], 0.125)
                self.assertEqual(report["windows"][0]["full_mae"], 0)
                self.assertEqual(report["recovery"], {"status": "applied", "replaced_frames": 1024, "cache_hit": False})
                self.assertEqual(report["windows"][0]["recovery"]["replaced_frames"], 100)
                self.assertEqual(report["windows"][3]["recovery"]["status"], "outside-startup")
                self.assertNotIn("private-song", json.dumps(report))
                native[:] = reference
                good = verifier.verify(source, "ffmpeg")
                self.assertTrue(good["passed"])
                self.assertEqual(good["status"], "passed")
                self.assertTrue(good["timeline_passed"])
                self.assertTrue(good["reference_passed"])
                self.assertTrue(good["strict_localized_passed"])
                self.assertEqual(good["strict_localized_failed_checks"], [])

    def test_source_change_aborts_comparison_without_partial_metrics(self):
        rate, channels, count = 48000, 2, 3072
        pcm = np.full((count, channels), 0.125, dtype="<f4")
        for phase in ("edit", "metadata-error", "reference", "full", "window",
                      "window-recovery", "deleted", "digest"):
            with self.subTest(phase=phase), TemporaryDirectory() as folder:
                source = Path(folder) / "private-song.m4a"
                source.write_bytes(b"original")
                calls = []

                def change():
                    source.write_bytes(b"changed source generation")

                def edit(_):
                    if phase == "edit":
                        change()
                    return 1024 / rate, count / rate

                def decode(_path, start, duration, _cancel, *, recovery_report=None):
                    calls.append((start, duration))
                    if duration == 0:
                        if phase == "metadata-error":
                            change()
                            raise RuntimeError("private decoder error")
                        return rate, channels, count, b""
                    if len(calls) == 2 and phase == "full":
                        change()
                    if len(calls) == 3:
                        if phase == "window":
                            change()
                        elif phase == "deleted":
                            source.unlink()
                            raise OSError("private source path")
                        elif phase == "window-recovery":
                            recovery_report.update(status="source-changed")
                    first = round(start * rate)
                    stop = min(count, round((start + duration) * rate))
                    return rate, channels, count, pcm[first:stop].tobytes()

                def make_reference(command, **kwargs):
                    Path(command[-1]).write_bytes(pcm.tobytes())
                    if phase == "reference":
                        change()

                original_digest = verifier._digest
                digests = []

                def digest(path):
                    value = original_digest(path)
                    digests.append(value)
                    if phase == "digest" and len(digests) == 2:
                        return b"different digest"
                    return value

                with (
                    patch.object(verifier.sys, "platform", "win32"),
                    patch.object(verifier, "m4a_audio_edit", side_effect=edit),
                    patch.object(verifier, "_decode_windows", side_effect=decode),
                    patch.object(verifier.subprocess, "run", side_effect=make_reference),
                    patch.object(verifier, "_digest", side_effect=digest),
                ):
                    report = verifier.verify(source, "ffmpeg")
                self.assertEqual(report, {"schema": 1, "status": "source-changed",
                                          "source_unchanged": False, "passed": False})
                expected_calls = {"edit": 0, "metadata-error": 1, "reference": 1,
                                  "full": 2, "window": 3, "window-recovery": 3,
                                  "deleted": 3, "digest": 9}
                self.assertEqual(len(calls), expected_calls[phase])
                self.assertNotIn("private", json.dumps(report))

    def test_unchanged_source_decoder_error_remains_an_error(self):
        with TemporaryDirectory() as folder:
            source = Path(folder) / "private-song.m4a"
            source.write_bytes(b"original")
            with (
                patch.object(verifier.sys, "platform", "win32"),
                patch.object(verifier, "m4a_audio_edit", return_value=(1024 / 48000, 2.0)),
                patch.object(verifier, "_decode_windows", side_effect=RuntimeError("private error")),
            ):
                with self.assertRaises(RuntimeError):
                    verifier.verify(source, "ffmpeg")
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(verifier.main([str(source)]), 2)
                self.assertEqual(json.loads(output.getvalue()),
                                 {"schema": 1, "status": "error", "error_type": "RuntimeError"})

    def test_localized_channel_metrics_detect_errors_hidden_by_aggregate_mae(self):
        rate, channels, count = 48000, 2, 65536 + 1024 + 100
        reference = np.zeros((count, channels), dtype="<f4")
        for phase in ("unsampled-block", "partial-final-block", "window-only"):
            with self.subTest(phase=phase), TemporaryDirectory() as folder:
                source = Path(folder) / "private-song.m4a"
                source.write_bytes(b"source")
                native = reference.copy()
                if phase == "unsampled-block":
                    native[4096:5120, 1] = 0.003
                elif phase == "partial-final-block":
                    native[-100:, 1] = 0.003

                def decode(_path, start, duration, _cancel, *, recovery_report=None):
                    if duration == 0:
                        return rate, channels, count, b""
                    first = round(start * rate)
                    stop = min(count, round((start + duration) * rate))
                    part = native[first:stop].copy()
                    if phase == "window-only" and first == 0 and stop == 100:
                        part[:, 1] = 0.003
                    return rate, channels, count, part.tobytes()

                def make_reference(command, **kwargs):
                    Path(command[-1]).write_bytes(reference.tobytes())

                with (
                    patch.object(verifier.sys, "platform", "win32"),
                    patch.object(verifier, "m4a_audio_edit", return_value=(1024 / rate, count / rate)),
                    patch.object(verifier, "_decode_windows", side_effect=decode),
                    patch.object(verifier.subprocess, "run", side_effect=make_reference),
                ):
                    report = verifier.verify(source, "ffmpeg")

                # The existing aggregate pass gate deliberately stays stable.
                self.assertTrue(report["passed"])
                self.assertFalse(report["strict_localized_passed"])
                self.assertIn("localized_reference_passed", report["strict_localized_failed_checks"])
                self.assertEqual("localized_timeline_passed" in report["strict_localized_failed_checks"],
                                 phase == "window-only")
                self.assertFalse(report["localized_reference_passed"])
                self.assertEqual(report["full_reference_failed_regions"],
                                 {"unsampled-block": ["interior"],
                                  "partial-final-block": ["last100"],
                                  "window-only": []}[phase])
                self.assertEqual(report["full_reference_channel_mae"][0], 0.0)
                self.assertEqual(report["full_reference_max_block_mae"][0], 0.0)
                if phase == "window-only":
                    self.assertEqual(report["full_reference_max_block_mae"][1], 0.0)
                    self.assertFalse(report["localized_timeline_passed"])
                    self.assertEqual(report["localized_timeline_failed_windows"], [0])
                    self.assertEqual(report["localized_reference_failed_windows"], [0])
                    row = report["windows"][0]
                    self.assertAlmostEqual(row["full_channel_mae"][1], 0.003)
                    self.assertAlmostEqual(row["reference_max_block_mae"][1], 0.003)
                else:
                    self.assertTrue(report["localized_timeline_passed"])
                    self.assertAlmostEqual(report["full_reference_max_block_mae"][1], 0.003)
                    affected = 1024 if phase == "unsampled-block" else 100
                    self.assertAlmostEqual(report["full_reference_channel_mae"][1],
                                           0.003 * affected / count, places=10)
                    self.assertEqual(report["localized_reference_failed_windows"],
                                     [] if phase == "unsampled-block" else [6])
                json.dumps(report, allow_nan=False)

    def test_reference_regions_match_independent_slices_across_chunk_boundary(self):
        for count in (3072, 65536 + 50, 131072 + 512, 65536 + 1024 + 100):
            for channels in (1, 2):
                with self.subTest(count=count, channels=channels):
                    error = np.zeros((count, channels), dtype=np.float64)
                    error[:100, 0] = 0.004
                    error[1024:2048, -1] = 0.003
                    error[-100:, -1] = 0.006
                    regions = verifier._ReferenceRegions(count, channels)
                    for first in range(0, count, 65536):
                        regions.update(first, error[first:first+65536])
                    rows = regions.report()
                    self.assertEqual([row["region"] for row in rows],
                                     ["first100", "startup", "interior", "tail", "last100"])
                    for row, (first, stop) in zip(rows, (
                        (0, 100), (0, 1024), (1024, count-1024),
                        (count-1024, count), (count-100, count),
                    )):
                        self.assertEqual((row["first_frame"], row["stop_frame"]), (first, stop))
                        part = error[first:stop]
                        means = np.mean(part, axis=0)
                        maximum = np.max([np.mean(part[i:i+1024], axis=0)
                                          for i in range(0, len(part), 1024)], axis=0)
                        np.testing.assert_allclose(row["reference_channel_mae"], means, atol=1e-15)
                        np.testing.assert_allclose(row["reference_max_block_mae"], maximum, atol=1e-15)
                        self.assertEqual(row["passed"], bool(np.all(maximum < verifier.MAE_LIMIT)))

    def test_reference_regions_report_independent_localized_failures(self):
        count = 65536 + 50
        error = np.zeros((count, 2), dtype=np.float64)
        error[:100, 0] = 0.004
        error[-100:, 1] = 0.003
        regions = verifier._ReferenceRegions(count, 2)
        for first in range(0, count, 65536):
            regions.update(first, error[first:first+65536])
        rows = regions.report()
        self.assertEqual([r["region"] for r in rows if not r["passed"]], ["first100", "last100"])
        self.assertAlmostEqual(rows[-1]["reference_channel_mae"][1], 0.003)
        self.assertAlmostEqual(rows[-2]["reference_channel_mae"][1], 0.003 * 100 / 1024)

    def test_channel_metrics_mono_and_partial_block(self):
        reference = np.zeros((1025, 1), dtype="<f4")
        actual = reference.copy()
        actual[-1, 0] = 0.25
        aggregate, channel, block = verifier._channel_metrics(actual, reference)
        self.assertAlmostEqual(aggregate, 0.25 / 1025)
        np.testing.assert_allclose(channel, [0.25 / 1025])
        np.testing.assert_array_equal(block, [0.25])

    def test_classification_preserves_strict_pass_gate(self):
        windows = [
            {"first_frame": first, "stop_frame": stop,
             "full_mae": 0.0, "reference_mae": 0.0}
            for first, stop in verifier.window_bounds(96000)
        ]
        limit = verifier.MAE_LIMIT

        def check(full_mae, unchanged, status, timeline, reference):
            result = verifier._classify(full_mae, windows, unchanged)
            self.assertEqual(result["status"], status)
            self.assertEqual(result["timeline_passed"], timeline)
            self.assertEqual(result["reference_passed"], reference)
            self.assertEqual(result["passed"], unchanged and timeline and reference)
            return result

        check(0.0, True, "passed", True, True)
        windows[0]["reference_mae"] = limit
        result = check(0.0, True, "startup-reference-mismatch", True, False)
        self.assertEqual(result["reference_failed_windows"], [0])
        windows[3]["reference_mae"] = limit
        check(0.0, True, "reference-mismatch", True, False)
        windows[0]["reference_mae"] = windows[3]["reference_mae"] = 0.0
        check(limit, True, "reference-mismatch", True, False)
        windows[4]["full_mae"] = limit
        result = check(0.0, True, "native-window-mismatch", False, True)
        self.assertEqual(result["timeline_failed_windows"], [4])
        check(0.0, False, "source-changed", False, True)
        windows[4]["full_mae"] = 0.0
        check(0.0, False, "source-changed", True, True)

    def test_finite_extreme_pcm_difference_does_not_overflow_float32(self):
        maximum = np.finfo(np.float32).max
        error = verifier._mae(
            np.array([maximum], dtype=np.float32),
            np.array([-maximum], dtype=np.float32),
        )
        self.assertTrue(np.isfinite(error))
        self.assertEqual(error, 2 * float(maximum))

    def test_experimental_stereo_requires_applied_recovery_and_localized_parity(self):
        rate, channels, count = 24000, 2, 48000
        reference = np.zeros((count, channels), dtype="<f4")
        for phase in ("good", "declined", "partial-declined", "hidden-error", "source-changed",
                      "baseline-tail-error", "baseline-source-changed", "baseline-policy-error"):
            with self.subTest(phase=phase), TemporaryDirectory() as folder:
                source = Path(folder) / "private-song.m4a"
                source.write_bytes(b"source")
                native = reference.copy()
                if phase == "hidden-error":
                    native[4096:5120, 1] = 0.003
                calls = []

                def decode(_path, start, duration, _cancel, *, recovery_report=None,
                           experimental_stereo=False):
                    calls.append(experimental_stereo)
                    if duration == 0:
                        return rate, channels, count, b""
                    first = round(start * rate)
                    stop = min(count, round((start + duration) * rate))
                    if not experimental_stereo:
                        self.assertEqual((first, stop), (0, 3072))
                        baseline = native[:3072].copy()
                        baseline[:1024, 0] = 0.1
                        if phase == "baseline-tail-error":
                            baseline[2048:3072, 1] = 0.003
                        if phase == "baseline-source-changed":
                            source.write_bytes(b"changed source")
                        recovery_report.update(
                            status="applied" if phase == "baseline-policy-error" else "unsupported-format",
                            replaced_frames=1024 if phase == "baseline-policy-error" else 0,
                            cache_hit=False)
                        return rate, channels, count, baseline.tobytes()
                    replaced = max(0, min(stop, 1024)-first)
                    status = "applied" if replaced else "outside-startup"
                    if phase == "declined" or (phase == "partial-declined" and stop == 100):
                        status, replaced = "tail-mismatch", 0
                    if phase == "source-changed" and stop == 100:
                        source.write_bytes(b"changed source")
                    recovery_report.update(status=status, replaced_frames=replaced, cache_hit=False)
                    return rate, channels, count, native[first:stop].tobytes()

                def make_reference(command, **kwargs):
                    Path(command[-1]).write_bytes(reference.tobytes())

                with (
                    patch.object(verifier.sys, "platform", "win32"),
                    patch.object(verifier, "m4a_audio_edit", return_value=(1024 / rate, count / rate)),
                    patch.object(verifier, "_decode_windows", side_effect=decode),
                    patch.object(verifier.subprocess, "run", side_effect=make_reference),
                ):
                    if phase == "baseline-policy-error":
                        with self.assertRaisesRegex(ValueError, "baseline recovery policy"):
                            verifier.verify(source, "ffmpeg", experimental_stereo=True)
                        continue
                    report = verifier.verify(source, "ffmpeg", experimental_stereo=True)
                self.assertEqual(calls[:3], [False, True, False])
                self.assertTrue(all(calls[3:]))
                if phase in ("source-changed", "baseline-source-changed"):
                    self.assertEqual(report, {"schema": 1, "status": "source-changed",
                                              "source_unchanged": False, "passed": False})
                    continue
                self.assertEqual(len(calls), 10)
                self.assertTrue(report["passed"])
                self.assertFalse(report["startup_recovery_enabled"])
                self.assertEqual(report["recovery_policy"], "experimental-stereo")
                self.assertEqual(report["experimental_recovery_applied"],
                                 phase not in ("declined", "partial-declined"))
                self.assertEqual(report["qualification_passed"], phase == "good")
                self.assertEqual(report["experimental_baseline_tail_passed"], phase != "baseline-tail-error")
                comparison = report["experimental_baseline_comparison"]
                self.assertEqual([(w["first_frame"], w["stop_frame"]) for w in comparison],
                                 [(0, 100), (0, 1024), (1024, 2048), (2048, 3072)])
                np.testing.assert_allclose(comparison[0]["baseline_reference_channel_mae"], [0.1, 0])
                self.assertEqual(comparison[0]["experimental_reference_channel_mae"], [0, 0])
                np.testing.assert_allclose(comparison[0]["baseline_experimental_channel_mae"], [0.1, 0])
                np.testing.assert_allclose(comparison[-1]["baseline_experimental_channel_mae"],
                                           [0, 0.003 if phase == "baseline-tail-error" else 0])
                self.assertNotIn("private-song", json.dumps(report, allow_nan=False))
                self.assertEqual(source.read_bytes(), b"source")

    def test_experimental_stereo_rejects_other_formats_before_reference(self):
        with TemporaryDirectory() as folder:
            source = Path(folder) / "source.m4a"
            source.touch()
            source.write_bytes(b"source")
            for rate, channels in ((48000, 2), (24000, 1), (44100, 2)):
                with self.subTest(rate=rate, channels=channels), (
                    patch.object(verifier.sys, "platform", "win32")
                ), patch.object(verifier, "m4a_audio_edit", return_value=(1024 / rate, 2.0)), (
                    patch.object(verifier, "_decode_windows", return_value=(rate, channels, rate*2, b""))
                ), patch.object(verifier.subprocess, "run") as run:
                    with self.assertRaisesRegex(ValueError, "24/32 kHz stereo"):
                        verifier.verify(source, "ffmpeg", experimental_stereo=True)
                    run.assert_not_called()

    def test_strict_localized_cli_rejects_incomplete_or_localized_failure(self):
        for report, expected in (
            ({"passed": True, "strict_localized_passed": True}, 0),
            ({"passed": True, "strict_localized_passed": False}, 1),
            ({"passed": True}, 1),
            ({"passed": False, "status": "source-changed"}, 1),
        ):
            with self.subTest(report=report), patch.object(verifier, "verify", return_value=report) as verify:
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(verifier.main(["private.m4a", "--strict-localized"]), expected)
                self.assertEqual(json.loads(output.getvalue()), report)
                verify.assert_called_once_with(Path("private.m4a"), "ffmpeg")

    def test_combined_strict_and_experimental_flags_do_not_bypass_qualification(self):
        report = {"passed": True, "strict_localized_passed": True, "qualification_passed": False}
        with patch.object(verifier, "verify", return_value=report) as verify:
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(verifier.main(["private.m4a", "--strict-localized", "--experimental-stereo"]), 1)
            self.assertEqual(json.loads(output.getvalue()), report)
            verify.assert_called_once_with(Path("private.m4a"), "ffmpeg", experimental_stereo=True)

    def test_experimental_cli_uses_strict_qualification_not_aggregate_pass(self):
        for report, expected in (
            ({"passed": True, "qualification_passed": True}, 0),
            ({"passed": True, "qualification_passed": False}, 1),
            ({"passed": False, "status": "source-changed"}, 1),
        ):
            with patch.object(verifier, "verify", return_value=report) as verify:
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(verifier.main(["private.m4a", "--experimental-stereo"]), expected)
                self.assertEqual(json.loads(output.getvalue()), report)
                verify.assert_called_once_with(Path("private.m4a"), "ffmpeg", experimental_stereo=True)

    def test_cli_status_and_redacted_errors(self):
        with patch.object(verifier, "verify", side_effect=ValueError("private filename")):
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(verifier.main(["private.m4a"]), 2)
            self.assertEqual(json.loads(output.getvalue()),
                             {"schema": 1, "status": "error", "error_type": "ValueError"})
        for passed, expected in ((True, 0), (False, 1)):
            with patch.object(verifier, "verify", return_value={"passed": passed}):
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(verifier.main(["private.m4a"]), expected)
                self.assertEqual(json.loads(output.getvalue()), {"passed": passed})
