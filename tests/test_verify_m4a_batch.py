"""Batch collector tests without Windows native audio or private files."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from scripts import verify_m4a_batch as batch


def result(code=0, **changes):
    report = {
        "schema": 1, "status": "passed", "source_unchanged": True,
        "sample_rate": 48000, "channels": 2, "presentation_frames": 96000,
        "passed": True, "localized_timeline_passed": True,
        "localized_reference_passed": True, "strict_localized_passed": True,
        "strict_localized_failed_checks": [], "full_reference_failed_regions": [],
        "full_mae": 0.00001, "full_reference_max_block_mae": [0.00001, 0.00002],
        "localized_timeline_failed_windows": [], "localized_reference_failed_windows": [],
        "unexpected": "C:/private/secret.m4a",
    }
    report.update(changes)
    return subprocess.CompletedProcess([], code, json.dumps(report), "private stderr")


class BatchVerifierTests(unittest.TestCase):
    def test_mixed_batch_keeps_order_and_continues_after_errors(self):
        paths = [Path(f"private-{i}.m4a") for i in range(7)]
        with patch.object(batch.subprocess, "run", side_effect=[
            result(),
            result(1, localized_reference_passed=False, strict_localized_passed=False,
                   strict_localized_failed_checks=["localized_reference_passed"],
                   localized_reference_failed_windows=[6]),
            subprocess.TimeoutExpired("private timeout", 900),
            OSError("private path"),
            subprocess.CompletedProcess([], 2, '{"schema":1,"status":"error","error_type":"OSError"}', ""),
            result(1, status="source-changed", source_unchanged=False, passed=False),
            result(),
        ]) as run:
            report = batch.collect(paths, "private-ffmpeg", 900)
        self.assertEqual(report["counts"], {"passed": 2, "failed": 2, "error": 3})
        self.assertFalse(report["passed"])
        self.assertEqual([row["case"] for row in report["cases"]], list(range(1, 8)))
        self.assertEqual(report["cases"][1]["localized_reference_failed_windows"], [6])
        self.assertEqual(report["cases"][5]["status"], "source-changed")
        self.assertNotIn("private", json.dumps(report))
        for index, call in enumerate(run.call_args_list):
            self.assertEqual(call.args[0], [
                batch.sys.executable, "-m", "scripts.verify_m4a_timeline",
                str(paths[index]), "--ffmpeg", "private-ffmpeg", "--strict-localized"])
            self.assertEqual(call.kwargs["timeout"], 900)
            self.assertTrue(call.kwargs["capture_output"])
            self.assertFalse(call.kwargs["check"])

    def test_inconsistent_invalid_or_nonfinite_results_never_pass(self):
        candidates = [
            result(1), result(0, strict_localized_passed=False),
            result(0, source_unchanged=False), result(0, channels=True),
            result(0, full_mae=float("nan")), result(0, full_reference_max_block_mae=[0]),
            result(0, full_reference_failed_regions=["private"]),
            result(0, localized_reference_failed_windows=[7]),
            result(0, localized_reference_failed_windows=[6]),
            result(0, full_mae=0.002),
            result(0, full_reference_max_block_mae=[0.003, 0]),
            subprocess.CompletedProcess([], 0, '{"schema":1,"passed":true}', ""),
            subprocess.CompletedProcess([], 0, "private invalid JSON", ""),
            subprocess.CompletedProcess([], 99, "", ""),
        ]
        for candidate in candidates:
            with self.subTest(code=candidate.returncode):
                self.assertEqual(batch._summarize(1, candidate),
                                 {"case": 1, "outcome": "error", "reason": "invalid-verifier-result"})

    def test_region_only_failure_is_not_a_strict_pass(self):
        row = batch._summarize(1, result(
            1, full_reference_failed_regions=["last100"], strict_localized_passed=False,
            strict_localized_failed_checks=["full_reference_failed_regions"]))
        self.assertEqual(row["outcome"], "failed")
        self.assertEqual(row["full_reference_failed_regions"], ["last100"])

    def test_limits_are_checked_before_launch(self):
        with patch.object(batch.subprocess, "run") as run:
            for paths, timeout in (([], 900), ([Path("a")] * 33, 900),
                                   ([Path("a")], 59), ([Path("a")], 1801)):
                with self.assertRaises(ValueError):
                    batch.collect(paths, timeout=timeout)
            run.assert_not_called()

    def test_cli_exit_status_and_json(self):
        for counts, passed, expected in (
            ({"passed": 1, "failed": 0, "error": 0}, True, 0),
            ({"passed": 0, "failed": 1, "error": 0}, False, 1),
            ({"passed": 0, "failed": 1, "error": 1}, False, 2),
        ):
            report = {"counts": counts, "passed": passed}
            with patch.object(batch, "collect", return_value=report) as collect:
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(batch.main(["a.m4a", "--timeout", "120"]), expected)
                self.assertEqual(json.loads(output.getvalue()), report)
                collect.assert_called_once_with([Path("a.m4a")], "ffmpeg", 120)


if __name__ == "__main__":
    unittest.main()
