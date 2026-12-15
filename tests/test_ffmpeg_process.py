"""Real pipe and process lifecycle checks without requiring an FFmpeg install."""

import subprocess
import sys
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
import json
from app.utils.native_staging_owner import (
    native_child_scope, record_native_staging_process, observe_native_staging_children,
)
from unittest.mock import Mock, patch

from app.ffmpeg.process import (
    FFmpegProcessCancelled, FFmpegProcessError, parse_progress_seconds, run_ffmpeg,
    _reap_ffmpeg, _join_readers,
)


class FFmpegProcessTests(unittest.TestCase):
    def run_child(self, script, **kwargs):
        processes = []
        popen = subprocess.Popen

        def spawn(*args, **options):
            process = popen(*args, **options)
            processes.append(process)
            return process

        try:
            with patch("app.ffmpeg.process.subprocess.Popen", side_effect=spawn):
                run_ffmpeg([sys.executable, "-u", "-c", script], **kwargs)
        finally:
            for process in processes:
                self.assertIsNotNone(process.poll(), "child must be reaped on every exit path")
                self.assertTrue(process.stdout.closed)
                self.assertTrue(process.stderr.closed)

    def test_scoped_child_records_are_distinct_and_context_is_restored(self):
        with TemporaryDirectory() as raw:
            directory = Path(raw)
            job = "a" * 32
            with patch("app.utils.native_staging_owner._windows_process_identity",
                       return_value=(12345, "running")):
                record_native_staging_process(directory, job_id=job)
                with native_child_scope(directory, job):
                    self.run_child("print('one')")
                    self.run_child("print('two')")
                self.run_child("print('outside scope')")
                records = list(directory.glob(".mms-child-*.json"))
                self.assertEqual(len(records), 2)
                for record in records:
                    payload = json.loads(record.read_text())
                    self.assertEqual(payload["job_id"], job)
                    self.assertEqual(payload["role"], "ffmpeg")
                    self.assertNotIn("command", payload)
                self.assertEqual(observe_native_staging_children(directory), {"running": 2})
                payload = json.loads(records[0].read_text())
                payload["job_id"] = "b" * 32
                records[0].write_text(json.dumps(payload))
                self.assertEqual(observe_native_staging_children(directory), {"unknown": 1, "running": 1})

    def test_drains_both_pipes_and_bounds_diagnostics(self):
        progress = []
        diagnostics = []
        analysis = []
        self.run_child(
            "import sys\nfor n in range(3000):\n print('out_time_us=' + str(n))\n"
            " print('diagnostic-' + str(n), file=sys.stderr)",
            progress_parser=progress.append, capture_stderr=diagnostics, stderr_parser=analysis.append,
        )
        self.assertEqual(len(progress), 3000)
        self.assertEqual(len(diagnostics), 400)
        self.assertEqual(diagnostics[0], "diagnostic-2600\n")
        self.assertEqual(diagnostics[-1], "diagnostic-2999\n")
        self.assertEqual(len(analysis), 3000)
        self.assertEqual(analysis[0], "diagnostic-0\n")
        self.assertEqual(analysis[-1], "diagnostic-2999\n")

    def test_cancels_a_process_that_stops_writing_progress(self):
        cancel = threading.Event()
        with self.assertRaises(FFmpegProcessCancelled):
            self.run_child(
                "import time; print('ready'); time.sleep(30)",
                progress_parser=lambda _line: cancel.set(), cancel_event=cancel,
            )

    def test_reap_escalates_after_terminate_wait_os_error(self):
        process = Mock(pid=123)
        process.poll.return_value = None

        def wait(*, timeout):
            self.assertEqual(timeout, 3.0)
            if process.kill.call_count == 0:
                raise OSError("wait failed")
            process.poll.return_value = -9
            return -9

        process.wait.side_effect = wait
        _reap_ffmpeg(process)
        process.terminate.assert_called_once()
        process.kill.assert_called_once()
        self.assertEqual(process.poll(), -9)

    def test_reap_retries_denied_kill_and_timeout_until_exit(self):
        process = Mock(pid=123)
        process.poll.return_value = None
        process.terminate.side_effect = OSError("terminate denied")
        process.kill.side_effect = [OSError("kill denied"), None, None]

        def wait(*, timeout):
            if process.kill.call_count == 2:
                raise subprocess.TimeoutExpired("ffmpeg", timeout)
            process.poll.return_value = -9
            return -9

        process.wait.side_effect = wait
        with patch("app.ffmpeg.process.sleep") as retry_delay, self.assertLogs(
            "app.ffmpeg.process", level="ERROR"
        ) as logs:
            _reap_ffmpeg(process)
        self.assertEqual(process.kill.call_count, 3)
        self.assertEqual(retry_delay.call_count, 2)
        self.assertEqual(process.poll(), -9)
        self.assertIn("shutdown unconfirmed", logs.output[0])

    def test_join_readers_waits_for_confirmed_exit(self):
        slow = Mock()
        slow.is_alive.side_effect = [True, True, False]
        fast = Mock()
        fast.is_alive.return_value = False
        with self.assertLogs("app.ffmpeg.process", level="WARNING"):
            _join_readers([slow, fast])
        self.assertEqual(slow.join.call_count, 3)
        fast.join.assert_called_once_with(timeout=1.0)

    def test_pre_cancelled_work_does_not_spawn(self):
        cancel = threading.Event()
        cancel.set()
        with patch("app.ffmpeg.process.subprocess.Popen") as spawn:
            with self.assertRaises(FFmpegProcessCancelled):
                run_ffmpeg([sys.executable], cancel_event=cancel)
        spawn.assert_not_called()

    def test_progress_failure_reaches_caller_and_stops_child(self):
        def broken_progress(_line):
            raise ValueError("broken callback")

        with self.assertRaisesRegex(FFmpegProcessError, "broken callback") as caught:
            self.run_child(
                "import time; print('ready'); time.sleep(30)",
                progress_parser=broken_progress,
            )
        self.assertIsInstance(caught.exception.__cause__, ValueError)

    def test_nonzero_exit_keeps_stderr_for_caller(self):
        diagnostics = []
        with self.assertRaisesRegex(FFmpegProcessError, "bad input"):
            self.run_child(
                "import sys; print('bad input', file=sys.stderr); sys.exit(7)",
                capture_stderr=diagnostics,
            )
        self.assertEqual(diagnostics, ["bad input\n"])

    def test_start_failure_has_context(self):
        with patch("app.ffmpeg.process.subprocess.Popen", side_effect=OSError("missing")):
            with self.assertRaisesRegex(FFmpegProcessError, "Could not start FFmpeg: missing"):
                run_ffmpeg(["missing-ffmpeg"])

    def test_progress_formats(self):
        for line in ("out_time_us=1500000", "out_time_ms=1500000", "out_time=00:00:01.5"):
            self.assertEqual(parse_progress_seconds(line), 1.5)
        for line in (
            "out_time_us=N/A", "out_time=N/A", "progress=end", "out_time=0:0:bad",
            "out_time_us=-9223372036854775808", "out_time_us=nan",
            "out_time_ms=inf", "out_time=00:00:NaN", "out_time=-00:00:01.5",
            "out_time=01:-01:01.5", "out_time=01:00:-01.5",
        ):
            self.assertIsNone(parse_progress_seconds(line))
        self.assertEqual(parse_progress_seconds("out_time_us=0"), 0.0)


if __name__ == "__main__":
    unittest.main()
