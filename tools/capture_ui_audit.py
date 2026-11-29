"""Render every application dialog and editor surface without touching user data.

Run ``python tools/capture_ui_audit.py``. PNGs and the coverage manifest go to
build/ui-refresh/audit/. No downloads, audio analysis or export jobs are started.
"""

from __future__ import annotations

import argparse
import ast
import importlib
import json
import os
from pathlib import Path
import sys
import tempfile
import wave

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QSettings, Qt
from PySide6.QtGui import QColor, QIcon
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QTabWidget


PHASE7_SCREENS = (
    "inspector-search", "export-dimension-warning", "lyrics-timing-warning",
    "recovery-selection", "performance-monitor", "performance-settings",
)


def audit_report(results, expected, captured):
    """An error in any state is a failed audit, even if its dialog opened."""
    return {"captures": results, "dialogs": len(captured),
            "missing": sorted(set(expected) - set(captured)),
            "errors": [entry for entry in results if "error" in entry]}


def audit_failed(report):
    return bool(report["missing"] or report["errors"])


def capture_phase7(window, tracks, data, save, results, app):
    """Capture explicit warning/search/recovery states with synthetic data."""
    from datetime import UTC, datetime
    from app.dialogs.export_preview_dialog import ExportPreviewDialog
    from app.dialogs.export_settings_dialog import ExportSettingsDialog
    from app.dialogs.lrc_generator_dialog import LrcGeneratorDialog
    from app.dialogs.recovery_selection_dialog import RecoverySelectionDialog
    from app.models.project import ProjectDocument, ProjectSettings
    from app.models.source import Source, SourceType
    from app.services.autosave_service import RecoverySnapshot
    from app.utils.i18n import Language

    translator = window.translator
    expected = {f"{locale}-{screen}" for locale in ("ko", "en") for screen in PHASE7_SCREENS}
    captured = set()

    def capture(widget, name):
        save(widget, name)
        captured.add(name)

    def run(name, action):
        try:
            action()
        except Exception as error:
            results.append({"screen": name, "error": f"{type(error).__name__}: {error}"})
        finally:
            app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            app.processEvents()

    original_language = translator.language
    try:
        for language in (Language.KOREAN, Language.ENGLISH):
            translator.set_language(language)
            prefix = language.value + "-"

            def inspector_case():
                source = Source(SourceType.TEXT, "Audit title")
                window.store.add(source)
                try:
                    window.store.select(source.id)
                    inspector = window.inspector
                    inspector.property_search.setText("font size")
                    index = inspector.property_search_results.findData("font_size")
                    if index < 1:
                        raise RuntimeError("Font-size search result missing")
                    inspector._open_property_search_result(index)
                    capture(inspector, prefix + "inspector-search")
                finally:
                    window.inspector.property_search.clear()
                    window.store.remove(source.id)

            def export_case():
                dialog = ExportSettingsDialog(window.settings_service.current, 3, 6.0,
                    translator, data / "portrait.mp4", canvas_size=(1080, 1920))
                try:
                    dialog.engine_combo.setCurrentIndex(dialog.engine_combo.findData("native_gpu"))
                    index = next(i for i in range(dialog.resolution_combo.count())
                                 if dialog.resolution_combo.itemData(i)[1] == 3840)
                    dialog.resolution_combo.setCurrentIndex(index)
                    if dialog.native_dimensions_warning.isHidden():
                        raise RuntimeError("Expected native dimension warning")
                    capture(dialog, prefix + "export-dimension-warning")
                finally:
                    dialog.reject()
                    dialog.deleteLater()

            def lyrics_case():
                dialog = LrcGeneratorDialog([], translator)
                try:
                    dialog.lines = ["First line", "Second line", "Third line", "Fourth line"]
                    dialog.timestamps = [1.0, 3.0, 2.0, 3.0]
                    dialog.pages.setCurrentIndex(2)
                    dialog._refresh_table()
                    if dialog.timing_warning_label.isHidden():
                        raise RuntimeError("Expected LRC timing warning")
                    capture(dialog, prefix + "lyrics-timing-warning")
                finally:
                    # Synthetic draft only; never prompt to discard a user's work.
                    dialog.done(QDialog.DialogCode.Rejected)
                    dialog.deleteLater()

            def recovery_case():
                snapshot = RecoverySnapshot(
                    data / "example.recovery.json",
                    ProjectDocument(settings=ProjectSettings(title="Recovered workspace")),
                    data / "missing.pvsproj", datetime.now(UTC),
                )
                dialog = RecoverySelectionDialog([snapshot], translator.is_korean)
                try:
                    dialog.entries.setCurrentRow(0)
                    capture(dialog, prefix + "recovery-selection")
                finally:
                    dialog.reject()
                    dialog.deleteLater()

            def performance_case():
                dialog = ExportPreviewDialog(window.canvas.scene_model, tracks, translator,
                                             preferred_backend="cpu")
                try:
                    dialog.show()
                    monitor = dialog.performance_monitor
                    monitor.show()
                    capture(monitor, prefix + "performance-monitor")
                    monitor.configure()
                    capture(monitor.options, prefix + "performance-settings")
                finally:
                    dialog.close()
                    dialog.deleteLater()

            for name, action in (
                ("inspector-search", inspector_case), ("export-dimension-warning", export_case),
                ("lyrics-timing-warning", lyrics_case), ("recovery-selection", recovery_case),
                ("performance-monitor", performance_case),
            ):
                run(prefix + name, action)
    finally:
        translator.set_language(original_language)
    return audit_report(results, expected, captured)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phase7-only", action="store_true", help="Capture targeted Phase 7 states in Korean and English.")
    args = parser.parse_args()
    output = ROOT / "build/ui-refresh/audit"
    if args.phase7_only:
        output = output / "phase7"
    output.mkdir(parents=True, exist_ok=True)
    results = []
    with tempfile.TemporaryDirectory(prefix="ui-audit-", dir=output) as raw:
        data = Path(raw)
        os.environ["LOCALAPPDATA"] = str(data)
        os.environ["PLAYLIST_CANVAS_PRESET_DIR"] = str(data / "presets")
        QSettings.setDefaultFormat(QSettings.Format.IniFormat)
        QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, str(data))
        app = QApplication.instance() or QApplication([])
        app.setOrganizationName("MusicMotionAudit")
        app.setApplicationName("UIAudit")
        app.setWindowIcon(QIcon(str(ROOT / "app/resources/app_icon.svg")))
        QSettings().setValue("language", "ko")
        from app.ui.main_window import MainWindow
        from app.models.playlist import PlaylistTrack
        from app.models.source import Source, SourceType
        from app.services.playlist_service import AudioImportCandidate
        from app.services.theme_service import Theme
        from app.services.update_service import ReleaseInfo
        from app.dialogs.welcome_dialog import MAIN_GUIDE, MAIN_GUIDE_TITLE

        window = MainWindow()
        window.resize(1440, 900)
        window.show()
        QTest.qWait(350)
        translator = window.translator
        audio = data / "Evening.wav"
        with wave.open(str(audio), "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(8000)
            handle.writeframes(b"\0\0" * 16000)
        tracks = [PlaylistTrack(str(audio), title, artist="Music Motion", duration_seconds=2)
                  for title in ("Evening Walk", "Soft Focus", "After the Rain")]
        cues = [{"start": 0.0, "end": 1.0, "text": "오늘의 장면을 음악으로 남겨요"},
                {"start": 1.0, "end": 2.0, "text": "A quiet moment, a moving canvas"}]
        source = Source(name="가사", source_type=SourceType.LYRICS)
        release = ReleaseInfo("0.0.0", "v0.0.0", "UI preview", "", "", "https://example.com")
        candidate = AudioImportCandidate(tracks[0])
        image_path = data / "canvas.png"
        window.canvas.grab().save(str(image_path))
        settings = window.settings_service.current
        factories = {
            "AboutDialog": (translator, None, data),
            "AudioMetadataDialog": ([candidate], translator),
            "AutoMixEditorDialog": (window,),
            "ColorEditorDialog": (QColor("#B4CDC3"), source, translator, "색상"),
            "ContentPreviewDialog": (str(image_path), "image", True),
            "CrashReportDialog": ("OSError", "파일을 열 수 없습니다.", "Example details", None, True),
            "ExportCompleteDialog": (data / "video.mp4", translator),
            "ExportPreviewDialog": (window.canvas.scene_model, tracks, translator),
            "ExportProgressDialog": (),
            "ExportSettingsDialog": (settings, 3, 360.0, translator, data / "video.mp4"),
            "FFmpegInstallProgressDialog": (True,),
            "HelpDialog": (translator,),
            "LrcGeneratorDialog": ([], translator),
            "LrcShortcutsDialog": (translator,),
            "LyricsAnimationDialog": (source, translator),
            "LyricsCompareDialog": (cues, cues, "current.lrc", "incoming.lrc", translator),
            "LyricsLineStyleDialog": (source, translator),
            "LyricsSearchDialog": (tracks, translator),
            "M3uImportDialog": ([candidate], data / "playlist.m3u8", [], translator),
            "MissingMediaDialog": ([], translator),
            "Mp3MetadataEditorDialog": (translator,),
            "NewProjectDialog": (translator,),
            "PlaylistExportDialog": (data, translator),
            "DesignPresetDialog": (translator,),
            "PreviewLoadingDialog": (["캔버스 준비", "오디오 준비", "미리보기 열기"], True),
            "ProjectCrashReportDialog": dict(project_path="Example.pvsproj", stage="open", exception_type="OSError",
                exception_message="파일을 열 수 없습니다.", cause_type="OSError", cause_message="Example",
                guidance="파일 경로를 확인하세요.", report_text="Example details", log_path=str(data), korean=True),
            "ProjectSettingsDialog": (window.project_settings, translator, window.canvas.grab()),
            "SettingsDialog": (settings, translator.language, Theme.DARK, translator),
            "ShortcutsDialog": (translator,),
            "StartupDialog": (translator, window.recent_projects),
            "TextEditorDialog": ("제목\n{track_title}", translator),
            "TrackDetailsDialog": (tracks[0], translator),
            "TrackOrderDialog": (tracks, translator),
            "TtmlRowsDialog": (cues, translator),
            "UpdateAvailableDialog": (release, "0.0.0", True, False),
            "UpdateDownloadDialog": (release, True),
            "VideoSourceDialog": (Source(name="영상", source_type=SourceType.VIDEO), True),
            "GuideDialog": (MAIN_GUIDE, MAIN_GUIDE_TITLE, True),
        }

        def save(widget, name):
            widget.show()
            QTest.qWait(70)
            if not widget.grab().save(str(output / f"{name}.png")):
                raise RuntimeError(f"Could not save {name}")
            results.append({"screen": name, "size": [widget.width(), widget.height()]})

        if args.phase7_only:
            try:
                report = capture_phase7(window, tracks, data, save, results, app)
            finally:
                window.project_session.dirty = False
                window.close()
                window.deleteLater()
                app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                app.processEvents()
            (output / "manifest.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
            print(json.dumps({"captures": len(results), "missing": report["missing"], "errors": report["errors"]}))
            return int(audit_failed(report))

        save(window, "editor-empty")
        from app.ui.launch_splash import LaunchSplash
        splash = LaunchSplash("Music Motion Studio", "UI audit", app.windowIcon())
        splash.set_status("작업 공간을 준비하는 중…", "Preparing the workspace…", 75)
        save(splash, "launch-splash")
        splash.close()
        window.playlist_service.add_tracks(tracks)
        for index in range(window.left_tabs.count()):
            window.left_tabs.setCurrentIndex(index)
            save(window, f"editor-left-{index}")
        window.left_tabs.setCurrentIndex(0)
        window.bottom_tabs.setCurrentIndex(1)
        save(window, "editor-timeline")
        window.bottom_tabs.setCurrentIndex(0)
        window.resize(1100, 720)
        save(window, "editor-small")
        window.resize(1440, 900)
        for source_type in SourceType:
            sample = Source(name=source_type.value, source_type=source_type)
            window.store.add(sample)
            window.store.select(sample.id)
            for index in range(window.inspector.property_tabs.count()):
                window.inspector.property_tabs.setCurrentIndex(index)
                save(window.inspector, f"inspector-{source_type.value}-{index}")
            window.store.remove(sample.id)

        captured = set()
        for path in sorted((ROOT / "app/dialogs").glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            names = [node.name for node in tree.body if isinstance(node, ast.ClassDef)
                     and node.name in factories]
            if not names:
                continue
            module = importlib.import_module(f"app.dialogs.{path.stem}")
            for name in names:
                dialog = None
                try:
                    cls = getattr(module, name)
                    args = factories[name]
                    kwargs = args if isinstance(args, dict) else {}
                    if name == "ExportPreviewDialog":
                        kwargs = {"preferred_backend": "cpu"}
                    dialog = cls(**kwargs) if isinstance(args, dict) else cls(*args, **kwargs)
                    save(dialog, name)
                    if name == "StartupDialog":
                        from app.services.project_service import ProjectService
                        project_path = data / "Evening.pvsproj"
                        ProjectService.save(project_path, window._project_document())
                        window.recent_projects.add(project_path)
                        save(dialog, "StartupDialog-recent")
                    for tabs in dialog.findChildren(QTabWidget):
                        if tabs.isVisible() and tabs.count() > 1:
                            for index in range(tabs.count()):
                                tabs.setCurrentIndex(index)
                                save(dialog, f"{name}-{tabs.objectName() or 'tabs'}-{index}")
                    captured.add(name)
                except Exception as error:
                    results.append({"screen": name, "error": f"{type(error).__name__}: {error}"})
                finally:
                    if dialog is not None:
                        if name == "ExportPreviewDialog":
                            dialog.close()  # releases preview workers in closeEvent
                        else:
                            dialog.reject()
                        dialog.deleteLater()
                    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                    app.processEvents()
        window.project_session.dirty = False
        window.close()
        window.deleteLater()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        expected = set()
        for path in (ROOT / "app/dialogs").glob("*.py"):
            for node in ast.parse(path.read_text(encoding="utf-8")).body:
                if isinstance(node, ast.ClassDef) and node.name != "AdaptiveDialog" and any(
                    ast.unparse(base) in {"QDialog", "AdaptiveDialog"} for base in node.bases
                ):
                    expected.add(node.name)
        report = audit_report(results, expected, captured)
        (output / "manifest.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        print(json.dumps({"images": len(results) - len(report["errors"]), "dialogs": len(captured),
                          "missing": report["missing"], "errors": report["errors"]}))
    return int(audit_failed(report))


if __name__ == "__main__":
    raise SystemExit(main())
