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

            def decode(_path, start, duration, _cancel):
                if duration == 0:
                    return rate, channels, count, b""
                first = round(start * rate)
                stop = min(count, round((start + duration) * rate))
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
                self.assertTrue(report["source_unchanged"])
                self.assertEqual(report["windows"][0]["reference_mae"], 0.125)
                self.assertEqual(report["windows"][0]["full_mae"], 0)
                self.assertNotIn("private-song", json.dumps(report))
                native[:] = reference
                self.assertTrue(verifier.verify(source, "ffmpeg")["passed"])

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
