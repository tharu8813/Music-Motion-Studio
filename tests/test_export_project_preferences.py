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
            self.assertEqual(saved["engine"], "ffmpeg")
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
            for project, engine, fps in ((first,"ffmpeg",30),(second,"native_gpu",60)):
                restored, preferences = settings_for_project(defaults, project.settings)
                self.assertEqual(restored.fps, fps)
                self.assertEqual(preferences["engine"], engine)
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
        for identity in ("", " ", "\\t"):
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
