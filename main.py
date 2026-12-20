"""Application entry point for Music Motion Studio."""

from __future__ import annotations

import os
import sys
from pathlib import Path
import shutil
import threading
from typing import TYPE_CHECKING

# Source/debug launches require the Rust compiler, Cargo and a matching
# compiled extension. End-user PyInstaller executables never need Rust.
if __name__ == "__main__" and not getattr(sys, "frozen", False):
    from scripts.rust_prerequisites import (
        RustPrerequisiteError, ensure_gpu_export_worker, require_developer_environment,
    )

    try:
        require_developer_environment()
        ensure_gpu_export_worker()
    except RustPrerequisiteError as error:
        raise SystemExit(f"[Music Motion Studio development] {error}") from error
    # Developer runs use the already-verified Rust export path by default.
    # Packaged releases keep their separately controlled default.
    os.environ.setdefault("PLAYLIST_CANVAS_ENABLE_RUST_EXPORT_ANALYSIS", "1")

from PySide6.QtCore import QSettings, QStandardPaths, QTimer
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QMessageBox

from app import LEGACY_PRODUCT_NAMES, PRODUCT_NAME, __version__
from app.ui.launch_splash import LaunchSplash
from app.utils.logging_setup import configure_logging, install_exception_hook

if TYPE_CHECKING:
    from app.ui.main_window import MainWindow


def project_path_from_arguments(arguments: list[str]) -> Path | None:
    """Return the first existing project passed by Explorer or the command line."""
    from app.services.project_persistence_service import is_project_path

    for argument in arguments:
        if not argument or argument.startswith("-"):
            continue
        candidate = Path(argument).expanduser()
        if not is_project_path(candidate):
            continue
        try:
            if candidate.is_file():
                return candidate.resolve()
        except OSError:
            continue
    return None


def open_initial_workspace(
    window: "MainWindow", launch_project: Path | None,
    *, update_recovery: Path | None = None,
) -> bool:
    """Open an Explorer target directly or fall back to the startup chooser."""
    if update_recovery is not None:
        window._offer_recovery(snapshot_path=update_recovery, confirm=False)
        return True
    if launch_project is not None:
        # Even a failed load keeps the initialized editor open; MainWindow shows
        # its recoverable project crash report and preserves the workspace.
        window.open_project_path(launch_project)
        return True
    return window.show_startup_dialog()


def _configure_product_identity(application: QApplication) -> None:
    """Apply the new brand and migrate settings/recoveries from the old name."""
    legacy_roots: list[Path] = []
    for name in LEGACY_PRODUCT_NAMES:
        application.setApplicationName(name)
        application.setOrganizationName(name)
        legacy_roots.append(Path(QStandardPaths.writableLocation(
            QStandardPaths.StandardLocation.AppLocalDataLocation
        )))

    application.setApplicationName(PRODUCT_NAME)
    application.setApplicationDisplayName(PRODUCT_NAME)
    application.setOrganizationName(PRODUCT_NAME)
    current_data = Path(QStandardPaths.writableLocation(
        QStandardPaths.StandardLocation.AppLocalDataLocation
    ))

    current = QSettings()
    migration_key = "migration/music_motion_studio_brand"
    if current.value(migration_key, False, bool):
        return
    # Prefer the most recent brand, then fill any gaps from the original name.
    # User choices already made in Music Motion Studio always win.
    for name in LEGACY_PRODUCT_NAMES:
        legacy = QSettings(QSettings.defaultFormat(), QSettings.Scope.UserScope, name, name)
        for key in legacy.allKeys():
            if not current.contains(key):
                current.setValue(key, legacy.value(key))

    current_recoveries = current_data / "recoveries"
    for legacy_data in legacy_roots:
        legacy_recoveries = legacy_data / "recoveries"
        if not legacy_recoveries.is_dir() or legacy_recoveries == current_recoveries:
            continue
        try:
            current_recoveries.mkdir(parents=True, exist_ok=True)
            for snapshot in legacy_recoveries.glob("*.recovery.json"):
                target = current_recoveries / snapshot.name
                if not target.exists():
                    shutil.copy2(snapshot, target)
        except OSError:
            # Leave the original intact and retry migration on the next launch.
            return
    current.setValue(migration_key, True)
    current.sync()


def choose_startup_mode(application: QApplication, *, smoke_test: bool = False,
                        force_safe_mode: bool = False) -> bool:
    """Prompt after an unclean exit. Return True for this session's safe mode.

    This is not a new crash: no traceback is generated or saved. 'Normal'
    preserves current settings; 'Safe' changes only temporary runtime flags.
    """
    if force_safe_mode:
        application.setProperty("safe_mode", True)
        return True
    application.setProperty("safe_mode", False)
    if smoke_test or not bool(application.property("previous_abnormal_shutdown")):
        return False
    dialog = QMessageBox()
    dialog.setIcon(QMessageBox.Icon.Warning)
    dialog.setWindowTitle("이전 실행이 비정상 종료됨 / Previous shutdown")
    dialog.setText(
        "이전 실행이 정상적으로 종료되지 않았습니다.\\n"
        "안전 모드로 시작할까요?\\n\\n"
        "The previous session did not close normally. Start in Safe Mode?"
    )
    dialog.setInformativeText(
        "안전 모드에서는 CPU 미리보기를 사용하고 자동 업데이트 확인과 "
        "백그라운드 분석을 일시 중지합니다. 프로젝트와 저장된 설정은 변경하지 않습니다.\\n\\n"
        "Safe Mode uses CPU preview and suspends automatic updates and background analysis."
    )
    safe_button = dialog.addButton(
        "안전 모드로 실행 / Safe Mode", QMessageBox.ButtonRole.AcceptRole
    )
    normal_button = dialog.addButton(
        "일반 모드로 실행 / Normal Mode", QMessageBox.ButtonRole.RejectRole
    )
    dialog.setDefaultButton(safe_button)
    dialog.exec()
    # Esc/close is treated as the conservative safe choice, never silent exit.
    enabled = dialog.clickedButton() is not normal_button
    application.setProperty("safe_mode", enabled)
    return enabled


