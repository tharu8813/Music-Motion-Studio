"""GUI-thread update discovery and verified download coordination."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, QSettings, QStandardPaths, QTimer
from PySide6.QtWidgets import QMessageBox

from app import __version__
from app.dialogs.update_dialogs import UpdateAvailableDialog, UpdateDownloadDialog
from app.services.update_service import GitHubUpdateService, ReleaseInfo, normalized_version
from app.services.update_worker import UpdateCheckWorker, UpdateDownloadWorker

if TYPE_CHECKING:
    from app.ui.main_window import MainWindow

LOGGER = logging.getLogger(__name__)


class UpdateDownloadCoordinator(QObject):
    """Own discovery/download workers; MainWindow retains installer handoff."""

    def __init__(self, window: MainWindow) -> None:
        super().__init__(window)
        self.window = window
        self._update_service = GitHubUpdateService()
        self._update_check_worker: UpdateCheckWorker | None = None
        self._update_check_manual = False
        self._update_check_reinstall = False
        self._close_after_update_check = False
        self._update_download_worker: UpdateDownloadWorker | None = None
        self._update_download_dialog: UpdateDownloadDialog | None = None
        self._downloaded_update_path: Path | None = None

    def schedule_automatic_update_check(self) -> None:
        """Check once after startup without delaying project selection or first paint."""
        # Keep automatic and manual requests on the same window entry point.
        QTimer.singleShot(1200, self, lambda: self.window._check_for_updates(manual=False))

    def _check_for_updates(self, manual: bool, reinstall: bool = False) -> None:
        """Request the latest stable GitHub Release on a background thread.

        ``reinstall`` (Settings → Maintenance) downloads its Setup whatever its version.
        """
        if self.window._pending_update_installer is not None or self.window._update_install_authorized:
            return
        if self._update_check_worker is not None:
            if manual:
                self.window.statusBar().showMessage(
                    "이미 업데이트를 확인하고 있습니다."
                    if self.window.translator.is_korean else
                    "An update check is already in progress.",
                    4000,
                )
            return
        if self._update_download_worker is not None:
            return
        self._update_check_manual = manual
        self._update_check_reinstall = reinstall
        self.window.check_updates_action.setEnabled(False)
        if manual:
            self.window.statusBar().showMessage(
                "GitHub에서 최신 버전을 확인하는 중입니다…"
                if self.window.translator.is_korean else
                "Checking GitHub for the latest version…"
            )
        worker = UpdateCheckWorker(self._update_service)
        worker.setParent(self)
        self._update_check_worker = worker
        worker.release_found.connect(self._update_release_found)
        worker.failed.connect(self._update_check_failed)
        worker.finished.connect(self._update_check_finished)
        korean = self.window.translator.is_korean
        self.window.activity_progress.begin(
            "update_check",
            "업데이트 확인" if korean else "Checking for updates",
            detail="GitHub 릴리즈 확인 중" if korean else "Checking GitHub releases",
        )
        worker.start()

    def _update_release_found(self, release: ReleaseInfo) -> None:
        """Compare versions, honor automatic dismissal, and show release notes."""
        if self._close_after_update_check:
            return  # the user is closing; don't pop release notes on the way out
        manual = self._update_check_manual
        korean = self.window.translator.is_korean
        if self._update_check_reinstall:
            if release.can_install:
                self._start_update_download(release)
            else:
                QMessageBox.warning(
                    self.window,
                    "강제 재설치" if korean else "Force reinstall",
                    "최신 릴리즈에 검증된 Setup 파일이 없어 재설치할 수 없습니다."
                    if korean else
                    "The latest release has no verified Setup file, so it cannot be reinstalled.",
                )
            return
        try:
            release_version = normalized_version(release.version)
            current_version = normalized_version(__version__)
        except Exception as error:
            self._update_check_failed(str(error))
            return
        if current_version > release_version:
            QMessageBox.warning(
                self.window,
                "버전 확인 경고" if korean else "Version check warning",
                (
                    f"현재 프로그램 버전({__version__})이 GitHub 최신 릴리즈"
                    f"({release.version})보다 높습니다.\n"
                    "개발 또는 아직 공개되지 않은 빌드일 수 있으며 업데이트는 실행하지 않습니다."
                )
                if korean else
                (
                    f"The installed version ({__version__}) is newer than the latest "
                    f"GitHub release ({release.version}).\n"
                    "This may be a development or not-yet-published build. No update will run."
                ),
            )
            return
        if current_version == release_version:
            if manual:
                UpdateAvailableDialog(
                    release, __version__, korean, False, self.window, up_to_date=True,
                ).exec()
            return

        settings = QSettings()
        skipped = str(settings.value("updates/skipped_release_tag", "") or "")
        if not manual and skipped == release.tag_name:
            return
        dialog = UpdateAvailableDialog(release, __version__, korean, not manual, self.window)
        if dialog.exec() != dialog.DialogCode.Accepted:
            if not manual:
                settings.setValue("updates/skipped_release_tag", release.tag_name)
                settings.sync()
            return
        settings.remove("updates/skipped_release_tag")
        settings.sync()
        self._start_update_download(release)

    def _update_check_failed(self, message: str) -> None:
        """Keep automatic network failures quiet but explain manual failures."""
        LOGGER.warning("Update check failed: %s", message)
        if self._update_check_manual and not self._close_after_update_check:
            korean = self.window.translator.is_korean
            QMessageBox.warning(
                self.window,
                "업데이트 확인 실패" if korean else "Update check failed",
                f"최신 릴리즈를 확인하지 못했습니다.\n\n{message}"
                if korean else f"Could not check the latest release.\n\n{message}",
            )

    def _update_check_finished(self) -> None:
        self.window.activity_progress.finish("update_check")
        self.window.check_updates_action.setEnabled(True)
        self.window.statusBar().clearMessage()
        if self._update_check_worker:
            self._update_check_worker.deleteLater()
        self._update_check_worker = None
        if self._close_after_update_check:
            self._close_after_update_check = False
            QTimer.singleShot(0, self.window.close)

    def _start_update_download(self, release: ReleaseInfo) -> None:
        """Download the selected GitHub Setup into the per-user update directory."""
        if not release.can_install or self._update_download_worker is not None:
            return
        data_root = QStandardPaths.writableLocation(
            QStandardPaths.StandardLocation.AppLocalDataLocation
        )
        target = Path(data_root or Path.cwd() / ".app-data") / "updates"
        korean = self.window.translator.is_korean
        dialog = UpdateDownloadDialog(release, korean, self.window)
        worker = UpdateDownloadWorker(self._update_service, release, target)
        worker.setParent(self)
        self._update_download_dialog = dialog
        self._update_download_worker = worker
        self._downloaded_update_path = None
        worker.progress.connect(dialog.update_progress)
        worker.progress.connect(
            lambda fraction, message: self.window.activity_progress.update(
                "update_download", fraction, message,
            )
        )
        worker.succeeded.connect(self._update_download_succeeded)
        worker.failed.connect(self._update_download_failed)
        worker.cancelled.connect(self._update_download_cancelled)
        worker.finished.connect(self._update_download_finished)
        dialog.cancel_requested.connect(worker.cancel)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        self.window.activity_progress.begin(
            "update_download",
            "업데이트 다운로드" if korean else "Downloading update",
            detail=release.version,
        )
        worker.start()

    def _update_download_succeeded(self, path: Path) -> None:
        self._downloaded_update_path = Path(path)
        if self._update_download_dialog:
            self._update_download_dialog.complete(True)
            self._update_download_dialog = None

    def _update_download_failed(self, message: str) -> None:
        LOGGER.error("Update download failed: %s", message)
        if self._update_download_dialog:
            self._update_download_dialog.complete(False)
            self._update_download_dialog = None
        korean = self.window.translator.is_korean
        QMessageBox.critical(
            self.window,
            "업데이트 다운로드 실패" if korean else "Update download failed",
            f"Setup을 안전하게 다운로드하지 못했습니다.\n\n{message}"
            if korean else f"The Setup file could not be downloaded safely.\n\n{message}",
        )

    def _update_download_cancelled(self) -> None:
        if self._update_download_dialog:
            self._update_download_dialog.complete(False)
            self._update_download_dialog = None
        self.window.statusBar().showMessage(
            "업데이트 다운로드를 취소했습니다."
            if self.window.translator.is_korean else
            "Update download cancelled.",
            5000,
        )

    def _update_download_finished(self) -> None:
        self.window.activity_progress.finish("update_download")
        path = self._downloaded_update_path
        self._downloaded_update_path = None
        worker = self._update_download_worker
        release = worker.release if worker is not None else None
        if worker is not None:
            worker.deleteLater()
        self._update_download_worker = None
        if path is not None and release is not None:
            self.window._pending_update_installer = path
            QTimer.singleShot(0, self.window, lambda: self.window._launch_update_setup(
                path, release.asset_size, release.asset_sha256,
            ))

