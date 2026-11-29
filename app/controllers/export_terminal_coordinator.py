"""Terminal export presentation and deferred worker cleanup.

The orchestrator retains render preparation and scheduling. This coordinator
handles committed outcomes, independent cleanup steps and completion UI.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QMessageBox

from app.dialogs.export_complete_dialog import ExportCompleteDialog
from app.renderer.ffmpeg_renderer import RenderResult
from app.services.export_formats import is_audio_export

if TYPE_CHECKING:
    from app.controllers.export_controller import ExportOrchestrator

LOGGER = logging.getLogger(__name__)


class ExportTerminalCoordinator:
    def __init__(self, orchestrator: ExportOrchestrator) -> None:
        self.orchestrator = orchestrator
        self.window = orchestrator.window

    # -- completion handlers -----------------------------------------------

    @staticmethod
    def _finish_step(name, action) -> None:
        """Attempt independent terminal UI work even if another step failed."""
        try:
            action()
        except Exception:
            LOGGER.exception("Export terminal step failed: %s", name)

    def succeeded(self, result: RenderResult) -> None:
        """Present a completed background export without losing its result."""
        window = self.window
        # Record the committed result before optional UI notifications.
        window._active_export_output_path = result.output_path
        window._pending_export_result = result
        dialog, window._export_dialog = window._export_dialog, None
        if dialog:
            self._finish_step("close successful progress dialog", lambda: dialog.complete(True))

        def show_status():
            korean = window.translator.is_korean
            media = ("오디오" if korean else "Audio") if is_audio_export(result.output_path) else ("영상" if korean else "Video")
            message = f"{media} 생성 완료: {result.output_path}" if korean else f"{media} created: {result.output_path}"
            window.statusBar().showMessage(message, 7000)

        self._finish_step("show success status", show_status)
        self._finish_step("notify completion", lambda: window._notify_export_stage("Complete"))

    def failed(self, message: str) -> None:
        """Show FFmpeg failure details reported by the worker thread."""
        window = self.window
        LOGGER.error("Video export failed: %s", message)
        if window._export_dialog:
            window._export_dialog.complete(False)
            window._export_dialog = None
        korean = window.translator.is_korean
        window._pending_export_result = None
        self.orchestrator.notify_problem(message)
        QMessageBox.critical(window, "내보내기 오류" if korean else "Export error", message)
        window.statusBar().showMessage(message, 7000)

    def cancelled(self) -> None:
        """Close the progress window after safe cancellation and temp cleanup."""
        window = self.window
        if window._export_dialog:
            window._export_dialog.complete(False)
            window._export_dialog = None
        message = "내보내기를 취소했습니다." if window.translator.is_korean else "Export cancelled."
        window._pending_export_result = None
        self.orchestrator.notify_problem(message, cancelled=True)
        window.statusBar().showMessage(message, 5000)

    def finished(self) -> None:
        """Release the UI export lock after any worker completion path."""
        window = self.window
        completed_result = window._pending_export_result
        window._pending_export_result = None
        self._finish_step("record export timing", lambda: self.orchestrator.record_video_export_total_wall_time(
            completed=completed_result is not None,
        ))
        self._finish_step("finish activity indicator", lambda: window.activity_progress.finish("export"))
        self._finish_step("unlock main form", window._unlock_main_form_after_export)
        self._finish_step("clear frame staging", window._clear_export_frame_staging)
        self._finish_step("clear audio staging", self.orchestrator.clear_audio_staging)
        worker = window._render_worker
        self._finish_step("schedule worker release", lambda: QTimer.singleShot(
            0, lambda: self._release_if_current(worker),
        ))
        self._finish_step("resume deferred close", window._resume_close_after_export_cancel)
        # Optional profiling must never block release or the completion dialog.
        from app.utils.performance import save as save_profile
        self._finish_step("save export profile", save_profile)
        if completed_result is not None:
            QTimer.singleShot(
                0,
                lambda result=completed_result: self.orchestrator.show_complete_dialog(
                    result,
                ),
            )
        else:
            window._active_export_output_path = None

    def show_complete_dialog(self, result: RenderResult) -> None:
        """Offer useful next actions only after the editor has been unlocked."""
        window = self.window
        dialog = ExportCompleteDialog(
            result.output_path, window.translator, window, validation=result.validation,
        )
        dialog.exec()
        export_again = dialog.export_again_requested
        window._active_export_output_path = None
        if export_again:
            QTimer.singleShot(0, window._export_video)

    def resume_close_after_cancel(self) -> None:
        """Continue a window-close request only after export resources stop."""
        window = self.window
        if not window._close_after_export_cancel:
            return
        window._close_after_export_cancel = False
        QTimer.singleShot(0, window.close)

    def _release_if_current(self, worker) -> None:
        """A deferred release must not delete a replacement worker."""
        if self.window._render_worker is worker:
            self.window._release_render_worker()

    def release_render_worker(self) -> None:
        """Delete the completed worker after its queued result signal is delivered."""
        window = self.window
        if window._render_worker:
            window._render_worker.deleteLater()
        window._render_worker = None
