"""End-to-end video export timer is accurate and records at most once."""
from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch
from pathlib import Path
from app.renderer.ffmpeg_renderer import RenderResult

from app.controllers.export_controller import ExportOrchestrator


class VideoExportWallTimerTests(unittest.TestCase):
    def test_records_elapsed_time_once_and_resets(self) -> None:
        orchestrator = ExportOrchestrator.__new__(ExportOrchestrator)
        orchestrator._video_export_started_at = 100.0
        with patch("app.utils.performance.ENABLED", True), \
                patch("app.utils.performance.PROFILE.observe") as observe, \
                patch("app.controllers.export_controller.monotonic", return_value=127.25):
            orchestrator.record_video_export_total_wall_time(completed=True)
            orchestrator.record_video_export_total_wall_time(completed=True)
        self.assertEqual(observe.call_count, 2)
        observe.assert_any_call("export.total_wall_seconds", 27.25)
        observe.assert_any_call("export.completed_wall_seconds", 27.25)
        self.assertIsNone(orchestrator._video_export_started_at)

    def test_cancelled_video_export_is_recorded_as_incomplete(self) -> None:
        orchestrator = ExportOrchestrator.__new__(ExportOrchestrator)
        orchestrator._video_export_started_at = 40.0
        with patch("app.utils.performance.ENABLED", True), \
                patch("app.utils.performance.PROFILE.observe") as observe, \
                patch("app.controllers.export_controller.monotonic", return_value=46.0):
            orchestrator.record_video_export_total_wall_time()
        observe.assert_any_call("export.total_wall_seconds", 6.0)
        observe.assert_any_call("export.incomplete_wall_seconds", 6.0)

    def test_does_not_record_audio_only_or_preflight_rejection(self) -> None:
        orchestrator = ExportOrchestrator.__new__(ExportOrchestrator)
        orchestrator._video_export_started_at = None
        with patch("app.utils.performance.ENABLED", True), \
                patch("app.utils.performance.PROFILE.observe") as observe:
            orchestrator.record_video_export_total_wall_time()
        observe.assert_not_called()

    def test_profiling_disabled_does_not_allocate_measurements(self) -> None:
        orchestrator = ExportOrchestrator.__new__(ExportOrchestrator)
        orchestrator._video_export_started_at = 50.0
        with patch("app.utils.performance.ENABLED", False), \
                patch("app.utils.performance.PROFILE.observe") as observe:
            orchestrator.record_video_export_total_wall_time()
        observe.assert_not_called()
        self.assertIsNone(orchestrator._video_export_started_at)


class ExportTerminalCleanupTests(unittest.TestCase):
    def test_success_notification_errors_keep_committed_result(self):
        window = MagicMock()
        controller = ExportOrchestrator(window)
        result = RenderResult(Path("complete.mp4"), 1)
        dialog = window._export_dialog
        dialog.complete.side_effect = RuntimeError("dialog failure")
        window.statusBar.return_value.showMessage.side_effect = RuntimeError("status failure")
        with self.assertLogs("app.controllers.export_terminal_coordinator", level="ERROR") as logs:
            controller.succeeded(result)
        self.assertIs(window._pending_export_result, result)
        self.assertEqual(window._active_export_output_path, result.output_path)
        self.assertIsNone(window._export_dialog)
        window._notify_export_stage.assert_called_once_with("Complete")
        self.assertEqual(len(logs.records), 2)

    def test_cleanup_failures_do_not_block_other_cleanup_or_completion(self):
        for completed in (True, False):
            with self.subTest(completed=completed):
                window = MagicMock()
                controller = ExportOrchestrator(window)
                result = RenderResult(Path("complete.mp4"), 1) if completed else None
                window._pending_export_result = result
                controller.record_video_export_total_wall_time = MagicMock(side_effect=RuntimeError("timing"))
                window._clear_export_frame_staging.side_effect = OSError("locked staging")
                controller.clear_audio_staging = MagicMock()
                controller.show_complete_dialog = MagicMock()
                with patch("app.utils.performance.save", side_effect=OSError("profile")), patch(
                    "app.controllers.export_terminal_coordinator.QTimer.singleShot",
                    side_effect=lambda delay, action: action(),
                ), self.assertLogs("app.controllers.export_terminal_coordinator", level="ERROR") as logs:
                    controller.finished()
                self.assertEqual(len(logs.records), 3)
                self.assertIsNone(window._pending_export_result)
                controller.record_video_export_total_wall_time.assert_called_once_with(completed=completed)
                window.activity_progress.finish.assert_called_once_with("export")
                window._unlock_main_form_after_export.assert_called_once()
                controller.clear_audio_staging.assert_called_once()
                window._release_render_worker.assert_called_once()
                window._resume_close_after_export_cancel.assert_called_once()
                if completed:
                    controller.show_complete_dialog.assert_called_once_with(result)
                else:
                    controller.show_complete_dialog.assert_not_called()
                    self.assertIsNone(window._active_export_output_path)


    def test_deferred_release_cannot_delete_replacement_render_worker(self):
        window = MagicMock()
        controller = ExportOrchestrator(window)
        old_worker = MagicMock()
        replacement = MagicMock()
        window._render_worker = old_worker
        window._pending_export_result = None
        controller.clear_audio_staging = MagicMock()
        with patch("app.utils.performance.save"), patch(
            "app.controllers.export_terminal_coordinator.QTimer.singleShot"
        ) as schedule:
            controller.finished()
        callback = schedule.call_args_list[0].args[1]
        window._render_worker = replacement
        callback()
        window._release_render_worker.assert_not_called()
        self.assertIs(window._render_worker, replacement)
        window._render_worker = old_worker
        callback()
        window._release_render_worker.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
