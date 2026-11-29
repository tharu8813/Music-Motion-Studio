"""GUI-thread coordinator for managed FFmpeg installation and release discovery."""

from __future__ import annotations

from dataclasses import replace
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, QTimer
from PySide6.QtWidgets import QMessageBox, QWidget

from app.dialogs.ffmpeg_install_progress_dialog import FFmpegInstallProgressDialog
from app.ffmpeg.install_worker import FFmpegCatalogWorker, FFmpegInstallWorker
from app.ffmpeg.managed_installer import (
    FFmpegInstallError, FFmpegReleaseOption, ManagedFFmpegInstallation, ManagedFFmpegInstaller,
)

if TYPE_CHECKING:
    from app.dialogs.settings_dialog import SettingsDialog
    from app.ui.main_window import MainWindow

LOGGER = logging.getLogger(__name__)


class FFmpegManagementCoordinator(QObject):
    """Own catalog and installation workers, while preserving managed-install policy."""

    def __init__(self, window: MainWindow) -> None:
        super().__init__(window)
        self.window = window
        self._ffmpeg_install_worker: FFmpegInstallWorker | None = None
        self._ffmpeg_catalog_worker: FFmpegCatalogWorker | None = None
        self._ffmpeg_catalog_cache: tuple[
            list[FFmpegReleaseOption], ManagedFFmpegInstallation | None,
        ] | None = None
        self._close_after_ffmpeg_catalog_cancel = False
        self._ffmpeg_install_dialog: FFmpegInstallProgressDialog | None = None

    def _load_ffmpeg_catalog(
        self, settings_dialog: SettingsDialog, *, force: bool = False,
    ) -> None:
        """Fetch selectable versions and managed state away from the UI thread."""
        if force:
            self._ffmpeg_catalog_cache = None
        if self._ffmpeg_catalog_cache is not None:
            releases, current = self._ffmpeg_catalog_cache
            settings_dialog.set_managed_installation(current)
            settings_dialog.set_ffmpeg_catalog(releases)
            return
        if self._ffmpeg_catalog_worker is not None:
            return
        worker = FFmpegCatalogWorker(ManagedFFmpegInstaller())
        worker.setParent(self)
        self._ffmpeg_catalog_worker = worker
        worker.succeeded.connect(self._ffmpeg_catalog_succeeded)
        worker.failed.connect(self._ffmpeg_catalog_failed)
        worker.finished.connect(self._release_ffmpeg_catalog_worker)
        worker.start()

    def _ffmpeg_catalog_succeeded(
        self, payload: object,
    ) -> None:
        if not isinstance(payload, tuple) or len(payload) != 2:
            return
        releases, current = payload
        if not isinstance(releases, list) or not all(
            isinstance(release, FFmpegReleaseOption) for release in releases
        ):
            return
        installation = (
            current if isinstance(current, ManagedFFmpegInstallation) else None
        )
        self._ffmpeg_catalog_cache = (releases, installation)
        if self.window._settings_dialog is not None:
            self.window._settings_dialog.set_managed_installation(installation)
            self.window._settings_dialog.set_ffmpeg_catalog(releases)

    def _ffmpeg_catalog_failed(
        self, message: str, current: object,
    ) -> None:
        if self.window._settings_dialog is not None:
            self.window._settings_dialog.set_managed_installation(
                current if isinstance(current, ManagedFFmpegInstallation) else None
            )
            self.window._settings_dialog.set_ffmpeg_catalog_error(message)

    def _release_ffmpeg_catalog_worker(self) -> None:
        if self._ffmpeg_catalog_worker:
            self._ffmpeg_catalog_worker.deleteLater()
        self._ffmpeg_catalog_worker = None
        if self._close_after_ffmpeg_catalog_cancel:
            self._close_after_ffmpeg_catalog_cancel = False
            QTimer.singleShot(0, self.window.close)

    def _start_ffmpeg_install(
        self, settings_dialog: SettingsDialog,
        release: FFmpegReleaseOption | None = None, *, force: bool = False,
    ) -> None:
        """Install the selected checksum-verified build after required consent."""
        if self._ffmpeg_install_worker is not None:
            return
        release = release or settings_dialog.selected_ffmpeg_release
        korean = self.window.translator.is_korean
        if release is None:
            QMessageBox.warning(
                settings_dialog,
                "FFmpeg 버전 확인" if korean else "Select an FFmpeg version",
                "설치할 버전을 먼저 선택해 주세요."
                if korean else "Select a version to install first.",
            )
            return
        if not release.recommended and not self._confirm_ffmpeg_release(
            settings_dialog, release,
            "재설치" if korean and force else "설치" if korean else
            "Reinstall" if force else "Install",
        ):
            return
        settings_dialog.set_ffmpeg_installing(True)
        progress = FFmpegInstallProgressDialog(korean, settings_dialog)
        progress.set_busy(
            "Preparing download",
            f"GitHub에서 FFmpeg {release.series} ({release.build}) 설치를 준비하는 중입니다."
            if korean else
            f"Preparing FFmpeg {release.series} ({release.build}) from GitHub.",
        )
        worker = FFmpegInstallWorker(
            ManagedFFmpegInstaller(), release, force=force,
        )
        worker.setParent(self)
        self._ffmpeg_install_dialog = progress
        self._ffmpeg_install_worker = worker
        worker.progress.connect(progress.update_progress)
        worker.progress.connect(
            lambda stage, fraction, message: self.window.activity_progress.update(
                "ffmpeg_install", fraction, f"{stage} · {message}",
            )
        )
        worker.succeeded.connect(self._ffmpeg_install_succeeded)
        worker.failed.connect(self._ffmpeg_install_failed)
        worker.cancelled.connect(self._ffmpeg_install_cancelled)
        worker.finished.connect(self._ffmpeg_install_finished)
        progress.cancel_requested.connect(worker.cancel)
        # Show the application-modal child before starting the worker so every
        # other window is disabled and the first network request is visible.
        # QDialog.open() forces WindowModal for parented dialogs. show() keeps
        # the explicit ApplicationModal setting from the installer dialog.
        progress.show()
        progress.raise_()
        progress.activateWindow()
        self.window.activity_progress.begin(
            "ffmpeg_install",
            (f"FFmpeg {release.series} 재설치" if force else
             f"FFmpeg {release.series} 다운로드 및 설치") if korean else
            (f"Reinstalling FFmpeg {release.series}" if force else
             f"Downloading and installing FFmpeg {release.series}"),
            detail=(f"선택한 빌드: {release.build}" if korean else
                    f"Selected build: {release.build}"),
        )
        worker.start()

    def _confirm_ffmpeg_release(
        self, parent: QWidget, release: FFmpegReleaseOption, operation: str,
    ) -> bool:
        """Warn for non-recommended or destructive version operations with notes."""
        korean = self.window.translator.is_korean
        box = QMessageBox(parent)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(
            "비권장 FFmpeg 버전" if korean else "Non-recommended FFmpeg version"
        )
        box.setText(
            f"FFmpeg {release.series}은(는) 이 Music Motion Studio 패치의 권장 버전이 아닙니다."
            if korean else
            f"FFmpeg {release.series} is not recommended for this Music Motion Studio patch."
        )
        excerpt = release.notes[:1000]
        box.setInformativeText(
            f"호환성이나 내보내기 결과가 달라질 수 있습니다.\n\n패치/배포 내용:\n{excerpt}\n\n{operation}을 계속할까요?"
            if korean else
            f"Compatibility or export output may differ.\n\nPatch/release notes:\n{excerpt}\n\nContinue with {operation.lower()}?"
        )
        box.setDetailedText(release.notes)
        box.setStandardButtons(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        box.setDefaultButton(QMessageBox.StandardButton.No)
        return box.exec() == QMessageBox.StandardButton.Yes

    def _start_ffmpeg_update(self, settings_dialog: SettingsDialog) -> None:
        release = settings_dialog.recommended_ffmpeg_release
        if release is not None:
            # Updating always targets the app-tested version, so it intentionally
            # skips the non-recommended warning.
            self._start_ffmpeg_install(settings_dialog, release)

    def _start_ffmpeg_reinstall(self, settings_dialog: SettingsDialog) -> None:
        current = settings_dialog.managed_installation
        release = next((
            entry for entry in settings_dialog.ffmpeg_releases
            if current is not None and entry.series == current.series
        ), None)
        if current is None or release is None:
            return
        korean = self.window.translator.is_korean
        response = QMessageBox.question(
            settings_dialog,
            "FFmpeg 재설치" if korean else "Reinstall FFmpeg",
            (f"현재 관리 중인 FFmpeg {current.series or current.version}을(를) "
             "다시 다운로드하고 검증한 뒤 교체할까요?")
            if korean else
            (f"Download, verify, and replace the managed FFmpeg "
             f"{current.series or current.version}?"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if response == QMessageBox.StandardButton.Yes:
            self._start_ffmpeg_install(settings_dialog, release, force=True)

    def _delete_managed_ffmpeg(self, settings_dialog: SettingsDialog) -> None:
        current = settings_dialog.managed_installation
        if current is None:
            return
        korean = self.window.translator.is_korean
        response = QMessageBox.warning(
            settings_dialog,
            "FFmpeg 삭제" if korean else "Delete FFmpeg",
            "앱에서 관리하는 현재 FFmpeg를 삭제합니다. 삭제 후에는 다시 설치하기 전까지 영상을 내보낼 수 없습니다. 계속할까요?"
            if korean else
            "Delete the currently app-managed FFmpeg. Video export will be unavailable until it is installed again. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if response != QMessageBox.StandardButton.Yes:
            return
        try:
            removed = ManagedFFmpegInstaller().uninstall_current()
        except FFmpegInstallError as error:
            QMessageBox.critical(
                settings_dialog,
                "FFmpeg 삭제 오류" if korean else "Could not delete FFmpeg",
                str(error),
            )
            return
        if removed is None:
            return
        configured_text = self.window.settings_service.current.ffmpeg_path.strip()
        removed_was_active = False
        if configured_text:
            try:
                removed_was_active = (
                    Path(configured_text).resolve(strict=False)
                    == removed.executable.resolve(strict=False)
                )
            except OSError:
                removed_was_active = Path(configured_text) == removed.executable
        if removed_was_active:
            settings_dialog.ffmpeg_edit.clear()
            self.window.settings_service.save(replace(
                self.window.settings_service.current, ffmpeg_path=""
            ))
        settings_dialog.set_managed_installation(None)
        self._ffmpeg_catalog_cache = None
        QMessageBox.information(
            settings_dialog,
            "FFmpeg 삭제 완료" if korean else "FFmpeg deleted",
            "관리 설치본을 삭제했습니다. 필요하면 권장 버전을 다시 설치할 수 있습니다."
            if korean else
            "The managed installation was deleted. You can reinstall the recommended version when needed.",
        )

    def _ffmpeg_install_succeeded(self, installation: ManagedFFmpegInstallation) -> None:
        """Persist the verified managed executable as the active FFmpeg path."""
        if self._ffmpeg_install_dialog:
            self._ffmpeg_install_dialog.complete(True)
            self._ffmpeg_install_dialog = None
        self.window.settings_service.save(replace(
            self.window.settings_service.current, ffmpeg_path=str(installation.executable)
        ))
        if self.window._settings_dialog:
            self.window._settings_dialog.ffmpeg_edit.setText(str(installation.executable))
            self.window._settings_dialog.set_managed_installation(installation)
            self.window._settings_dialog.set_ffmpeg_installing(False)
            releases = list(self.window._settings_dialog.ffmpeg_releases)
            self._ffmpeg_catalog_cache = (
                (releases, installation) if releases else None
            )
        korean = self.window.translator.is_korean
        message = (
            f"FFmpeg {installation.version} 설치 및 검증 완료"
            if korean else f"FFmpeg {installation.version} installed and verified"
        )
        self.window.statusBar().showMessage(message, 7000)
        QMessageBox.information(
            self.window._settings_dialog or self.window,
            "FFmpeg 설치 완료" if korean else "FFmpeg installed", message
        )

    def _ffmpeg_install_failed(self, message: str) -> None:
        """Report a failed installation while retaining every prior installation intact."""
        LOGGER.error("Managed FFmpeg installation failed: %s", message)
        if self._ffmpeg_install_dialog:
            self._ffmpeg_install_dialog.complete(False)
            self._ffmpeg_install_dialog = None
        if self.window._settings_dialog:
            self.window._settings_dialog.set_ffmpeg_install_error(message)
        korean = self.window.translator.is_korean
        QMessageBox.warning(
            self.window._settings_dialog or self.window,
            "FFmpeg 설치 오류" if korean else "FFmpeg installation error", message
        )

    def _ffmpeg_install_cancelled(self) -> None:
        """Close the install UI after the worker has removed temporary download data."""
        if self._ffmpeg_install_dialog:
            self._ffmpeg_install_dialog.complete(False)
            self._ffmpeg_install_dialog = None
        if self.window._settings_dialog:
            self.window._settings_dialog.set_ffmpeg_installing(False)
        self.window.statusBar().showMessage(
            "FFmpeg 설치를 취소했습니다."
            if self.window.translator.is_korean else "FFmpeg installation cancelled.",
            5000,
        )

    def _ffmpeg_install_finished(self) -> None:
        """Release completed installer resources after queued outcome signals are handled."""
        self.window.activity_progress.finish("ffmpeg_install")
        QTimer.singleShot(0, self, self._release_ffmpeg_install_worker)

    def _release_ffmpeg_install_worker(self) -> None:
        if self._ffmpeg_install_worker:
            self._ffmpeg_install_worker.deleteLater()
        self._ffmpeg_install_worker = None

