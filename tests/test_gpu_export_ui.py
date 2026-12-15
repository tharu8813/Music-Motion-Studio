"""Actual controller/worker routing with mocked GPU and FFmpeg hardware."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import MagicMock, patch

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication, QMessageBox

from app.controllers.export_controller import ExportOrchestrator, _RetryExportOptions
from app.models.source import Source, SourceType
from app.renderer.render_worker import RenderWorker
from app.renderer.native_gpu_optimizations import NativeGpuOptimizations
from app.renderer.native_gpu_stream import NativeGpuPreflightError
from app.renderer.ffmpeg_renderer import (
    EncoderUnavailableError, FFmpegRenderer, RenderError, RenderSettings,
)
from app.services.app_settings_service import AppSettings
from tests.test_native_canvas_project_probe import project_fixture


class FakeWorker(QObject):
    progress = Signal(str, float, str)
    succeeded = Signal(object)
    failed = Signal(str)
    native_preflight_failed = Signal(str)
    native_encoder_resolved = Signal(str, object)
    cancelled = Signal()
    finished = Signal()
    storage_path_changed = Signal(str, object)

    def __init__(self, *args, **kwargs):
        super().__init__()
        self.cancel = kwargs["cancel_event"].set
        self.native_optimizations = kwargs.get("native_optimizations")
        self.start = MagicMock()
        self.isRunning = MagicMock(return_value=False)
        self.isFinished = MagicMock(return_value=False)


class Bridge(QObject):
    closed = Signal()
    def __init__(self, *args, **kwargs):
        super().__init__()
        self.close_count = 0

    def close(self):
        self.close_count += 1
        self.closed.emit()


class GpuUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.output = str(Path(self.directory.name) / "new.mp4")
        self.window = MagicMock()
        self.project = project_fixture()
        self.window._project_document.return_value = self.project
        self.controller = ExportOrchestrator(self.window)
        self.options = MagicMock()
        self.options.engine_combo.findData.return_value = 1
        self.options.app_settings = AppSettings(render_width=self.project.canvas.width,
                                                render_height=self.project.canvas.height)
        self.options.save_as_default = False
        self.options.output_path = Path(self.output)
        self.controller.finished = MagicMock()
        self.controller.succeeded = MagicMock()
        self.controller.failed = MagicMock()
        self.controller.cancelled = MagicMock()
        self.controller.start_storage_monitor = MagicMock()
        self.bridges = []
        self.bridge_kwargs = []

        def make_bridge(*args, **kwargs):
            source = Bridge()
            self.bridges.append(source)
            self.bridge_kwargs.append(kwargs)
            return source

        for target, value in (
            ("app.renderer.native_project_export.resolve_native_executable", MagicMock()),
            ("app.controllers.export_controller.ExportProgressDialog", MagicMock()),
            ("app.controllers.export_controller.RenderWorker", FakeWorker),
            ("app.renderer.native_project_frames.GuiProjectFrameSource", make_bridge),
        ):
            mocked = patch(target, value)
            mocked.start()
            self.addCleanup(mocked.stop)

    def start(self):
        self.assertTrue(self.controller.start_gpu_export(MagicMock(), [], self.output, self.options))
        return self.window._render_worker

    def close_bridge(self):
        self.bridges[-1].closed.emit()

    def test_rust_gpu_always_uses_single_automatic_profile_scoped_to_export(self):
        worker = self.start()
        auto = NativeGpuOptimizations.for_profile("automatic")
        self.assertEqual(worker.native_optimizations, auto)
        self.assertEqual(self.bridge_kwargs[-1]["optimizations"], auto)
        self.assertTrue(all((
            auto.pipelined, auto.partial_bands, auto.compact_bands,
            auto.reuse_layers, auto.parallel_bgra, auto.adaptive_bgra, auto.gpu_radial,
        )))

    def test_gpu_export_summary_localizes_the_active_encoding_settings(self):
        self.window.translator.is_korean = True
        worker = self.start()
        label = self.window._export_dialog.set_export_details.call_args.args[2]
        self.assertIn("자동 선택 (확인 중)", label)
        self.assertNotIn("NVENC", label)
        worker.native_encoder_resolved.emit("h264_nvenc", ())
        self.app.processEvents()
        label = self.window._export_dialog.set_export_details.call_args.args[2]
        self.assertIn("화질 자동 · 인코딩 속도 P3", label)
        self.assertNotIn("Encoding speed", label)

        self.window.translator.is_korean = False
        self.options.app_settings = AppSettings(video_codec="h264_nvenc", native_nvenc_cq=19, native_nvenc_preset="p5")
        self.start()
        label = self.window._export_dialog.set_export_details.call_args.args[2]
        self.assertIn("Quality CQ 19 · Encoding speed P5", label)
        self.assertNotIn("인코딩 속도", label)

    def test_explicit_cpu_and_automatic_pipe_show_actual_quality(self):
        self.window.translator.is_korean = False
        self.options.app_settings = AppSettings(video_codec="libx265", crf=23, preset="slow",
                                                native_nvenc_cq=19, native_nvenc_preset="p5")
        self.start()
        label = self.window._export_dialog.set_export_details.call_args.args[2]
        self.assertIn("Quality CRF 23 · Encoding speed slow", label)
        self.options.app_settings = AppSettings(native_nvenc_cq=0)
        worker = self.start()
        worker.native_encoder_resolved.emit("libx264", (
            "--ffmpeg-encoder-args", '["-c:v", "libx264", "-preset", "veryfast", "-crf", "20"]',
        ))
        self.app.processEvents()
        label = self.window._export_dialog.set_export_details.call_args.args[2]
        self.assertIn("Automatic → CPU", label)
        self.assertIn("Quality CRF 20 · Encoding speed veryfast", label)
        self.assertNotIn("NVENC", label)

    def test_old_speed_choice_and_global_cli_flags_cannot_change_gui_gpu_mode(self):
        # Historical settings or a third-party caller may still have an old
        # speed control. It must be ignored; engine alone chooses the policy.
        self.options.gpu_speed_combo.currentData.return_value = "standard"
        with patch.dict(os.environ, {
            "PLAYLIST_CANVAS_NATIVE_LAYER_REUSE": "0",
            "PLAYLIST_CANVAS_NATIVE_PIPELINED": "0",
            "PLAYLIST_CANVAS_NATIVE_PARTIAL_BANDS": "0",
            "PLAYLIST_CANVAS_NATIVE_COMPACT_BANDS": "0",
            "PLAYLIST_CANVAS_NATIVE_PARALLEL_BGRA": "0",
        }):
            worker = self.start()
        auto = NativeGpuOptimizations.for_profile("automatic")
        self.assertEqual(worker.native_optimizations, auto)
        self.assertEqual(self.bridge_kwargs[-1]["optimizations"], auto)

    def test_gpu_setup_failure_closes_unstarted_bridge_and_releases_reservation(self):
        for stage in ("bridge", "worker", "dialog", "details", "lock"):
            with self.subTest(stage=stage):
                self.bridges.clear()
                self.window._render_worker = None
                self.window._export_preparation_cancel = None
                self.window._export_dialog = None
                self.window._lock_main_form_for_export.reset_mock(side_effect=True)
                self.window._unlock_main_form_after_export.reset_mock()
                self.window._resume_close_after_export_cancel.reset_mock()
                self.controller.failed.reset_mock()
                self.controller.finished.reset_mock()
                dialog = MagicMock()
                if stage == "details":
                    dialog.set_native_gpu_export.side_effect = RuntimeError("dialog configuration")
                if stage == "lock":
                    self.window._lock_main_form_for_export.side_effect = RuntimeError("lock")
                def make_bridge(*args, **kwargs):
                    if stage == "bridge":
                        raise RuntimeError("bridge creation")
                    source = Bridge()
                    self.bridges.append(source)
                    return source
                def make_worker(*args, **kwargs):
                    if stage == "worker":
                        raise RuntimeError("worker creation")
                    return FakeWorker(*args, **kwargs)
                with (
                    patch("app.renderer.native_project_frames.GuiProjectFrameSource", side_effect=make_bridge),
                    patch("app.controllers.export_controller.RenderWorker", side_effect=make_worker),
                    patch("app.controllers.export_controller.ExportProgressDialog",
                          return_value=dialog,
                          side_effect=RuntimeError("dialog creation") if stage == "dialog" else None),
                    patch("app.controllers.export_controller.report_unexpected_error"),
                    patch.object(QMessageBox, "question") as question,
                ):
                    self.assertTrue(self.controller.start_gpu_export(
                        MagicMock(), self.project.playlist, self.output, self.options))
                self.assertIsNone(self.window._render_worker)
                self.assertIsNone(self.window._export_preparation_cancel)
                self.assertIsNone(self.window._export_dialog)
                self.assertIsNone(self.window._active_export_output_path)
                self.controller.failed.assert_called_once()
                self.controller.finished.assert_not_called()
                self.window._unlock_main_form_after_export.assert_called_once()
                self.window._resume_close_after_export_cancel.assert_called_once()
                question.assert_not_called()
                if stage != "bridge":
                    self.assertEqual(len(self.bridges), 1)
                    self.assertEqual(self.bridges[0].close_count, 1)

    def test_gpu_start_exception_after_launch_keeps_bridge_until_both_signals(self):
        workers = []
        def make_worker(*args, **kwargs):
            worker = FakeWorker(*args, **kwargs)
            worker.isRunning.return_value = True
            worker.start.side_effect = RuntimeError("wrapper raised after start")
            workers.append(worker)
            return worker
        with (
            patch("app.controllers.export_controller.RenderWorker", side_effect=make_worker),
            patch("app.controllers.export_controller.report_unexpected_error") as report,
        ):
            worker = self.start()
        source = self.bridges[-1]
        self.assertIs(worker, workers[0])
        report.assert_called_once()
        self.assertTrue(self.window._export_preparation_cancel.is_set())
        self.assertEqual(source.close_count, 0)
        self.controller.finished.assert_not_called()
        worker.cancelled.emit()
        worker.finished.emit()
        self.controller.finished.assert_not_called()
        source.close()
        self.controller.cancelled.assert_called_once()
        self.controller.finished.assert_called_once()
        self.assertIsNone(self.window._export_preparation_cancel)

    def test_gpu_cancel_during_dialog_show_never_starts_worker(self):
        dialog = MagicMock()
        dialog.show.side_effect = lambda: self.window._export_preparation_cancel.set()
        with patch("app.controllers.export_controller.ExportProgressDialog", return_value=dialog):
            worker = self.start()
        worker.start.assert_not_called()
        self.assertEqual(self.bridges[-1].close_count, 1)
        self.controller.cancelled.assert_called_once()
        self.controller.finished.assert_called_once()
        self.assertIsNone(self.window._export_preparation_cancel)

    def test_success_waits_for_worker_and_gui_close(self):
        worker = self.start()
        result = object()
        worker.succeeded.emit(result)
        self.controller.succeeded.assert_not_called()
        worker.finished.emit()
        self.controller.finished.assert_not_called()
        self.controller.succeeded.assert_not_called()
        self.close_bridge()
        self.controller.succeeded.assert_called_once_with(result)
        self.controller.finished.assert_called_once()

    def test_committed_success_wins_over_late_cancel_and_duplicate_signals(self):
        worker = self.start()
        result = object()
        Path(self.output).write_bytes(b"committed MP4")
        worker.succeeded.emit(result)
        worker.cancel()
        worker.cancelled.emit()
        worker.failed.emit("late duplicate failure")
        with patch.object(QMessageBox, "question") as question:
            self.close_bridge()
            self.controller.succeeded.assert_not_called()
            worker.finished.emit()
            worker.finished.emit()
            self.close_bridge()
        self.controller.succeeded.assert_called_once_with(result)
        self.controller.cancelled.assert_not_called()
        self.controller.failed.assert_not_called()
        self.controller.finished.assert_called_once()
        question.assert_not_called()
        self.assertEqual(Path(self.output).read_bytes(), b"committed MP4")

    def test_terminal_signal_can_arrive_after_both_lifetime_signals(self):
        worker = self.start()
        self.close_bridge()
        worker.finished.emit()
        self.controller.finished.assert_not_called()
        result = object()
        worker.succeeded.emit(result)
        self.controller.succeeded.assert_called_once_with(result)
        self.controller.finished.assert_called_once()

    def test_1080p_output_from_720p_project_starts_gpu_without_fallback(self):
        # Export UI resolution may be higher than the Canvas size.
        self.options.app_settings = AppSettings(render_width=1920, render_height=1080)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes) as notice:
            worker = self.start()
        self.assertIsNotNone(worker)
        notice.assert_not_called()
        self.assertEqual(self.bridge_kwargs[-1]["scale"], 1.5)

    def test_gpu_preflight_fallback_is_in_selected_language_and_explains_sizes(self):
        self.options.app_settings = AppSettings(render_width=4000, render_height=2250)
        self.window.translator.is_korean = True
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes) as notice:
            self.assertFalse(
                self.controller.start_gpu_export(MagicMock(), [], self.output, self.options)
            )
        title, message = notice.call_args.args[1:3]
        self.assertIn("GPU 내보내기", title)
        self.assertIn("해상도", message)
        self.assertIn("1280×720", message)
        self.assertIn("4000×2250", message)
        self.assertNotIn("GPU export unavailable", message)
        self.assertNotIn("Continuing with FFmpeg", message)

        self.window.translator.is_korean = False
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes) as notice:
            self.assertFalse(
                self.controller.start_gpu_export(MagicMock(), [], self.output, self.options)
            )
        title, message = notice.call_args.args[1:3]
        self.assertEqual(title, "GPU export unavailable")
        self.assertIn("3840×2160", message)
        self.assertNotIn("기존 FFmpeg", message)

    def test_missing_gpu_worker_guidance_matches_execution_environment_and_language(self):
        for frozen, korean, expected, forbidden in (
            (False, True, "디버그 터미널", "강제 재설치"),
            (False, False, "F5 in VS Code", "Force reinstall"),
            (True, True, "무결성 검사", "Cargo"),
            (True, False, "Integrity check", "F5 in VS Code"),
        ):
            with self.subTest(frozen=frozen, korean=korean):
                self.window.translator.is_korean = korean
                with (
                    patch("app.controllers.export_controller.sys.frozen", frozen, create=True),
                    patch("app.renderer.native_project_export.resolve_native_executable",
                          side_effect=RenderError("Native GPU executable is missing. Expected: private/path")),
                    patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes) as notice,
                ):
                    self.assertFalse(self.controller.start_gpu_export(
                        MagicMock(), [], self.output, self.options,
                    ))
                message = notice.call_args.args[2]
                self.assertIn(expected, message)
                self.assertNotIn(forbidden, message)
                self.assertNotIn("private/path", message)
                self.assertIn("FFmpeg", message)
        self.assertFalse(self.bridges)
        self.controller.start_storage_monitor.assert_not_called()

    def test_unsupported_preflight_uses_ffmpeg_before_worker(self):
        self.project.settings.transition_mode = "crossfade"
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            self.assertFalse(self.controller.start_gpu_export(MagicMock(), [], self.output, self.options))
        self.controller.start_storage_monitor.assert_not_called()

    def test_gpu_tries_supported_video_and_routes_unsupported_effects_to_ffmpeg(self):
        source = Source(SourceType.VIDEO, "Video", width=320, height=180, z_index=30,
                        video_paths=["movie.mp4"], image_fit_mode="cover")
        self.project.sources.append(source)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes) as notice:
            worker = self.start()
            notice.assert_not_called()
            self.assertTrue(worker.native_optimizations.gpu_video)
            source.blur = 5.0
            # Cover now filters the whole image before cropping. It must
            # remain eligible for GPU export, not trigger the fallback.
            blurred_worker = self.start()
            self.assertTrue(blurred_worker.native_optimizations.gpu_video)
            notice.assert_not_called()
            source.shadow.enabled = True
            source.opacity = .5
            shadowed_worker = self.start()
            self.assertTrue(shadowed_worker.native_optimizations.gpu_video)
            notice.assert_not_called()
            # An actually unsupported effect must still route to FFmpeg.
            source.gradient.enabled = True
            self.assertFalse(self.controller.start_gpu_export(MagicMock(), [], self.output, self.options))
            notice.assert_called_once()

    def test_1080p_export_accepts_visualizer_and_text_with_shared_layer_order(self):
        self.project.sources.extend([
            Source(SourceType.TEXT, "Album title", z_index=10, text="%album%"),
            Source(SourceType.AUDIO_VISUALIZER, "Audio Visualizer", z_index=10),
        ])
        self.options.app_settings = AppSettings(render_width=1920, render_height=1080)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes) as notice:
            self.start()
        notice.assert_not_called()

    def test_error_offers_fallback_only_after_close(self):
        worker = self.start()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes) as question, \
             patch.object(self.controller, "export_video") as retry:
            worker.failed.emit("device lost")
            worker.finished.emit()
            question.assert_not_called()
            self.close_bridge()
            self.app.processEvents()
            retry.assert_called_once_with(
                _RetryExportOptions(self.options.app_settings, Path(self.output).resolve()),
                _force_ffmpeg=True,
            )
        self.options.engine_combo.setCurrentIndex.assert_not_called()

    def test_hardware_preflight_falls_back_after_close(self):
        self.window.translator.is_korean = True
        worker = self.start()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes) as question, \
             patch.object(self.controller, "export_video") as retry:
            worker.native_preflight_failed.emit("driver rejected resolution")
            worker.finished.emit()
            question.assert_not_called()
            self.close_bridge()
            self.app.processEvents()
            retry.assert_called_once_with(
                _RetryExportOptions(self.options.app_settings, Path(self.output).resolve()),
                _force_ffmpeg=True,
            )
        self.assertIn("MotionCore", question.call_args.args[2])
        self.assertIn("그래픽 드라이버(NVIDIA·AMD·Intel)", question.call_args.args[2])
        self.assertIn("FFmpeg", question.call_args.args[2])
        self.assertNotIn("driver rejected resolution", question.call_args.args[2])
        self.assertEqual(question.call_args.args[-1], QMessageBox.StandardButton.No)
        self.options.engine_combo.setCurrentIndex.assert_not_called()

    def test_declining_gpu_fallback_stops_before_worker_or_retry(self):
        self.options.app_settings = AppSettings(render_width=4000, render_height=2250)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No) as question:
            self.assertTrue(self.controller.start_gpu_export(MagicMock(), [], self.output, self.options))
        self.assertEqual(question.call_args.args[-1], QMessageBox.StandardButton.No)
        self.assertFalse(self.bridges)
        self.controller.start_storage_monitor.assert_not_called()

    def test_declining_hardware_fallback_never_starts_ffmpeg(self):
        worker = self.start()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No), \
             patch.object(self.controller, "export_video") as retry:
            worker.native_preflight_failed.emit("driver rejected resolution")
            worker.finished.emit()
            self.close_bridge()
            self.app.processEvents()
            retry.assert_not_called()
        self.controller.cancelled.assert_called_once()
        self.options.engine_combo.setCurrentIndex.assert_not_called()

    def test_cancel_during_fallback_confirmation_prevents_retry(self):
        worker = self.start()

        def cancel_during_question(*args):
            self.assertIsNotNone(self.window._export_preparation_cancel)
            worker.cancel()
            return QMessageBox.StandardButton.Yes

        with patch.object(QMessageBox, "question", side_effect=cancel_during_question), \
             patch.object(self.controller, "export_video") as retry:
            worker.native_preflight_failed.emit("device lost")
            worker.finished.emit()
            self.close_bridge()
            self.app.processEvents()
            retry.assert_not_called()
        self.controller.cancelled.assert_called_once()
        self.controller.finished.assert_called_once()
        self.assertIsNone(self.window._export_preparation_cancel)

    def test_cancel_after_confirmation_before_queued_retry_prevents_retry(self):
        worker = self.start()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes), \
             patch.object(self.controller, "export_video") as retry:
            worker.failed.emit("device lost")
            worker.finished.emit()
            self.close_bridge()
            worker.cancel()
            self.app.processEvents()
            retry.assert_not_called()
        self.controller.finished.assert_called_once()

    def test_retry_uses_accepted_snapshot_and_reserves_export_slot(self):
        accepted = AppSettings(video_codec="libx265", crf=23, preset="slow",
                               render_width=1280, render_height=720, fps=50,
                               audio_bitrate="320k")
        self.options.app_settings = accepted
        worker = self.start()
        alternate = Path(self.directory.name) / "different.mov"

        def accept_after_settings_changed(*args):
            self.options.app_settings = AppSettings()
            self.options.output_path = alternate
            return QMessageBox.StandardButton.Yes

        with patch.object(QMessageBox, "question", side_effect=accept_after_settings_changed), \
             patch.object(self.controller, "export_video") as retry:
            worker.failed.emit("device lost")
            worker.finished.emit()
            self.close_bridge()
            self.assertIsNotNone(self.window._export_preparation_cancel)
            self.app.processEvents()
            retry.assert_called_once_with(
                _RetryExportOptions(accepted, Path(self.output).resolve()), _force_ffmpeg=True,
            )
        self.assertIsNone(self.window._export_preparation_cancel)
        self.window.settings_service.save.assert_not_called()
        self.options.engine_combo.setCurrentIndex.assert_not_called()

    def _use_real_terminal_cleanup(self):
        self.controller.finished.side_effect = self.controller.terminal.finished
        self.window._release_render_worker.side_effect = self.controller.release_render_worker
        self.window._resume_close_after_export_cancel.side_effect = self.controller.resume_close_after_cancel
        self.window._close_after_export_cancel = False

    def test_retry_before_deferred_release_uses_real_terminal_coordinator(self):
        self._use_real_terminal_cleanup()
        worker = self.start()
        queued = []
        replacement = object()

        def start_replacement(*args, **kwargs):
            self.assertIsNone(self.window._render_worker)
            self.assertIsNone(self.window._export_preparation_cancel)
            self.window._render_worker = replacement

        with (
            patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes),
            patch.object(QTimer, "singleShot", side_effect=lambda _delay, callback: queued.append(callback)),
            patch.object(self.controller, "export_video", side_effect=start_replacement) as retry,
            patch("app.utils.performance.save"),
        ):
            worker.failed.emit("device lost")
            worker.finished.emit()
            self.close_bridge()
            self.assertEqual(len(queued), 2)
            self.assertIs(self.window._render_worker, worker)
            self.assertIsNotNone(self.window._export_preparation_cancel)
            # Deliberately execute retry before terminal coordinator release.
            queued[1]()
            retry.assert_called_once_with(
                _RetryExportOptions(self.options.app_settings, Path(self.output).resolve()),
                _force_ffmpeg=True,
            )
            queued[0]()
            self.assertIs(self.window._render_worker, replacement)
            self.assertIsNone(self.window._export_preparation_cancel)
        self.window._unlock_main_form_after_export.assert_called_once()

    def test_close_requested_during_real_terminal_cleanup_cancels_retry(self):
        self._use_real_terminal_cleanup()
        worker = self.start()
        queued = []
        observed = []

        def close_during_unlock():
            token = self.window._export_preparation_cancel
            if not observed:
                self.assertIsNotNone(token)
                observed.append(token)
                token.set()
                self.window._close_after_export_cancel = True

        self.window._unlock_main_form_after_export.side_effect = close_during_unlock
        with (
            patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes),
            patch.object(QTimer, "singleShot", side_effect=lambda _delay, callback: queued.append(callback)),
            patch.object(self.controller, "export_video") as retry,
            patch("app.utils.performance.save"),
        ):
            worker.failed.emit("device lost")
            worker.finished.emit()
            self.close_bridge()
            self.assertEqual(len(observed), 1)
            self.assertEqual(len(queued), 3)
            self.assertTrue(observed[0].is_set())
            # Deferred worker release, close and retry can run in any order.
            queued[2]()
            queued[0]()
            queued[1]()
            retry.assert_not_called()
            self.window.close.assert_called_once()
            self.assertIsNone(self.window._render_worker)
            self.assertIsNone(self.window._export_preparation_cancel)

    def test_prepared_worker_start_failure_releases_owned_staging(self):
        for failure in ("factory", "connect", "start", "cancel"):
            with self.subTest(failure=failure), TemporaryDirectory() as root:
                audio = TemporaryDirectory(dir=root, prefix="audio-")
                frames = TemporaryDirectory(dir=root, prefix="frames-")
                audio_path, frame_path = Path(audio.name), Path(frames.name)
                (audio_path / "prepared.wav").write_bytes(b"audio")
                (frame_path / "frame.png").write_bytes(b"frame")
                original = Path(root) / "original.wav"
                original.write_bytes(b"original")
                self.controller._audio_staging = audio
                self.controller.frames.staging = frames
                self.window._render_worker = None
                self.window._export_preparation_cancel = Event()
                token = self.window._export_preparation_cancel
                self.window._export_dialog = MagicMock()
                dialog = self.window._export_dialog
                self.window._active_export_output_path = Path(self.output)
                self.window._clear_export_frame_staging.side_effect = self.controller.clear_frame_staging
                self.controller.failed.reset_mock()
                self.controller.cancelled.reset_mock()
                self.window._unlock_main_form_after_export.reset_mock()
                self.window._resume_close_after_export_cancel.reset_mock()
                worker = MagicMock()
                worker.isRunning.return_value = False
                worker.isFinished.return_value = False
                make_worker = MagicMock(return_value=worker)
                if failure == "factory":
                    make_worker.side_effect = OSError("creation failed")
                elif failure == "connect":
                    worker.succeeded.connect.side_effect = RuntimeError("signal failed")
                elif failure == "start":
                    worker.start.side_effect = RuntimeError("start failed")
                else:
                    token.set()
                with patch("app.controllers.export_controller.report_unexpected_error"):
                    self.controller.start_prepared_worker(make_worker, token, token.set, False)
                self.assertIsNone(self.window._render_worker)
                self.assertIsNone(self.window._export_preparation_cancel)
                self.assertIsNone(self.window._export_dialog)
                self.assertIsNone(self.window._active_export_output_path)
                self.assertFalse(audio_path.exists())
                self.assertFalse(frame_path.exists())
                self.assertEqual(original.read_bytes(), b"original")
                dialog.complete.assert_called_once_with(False)
                self.window._unlock_main_form_after_export.assert_called_once()
                self.window._resume_close_after_export_cancel.assert_called_once()
                if failure == "cancel":
                    make_worker.assert_not_called()
                    self.controller.cancelled.assert_called_once()
                    self.controller.failed.assert_not_called()
                else:
                    self.controller.failed.assert_called_once()
                    self.controller.cancelled.assert_not_called()
                    if failure != "factory":
                        worker.deleteLater.assert_called_once()
                if failure != "start":
                    worker.start.assert_not_called()

    def test_prepared_worker_start_exception_after_launch_keeps_staging(self):
        with TemporaryDirectory() as root:
            staging = TemporaryDirectory(dir=root, prefix="audio-")
            self.controller._audio_staging = staging
            path = Path(staging.name) / "prepared.wav"
            path.write_bytes(b"audio")
            worker = MagicMock()
            worker.isRunning.return_value = True
            worker.start.side_effect = RuntimeError("wrapper raised after start")
            token = Event()
            self.window._export_preparation_cancel = token
            self.window._export_dialog = MagicMock()
            with patch("app.controllers.export_controller.report_unexpected_error") as report:
                self.controller.start_prepared_worker(lambda: worker, token, token.set, False)
            report.assert_called_once()
            worker.cancel.assert_called_once()
            worker.deleteLater.assert_not_called()
            self.assertIs(self.window._render_worker, worker)
            self.assertIsNone(self.window._export_preparation_cancel)
            self.assertEqual(path.read_bytes(), b"audio")
            self.controller.failed.assert_not_called()
            self.window._unlock_main_form_after_export.assert_not_called()
            self.controller.clear_audio_staging()

    def test_audio_only_startup_failure_and_cancel_use_shared_cleanup(self):
        for failure in ("dialog", "storage", "show-cancel", "start", "started-then-raise", "success"):
            with self.subTest(failure=failure):
                self.window._render_worker = None
                self.window._export_preparation_cancel = None
                self.window._export_dialog = None
                self.window.translator.is_korean = False
                self.window._playlist_duration.return_value = 1.0
                self.window._clear_export_frame_staging.side_effect = self.controller.clear_frame_staging
                self.window._unlock_main_form_after_export.reset_mock()
                self.window._resume_close_after_export_cancel.reset_mock()
                self.controller.failed.reset_mock()
                self.controller.cancelled.reset_mock()
                self.controller.start_storage_monitor.reset_mock(side_effect=True)
                worker = MagicMock()
                worker.isRunning.return_value = failure == "started-then-raise"
                worker.isFinished.return_value = False
                dialog = MagicMock()
                if failure == "storage":
                    self.controller.start_storage_monitor.side_effect = OSError("storage monitor")
                if failure == "show-cancel":
                    dialog.show.side_effect = lambda: self.window._export_preparation_cancel.set()
                if failure in ("start", "started-then-raise"):
                    worker.start.side_effect = RuntimeError("worker start failure")
                output = str(Path(self.directory.name) / "audio.wav")
                renderer = MagicMock()
                with (
                    patch("app.controllers.export_controller.ExportProgressDialog",
                          side_effect=OSError("dialog setup") if failure == "dialog" else None,
                          return_value=dialog),
                    patch.object(self.controller, "create_render_worker", return_value=worker) as factory,
                    patch("app.controllers.export_controller.report_unexpected_error"),
                ):
                    self.controller.start_audio_export(
                        renderer, self.project.playlist, output, RenderSettings())
                self.assertIsNone(self.window._export_preparation_cancel)
                if failure in ("success", "started-then-raise"):
                    self.assertIs(self.window._render_worker, worker)
                    self.assertIs(self.window._export_dialog, dialog)
                    self.window._unlock_main_form_after_export.assert_not_called()
                    worker.deleteLater.assert_not_called()
                    worker.start.assert_called_once()
                    if failure == "started-then-raise":
                        worker.cancel.assert_called_once()
                    self.controller.failed.assert_not_called()
                else:
                    self.assertIsNone(self.window._render_worker)
                    self.assertIsNone(self.window._export_dialog)
                    self.assertIsNone(self.window._active_export_output_path)
                    self.window._unlock_main_form_after_export.assert_called_once()
                    self.window._resume_close_after_export_cancel.assert_called_once()
                    if failure == "dialog":
                        factory.assert_not_called()
                    else:
                        worker.deleteLater.assert_called_once()
                        dialog.complete.assert_called_once_with(False)
                    if failure == "show-cancel":
                        self.controller.cancelled.assert_called_once()
                        self.controller.failed.assert_not_called()
                    else:
                        self.controller.failed.assert_called_once()
                    if failure != "start":
                        worker.start.assert_not_called()
                self.assertFalse(Path(output).exists())
                if failure != "dialog":
                    dialog.set_audio_only.assert_called_once_with(True)
                    self.assertEqual(factory.call_args.kwargs["preparation_weight"], 0.0)

    def test_aborted_preparation_cleans_independent_resources_after_failure(self):
        for failed_step in ("audio", "frames", "dialog", "activity"):
            with self.subTest(failed_step=failed_step), TemporaryDirectory() as root:
                audio = TemporaryDirectory(dir=root, prefix="audio-")
                frames = TemporaryDirectory(dir=root, prefix="frames-")
                audio_path, frame_path = Path(audio.name), Path(frames.name)
                (audio_path / "prepared.wav").write_bytes(b"temporary audio")
                (frame_path / "frame.png").write_bytes(b"temporary frame")
                original = Path(root) / "original.wav"
                original.write_bytes(b"original")
                self.controller._audio_staging = audio
                self.controller.frames.staging = frames
                self.controller.frames.cache["base"] = (QImage(), frame_path / "frame.png")
                self.controller.frames.index = 1
                self.controller.frames.capture_count = 1
                self.window._export_preparation_cancel = Event()
                reservation = self.window._export_preparation_cancel
                self.window._export_dialog = MagicMock()
                dialog = self.window._export_dialog
                self.window._clear_export_frame_staging.reset_mock(side_effect=True)
                self.window._clear_export_frame_staging.side_effect = self.controller.clear_frame_staging
                self.window._unlock_main_form_after_export.reset_mock(side_effect=True)
                self.window.activity_progress.finish.reset_mock(side_effect=True)

                def fail_after_cleanup(cleanup):
                    cleanup()
                    raise OSError("injected cleanup error")

                real_audio_cleanup = audio.cleanup
                real_frame_cleanup = frames.cleanup
                if failed_step == "audio":
                    audio.cleanup = lambda: fail_after_cleanup(real_audio_cleanup)
                elif failed_step == "frames":
                    self.window._clear_export_frame_staging.side_effect = (
                        lambda: fail_after_cleanup(self.controller.clear_frame_staging))
                elif failed_step == "dialog":
                    dialog.complete.side_effect = OSError("dialog failure")
                else:
                    self.window.activity_progress.finish.side_effect = OSError("activity failure")

                observed = []

                def check_unlock():
                    observed.append(self.window._export_preparation_cancel)

                self.window._unlock_main_form_after_export.side_effect = check_unlock
                with self.assertLogs("app.controllers.export_terminal_coordinator", level="ERROR"):
                    self.controller.cleanup_aborted_preparation()
                self.assertFalse(audio_path.exists())
                self.assertFalse(frame_path.exists())
                self.assertEqual(original.read_bytes(), b"original")
                self.assertIsNone(self.controller._audio_staging)
                self.assertIsNone(self.controller.frames.staging)
                self.assertFalse(self.controller.frames.cache)
                self.assertEqual(self.controller.frames.index, 0)
                self.assertIsNone(self.window._export_dialog)
                self.assertIsNone(self.window._export_preparation_cancel)
                dialog.complete.assert_called_once_with(False)
                self.window.activity_progress.finish.assert_called_once_with("export")
                self.window._unlock_main_form_after_export.assert_called_once()
                self.assertEqual(observed, [reservation])

    def test_file_created_during_confirmation_blocks_actual_retry(self):
        worker = self.start()

        def accept_after_file_created(*args):
            Path(self.output).write_bytes(b"external output")
            return QMessageBox.StandardButton.Yes

        def release_worker():
            self.window._render_worker = None

        self.controller.finished.side_effect = release_worker
        with patch.object(QMessageBox, "question", side_effect=accept_after_file_created), \
             patch.object(QMessageBox, "warning") as warning, \
             patch("app.controllers.export_controller.FFmpegRenderer") as renderer, \
             patch("app.controllers.export_controller.remember_export_preferences") as remember:
            worker.failed.emit("device lost")
            worker.finished.emit()
            self.close_bridge()
            self.app.processEvents()
            warning.assert_called_once()
            renderer.assert_not_called()
            remember.assert_not_called()
        self.assertEqual(Path(self.output).read_bytes(), b"external output")
        self.assertIsNone(self.window._export_preparation_cancel)
        self.window._unlock_main_form_after_export.assert_called_once()

    def test_auto_encoder_cpu_retry_preserves_resolved_workload_and_preferences(self):
        self.window.playlist_service.tracks = self.project.playlist
        self.assertTrue(any(track.enabled for track in self.project.playlist))
        for selected_mode, saved_mode in (("stable", "max_speed"), ("max_speed", "stable")):
            with self.subTest(selected_mode=selected_mode):
                requested = AppSettings(video_codec="auto", render_width=3840,
                                        render_height=2160, fps=60, crf=23,
                                        preset="slow", audio_bitrate="320k",
                                        work_mode=saved_mode)
                renderer = MagicMock()
                renderer.preflight_export.side_effect = [
                    EncoderUnavailableError("NVENC unavailable"), None,
                ]
                self.window.settings_service.save.reset_mock()
                with (
                    patch("app.controllers.export_controller.VideoEncoderAdvisor.automatic_encoder",
                          return_value="h264_nvenc"),
                    patch("app.controllers.export_controller.ExportPolicy.choose_work_mode",
                          return_value=selected_mode) as workload,
                    patch.object(QMessageBox, "warning",
                                 return_value=QMessageBox.StandardButton.Yes),
                ):
                    resolved = self.controller.resolve_render_settings(
                        renderer, requested, self.output, True)
                self.assertIsNotNone(resolved)
                _, settings, effective, _, automatic = resolved
                self.assertTrue(automatic)
                self.assertEqual(settings.video_codec, "libx264")
                self.assertEqual(effective.work_mode, selected_mode)
                self.assertEqual(requested.work_mode, saved_mode)
                self.assertEqual(requested.video_codec, "auto")
                workload.assert_called_once_with(3840, 2160, 60)
                first, second = (call.args[2] for call in renderer.preflight_export.call_args_list)
                self.assertEqual(first.video_codec, "h264_nvenc")
                self.assertEqual(second.video_codec, "libx264")
                self.assertEqual(first.work_mode, selected_mode)
                self.assertEqual(second.work_mode, selected_mode)
                self.assertEqual(second, settings)
                self.assertEqual((second.output_width, second.output_height, second.fps,
                                  second.crf, second.preset, second.audio_bitrate),
                                 (3840, 2160, 60, 23, "slow", "320k"))
                self.window.settings_service.save.assert_called_once_with(requested)

    def test_forced_retry_never_persists_settings_or_enters_gpu(self):
        self.window._render_worker = None
        self.window._export_preparation_cancel = None
        self.window.playlist_service.tracks = self.project.playlist
        self.window.settings_service.current = AppSettings()
        self.window.settings_service.default_output_directory.return_value = Path(self.directory.name)
        accepted = AppSettings(video_codec="libx265", crf=23, preset="slow", fps=50)
        snapshot = _RetryExportOptions(accepted, Path(self.output), save_as_default=True)
        with patch("app.controllers.export_controller.FFmpegRenderer") as renderer, \
             patch("app.controllers.export_controller.remember_export_preferences") as remember, \
             patch.object(self.controller, "start_gpu_export") as gpu, \
             patch.object(self.controller, "resolve_render_settings", return_value=None) as resolve:
            self.controller.export_video(snapshot, _force_ffmpeg=True)
            remember.assert_not_called()
            gpu.assert_not_called()
            resolve.assert_called_once_with(renderer.return_value, accepted, self.output, False)
        self.assertTrue(renderer.return_value.prevent_output_overwrite)
        self.window.settings_service.save.assert_not_called()

    def test_cancel_never_offers_fallback(self):
        worker = self.start()
        worker.cancel()
        with patch.object(QMessageBox, "question") as question:
            worker.failed.emit("cancelled during device initialization")
            worker.finished.emit()
            self.close_bridge()
        question.assert_not_called()
        self.controller.cancelled.assert_called_once()

    def test_cancelled_signal_with_gui_close_first_keeps_lifetime(self):
        worker = self.start()
        with patch.object(QMessageBox, "question") as question:
            worker.cancel()
            worker.cancelled.emit()
            self.controller.cancelled.assert_not_called()
            self.close_bridge()
            self.controller.finished.assert_not_called()
            self.controller.cancelled.assert_not_called()
            worker.finished.emit()
            worker.finished.emit()
            self.close_bridge()
        question.assert_not_called()
        self.controller.cancelled.assert_called_once()
        self.controller.finished.assert_called_once()

    def test_existing_output_blocks_midstream_retry(self):
        worker = self.start()
        Path(self.output).write_bytes(b"existing")
        with patch.object(QMessageBox, "question") as question:
            worker.failed.emit("device lost")
            worker.finished.emit()
            self.close_bridge()
        question.assert_not_called()
        self.assertEqual(Path(self.output).read_bytes(), b"existing")

    def test_native_worker_throttles_gui_progress_but_reports_first_and_last(self):
        renderer = MagicMock()
        worker = RenderWorker(renderer, QImage(), [], self.output, RenderSettings())
        seen = []
        worker.progress.connect(lambda stage, fraction, message: seen.append(
            (stage, fraction, message),
        ))
        with patch("app.renderer.render_worker.monotonic",
                   side_effect=(100.0, 100.05, 100.12, 100.30, 100.32)):
            for index in (1, 2, 3, 10, 100):
                worker._report_native_frame(index, 100)
        self.assertEqual([row[2] for row in seen], [
            "MotionCore: 1/100 frames",
            "MotionCore: 10/100 frames",
            "MotionCore: 100/100 frames",
        ])
        self.assertAlmostEqual(seen[-1][1], .85)
        self.assertEqual({row[0] for row in seen}, {"Encoding video"})

    def test_worker_routes_gpu_and_preserves_ffmpeg(self):
        renderer = MagicMock()
        worker = RenderWorker(renderer, QImage(), [], self.output, RenderSettings())
        worker.run()
        renderer.render.assert_called_once()
        cancel = Event()
        source = object()
        worker = RenderWorker(renderer, QImage(), [], self.output,
                              RenderSettings(native_nvenc_preset="p5", native_nvenc_cq=19),
                              native_project=self.project, native_frame_source=source,
                              cancel_event=cancel)
        with patch("app.renderer.native_project_export.export_project_document") as export:
            worker.run()
        self.assertIs(export.call_args.kwargs["cancel_event"], cancel)
        self.assertIs(export.call_args.kwargs["frame_source"], source)
        self.assertIsNone(export.call_args.kwargs["optimizations"])
        self.assertEqual(export.call_args.kwargs["native_nvenc_preset"], "p5")
        self.assertEqual(export.call_args.kwargs["native_nvenc_cq"], 19)
        self.assertEqual(renderer.render.call_count, 1)

    def test_worker_signals_hardware_preflight_separately_from_render_failure(self):
        worker = RenderWorker(MagicMock(), QImage(), [], self.output, RenderSettings(),
                              native_project=self.project)
        errors = []
        worker.native_preflight_failed.connect(errors.append)
        with patch("app.renderer.native_project_export.export_project_document",
                   side_effect=NativeGpuPreflightError("cannot open NVENC")):
            worker.run()
        self.assertEqual(errors, ["cannot open NVENC"])

    def test_export_video_ui_dispatches_gpu_and_explicit_ffmpeg_selection(self):
        self.window._render_worker = None
        self.window._export_preparation_cancel = None
        self.window.playlist_service.tracks = self.project.playlist
        self.window.settings_service.current = AppSettings()
        self.window.settings_service.default_output_directory.return_value = Path(self.directory.name)
        with patch("app.controllers.export_controller.FFmpegRenderer"), \
             patch.object(self.controller, "start_gpu_export", return_value=True) as gpu, \
             patch.object(self.controller, "resolve_render_settings", return_value=None) as ffmpeg:
            self.options.engine_combo.currentData.return_value = "native_gpu"
            self.controller.export_video(self.options)
            gpu.assert_called_once()
            ffmpeg.assert_not_called()
            self.options.engine_combo.currentData.return_value = "ffmpeg"
            self.controller.export_video(self.options)
            self.assertEqual(gpu.call_count, 1)
            ffmpeg.assert_called_once()
            ffmpeg.reset_mock()
            self.options.engine_combo.currentData.return_value = "native_gpu"
            gpu.return_value = False
            self.controller.export_video(self.options)
            self.options.engine_combo.setCurrentIndex.assert_not_called()
            ffmpeg.assert_called_once()

    def test_duplicate_export_is_blocked_before_options(self):
        self.window._render_worker = object()
        self.controller.export_video(self.options)
        self.window._project_document.assert_not_called()

    def test_ffmpeg_fallback_publication_refuses_output_race(self):
        renderer = FFmpegRenderer.__new__(FFmpegRenderer)
        renderer.prevent_output_overwrite = True
        target = Path(self.output)
        staged = target.with_suffix(".part")
        staged.write_bytes(b"new")
        target.write_bytes(b"keep")
        with self.assertRaises(OSError):
            renderer._publish_output(staged, target)
        self.assertEqual(target.read_bytes(), b"keep")
        target.unlink()
        renderer._publish_output(staged, target)
        self.assertEqual(target.read_bytes(), b"new")


if __name__ == "__main__":
    unittest.main()
