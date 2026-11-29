"""Read-only recovery inventory and bounded metadata size checks."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from app.utils.native_staging_report import build_native_staging_report, measure_staging_usage
from tools.native_staging_inventory import main


class NativeStagingReportTests(unittest.TestCase):
    def test_counts_nested_regular_files_without_reading_or_removing_data(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            folder = root / "mms-native-audio-old"
            nested = folder / "nested"
            nested.mkdir(parents=True)
            first, second = folder / "audio.part", nested / "video.part"
            first.write_bytes(b"a" * 13)
            second.write_bytes(b"b" * 7)
            old = time.time() - 3 * 86400
            for path in (first, second, nested, folder):
                os.utime(path, (old, old))
            with patch.object(Path, "open", side_effect=AssertionError("Do not read media")):
                # No marker files exist; marker readers stop at lstat.
                result = build_native_staging_report(root=root)
            self.assertEqual(result["observed_logical_bytes"], 20)
            self.assertTrue(result["observed_size_complete"])
            self.assertFalse(result["deletion_authorized"])
            job, = result["jobs"]
            member, = job["members"]
            self.assertEqual(member["files"], 2)
            self.assertEqual(job["status"], "incomplete")
            self.assertEqual(first.read_bytes(), b"a" * 13)
            self.assertEqual(second.read_bytes(), b"b" * 7)

    def test_bounds_and_missing_root_are_not_complete(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            for index in range(3):
                (root / str(index)).write_bytes(b"123")
            usage = measure_staging_usage(root, max_entries=2)
            self.assertEqual((usage.files, usage.logical_bytes, usage.entries_examined), (2, 6, 2))
            self.assertFalse(usage.complete)
            result = build_native_staging_report(root=root / "missing")
            self.assertTrue(result["root_unavailable"])
            self.assertFalse(result["observed_size_complete"])

    def test_link_targets_are_not_counted(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            directory = root / "staging"
            directory.mkdir()
            outside = root / "outside"
            outside.mkdir()
            (outside / "keep").write_bytes(b"x" * 100)
            (directory / "owned").write_bytes(b"abc")
            try:
                (directory / "link").symlink_to(outside, target_is_directory=True)
            except OSError:
                self.skipTest("Directory symlinks unavailable")
            usage = measure_staging_usage(directory)
            self.assertEqual((usage.files, usage.logical_bytes), (1, 3))
            self.assertFalse(usage.complete)
            self.assertEqual((outside / "keep").read_bytes(), b"x" * 100)

    def test_cli_prints_read_only_json(self):
        out = io.StringIO()
        with patch("tools.native_staging_inventory.build_native_staging_report",
                   return_value={"read_only": True}) as build, redirect_stdout(out):
            self.assertEqual(main(["--max-age-days", "3"]), 0)
        build.assert_called_once_with(max_age_days=3.0)
        self.assertEqual(json.loads(out.getvalue()), {"read_only": True})


if __name__ == "__main__":
    unittest.main()
