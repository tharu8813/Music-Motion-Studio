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
