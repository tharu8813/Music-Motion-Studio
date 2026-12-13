"""Real child-process regression checks; no Qt or GPU dependency."""
from concurrent.futures import CancelledError
from pathlib import Path
import subprocess
import sys
from threading import Event, Thread, Timer
from time import monotonic
import unittest
from tempfile import TemporaryDirectory
import json
from app.utils.native_staging_owner import native_child_scope, record_native_staging_process
from unittest.mock import Mock, patch

from app.utils.cancellable_subprocess import _reap_probe, run_probe


class CancellableProbeTests(unittest.TestCase):
    def test_probe_records_child_even_on_timeout_and_restores_scope(self):
        with TemporaryDirectory() as raw:
            directory = Path(raw)
            job = "a" * 32
            with patch("app.utils.native_staging_owner._windows_process_identity",
                       return_value=(12345, "running")):
                record_native_staging_process(directory, job_id=job)
                with self.assertRaises(subprocess.TimeoutExpired), native_child_scope(directory, job):
                    run_probe([sys.executable, "-c", "import time; time.sleep(30)"],
                              cancel_event=Event(), timeout=0.15)
                run_probe([sys.executable, "-c", "print('outside')"], cancel_event=Event())
            record, = directory.glob(".mms-child-*.json")
            payload = json.loads(record.read_text())
            self.assertEqual(payload["role"], "probe")
            self.assertEqual(payload["job_id"], job)

    def test_drains_both_noisy_pipes_with_bounded_retention(self):
        result = run_probe([sys.executable, "-c",
                            "import sys; sys.stdout.write('x'*200000); "
                            "sys.stderr.write('y'*200000)"], cancel_event=Event(),
                           timeout=5, output_limit=2048)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"x" * 2048)
        self.assertEqual(result.stderr, b"y" * 2048)

    def test_cancel_reaps_sleeping_child_promptly(self):
        flag = Event()
        timer = Timer(0.2, flag.set)
        timer.start()
        original = subprocess.Popen
        children = []

        def launch(*args, **kwargs):
            child = original(*args, **kwargs)
            children.append(child)
            return child

        start = monotonic()
        try:
            with patch("app.utils.cancellable_subprocess.subprocess.Popen", side_effect=launch):
                with self.assertRaises(CancelledError):
                    run_probe([sys.executable, "-c", "import time; time.sleep(30)"],
                              cancel_event=flag)
        finally:
            timer.cancel()
        self.assertLess(monotonic() - start, 3)
        self.assertIsNotNone(children[0].poll())

    def test_reap_retries_kill_denial_and_wait_timeout_until_exit(self):
        process = Mock(pid=123)
        process.poll.side_effect = [None, None, None, None, None, 0]
        process.kill.side_effect = [OSError('kill denied'), None, None]
        process.wait.side_effect = [subprocess.TimeoutExpired('probe', 3), 0]
        with patch('app.utils.cancellable_subprocess.sleep') as pause:
            with self.assertLogs('app.utils.cancellable_subprocess', level='ERROR') as logs:
                _reap_probe(process)
        self.assertEqual(process.kill.call_count, 3)
        self.assertEqual(process.wait.call_count, 2)
        self.assertEqual(pause.call_count, 2)
        self.assertEqual(len(logs.records), 1)

    def test_second_reader_start_failure_reaps_child_and_joins_first_reader(self):
        children = []
        readers = []
        original = subprocess.Popen

        def launch(*args, **kwargs):
            child = original(*args, **kwargs)
            children.append(child)
            return child

        def make_reader(*args, **kwargs):
            reader = Thread(*args, **kwargs)
            readers.append(reader)
            if len(readers) == 2:
                reader.start = Mock(side_effect=RuntimeError('thread start denied'))
            return reader

        with (patch('app.utils.cancellable_subprocess.subprocess.Popen', side_effect=launch),
              patch('app.utils.cancellable_subprocess.Thread', side_effect=make_reader)):
            with self.assertRaisesRegex(RuntimeError, 'thread start denied'):
                run_probe([sys.executable, '-c', 'import time; time.sleep(30)'],
                          cancel_event=Event())
        self.assertIsNotNone(children[0].poll())
        self.assertEqual(len(readers), 2)
        self.assertFalse(readers[0].is_alive())
        self.assertTrue(children[0].stdout.closed)
        self.assertTrue(children[0].stderr.closed)

    def test_timeout_and_nonzero_exit(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            run_probe([sys.executable, "-c", "import time; time.sleep(30)"],
                      cancel_event=Event(), timeout=0.15)
        result = run_probe([sys.executable, "-c", "raise SystemExit(7)"],
                           cancel_event=Event())
        self.assertEqual(result.returncode, 7)


if __name__ == "__main__":
    unittest.main()
