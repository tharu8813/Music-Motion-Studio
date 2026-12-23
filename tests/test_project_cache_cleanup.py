"""Extracted media is removed only when its package still holds the same bytes."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch
import zipfile

from PySide6.QtCore import QSettings
from PySide6.QtGui import QColor, QImage

from app.models.playlist import PlaylistTrack
from app.models.project import ProjectDocument
from app.services import project_cache
from app.services.project_service import ProjectService


def _picture(color):
    image = QImage(16, 16, QImage.Format.Format_RGB32)
    image.fill(QColor(color))
    return image


class ProjectCacheCleanupTests(unittest.TestCase):
    def setUp(self):
        raw = TemporaryDirectory()
        self.addCleanup(raw.cleanup)
        self.root = Path(raw.name).resolve()
        for target, value in (
            ("app.services.project_service.gettempdir", str(self.root)),
            ("app.services.project_cache.QStandardPaths.writableLocation", str(self.root / "data")),
            ("app.presets.user_preset_service.UserPresetService.directory", self.root / "presets"),
        ):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        QSettings().clear()
        self.addCleanup(QSettings().clear)
        self.addCleanup(ProjectService.release_cache_locks)
        self.package = self.root / "work.pvsproj"
        tracks = []
        for name in ("one", "two"):
            path = self.root / f"{name}.wav"
            path.write_bytes(name.encode() * 1000)  # same size, different content
            tracks.append(PlaylistTrack(str(path), name))
        ProjectService.save(self.package, ProjectDocument(playlist=tracks), thumbnail=_picture("red"))
        # Open, save again (packaged names change), close: the usual leftover.
        self.document = ProjectService.load(self.package)
        self.cached = [Path(track.file_path) for track in self.document.playlist]
        self.folder = self.cached[0].parent.parent
        self.save()
        ProjectService.release_cache_locks()

    def save(self, thumbnail="red"):
        ProjectService.save(self.package, self.document, thumbnail=_picture(thumbnail))

    def clean(self, **options):
        project_cache.prune_project_cache(self.root, ProjectService, set(), 30, 0, **options)

    def assert_media_kept(self):
        self.assertEqual([path.read_bytes() for path in self.cached], [b"one" * 1000, b"two" * 1000])

    def test_renamed_but_identical_media_is_removed(self):
        with zipfile.ZipFile(self.package) as archive:
            packaged = {Path(name).name for name in archive.namelist()}
        self.assertTrue(packaged.isdisjoint(path.name for path in self.cached))
        self.clean()
        self.assertFalse(self.folder.exists())
        reopened = ProjectService.load(self.package)
        self.assertEqual(Path(reopened.playlist[1].file_path).read_bytes(), b"two" * 1000)

    def test_an_older_thumbnail_stays_while_identical_media_goes(self):
        self.save(thumbnail="blue")
        self.clean()
        self.assertFalse(any(path.exists() for path in self.cached))
        self.assertTrue((self.folder / ProjectService.THUMBNAIL_NAME).is_file())
        self.clean()  # nothing more to do, and no error
        self.assertTrue((self.folder / ProjectService.THUMBNAIL_NAME).is_file())

    def test_one_changed_asset_of_the_same_size_keeps_every_asset(self):
        self.cached[1].write_bytes(b"new" * 1000)
        self.clean()
        self.assertEqual(self.cached[0].read_bytes(), b"one" * 1000)
        self.assertEqual(self.cached[1].read_bytes(), b"new" * 1000)

    def test_media_removed_from_the_project_is_kept(self):
        self.document.playlist.pop()
        self.document.content_library.clear()
        self.save()
        ProjectService.release_cache_locks()
        self.clean()
        self.assert_media_kept()

    def test_a_damaged_package_keeps_the_cache(self):
        with zipfile.ZipFile(self.package) as archive:
            info = next(i for i in archive.infolist() if i.filename.endswith("two.wav"))
        data = bytearray(self.package.read_bytes())
        position = data.index(b"two" * 1000, info.header_offset)
        data[position:position + 3] = b"bad"
        self.package.write_bytes(bytes(data))
        self.clean()
        self.assert_media_kept()

    def test_paths_used_by_recovery_presets_settings_or_other_projects_are_kept(self):
        used = str(self.cached[0])
        other = self.root / "reference.pvsproj"
        document = ProjectDocument(playlist=[PlaylistTrack(used, "one")])
        document.settings.content_mode = "reference"
        ProjectService.save(other, document)
        recovery = self.root / "data" / "recoveries" / "x.recovery.json"
        preset = self.root / "presets" / "mine.pcpreset.json"
        for path in (recovery, preset):
            path.parent.mkdir(parents=True)

        def write(path):
            path.write_text(json.dumps({"content_path": used}), encoding="utf-8")
            return path.unlink

        for label, use in (
            ("recovery", lambda: write(recovery)),
            ("preset", lambda: write(preset)),
            ("setting", lambda: QSettings().setValue("template", json.dumps({"path": used}))),
            ("recent project", lambda: QSettings().setValue("projects/recent", [str(other)])),
        ):
            with self.subTest(label):
                undo = use()
                self.clean()
                self.assert_media_kept()
                undo() if undo is not None else QSettings().clear()
        self.clean()
        self.assertFalse(self.folder.exists())

    def test_an_unreadable_reference_defers_all_removal(self):
        broken = self.root / "broken.pvsproj"
        with zipfile.ZipFile(broken, "w") as archive:
            archive.writestr("other.txt", "no manifest")
        QSettings().setValue("projects/recent", [str(broken)])
        with self.assertLogs("app.services.project_cache", level="WARNING"):
            self.clean()
        self.assert_media_kept()

    def test_recovery_temp_files_defer_while_new_and_protect_their_media_when_old(self):
        leftover = self.root / "data" / "recoveries" / "tmpabc.tmp"
        leftover.parent.mkdir(parents=True)
        cut_short = json.dumps({"path": str(self.cached[0]), "title": "unfinished"})[:-5]
        leftover.write_text("{}", encoding="utf-8")
        with self.assertLogs("app.services.project_cache", level="WARNING"):
            self.clean()
        self.assert_media_kept()
        old = time.time() - 3 * 86_400
        leftover.write_text(cut_short, encoding="utf-8")
        os.utime(leftover, (old, old))
        self.clean()
        self.assert_media_kept()
        leftover.write_text("{}", encoding="utf-8")
        os.utime(leftover, (old, old))
        self.clean()
        self.assertFalse(self.folder.exists())
        self.assertTrue(leftover.exists())

    def test_a_reference_that_appears_during_the_comparison_is_respected(self):
        recovery = self.root / "data" / "recoveries" / "x.recovery.json"
        recovery.parent.mkdir(parents=True)
        original = project_cache._removable

        def compare(*args):
            result = original(*args)
            recovery.write_text(json.dumps({"path": str(self.cached[0])}), encoding="utf-8")
            return result

        with patch.object(project_cache, "_removable", side_effect=compare):
            self.clean()
        self.assert_media_kept()

    def test_open_projects_and_cancelled_cleanup_keep_media(self):
        cancel = threading.Event()
        cancel.set()
        self.clean(cancel=cancel)
        self.assert_media_kept()
        opened = Path(ProjectService.load(self.package).playlist[0].file_path)
        self.clean()
        self.assertTrue(opened.is_file())

    def test_background_cleanup_finishes_and_stops(self):
        cleaner = project_cache.CacheCleaner()
        cleaner.start(self.root, ProjectService, budget=0)
        cleaner._thread.join(20)
        self.assertFalse(self.folder.exists())
        cleaner.stop()
        self.assertFalse(cleaner._thread.is_alive())

    def test_different_sizes_are_settled_without_reading_media(self):
        self.cached[0].write_bytes(b"longer than before" * 1000)
        files = project_cache._files(self.folder)
        with patch.object(zipfile.ZipFile, "open", side_effect=AssertionError("read media")):
            self.assertEqual(project_cache._removable(self.folder, files, ProjectService), [])


if __name__ == "__main__":
    unittest.main()
