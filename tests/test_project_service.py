from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import os
import shutil
import time
import unittest
import zipfile
from unittest.mock import patch

from PySide6.QtCore import QLockFile
from PySide6.QtGui import QColor, QImage

from app import __version__
from app.models.playlist import PlaylistTrack
from app.models.project import ProjectContent, ProjectDocument, ProjectSettings
from app.models.source import Source, SourceType
from app.services.project_service import (
    ProjectError, ProjectLoadCancelled, ProjectSaveConflict, ProjectService,
)
from app.services.project_media_service import ProjectMediaService


class ProjectServiceTests(unittest.TestCase):
    def test_two_editors_cannot_save_stale_revision(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            target = ProjectService.save(root / "work.pvsproj", ProjectDocument())
            document_a, revision_a = ProjectService.load_with_revision(target)
            document_b, revision_b = ProjectService.load_with_revision(target)
            self.assertEqual(revision_a, revision_b)
            document_a.settings.title = "Editor A"
            ProjectService.save(target, document_a, expected_revision=revision_a)
            saved = target.read_bytes()
            document_b.settings.title = "Editor B"
            with self.assertRaises(ProjectSaveConflict):
                ProjectService.save(target, document_b, expected_revision=revision_b)
            self.assertEqual(target.read_bytes(), saved)
            self.assertEqual(ProjectService.inspect(target).title, "Editor A")
            other = root / "copy.pvsproj"
            ProjectService.save(other, document_b, expected_revision=None)
            self.assertEqual(ProjectService.inspect(other).title, "Editor B")
            self.assertEqual(list(root.glob(".mms-save-*.lock")), [])

    def test_explicit_missing_revision_refuses_newly_created_destination(self):
        with TemporaryDirectory() as raw:
            target = Path(raw) / "new.pvsproj"
            self.assertIsNone(ProjectService.revision(target))
            ProjectService.save(target, ProjectDocument(), expected_revision=None)
            saved = target.read_bytes()
            with self.assertRaises(ProjectSaveConflict):
                ProjectService.save(target, ProjectDocument(), expected_revision=None)
            self.assertEqual(target.read_bytes(), saved)
            revision = ProjectService.revision(target)
            target.unlink()
            with self.assertRaises(ProjectSaveConflict):
                ProjectService.save(target, ProjectDocument(), expected_revision=revision)
            self.assertFalse(target.exists())

    def test_save_lock_refuses_other_writer_and_is_released_for_retry(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            target = ProjectService.save(root / "work.pvsproj", ProjectDocument())
            saved = target.read_bytes()
            lease = QLockFile(str(ProjectService._save_lock_path(target)))
            lease.setStaleLockTime(0)
            self.assertTrue(lease.tryLock(0))
            try:
                with self.assertRaises(ProjectSaveConflict):
                    ProjectService.save(target, ProjectDocument())
                self.assertEqual(target.read_bytes(), saved)
            finally:
                lease.unlock()
            ProjectService.save(target, ProjectDocument())
            self.assertEqual(list(root.glob(".mms-save-*.lock")), [])

    def test_external_destination_change_during_sync_is_not_overwritten(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            target = ProjectService.save(root / "work.pvsproj", ProjectDocument())
            external = b"external project replacement"
            actual_sync = os.fsync
            def sync_then_replace(fd):
                actual_sync(fd)
                target.write_bytes(external)
            with patch("app.services.project_service.os.fsync", side_effect=sync_then_replace):
                with self.assertRaises(ProjectSaveConflict):
                    ProjectService.save(target, ProjectDocument())
            self.assertEqual(target.read_bytes(), external)
            self.assertEqual(list(root.glob("*.tmp")), [])
            self.assertEqual(list(root.glob(".mms-save-*.lock")), [])

    def test_load_revision_refuses_project_changed_during_read(self):
        with TemporaryDirectory() as raw:
            target = ProjectService.save(Path(raw) / "work.pvsproj", ProjectDocument())
            actual_load = ProjectService.load
            def load_then_change(*args, **kwargs):
                document = actual_load(*args, **kwargs)
                target.write_bytes(b"externally changed")
                return document
            with patch.object(ProjectService, "load", side_effect=load_then_change):
                with self.assertRaises(ProjectSaveConflict):
                    ProjectService.load_with_revision(target)

    def test_save_syncs_complete_package_before_replacing_existing_project(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            target = ProjectService.save(root / "work.pvsproj", ProjectDocument())
            previous = target.read_bytes()
            document = ProjectDocument(settings=ProjectSettings(title="Synced project"))
            actual_sync = os.fsync
            def sync_complete_package(fd):
                self.assertEqual(target.read_bytes(), previous)
                temporary, = root.glob("*.tmp")
                with zipfile.ZipFile(temporary) as archive:
                    self.assertIsNone(archive.testzip())
                    payload = json.loads(archive.read(ProjectService.MANIFEST_NAME))
                    self.assertEqual(payload["settings"]["title"], "Synced project")
                actual_sync(fd)
            with patch("app.services.project_service.os.fsync", side_effect=sync_complete_package) as sync:
                ProjectService.save(target, document)
                sync.assert_called_once()
            self.assertEqual(ProjectService.load(target).settings.title, "Synced project")
            self.assertEqual(list(root.glob("*.tmp")), [])

    def test_failed_sync_or_replace_keeps_last_good_project(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            target = ProjectService.save(root / "work.pvsproj", ProjectDocument())
            previous = target.read_bytes()
            replacement = ProjectDocument(settings=ProjectSettings(title="Not saved"))
            for operation in ("fsync", "replace"):
                with self.subTest(operation=operation):
                    mock = (patch("app.services.project_service.os.fsync", side_effect=OSError("disk sync failed"))
                            if operation == "fsync" else
                            patch.object(Path, "replace", side_effect=PermissionError("target locked")))
                    with mock, self.assertRaises(ProjectError):
                        ProjectService.save(target, replacement)
                    self.assertEqual(target.read_bytes(), previous)
                    self.assertEqual(list(root.glob("*.tmp")), [])
                    self.assertNotEqual(ProjectService.load(target).settings.title, "Not saved")

    def test_embedded_media_changes_during_copy_preserve_last_good_package(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            target = ProjectService.save(root / "work.pvsproj", ProjectDocument())
            previous = target.read_bytes()
            media = root / "track.wav"
            document = ProjectDocument(
                settings=ProjectSettings(content_mode="embed"),
                playlist=[PlaylistTrack(str(media), "Track")],
            )
            original_write = zipfile.ZipFile.write
            for change in ("grow", "same-size", "replace", "delete"):
                with self.subTest(change=change):
                    media.write_bytes(b"original audio")
                    before = media.stat()
                    def copy_and_change(archive, filename, *args, **kwargs):
                        result = original_write(archive, filename, *args, **kwargs)
                        if Path(filename) == media.resolve():
                            if change == "grow":
                                media.write_bytes(b"longer audio content")
                            elif change == "same-size":
                                media.write_bytes(b"changed! audio")
                                os.utime(media, ns=(before.st_atime_ns, before.st_mtime_ns + 2_000_000_000))
                            elif change == "replace":
                                replacement = root / "replacement.wav"
                                replacement.write_bytes(b"original audio")
                                replacement.replace(media)
                            else:
                                media.unlink()
                        return result
                    with patch.object(zipfile.ZipFile, "write", copy_and_change):
                        with self.assertRaisesRegex(ProjectError, "Media changed|Media disappeared"):
                            ProjectService.save(target, document)
                    self.assertEqual(target.read_bytes(), previous)
                    self.assertEqual(list(root.glob("*.tmp")), [])

            media.write_bytes(b"stable audio")
            ProjectService.save(target, document)
            with zipfile.ZipFile(target) as archive:
                asset, = [name for name in archive.namelist() if name.startswith("assets/")]
                self.assertEqual(archive.read(asset), b"stable audio")

    def test_embedded_media_change_after_archive_sync_prevents_publication(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            target = ProjectService.save(root / "work.pvsproj", ProjectDocument())
            previous = target.read_bytes()
            media = root / "track.wav"
            media.write_bytes(b"audio")
            document = ProjectDocument(
                settings=ProjectSettings(content_mode="embed"),
                playlist=[PlaylistTrack(str(media), "Track")],
            )
            original_sync = os.fsync
            def sync_then_change(fd):
                original_sync(fd)
                media.write_bytes(b"updated audio")
            with patch("app.services.project_service.os.fsync", side_effect=sync_then_change):
                with self.assertRaisesRegex(ProjectError, "Media changed"):
                    ProjectService.save(target, document)
            self.assertEqual(target.read_bytes(), previous)
            self.assertEqual(list(root.glob("*.tmp")), [])

    def test_non_package_input_is_rejected_and_save_does_not_overwrite_it(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "notes.json"
            document = ProjectDocument(settings=ProjectSettings(title="New package"))
            original = json.dumps(document.to_dict()).encode("utf-8")
            path.write_bytes(original)
            for read in (ProjectService.inspect, ProjectService.load):
                with self.assertRaisesRegex(ProjectError, r"Choose a \.pvsproj"):
                    read(path)
            with self.assertRaisesRegex(ProjectError, r"Choose a \.pvsproj"):
                ProjectService.save(path, document)
            saved = ProjectService.save(path.with_suffix(""), document)
            self.assertEqual(saved, path.with_suffix(".pvsproj").resolve())
            self.assertEqual(ProjectService.load(saved).settings.title, "New package")
            self.assertEqual(path.read_bytes(), original)

    def test_invalid_package_manifest_is_rejected_before_media_extraction(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "invalid.pvsproj"
            manifest = ProjectDocument().to_dict()
            manifest["canvas"]["width"] = 0
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr(ProjectService.MANIFEST_NAME, json.dumps(manifest))
                archive.writestr("assets/image.png", b"media fixture")
            reports = []
            with self.assertRaises(ProjectError):
                ProjectService.load(path, progress=lambda *state: reports.append(state))
            self.assertEqual(reports, [])

    def test_shared_media_resolves_once_and_rechecks_after_file_removal(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "shared.wav"
            media.write_bytes(b"fixture")
            document = ProjectDocument(playlist=[PlaylistTrack(str(media), f"Track {i}") for i in range(3)])
            with patch.object(ProjectMediaService, "_resolve_existing_path",
                              wraps=ProjectMediaService._resolve_existing_path) as resolve:
                self.assertEqual(ProjectMediaService.validate(document, root / "fixture.pvsproj"), [])
                resolve.assert_called_once()
            media.unlink()
            missing = ProjectMediaService.validate(document, root / "fixture.pvsproj")
            self.assertEqual([entry.identifier for entry in missing], [track.id for track in document.playlist])

    def test_package_save_enforces_the_same_limits_as_load_before_replacing_a_file(self):
        with TemporaryDirectory() as raw:
            root = Path(raw)
            target = root / "work.pvsproj"
            document = ProjectDocument(sources=[Source(SourceType.TEXT, "Text", text="가사" * 100)])
            target.write_bytes(b"previous project")
            payload_size = len(json.dumps(document.to_dict(), ensure_ascii=False, indent=2).encode("utf-8"))
            with patch.object(ProjectService, "MAX_MANIFEST_BYTES", payload_size - 1):
                with self.assertRaisesRegex(ProjectError, "manifest"):
                    ProjectService.save(target, document)
            self.assertEqual(target.read_bytes(), b"previous project")
            with patch.object(ProjectService, "MAX_MANIFEST_BYTES", payload_size + 100):
                ProjectService.save(target, document)
                self.assertEqual(ProjectService.load(target).sources[0].text, document.sources[0].text)
                self.assertEqual(ProjectService.inspect(target).title, document.settings.title)

            audio = root / "song.wav"
            audio.write_bytes(b"audio")
            document.playlist = [PlaylistTrack(str(audio), "Song")]
            previous = target.read_bytes()
            with patch.object(ProjectService, "MAX_ASSETS", 0):
                with self.assertRaisesRegex(ProjectError, "too many assets"):
                    ProjectService.save(target, document)
            self.assertEqual(target.read_bytes(), previous)
            self.assertEqual(list(root.glob("*.tmp")), [])

    def test_invalid_save_preserves_the_last_valid_project(self):
        with TemporaryDirectory() as raw:
            target = ProjectService.save(Path(raw) / "work.pvsproj", ProjectDocument())
            previous = target.read_bytes()
            invalid = ProjectDocument(playlist=[PlaylistTrack("song.wav", "Song", lyrics=[
                {"start": 10, "end": 5, "text": "Invalid"},
            ])])
            with self.assertRaises(ProjectError):
                ProjectService.save(target, invalid)
            self.assertEqual(target.read_bytes(), previous)

    def test_cache_budget_evicts_oldest_verified_package_across_both_roots(self):
        with TemporaryDirectory() as raw, patch(
            "app.services.project_service.gettempdir", return_value=raw,
        ), ExitStack() as cleanup:
            cleanup.callback(ProjectService.release_cache_locks)
            root = Path(raw)
            audio = root / "song.wav"
            audio.write_bytes(b"x" * 1024)
            folders = []
            for name in ("first", "second"):
                project = ProjectService.save(root / f"{name}.pvsproj", ProjectDocument(
                    playlist=[PlaylistTrack(str(audio), "Song")],
                ))
                cached = Path(ProjectService.load(project).playlist[0].file_path)
                folders.append(cached.parent.parent)
            ProjectService.cleanup_cache(max_bytes=0)
            self.assertTrue(all(folder.exists() for folder in folders))
            for folder in folders:
                ProjectService._cache_locks.pop(folder).unlock()
            older, newer = folders
            legacy = root / "PlaylistVideoStudio" / "project-cache" / older.name
            legacy.parent.mkdir(parents=True)
            older.rename(legacy)
            old = time.time() - 86400
            os.utime(legacy, (old, old))
            budget = sum(p.stat().st_size for p in newer.rglob("*") if p.is_file())
            ProjectService.cleanup_cache(max_bytes=budget)
            self.assertFalse(legacy.exists())
            self.assertTrue(newer.exists())
            self.assertTrue(project.exists())

    def test_cache_budget_preserves_recovery_missing_sources_and_changed_bytes(self):
        with TemporaryDirectory() as raw, patch(
            "app.services.project_service.gettempdir", return_value=raw,
        ), patch("app.services.project_cache.QStandardPaths.writableLocation", return_value=raw):
            root = Path(raw)
            audio = root / "song.wav"
            audio.write_bytes(b"audio")
            package = ProjectService.save(root / "work.pvsproj", ProjectDocument(
                playlist=[PlaylistTrack(str(audio), "Song")],
            ))
            cached = Path(ProjectService.load(package).playlist[0].file_path)
            folder = cached.parent.parent
            ProjectService._cache_locks.pop(folder).unlock()
            recovery = root / "recoveries" / "work.recovery.json"
            recovery.parent.mkdir()
            recovery.write_text(json.dumps({"file_path": str(cached)}))
            ProjectService.cleanup_cache(max_bytes=0)
            self.assertTrue(cached.exists())
            recovery.unlink()
            moved = package.rename(root / "moved.pvsproj")
            with self.assertLogs("app.services.project_cache", level="WARNING"):
                ProjectService.cleanup_cache(max_bytes=0)
            self.assertTrue(cached.exists())
            moved.rename(package)
            cached.write_bytes(b"edits")
            ProjectService.cleanup_cache(max_bytes=0)
            self.assertEqual(cached.read_bytes(), b"edits")
            cached.write_bytes(b"audio")
            ProjectService.cleanup_cache(max_bytes=0)
            self.assertFalse(folder.exists())
            self.assertEqual(Path(ProjectService.load(package).playlist[0].file_path).read_bytes(), b"audio")
            ProjectService._cache_locks.pop(folder).unlock()

    def test_cleanup_keeps_media_leased_by_a_running_editor(self):
        with TemporaryDirectory() as raw, patch("app.services.project_service.gettempdir", return_value=raw), ExitStack() as cleanup:
            cleanup.callback(ProjectService.release_cache_locks)
            root = Path(raw)
            audio = root / "song.wav"
            audio.write_bytes(b"audio")
            package = ProjectService.save(root / "work.pvsproj", ProjectDocument(
                playlist=[PlaylistTrack(str(audio), "Song")],
            ))
            cached = Path(ProjectService.load(package).playlist[0].file_path)
            cache_root = cached.parent.parent
            stale = cache_root.with_name("unused-cache")
            stale.mkdir()
            old = time.time() - 31 * 86_400
            for directory in (cache_root, stale):
                os.utime(directory, (old, old))
            ProjectService.cleanup_cache()
            self.assertEqual(cached.read_bytes(), b"audio")
            self.assertFalse(stale.exists())
            ProjectService._cache_locks.pop(cache_root).unlock()
            ProjectService.cleanup_cache()
            self.assertFalse(cache_root.exists())

    def test_recovery_reextracts_missing_media_and_keeps_unsaved_edits_and_external_paths(self):
        with TemporaryDirectory() as raw, patch("app.services.project_service.gettempdir", return_value=raw), ExitStack() as cleanup:
            cleanup.callback(ProjectService.release_cache_locks)
            root = Path(raw)
            audio = root / "song.wav"
            audio.write_bytes(b"audio")
            image = root / "cover.png"
            thumbnail = QImage(16, 16, QImage.Format.Format_RGB32)
            thumbnail.fill(QColor("red"))
            thumbnail.save(str(image))
            package = ProjectService.save(root / "work.pvsproj", ProjectDocument(
                sources=[Source(SourceType.IMAGE, "Cover", content_path=str(image))],
                playlist=[PlaylistTrack(str(audio), "Song", cover_path=str(image), video_paths=[str(image)])],
                content_library=[ProjectContent(str(audio), "audio")],
                settings=ProjectSettings(thumbnail_mode="custom", thumbnail_path=str(image)),
            ), thumbnail)
            document = ProjectService.load(package)
            document.playlist[0].title = "Unsaved title"
            external = str(root / "missing-external.png")
            document.sources.append(Source(SourceType.IMAGE, "Missing", content_path=external))
            previous_path = Path(document.playlist[0].file_path)
            shutil.rmtree(previous_path.parent.parent)
            stat = package.stat()
            os.utime(package, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
            with patch.object(ProjectService, "load", wraps=ProjectService.load) as load:
                ProjectService.restore_recovery_media(document, package, load)
                load.assert_called_once_with(package)
            self.assertNotEqual(Path(document.playlist[0].file_path), previous_path)
            self.assertEqual(document.playlist[0].title, "Unsaved title")
            self.assertEqual(Path(document.playlist[0].file_path).read_bytes(), b"audio")
            self.assertTrue(Path(document.sources[0].content_path).is_file())
            self.assertTrue(Path(document.playlist[0].cover_path).is_file())
            self.assertTrue(Path(document.playlist[0].video_paths[0]).is_file())
            self.assertTrue(Path(document.content_library[0].path).is_file())
            self.assertTrue(Path(document.settings.thumbnail_path).is_file())
            self.assertEqual(document.sources[1].content_path, external)

    def test_simultaneous_editors_use_separate_media_and_reuse_their_own_cache(self):
        with TemporaryDirectory() as raw, patch("app.services.project_service.gettempdir", return_value=raw), ExitStack() as cleanup:
            cleanup.callback(ProjectService.release_cache_locks)
            root = Path(raw)
            audio = root / "song.wav"
            audio.write_bytes(b"audio")
            package = ProjectService.save(root / "work.pvsproj", ProjectDocument(
                playlist=[PlaylistTrack(str(audio), "Song")],
            ))
            first = Path(ProjectService.load(package).playlist[0].file_path)
            first_lease = ProjectService._cache_locks.pop(first.parent.parent)
            cleanup.callback(first_lease.unlock)
            second = Path(ProjectService.load(package).playlist[0].file_path)
            self.assertNotEqual(first, second)
            self.assertEqual(first.read_bytes(), second.read_bytes())
            first_lease.unlock()
            self.assertEqual(ProjectService.load(package).playlist[0].file_path, str(second.resolve()))

    def test_relative_media_prefers_project_folder_over_working_directory(self) -> None:
        with TemporaryDirectory(prefix="pvs-relative-") as directory:
            project_directory = Path(directory)
            media = project_directory / "track.wav"
            media.write_bytes(b"project audio")
            with patch.object(Path, "is_file", return_value=True):
                resolved = ProjectMediaService._resolve_existing_path(
                    "track.wav", project_directory,
                )
            self.assertEqual(resolved, media.resolve())

    def test_inspect_invalid_settings_reports_project_error(self) -> None:
        with TemporaryDirectory(prefix="pvs-inspect-") as directory:
            path = Path(directory) / "invalid.pvsproj"
            for settings in (None, [], "invalid", 42):
                with self.subTest(settings=settings):
                    with zipfile.ZipFile(path, "w") as archive:
                        archive.writestr(ProjectService.MANIFEST_NAME, json.dumps({"settings": settings}))
                    with self.assertRaises(ProjectError):
                        ProjectService.inspect(path)

    def test_missing_custom_track_cover_can_be_relinked_or_cleared(self) -> None:
        with TemporaryDirectory(prefix="pvs-cover-relink-") as raw_directory:
            directory = Path(raw_directory)
            audio = directory / "audio.wav"
            audio.write_bytes(b"audio")
            missing_cover = directory / "missing-cover.png"
            document = ProjectDocument(playlist=[PlaylistTrack(
                str(audio), "Track", cover_path=str(missing_cover),
            )])
            missing = ProjectMediaService.validate(
                document, directory / "project.pvsproj",
            )
            self.assertEqual([entry.kind for entry in missing], ["cover"])

            replacement = directory / "replacement.png"
            image = QImage(32, 32, QImage.Format.Format_ARGB32)
            image.fill(QColor("#2563EB"))
            self.assertTrue(image.save(str(replacement)))
            missing[0].replacement_path = str(replacement)
            ProjectMediaService.apply_replacements(document, missing)
            self.assertEqual(
                document.playlist[0].cover_path, str(replacement.resolve()),
            )

            missing[0].replacement_path = ""
            ProjectMediaService.apply_replacements(document, missing)
            self.assertEqual(document.playlist[0].cover_path, "")

    def test_missing_lyrics_file_keeps_cues_embedded_in_project(self) -> None:
        with TemporaryDirectory(prefix="pvs-lyrics-relink-") as raw_directory:
            directory = Path(raw_directory)
            audio = directory / "audio.wav"
            audio.write_bytes(b"audio")
            cues = [{"start": 1.0, "end": 3.0, "text": "Keep me"}]
            document = ProjectDocument(playlist=[PlaylistTrack(
                str(audio), "Track",
                lyrics_path=str(directory / "missing.lrc"),
                lyrics=[cue.copy() for cue in cues],
            )])
            missing = ProjectMediaService.validate(
                document, directory / "project.pvsproj",
            )

            self.assertEqual([entry.kind for entry in missing], ["lyrics"])
            ProjectMediaService.apply_replacements(document, missing)

            self.assertEqual(document.playlist[0].lyrics_path, "")
            self.assertEqual(document.playlist[0].lyrics, cues)

    def test_portable_package_embeds_and_reloads_content(self) -> None:
        with TemporaryDirectory(prefix="pvs-project-test-") as raw_directory:
            directory = Path(raw_directory)
            cover = directory / "cover.png"
            image = QImage(64, 64, QImage.Format.Format_ARGB32)
            image.fill(QColor("#243B55"))
            self.assertTrue(image.save(str(cover), "PNG"))
            audio = directory / "audio.wav"
            audio.write_bytes(b"test-audio-fixture")
            track_cover = directory / "track-cover.png"
            self.assertTrue(image.save(str(track_cover), "PNG"))
            document = ProjectDocument(
                sources=[Source(
                    SourceType.BACKGROUND, "Cover", content_path=str(cover),
                    background_mode="image",
                )],
                playlist=[PlaylistTrack(
                    str(audio), "Track", cover_path=str(track_cover),
                )],
                settings=ProjectSettings(title="Round trip", content_mode="embed"),
            )
            package = ProjectService.save(directory / "round-trip.pvsproj", document, image)
            restored = ProjectService.load(package)
            summary = ProjectService.inspect(package)
            self.assertTrue(Path(restored.sources[0].content_path).is_file())
            self.assertTrue(Path(restored.playlist[0].file_path).is_file())
            self.assertTrue(Path(restored.playlist[0].cover_path).is_file())
            self.assertEqual(
                Path(restored.playlist[0].cover_path).read_bytes(),
                track_cover.read_bytes(),
            )
            self.assertEqual(summary.title, "Round trip")
            self.assertTrue(summary.thumbnail)
            with zipfile.ZipFile(package) as archive:
                manifest = json.loads(archive.read(ProjectService.MANIFEST_NAME))
            self.assertEqual(manifest["app_version"], __version__)

    def test_package_load_reports_byte_progress_and_can_be_cancelled(self) -> None:
        import threading

        with TemporaryDirectory(prefix="pvs-project-progress-") as raw_directory:
            directory = Path(raw_directory)
            audio = directory / "audio.wav"
            audio.write_bytes(b"x" * (3 * 1024 * 1024 + 7))  # several chunks
            package = ProjectService.save(
                directory / "progress.pvsproj",
                ProjectDocument(
                    playlist=[PlaylistTrack(str(audio), "Track")],
                    settings=ProjectSettings(content_mode="embed"),
                ),
            )
            reports: list[tuple[int, int]] = []
            ProjectService.load(package, progress=lambda done, total: reports.append((done, total)))
            total = audio.stat().st_size
            self.assertEqual(reports[0], (0, total))
            self.assertEqual(reports[-1], (total, total))
            self.assertEqual([done for done, _ in reports], sorted(done for done, _ in reports))

            cancel = threading.Event()
            cancel.set()
            with self.assertRaises(ProjectLoadCancelled):
                ProjectService.load(package, cancel_event=cancel)
            self.assertTrue(issubclass(ProjectLoadCancelled, ProjectError))

    def test_repeated_package_saves_do_not_accumulate_hash_prefixes(self) -> None:
        with TemporaryDirectory(prefix="pvs-project-resave-") as raw_directory:
            directory = Path(raw_directory)
            audio = directory / "01. A Tribe Called Jazzyfact.m4a"
            audio.write_bytes(b"audio")
            package = directory / "repeated.pvsproj"
            document = ProjectDocument(
                playlist=[PlaylistTrack(str(audio), "Track")],
                settings=ProjectSettings(content_mode="embed"),
            )

            for _ in range(24):
                ProjectService.save(package, document)
                document = ProjectService.load(package)

            with zipfile.ZipFile(package) as archive:
                asset_names = [
                    Path(name).name for name in archive.namelist()
                    if name.startswith("assets/")
                ]
            self.assertEqual(len(asset_names), 1)
            self.assertLessEqual(
                len(asset_names[0]),
                ProjectService._MAX_ASSET_BASENAME_LENGTH + 13,
            )

    def test_legacy_package_with_overlong_asset_name_is_recovered(self) -> None:
        with TemporaryDirectory(prefix="pvs-project-long-name-") as raw_directory:
            directory = Path(raw_directory)
            package = directory / "legacy.pvsproj"
            long_name = f"{'1eebca161124_' * 22}01. Track.m4a"
            archive_path = f"assets/{long_name}"
            document = ProjectDocument(
                playlist=[PlaylistTrack(archive_path, "Track")],
                settings=ProjectSettings(content_mode="embed"),
            )
            with zipfile.ZipFile(package, "w") as archive:
                archive.writestr(
                    ProjectService.MANIFEST_NAME,
                    json.dumps(document.to_dict()).encode("utf-8"),
                )
                archive.writestr(archive_path, b"legacy-audio")

            restored = ProjectService.load(package)
            restored_audio = Path(restored.playlist[0].file_path)
            self.assertTrue(restored_audio.is_file())
            self.assertEqual(restored_audio.read_bytes(), b"legacy-audio")
            self.assertLessEqual(
                len(restored_audio.name),
                ProjectService._MAX_ASSET_BASENAME_LENGTH + 13,
            )

    @staticmethod
    def _write_package(package: Path, track_path: str, entries: dict[str, bytes]) -> None:
        document = ProjectDocument(
            playlist=[PlaylistTrack(track_path, "Track")],
            settings=ProjectSettings(content_mode="embed"),
        )
        with zipfile.ZipFile(package, "w") as archive:
            archive.writestr(
                ProjectService.MANIFEST_NAME,
                json.dumps(document.to_dict()).encode("utf-8"),
            )
            for name, payload in entries.items():
                archive.writestr(name, payload)

    def test_package_rejects_internal_references_that_were_not_extracted(self) -> None:
        with TemporaryDirectory(prefix="pvs-project-unsafe-") as raw_directory:
            directory = Path(raw_directory)
            (directory / "secret.txt").write_text("secret", encoding="utf-8")
            real = {"assets/0123456789ab_track.mp3": b"audio"}
            for reference in (
                "assets/../../secret.txt",
                "assets/../secret.txt",
                "assets/missing.mp3",
                "assets\\..\\..\\secret.txt",
                "assets/%2e%2e/secret.txt",
                "assets//0123456789ab_track.mp3",
                "assets/./0123456789ab_track.mp3",
                "Assets/0123456789ab_track.mp3",
                "assets",
            ):
                with self.subTest(reference=reference):
                    package = directory / "unsafe.pvsproj"
                    self._write_package(package, reference, real)
                    with self.assertRaises(ProjectError):
                        ProjectService.load(package)

    def test_package_rejects_duplicate_and_case_colliding_asset_entries(self) -> None:
        with TemporaryDirectory(prefix="pvs-project-dupe-") as raw_directory:
            package = Path(raw_directory) / "dupe.pvsproj"
            self._write_package(package, "assets/a_track.mp3", {
                "assets/a_track.mp3": b"one", "assets/A_track.mp3": b"two",
            })
            with self.assertRaises(ProjectError):
                ProjectService.load(package)
            with patch("warnings.warn"):  # zipfile warns on duplicate names
                self._write_package(package, "assets/a_track.mp3", {})
                with zipfile.ZipFile(package, "a") as archive:
                    archive.writestr("assets/a_track.mp3", b"one")
                    archive.writestr("assets/a_track.mp3", b"two")
            with self.assertRaises(ProjectError):
                ProjectService.load(package)

    def test_package_keeps_valid_internal_and_external_references(self) -> None:
        with TemporaryDirectory(prefix="pvs-project-valid-") as raw_directory:
            directory = Path(raw_directory)
            package = directory / "valid.pvsproj"
            name = "assets/0123456789ab_곡 ♪.mp3"
            self._write_package(package, name, {name: b"audio"})
            restored = Path(ProjectService.load(package).playlist[0].file_path)
            self.assertEqual(restored.read_bytes(), b"audio")

            # A leading slash is an (external) absolute path, never an asset.
            external = str((directory / "outside.mp3").resolve())
            for reference in ("/assets/file.mp3", external):
                with self.subTest(reference=reference):
                    self._write_package(package, reference, {})
                    self.assertEqual(
                        ProjectService.load(package).playlist[0].file_path, reference,
                    )

if __name__ == "__main__":
    unittest.main()