def main() -> int:
    """Create and run the Qt application."""
    if len(sys.argv) > 1 and sys.argv[1] == "--native-gpu-export":
        # The same explicit developer CLI verifies the frozen bundle without
        # changing editor settings or relying on a source-tree executable.
        from tools.native_gpu_full_export import main as native_export_main
        return native_export_main(sys.argv[2:])
    configure_logging()
    launch_project = project_path_from_arguments(sys.argv[1:])
    update_recovery = None
    if "--resume-update" in sys.argv:
        index = sys.argv.index("--resume-update")
        if index + 1 < len(sys.argv):
            update_recovery = Path(sys.argv[index + 1])
    application = QApplication(sys.argv)
    _configure_product_identity(application)
    application.setApplicationVersion(__version__)
    resource_root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    icon_path = resource_root / "app" / "resources" / "app_icon.ico"
    icon = QIcon(str(icon_path)) if icon_path.is_file() else None
    if icon is not None:
        application.setWindowIcon(icon)
    # Paint a loading window before the heavy UI modules are even imported,
    # so launching gives immediate feedback; it closes once the editor is up.
    splash = LaunchSplash(PRODUCT_NAME, __version__, icon)
    splash.show()
    splash.set_status("프로그램을 불러오는 중…", "Loading the application…", 10)
    install_exception_hook()
    # Ask before constructing hardware-backed widgets and restoring projects.
    # A forced stop is expected to leave a marker, not a new Python exception.
    prompt_needed = (application.property("previous_abnormal_shutdown")
                     and "--smoke-test" not in sys.argv and "--safe-mode" not in sys.argv)
    if prompt_needed:
        # Hiding the splash momentarily leaves no application windows. Keep
        # Qt from interpreting that transition as an app shutdown.
        application.setQuitOnLastWindowClosed(False)
        splash.hide()
    try:
        safe_mode = choose_startup_mode(
            application, smoke_test="--smoke-test" in sys.argv,
            force_safe_mode="--safe-mode" in sys.argv,
        )
    finally:
        if prompt_needed:
            splash.show()
            application.setQuitOnLastWindowClosed(True)
    from app.utils.temp_cleanup import sweep_stale_temp_dirs
    from app.services.project_service import ProjectService

    if not safe_mode:
        threading.Thread(target=sweep_stale_temp_dirs, daemon=True).start()
        threading.Thread(target=ProjectService.cleanup_cache, daemon=True).start()
    splash.set_status("분석 환경을 준비하는 중…", "Preparing audio analysis…", 30)
    from app.automix.cache import cache_directories, prune_caches

    # Imports stay on this thread: a daemon thread still importing when the
    # app quits hung interpreter shutdown. The thread only touches files.
    if not safe_mode:
        threading.Thread(target=prune_caches, args=(cache_directories(),), daemon=True).start()
    splash.set_status("편집 도구를 불러오는 중…", "Loading editing tools…", 50)
    from app.ui.main_window import MainWindow

    splash.set_status("작업 공간을 준비하는 중…", "Preparing the workspace…", 75)
    window = MainWindow()
    splash.set_status("편집 화면을 여는 중…", "Opening the editor…", 90)
    window.show()
    splash.set_status("준비 완료", "Ready", 100)
    splash.finish(window)
    if "--smoke-test" in sys.argv:
        if getattr(sys, "frozen", False):
            # Exercise the production resolver inside the installed app, not
            # a source checkout or PATH. This is not a GPU rendering test.
            from app.renderer.native_project_export import resolve_native_executable, NATIVE_EXECUTABLE
            expected = (Path(sys._MEIPASS) / "native" / NATIVE_EXECUTABLE).resolve()
            if resolve_native_executable() != expected:
                raise RuntimeError("Frozen smoke did not resolve the bundled render engine")
        QTimer.singleShot(0, application.quit)
        return application.exec()
    window.set_project_open(False)
    if not safe_mode:
        window.schedule_automatic_update_check()
    from app.dialogs.welcome_dialog import MAIN_GUIDE, MAIN_GUIDE_TITLE, WELCOME_KEY, GuideDialog, first_time

    if update_recovery is None and first_time(WELCOME_KEY):
        GuideDialog(MAIN_GUIDE, MAIN_GUIDE_TITLE, window.translator.is_korean, window).exec()
    if not open_initial_workspace(window, launch_project, update_recovery=update_recovery):
        window.set_project_open(False)
    window.check_ffmpeg_availability()
    return application.exec()


if __name__ == "__main__":
    from multiprocessing import freeze_support

    freeze_support()
    raise SystemExit(main())
