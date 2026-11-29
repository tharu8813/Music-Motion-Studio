import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
import json
from unittest.mock import patch

from app.utils.native_staging_owner import (
    OWNER_FILE, WORKER_FILE, native_staging_job_id, observe_native_staging_process,
    record_native_staging_process,
)

from app.utils.temp_cleanup import (
    find_stale_native_temp_dirs, inspect_stale_native_jobs, sweep_stale_temp_dirs,
)


class SweepStaleTempDirsTests(unittest.TestCase):
    def test_removes_only_old_app_folders(self) -> None:
        with TemporaryDirectory() as raw:
            root = Path(raw)
            old = time.time() - 3 * 86_400
            for name in ("playlist-video-frames-a", "playlist-preview-audio-b", "other-c"):
                folder = root / name
                folder.mkdir()
                (folder / "x.nut").write_bytes(b"0")
                os.utime(folder, (old, old))
            (root / "playlist-video-live").mkdir()  # fresh: may belong to a running export

            self.assertEqual(sweep_stale_temp_dirs(root=root), 2)
            self.assertEqual(
                sorted(entry.name for entry in root.iterdir()),
                ["other-c", "playlist-video-live"],
            )


class NativeStagingInventoryTests(unittest.TestCase):
    def test_old_candidates_are_logged_but_never_removed(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            old = time.time() - 3 * 86_400
            candidates = []
            for prefix in ("mms-native-audio-", "mms-native-complete-", "mms-native-stream-"):
                folder = root / (prefix + "abandoned")
                folder.mkdir()
                child = folder / "data.part"
                child.write_bytes(b"preserve")
                os.utime(child, (old, old))
                os.utime(folder, (old, old))
                candidates.append(folder)
            active = root / "mms-native-complete-active"
            active.mkdir()
            (active / "live.h264.part").write_bytes(b"active")
            os.utime(active, (old, old))
            fresh = root / "mms-native-audio-fresh"
            fresh.mkdir()
            unrelated = root / ".mms-native-mux-user-output"
            unrelated.mkdir()
            os.utime(unrelated, (old, old))
            self.assertEqual(find_stale_native_temp_dirs(root=root), tuple(sorted(candidates)))
            with self.assertLogs("app.utils.temp_cleanup", level="INFO") as logs:
                self.assertEqual(sweep_stale_temp_dirs(root=root), 0)
            self.assertEqual(len(logs.records), 3)
            for folder in candidates:
                self.assertEqual((folder / "data.part").read_bytes(), b"preserve")
            self.assertTrue(active.exists())
            self.assertTrue(fresh.exists())
            self.assertTrue(unrelated.exists())

    def test_job_inventory_includes_fresh_siblings_and_live_workers(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            job = "a" * 32
            audio = root / "mms-native-audio-old"
            stream = root / "mms-native-stream-live"
            other = root / "mms-native-complete-other"
            for directory in (audio, stream, other):
                directory.mkdir()
            old = time.time() - 3 * 86_400
            with patch("app.utils.native_staging_owner._windows_process_identity",
                       return_value=(12345, "running")):
                for directory in (audio, stream):
                    record_native_staging_process(directory, job_id=job)
                record_native_staging_process(stream, worker_pid=123, job_id=job)
                record_native_staging_process(other, job_id="b" * 32)
            for path in (audio / OWNER_FILE, audio):
                os.utime(path, (old, old))
            with patch("app.utils.native_staging_owner._windows_process_identity",
                       side_effect=lambda pid: (12345, "running" if pid == 123 else "exited")):
                observed, = inspect_stale_native_jobs(root=root)
                self.assertEqual(observed.job_id, job)
                self.assertEqual([member.directory for member in observed.members], [audio, stream])
                self.assertEqual([member.stale for member in observed.members], [True, False])
                self.assertEqual(observed.status, "running_observed")
                with self.assertLogs("app.utils.temp_cleanup", level="INFO") as logs:
                    self.assertEqual(sweep_stale_temp_dirs(root=root), 0)
                self.assertIn("job_status=running_observed", logs.output[0])
            with patch("app.utils.native_staging_owner._windows_process_identity",
                       return_value=(12345, "exited")):
                observed, = inspect_stale_native_jobs(root=root)
                self.assertEqual(observed.status, "recent_or_uninspected")
                for path in (*stream.iterdir(), stream):
                    os.utime(path, (old, old))
                observed, = inspect_stale_native_jobs(root=root)
                self.assertEqual(observed.status, "no_running_recorded_process_observed")
            self.assertTrue(all(directory.exists() for directory in (audio, stream, other)))

    def test_unknown_records_remain_separate_and_incomplete(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            old = time.time() - 3 * 86_400
            for name in ("mms-native-audio-legacy", "mms-native-stream-unknown"):
                directory = root / name
                directory.mkdir()
                os.utime(directory, (old, old))
            jobs = inspect_stale_native_jobs(root=root)
            self.assertEqual(len(jobs), 2)
            self.assertTrue(all(job.job_id is None and job.status == "incomplete"
                                and len(job.members) == 1 for job in jobs))

    def test_missing_root_is_nonfatal(self):
        with TemporaryDirectory() as raw:
            missing = Path(raw) / "missing"
            self.assertEqual(find_stale_native_temp_dirs(root=missing), ())
            self.assertEqual(sweep_stale_temp_dirs(root=missing), 0)

    def test_does_not_follow_native_or_legacy_directory_links(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            target = root / "user-files"
            target.mkdir()
            (target / "keep.txt").write_bytes(b"keep")
            old = time.time() - 3 * 86_400
            os.utime(target, (old, old))
            for name in ("mms-native-complete-link", "playlist-video-link"):
                try:
                    (root / name).symlink_to(target, target_is_directory=True)
                except OSError:
                    self.skipTest("Directory symlinks unavailable on this runner")
            self.assertEqual(find_stale_native_temp_dirs(root=root), ())
            self.assertEqual(sweep_stale_temp_dirs(root=root), 0)
            self.assertEqual((target / "keep.txt").read_bytes(), b"keep")


class NativeOwnerRecordTests(unittest.TestCase):
    def test_exclusive_owner_and_worker_markers_and_pid_reuse(self):
        with TemporaryDirectory() as raw:
            directory = Path(raw)
            with patch("app.utils.native_staging_owner._windows_process_identity",
                       return_value=(12345, "running")):
                record_native_staging_process(directory)
                record_native_staging_process(directory, worker_pid=123)
                self.assertEqual(observe_native_staging_process(directory), "running")
                self.assertEqual(observe_native_staging_process(directory, worker=True), "running")
                self.assertEqual(json.loads((directory / WORKER_FILE).read_text())["pid"], 123)
            original = (directory / OWNER_FILE).read_bytes()
            with patch("app.utils.native_staging_owner._windows_process_identity",
                       return_value=(54321, "running")), self.assertLogs(
                           "app.utils.native_staging_owner", level="WARNING"):
                record_native_staging_process(directory)
                self.assertEqual(observe_native_staging_process(directory), "pid_reused")
            self.assertEqual((directory / OWNER_FILE).read_bytes(), original)
            with patch("app.utils.native_staging_owner._windows_process_identity",
                       return_value=(12345, "exited")):
                self.assertEqual(observe_native_staging_process(directory), "exited")

    def test_job_correlation_rejects_mismatched_or_malformed_markers(self):
        with TemporaryDirectory() as raw:
            directory = Path(raw)
            job = "a" * 32
            with patch("app.utils.native_staging_owner._windows_process_identity",
                       return_value=(12345, "running")):
                record_native_staging_process(directory, job_id=job)
                record_native_staging_process(directory, worker_pid=123, job_id="b" * 32)
                self.assertEqual(native_staging_job_id(directory), job)
                self.assertEqual(observe_native_staging_process(directory), "running")
                self.assertEqual(observe_native_staging_process(directory, worker=True), "unknown")
                marker = directory / WORKER_FILE
                payload = json.loads(marker.read_text())
                payload["job_id"] = job
                marker.write_text(json.dumps(payload))
                self.assertEqual(observe_native_staging_process(directory, worker=True), "running")
                owner = directory / OWNER_FILE
                payload = json.loads(owner.read_text())
                payload["job_id"] = "not-a-job"
                owner.write_text(json.dumps(payload))
                self.assertIsNone(native_staging_job_id(directory))
                self.assertEqual(observe_native_staging_process(directory), "unknown")

    def test_legacy_owner_has_no_job_id_but_remains_readable(self):
        with TemporaryDirectory() as raw:
            directory = Path(raw)
            with patch("app.utils.native_staging_owner._windows_process_identity",
                       return_value=(12345, "running")):
                record_native_staging_process(directory)
                self.assertIsNone(native_staging_job_id(directory))
                self.assertEqual(observe_native_staging_process(directory), "running")

    def test_unknown_or_untrusted_markers_never_prove_inactivity(self):
        with TemporaryDirectory() as raw:
            directory = Path(raw)
            marker = directory / OWNER_FILE
            self.assertEqual(observe_native_staging_process(directory), "unknown")
            for data in (b"{", b"x" * 4097, b"{}", b'{"schema":1,"pid":true}'):
                marker.write_bytes(data)
                self.assertEqual(observe_native_staging_process(directory), "unknown")
            marker.unlink()
            with patch("app.utils.native_staging_owner._windows_process_identity",
                       return_value=(None, "unknown")):
                record_native_staging_process(directory)
                self.assertEqual(observe_native_staging_process(directory), "unknown")

    @unittest.skipUnless(os.name == "nt", "Windows process identity API")
    def test_real_current_process_identity_is_observed(self):
        with TemporaryDirectory() as raw:
            directory = Path(raw)
            record_native_staging_process(directory)
            self.assertEqual(observe_native_staging_process(directory), "running")


if __name__ == "__main__":
    unittest.main()
