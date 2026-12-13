"""Batch collector tests without Windows native audio or private files."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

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
        with patch.object(batch, "_run_verifier", side_effect=[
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
            self.assertEqual(set(call.kwargs), {"timeout"})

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
        with patch.object(batch, "_run_verifier") as run:
            for paths, timeout in (([], 900), ([Path("a")] * 33, 900),
                                   ([Path("a")], 59), ([Path("a")], 1801)):
                with self.assertRaises(ValueError):
                    batch.collect(paths, timeout=timeout)
            run.assert_not_called()

    def test_cleanup_failure_stops_remaining_cases(self):
        with patch.object(batch, "_run_verifier", side_effect=[
            result(), batch.CleanupIncomplete("private"), result(),
        ]) as run:
            report = batch.collect([Path("a"), Path("b"), Path("c")])
        self.assertEqual(run.call_count, 2)
        self.assertEqual(report["counts"], {"passed": 1, "failed": 0, "error": 2})
        self.assertEqual(report["cases"][1]["reason"], "cleanup-incomplete")
        self.assertEqual(report["cases"][2]["reason"], "not-run-after-cleanup-failure")
        self.assertNotIn("private", json.dumps(report))

    def test_windows_cleanup_is_pid_scoped_and_reaps_direct_child(self):
        for returncode in (0, 1):
            process = Mock(pid=12345)
            process.poll.return_value = None
            with (
                self.subTest(returncode=returncode),
                patch.object(batch.subprocess, "run", return_value=Mock(returncode=returncode)) as kill,
            ):
                if returncode == 0:
                    batch._stop_owned_process(process, windows=True)
                else:
                    with self.assertRaises(batch.CleanupIncomplete):
                        batch._stop_owned_process(process, windows=True)
                self.assertEqual(kill.call_args.args[0][1:], ["/PID", "12345", "/T", "/F"])
                self.assertEqual(kill.call_args.kwargs["timeout"], batch.CLEANUP_TIMEOUT)
                process.kill.assert_called_once()
                process.wait.assert_called_once_with(timeout=batch.CLEANUP_TIMEOUT)

    def test_real_child_output_and_timeout(self):
        command = [sys.executable, "-c", "print('hello')"]
        output = batch._run_verifier(command, timeout=20)
        self.assertEqual(output.returncode, 0)
        self.assertEqual(output.stdout.strip(), "hello")
        self.assertEqual(output.stderr, "")
        oversized = batch._run_verifier(
            [sys.executable, "-c", f"print('x' * {batch.MAX_REPORT_BYTES+1})"],
            timeout=20)
        self.assertEqual(oversized.stdout, "")
        with self.assertRaises(subprocess.TimeoutExpired):
            batch._run_verifier([sys.executable, "-c", "import time; time.sleep(60)"],
                                timeout=2)

    def test_interrupt_requests_cleanup(self):
        process = Mock()
        process.wait.side_effect = KeyboardInterrupt()
        with (
            patch.object(batch.subprocess, "Popen", return_value=process),
            patch.object(batch, "_stop_owned_process") as stop,
        ):
            with self.assertRaises(KeyboardInterrupt):
                batch._run_verifier(["example"], timeout=2)
        stop.assert_called_once_with(process)

    @unittest.skipUnless(os.name == "nt", "Windows process tree integration")
    def test_windows_actual_grandchild_is_stopped(self):
        import ctypes
        from ctypes import wintypes

        # The child starts a real sleeping grandchild and records its PID.
        # No FFmpeg or native audio dependency, and no unrelated process killed.
        with TemporaryDirectory() as folder:
            marker = Path(folder) / "grandchild.pid"
            code = (
                "import pathlib, subprocess, sys, time; "
                "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
                "pathlib.Path(sys.argv[1]).write_text(str(p.pid)); time.sleep(60)"
            )
            with self.assertRaises(subprocess.TimeoutExpired):
                batch._run_verifier([sys.executable, "-c", code, str(marker)], timeout=5)
            pid = int(marker.read_text())
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel.OpenProcess.restype = wintypes.HANDLE
            kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel.WaitForSingleObject.restype = wintypes.DWORD
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
            if handle:
                try:
                    self.assertEqual(kernel.WaitForSingleObject(handle, 5000), 0)
                finally:
                    kernel.CloseHandle(handle)
            else:
                self.assertEqual(ctypes.get_last_error(), 87)  # no such process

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
