"""Project-specific export persistence and package thumbnail regression tests."""

from __future__ import annotations

from dataclasses import asdict
from unittest import TestCase
from unittest.mock import MagicMock, patch

from PySide6.QtCore import QRectF, QSize
from PySide6.QtGui import QImage

from app.controllers.project_controller import ProjectController
from app.models.project import ProjectDocument, ProjectSettings
from app.services.app_settings_service import AppSettings
from app.services.project_export_preferences import (
    load_export_preferences, remember_export_preferences, settings_for_project,
)


class _MemorySettings:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def value(self, key: str, default: str = "") -> str:
        return self.values.get(key, default)

    def setValue(self, key: str, value: str) -> None:  # noqa: N802
        self.values[key] = value


class ProjectExportPreferencesTests(TestCase):
    def test_first_export_uses_app_defaults_and_later_export_is_project_scoped(self) -> None:
        first = ProjectSettings(title="First", created_at="2026-01-01T01:00:00+00:00")
        second = ProjectSettings(title="Second", created_at="2026-01-02T01:00:00+00:00")
        app_defaults = AppSettings(fps=30, crf=18, output_directory="C:/Exports")
        storage = _MemorySettings()
        with patch("app.services.project_export_preferences.QSettings", return_value=storage):
            initial, profile = settings_for_project(app_defaults, first)
            self.assertEqual(initial, app_defaults)
            self.assertEqual(profile, {})
            changed = AppSettings(fps=60, crf=22, output_directory="D:/Videos")
            remember_export_preferences(
                first, changed, engine="ffmpeg", kind="audio", file_format="mp3",
            )
            restored, saved = settings_for_project(app_defaults, first)
            self.assertEqual(restored.fps, 60)
            self.assertEqual(restored.output_directory, "D:/Videos")
            self.assertEqual(saved["engine"], "native_gpu")
            self.assertEqual(saved["format"], "mp3")
            self.assertEqual(settings_for_project(app_defaults, second)[0], app_defaults)
            self.assertEqual(app_defaults.fps, 30)
            # The values also travel with the project file on its next save.
            loaded = ProjectDocument.from_dict(
                ProjectDocument(settings=first).to_dict()
            )
            self.assertEqual(loaded.settings.export_preferences["fps"], 60)

    def test_legacy_projects_without_creation_identity_do_not_share_preferences(self) -> None:
        from hashlib import sha256
        import json

        def legacy(engine, fps):
            data = ProjectDocument().to_dict()
            data["version"] = 1
            for key in ("created_at", "created_app_version", "modified_at"):
                data["settings"].pop(key)
            data["settings"]["export_preferences"] = {"engine": engine, "fps": fps}
            return ProjectDocument.from_dict(data)

        first = legacy("ffmpeg", 30)
        second = legacy("native_gpu", 60)
        storage = _MemorySettings()
        # Old versions used one shared key for every unknown identity.
        old_key = "project_exports/" + sha256(b"").hexdigest()
        storage.values[old_key] = json.dumps({"engine": "ffmpeg", "fps": 120})
        original_storage = dict(storage.values)
        defaults = AppSettings(fps=24)
        with patch("app.services.project_export_preferences.QSettings", return_value=storage) as factory:
            for project, _engine, fps in ((first,"ffmpeg",30),(second,"native_gpu",60)):
                restored, preferences = settings_for_project(defaults, project.settings)
                self.assertEqual(restored.fps, fps)
                self.assertEqual(preferences["engine"], "native_gpu")
            remember_export_preferences(first.settings, AppSettings(fps=48),
                engine="ffmpeg", kind="video", file_format="mkv")
            self.assertEqual(settings_for_project(defaults, first.settings)[0].fps, 48)
            self.assertEqual(settings_for_project(defaults, second.settings)[0].fps, 60)
            # Both projects survive serialization without inventing identity.
            again = ProjectDocument.from_dict(first.to_dict())
            self.assertEqual(again.settings.created_at, "")
            self.assertEqual(again.settings.created_app_version, "")
            self.assertEqual(settings_for_project(defaults, again.settings)[0].fps, 48)
            self.assertEqual(again.settings.export_preferences["format"], "mkv")
            self.assertEqual(storage.values, original_storage)
            factory.assert_not_called()

    def test_unknown_identity_with_no_snapshot_uses_app_defaults(self) -> None:
        for identity in ("", " ", "\t"):
            with self.subTest(identity=identity), patch(
                "app.services.project_export_preferences.QSettings"
            ) as factory:
                project = ProjectSettings(created_at=identity)
                defaults = AppSettings(fps=30)
                self.assertEqual(settings_for_project(defaults, project), (defaults, {}))
                remember_export_preferences(project, AppSettings(fps=60),
                    engine="native_gpu", kind="video", file_format="mp4")
                self.assertEqual(settings_for_project(defaults, project)[0].fps, 60)
                factory.assert_not_called()

    def test_legacy_package_and_recovery_keep_independent_export_snapshots(self) -> None:
        from hashlib import sha256
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from zipfile import ZipFile

        from app.services.autosave_service import AutosaveService
        from app.services.project_service import ProjectService

        with TemporaryDirectory() as directory:
            root = Path(directory)
            storage = _MemorySettings()
            storage.values["project_exports/" + sha256(b"").hexdigest()] = json.dumps(
                {"engine": "native_gpu", "fps": 120})
            defaults = AppSettings(fps=24)
            snapshots = {}
            original_hashes = {}
            with patch("app.services.project_export_preferences.QSettings", return_value=storage) as factory:
                autosave = AutosaveService(root)
                for name, engine, fps, fmt in (
                        ("legacy-a", "ffmpeg", 30, "mkv"),
                        ("legacy-b", "native_gpu", 60, "mp4")):
                    target = root / (name + ".pvsproj")
                    payload = ProjectDocument(settings=ProjectSettings(
                        title=name, content_mode="reference",
                        export_preferences={"engine": engine, "kind": "video",
                                            "format": fmt, "fps": fps})).to_dict()
                    payload["version"] = 1
                    for key in ("created_at", "created_app_version", "modified_at"):
                        payload["settings"].pop(key)
                    with ZipFile(target, "w") as archive:
                        archive.writestr(ProjectService.MANIFEST_NAME, json.dumps(payload))
                    original_hashes[target] = sha256(target.read_bytes()).hexdigest()
                    doc, revision = ProjectService.load_with_revision(target)
                    self.assertEqual(doc.settings.created_at, "")
                    restored, prefs = settings_for_project(defaults, doc.settings)
                    self.assertEqual((restored.fps, prefs["engine"], prefs["format"]),
                                     (fps, "native_gpu", fmt))
                    remember_export_preferences(doc.settings,
                        AppSettings(fps=fps*2, native_nvenc_cq=21, native_nvenc_preset="p5"),
                        engine=engine, kind="video", file_format=fmt)
                    snapshot = autosave.save(doc, target, base_revision=revision)
                    snapshots[name] = (target, snapshot.path, revision, dict(doc.settings.export_preferences))

                self.assertNotEqual(snapshots["legacy-a"][1], snapshots["legacy-b"][1])
                for name, (target, recovery_path, revision, expected) in snapshots.items():
                    recovery = autosave.load_snapshot(recovery_path)
                    self.assertEqual(recovery.project_path, target.resolve())
                    self.assertEqual(recovery.base_revision, revision)
                    self.assertTrue(recovery.dirty)
                    self.assertEqual(recovery.document.settings.export_preferences, expected)
                    self.assertEqual(recovery.document.settings.created_at, "")
                    # Preserve original package: save recovered work separately.
                    saved = ProjectService.save(root / (name + "-recovered.pvsproj"),
                                                recovery.document, expected_revision=None)
                    reopened = ProjectService.load(saved)
                    self.assertEqual(reopened.settings.export_preferences, expected)
                    self.assertEqual(reopened.settings.created_at, "")
                    self.assertEqual(reopened.settings.created_app_version, "")
                    restored, prefs = settings_for_project(defaults, reopened.settings)
                    self.assertEqual(restored.fps, expected["fps"])
                    self.assertEqual(restored.native_nvenc_cq, 21)
                    self.assertEqual(restored.native_nvenc_preset, "p5")
                    self.assertEqual(prefs["engine"], "native_gpu")
                    self.assertEqual(sha256(target.read_bytes()).hexdigest(), original_hashes[target])
                factory.assert_not_called()

    def test_confirmed_legacy_export_schedules_history_and_autosave_once(self) -> None:
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace
        from app.controllers.export_controller import ExportOrchestrator
        from app.controllers.history_controller import HistoryController
        from app.models.playlist import PlaylistTrack
        from app.services.project_session import ProjectSession

        with TemporaryDirectory() as directory:
            root = Path(directory)
            for identity in ("", "2026-01-01T00:00:00+00:00"):
                with self.subTest(identity=identity):
                    storage = _MemorySettings()
                    project = ProjectSettings(created_at=identity)
                    session = ProjectSession(ready=True)
                    window = SimpleNamespace(
                        project_settings=project, _render_worker=None,
                        _export_preparation_cancel=None,
                        translator=SimpleNamespace(is_korean=False),
                        playlist_service=SimpleNamespace(tracks=[
                            PlaylistTrack(str(root/"missing.wav"), "Song", duration_seconds=5)]),
                        settings_service=SimpleNamespace(current=AppSettings(),
                            default_output_directory=lambda: root),
                        _update_project_status=MagicMock(), _history_timer=MagicMock(),
                        _autosave_debounce_timer=MagicMock(),
                    )
                    history = HistoryController(window, session)
                    window._schedule_history = history.schedule
                    orchestrator = ExportOrchestrator(window)
                    options = MagicMock()
                    options.output_path = root/"lyrics.srt"
                    options.app_settings = AppSettings(fps=60)
                    options.engine_combo.currentData.return_value = "ffmpeg"
                    options.export_type_combo.currentData.return_value = "subtitle"
                    options.output_format = "srt"
                    with patch("app.services.project_export_preferences.QSettings",
                               return_value=storage), patch.object(orchestrator, "export_subtitles") as dispatch:
                        orchestrator.export_video(options)
                        orchestrator.export_video(options)
                        self.assertEqual(dispatch.call_count, 2)
                        self.assertEqual(project.export_preferences["fps"], 60)
                        self.assertEqual(session.dirty, not identity)
                        self.assertEqual(session.change_serial, 0 if identity else 1)
                        self.assertEqual(window._history_timer.start.call_count, 0 if identity else 1)
                        self.assertEqual(window._autosave_debounce_timer.start.call_count, 0 if identity else 1)
                        if not identity:
                            saved_serial = session.change_serial
                            options.app_settings = AppSettings(fps=120)
                            orchestrator.export_video(options)
                            self.assertFalse(session.mark_saved(saved_serial))
                            self.assertEqual(window._autosave_debounce_timer.start.call_count, 2)
                            self.assertEqual(project.export_preferences["fps"], 120)
                            self.assertEqual(storage.values, {})

    def test_missing_creation_version_is_not_inferred_from_last_writer(self) -> None:
        data = ProjectDocument().to_dict()
        data["app_version"] = "1.1.0"
        data["settings"].pop("created_app_version")
        data["settings"].pop("created_at")
        data["settings"].pop("modified_at")
        loaded = ProjectDocument.from_dict(data)
        self.assertEqual(loaded.app_version, "1.1.0")
        self.assertEqual(loaded.settings.created_app_version, "")
        self.assertEqual(loaded.settings.created_at, "")
        self.assertEqual(loaded.settings.modified_at, "")
        again = ProjectDocument.from_dict(loaded.to_dict())
        self.assertEqual(
            (again.settings.created_app_version, again.settings.created_at, again.settings.modified_at),
            ("", "", ""),
        )

    def test_thumbnail_always_captures_canvas_even_with_custom_thumbnail_selected(self) -> None:
        window = MagicMock()
        window.project_settings = ProjectSettings(
            thumbnail_mode="custom", thumbnail_path="C:/external-thumbnail.png",
        )
        window.canvas.scene_model.artboard_rect = QRectF(0, 0, 1280, 720)
        source = QImage(480, 270, QImage.Format.Format_ARGB32)
        source.fill(0xFF123456)
        controller = ProjectController(window, MagicMock())
        with patch(
            "app.controllers.project_controller.CanvasSnapshot.capture",
            return_value=source,
        ) as capture:
            thumbnail = controller.thumbnail_image()
        capture.assert_called_once_with(
            window.canvas.scene_model, output_size=QSize(480, 270),
        )
        self.assertFalse(thumbnail.isNull())
        self.assertEqual(thumbnail.size().width(), 480)
        self.assertEqual(thumbnail.size().height(), 270)
