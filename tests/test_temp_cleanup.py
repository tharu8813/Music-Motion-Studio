import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from app.utils.temp_cleanup import find_stale_native_temp_dirs, sweep_stale_temp_dirs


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


if __name__ == "__main__":
    unittest.main()
