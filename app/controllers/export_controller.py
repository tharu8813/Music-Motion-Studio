"""Export frame-staging, UI-lock, and notification orchestration.

Extracted from MainWindow: the frame-staging bookkeeping, main-form
lock/unlock, system-tray notifications, and storage-monitor plumbing that
surround an export run. MainWindow keeps identically-named thin wrapper
methods that delegate here.

The pure work-mode/output-validation decisions shared by the UI and the
renderer live separately in the stateless ExportPolicy
(app/services/export_policy.py); this class is only the MainWindow-coupled
orchestration around a run.

The core `_export_video` render orchestration (this file's `export_video`
method and its direct helpers) also lives here now. Tests keep real
FFmpeg/encoder hardware out of a run by patching FFmpegRenderer,
RenderWorker and ExportSettingsDialog here, at
"app.controllers.export_controller.<Name>".

FFmpeg install/catalog management lives in FFmpegManagementCoordinator:
it is a distinct concern (installing/selecting an ffmpeg.exe) from exporting
a project with one already configured.
"""

from __future__ import annotations

import json
import logging
import shutil
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from typing import TYPE_CHECKING

from PySide6.QtCore import QEventLoop, Qt, QTimer
from PySide6.QtGui import QFontDatabase, QImage, QImageReader, QImageWriter
from PySide6.QtWidgets import QApplication, QInputDialog, QMessageBox, QProgressDialog, QStyle, QSystemTrayIcon

from app.automix.settings import automix_settings_for
from app.models.audio_effects import has_audio_effects
from app.models.source import Source, SourceType
from app.timeline.render_plan import visual_segments
from app.animation.keyframe_render import KeyframeRenderBinding
from app.preview.album_art import extract_track_cover
from app.preview.export_plan import build_export_plan, canvas_render_scale
from app.preview.export_session import (
    ExportSession,
    FinalRenderStoppedError,
    PngStaging,
)
from app.controllers.render_outcome_gate import RenderOutcomeGate
from app.controllers.export_terminal_coordinator import ExportTerminalCoordinator
from app.dialogs.export_progress_dialog import ExportProgressDialog
from app.dialogs.export_settings_dialog import ExportSettingsDialog
from app.renderer.ffmpeg_renderer import (
    uses_gapless_playlist,
    EncoderUnavailableError,
    ExportMetadata,
    FFmpegNotFoundError,
    FFmpegRenderer,
    RenderCancelledError,
    RenderError,
    RenderFrame,
    RenderResult,
    RenderSettings,
    VideoClipOverlay,
    VisualizerOverlay,
    WORK_MODE_AUTO,
    WORK_MODE_MAX_SPEED,
    WORK_MODE_STABLE,
)
from app.renderer.png_frame_staging import (
    PngFrameStagingCancelled,
    PngFrameStagingError,
    PngFrameStagingPipeline,
)
from app.renderer.canvas_pipe import CanvasPipeError, piped_export_supported
from app.renderer.render_worker import RenderWorker
from app.services.app_settings_service import AppSettings, VIDEO_ENCODERS
from app.services.export_policy import ExportPolicy
from app.services.export_storage_service import ExportStorageMonitor, estimate_export_storage
from app.services.export_storage_service import estimate_audio_export_storage
from app.services.export_formats import is_audio_export, is_subtitle_export
from app.services.export_file_naming import project_export_stem
from app.services.project_export_preferences import (
    remember_export_preferences, settings_for_project,
)
from app.services.subtitle_export_service import SubtitleExportService
from app.services.lyrics_service import LyricsError
from app.services.playlist_service import PlaylistService
from app.services.track_tempo_service import prepare_track_tempos
from app.timeline.compiler import compile_playlist
from app.controllers.preview_audio_controller import prepare_audio_for_ui
from app.services.video_encoder_service import (
    AUTO_VIDEO_ENCODER,
    CPU_H264_ENCODER,
    NVIDIA_H264_ENCODER,
    VideoEncoderAdvisor,
)
from app.utils.logging_setup import report_unexpected_error
from app.renderer.native_project_overlays import visualizer_overlays
from app.utils.qt_worker_lifecycle import stop_qthread_now, wait_for_qthread_bounded
from app.video.timeline import build_video_occurrences

if TYPE_CHECKING:
    from app.ui.main_window import MainWindow

LOGGER = logging.getLogger(__name__)

# Share of the export progress bar given to preparation (Canvas capture,
# audio mix) before encoding starts.
EXPORT_PREPARATION_PROGRESS_WEIGHT = 0.25


@dataclass(frozen=True, slots=True)
class _RetryExportOptions:
    """Accepted settings and destination, independent of the closed Qt dialog."""

    app_settings: AppSettings
    output_path: Path
    save_as_default: bool = False


@dataclass(slots=True)
class ExportFrameStagingMetrics:
    """Read-only export diagnostics collected without changing staged frames."""

    started_at: float = field(default_factory=monotonic)
    elapsed_seconds: float = 0.0
    capture_count: int = 0
    unique_file_count: int = 0
    reused_frame_count: int = 0
    total_bytes: int = 0
    largest_file_bytes: int = 0
    largest_width: int = 0
    largest_height: int = 0
    stream_file_counts: dict[str, int] = field(default_factory=dict)
    stream_bytes: dict[str, int] = field(default_factory=dict)
    _lock: threading.Lock = field(
        default_factory=threading.Lock, repr=False, compare=False,
    )

    def record_capture(self) -> None:
        with self._lock:
            self.capture_count += 1

    def record_reuse(self) -> None:
        with self._lock:
            self.reused_frame_count += 1

    def record_file(self, stream_key: str, image: QImage, byte_count: int) -> None:
        with self._lock:
            self.unique_file_count += 1
            self.total_bytes += byte_count
            self.stream_file_counts[stream_key] = self.stream_file_counts.get(stream_key, 0) + 1
            self.stream_bytes[stream_key] = self.stream_bytes.get(stream_key, 0) + byte_count
            if byte_count > self.largest_file_bytes:
                self.largest_file_bytes = byte_count
                self.largest_width = image.width()
                self.largest_height = image.height()

    def snapshot(self) -> ExportFrameStagingMetrics:
        """Freeze current counters for diagnostics after the temp directory is gone."""
        with self._lock:
            return replace(
                self,
                elapsed_seconds=max(0.0, monotonic() - self.started_at),
                stream_file_counts=dict(self.stream_file_counts),
                stream_bytes=dict(self.stream_bytes),
            )


@dataclass(slots=True)
class ExportFrameState:
    """Disk-backed frame staging of the export in flight; owned by ExportOrchestrator."""

    staging: TemporaryDirectory[str] | None = None
    index: int = 0
    capture_count: int = 0
    # stream key -> last staged (image, path), to reuse identical consecutive frames
    cache: dict[str, tuple[QImage, Path]] = field(default_factory=dict)
    metrics: ExportFrameStagingMetrics | None = None
    png_pipeline: PngFrameStagingPipeline | None = None
    last_metrics: ExportFrameStagingMetrics | None = None
    """Summary of the most recently cleared staging, kept for diagnostics."""


class ExportOrchestrator:
    """Own export frame-staging, UI lock, and notification plumbing for a MainWindow."""

    def __init__(self, window: "MainWindow") -> None:
        self.window = window
        self.frames = ExportFrameState()
        self.terminal = ExportTerminalCoordinator(self)
        # Blended audio must outlive frame-staging relocation. The export disk-
        # space preflight intentionally tears down and recreates the frame temp
        # directory, so storing AutoMix/crossfade audio there made its returned
        # prepared_audio_path point at a deleted file before RenderWorker started.
        self._audio_staging: TemporaryDirectory[str] | None = None
        self._video_export_started_at: float | None = None
        # Live final encoders are owned here until confirmed stopped or handed
        # to the regular terminal coordinator. Never rely on a local list.
        self._pending_live_workers: list[RenderWorker] = []
        self._live_cleanup_in_progress = False

    def record_video_export_total_wall_time(self, *, completed: bool = False) -> None:
        """Measure full export wall time, distinguishing success from failure."""
        started, self._video_export_started_at = self._video_export_started_at, None
        if started is None:
            return
        from app.utils.performance import ENABLED, PROFILE
        if ENABLED:
            elapsed = max(0.0, monotonic() - started)
            PROFILE.observe("export.total_wall_seconds", elapsed)
            PROFILE.observe(
                "export.completed_wall_seconds" if completed else "export.incomplete_wall_seconds",
                elapsed,
            )

    def clear_audio_staging(self) -> None:
        """Release prepared transition audio after export completion/failure."""
        staging, self._audio_staging = self._audio_staging, None
        if staging is not None:
            staging.cleanup()

    def cleanup_aborted_preparation(self) -> None:
        """Clean up a stopped preparation even when an individual step fails.

        Call only before a render worker starts and after any active capture
        session has stopped. Keep the preparation reservation until cleanup
        and dialog callbacks finish; a close request must not destroy them.
        """
        window = self.window
        step = self.terminal._finish_step
        dialog, window._export_dialog = window._export_dialog, None
        try:
            step("clear aborted audio staging", self.clear_audio_staging)
            step("clear aborted frame staging", window._clear_export_frame_staging)
            if dialog is not None:
                step("close aborted progress dialog", lambda: dialog.complete(False))
            step("record aborted export timing", self.record_video_export_total_wall_time)
            step("finish aborted activity indicator", lambda: window.activity_progress.finish("export"))
            step("unlock aborted main form", window._unlock_main_form_after_export)
        finally:
            window._export_preparation_cancel = None

    def prepare_transition_audio(
        self, renderer: "FFmpegRenderer", active_tracks: list,
        render_settings: RenderSettings, cancel_event: threading.Event,
        progress_callback=None,
    ):
        """Prepare processed audio independently from frame staging."""
        window = self.window
        mode = window.project_settings.transition_mode
        effects = window.project_settings.audio_effects
        if (mode == "none" and not has_audio_effects(effects)
                and not uses_gapless_playlist(active_tracks)):
            self.clear_audio_staging()
            return None, None

        self.clear_audio_staging()
        self._audio_staging = TemporaryDirectory(prefix="playlist-audio-", ignore_cleanup_errors=True)
        try:
            return prepare_audio_for_ui(
                renderer, active_tracks, Path(self._audio_staging.name),
                mode, window.project_settings.crossfade_seconds,
                render_settings, cancel_event, progress_callback,
                automix_settings=automix_settings_for(window.project_settings),
                audio_effects=effects,
            )
        except Exception:
            self.clear_audio_staging()
            raise

    # -- frame staging -------------------------------------------------

    def stage_frame(
        self, image: QImage, duration_seconds: float, stream_key: str = "base",
    ) -> RenderFrame:
        """Stage a frame synchronously or queue it to the active PNG pipeline."""
        window = self.window
        if self.frames.staging is None:
            raise RenderError("Export frame staging has not been initialized.")
        if image.isNull():
            raise RenderError("Could not stage an empty export frame on disk.")
        self.frames.capture_count += 1
        if self.frames.metrics is None:
            self.frames.metrics = ExportFrameStagingMetrics()
        self.frames.metrics.record_capture()
        previous = self.frames.cache.get(stream_key)
        if previous is not None and image == previous[0]:
            self.frames.metrics.record_reuse()
            return RenderFrame(previous[1], max(0.001, duration_seconds))
        # Disk usage queries are surprisingly expensive on synced/network-backed
        # Windows temp drives. Check periodically instead of once per PNG.
        if self.frames.index % 32 == 0:
            free_space = shutil.disk_usage(self.frames.staging.name).free
            minimum_free = max(512 * 1024 * 1024, image.width() * image.height() * 8)
            if free_space < minimum_free:
                raise RenderError(
                    "Not enough temporary disk space to safely prepare export frames. "
                    "Free at least 1 GB on the system temporary drive and try again."
                )
        path = Path(self.frames.staging.name) / f"frame_{self.frames.index:07d}.png"
        self.frames.index += 1
        owned_image = image.copy()
        pipeline = self.frames.png_pipeline
        if pipeline is not None:
            try:
                pipeline.submit(owned_image, path, stream_key)
            except PngFrameStagingCancelled as error:
                raise RenderCancelledError(str(error)) from error
            except PngFrameStagingError as error:
                raise RenderError(str(error)) from error
        else:
            writer = QImageWriter(str(path), b"png")
            # Compression level 1 trades a little temporary disk space for much
            # faster preparation. FFmpeg output quality is unaffected.
            writer.setCompression(1)
            writer.setOptimizedWrite(False)
            if not writer.write(owned_image):
                raise RenderError(
                    f"Could not stage an export frame on disk: {writer.errorString()}"
                )
            try:
                staged_bytes = path.stat().st_size
            except OSError as error:
                # Diagnostics must never turn a successfully written export frame
                # into an export failure on an unusual or transient filesystem.
                LOGGER.warning("Could not measure staged export frame %s: %s", path, error)
                staged_bytes = 0
            self.frames.metrics.record_file(
                stream_key, owned_image, staged_bytes,
            )
        self.frames.cache[stream_key] = (owned_image, path)
        return RenderFrame(path, max(0.001, duration_seconds))

    def start_png_pipeline(
        self, cancel_event: "threading.Event", *, queue_capacity: int = 3,
    ) -> None:
        """Start bounded PNG writes so Canvas capture can continue concurrently."""
        window = self.window
        if self.frames.png_pipeline is not None:
            raise RenderError("Export PNG staging is already active.")
        if self.frames.metrics is None:
            self.frames.metrics = ExportFrameStagingMetrics()

        def record_written(stream_key: str, image: QImage, byte_count: int) -> None:
            metrics = self.frames.metrics
            if metrics is not None:
                metrics.record_file(stream_key, image, byte_count)

        pipeline = PngFrameStagingPipeline(
            record_written,
            cancel_event=cancel_event,
            wait_callback=QApplication.processEvents,
            shutdown_wait_callback=lambda: QApplication.processEvents(
                QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents
            ),
            queue_capacity=max(1, queue_capacity),
            defer_start=True,
        )
        # Take ownership before starting any writer; a later start failure
        # must flow through the normal preparation cleanup/retry path.
        self.frames.png_pipeline = pipeline
        try:
            pipeline.start()
        except PngFrameStagingCancelled as error:
            raise RenderCancelledError(str(error)) from error
        except PngFrameStagingError as error:
            raise RenderError(str(error)) from error

    def finish_png_pipeline(self) -> None:
        window = self.window
        pipeline = self.frames.png_pipeline
        if pipeline is None:
            return
        try:
            pipeline.finish()
        except PngFrameStagingCancelled as error:
            raise RenderCancelledError(str(error)) from error
        except PngFrameStagingError as error:
            raise RenderError(str(error)) from error
        if self.frames.png_pipeline is pipeline:
            self.frames.png_pipeline = None
        LOGGER.info(
            "PNG frame staging pipeline drained: peak_buffered_frames=%d",
            pipeline.peak_buffered_frames,
        )

    def cancel_png_pipeline(self) -> None:
        window = self.window
        pipeline = self.frames.png_pipeline
        if pipeline is not None:
            pipeline.cancel()
            if self.frames.png_pipeline is pipeline:
                self.frames.png_pipeline = None

    @staticmethod
    def animation_sample_rate(output_fps: int) -> int:
        """Sample Canvas motion at the exact frame rate selected for export."""
        return max(1, min(240, int(output_fps)))

    def clear_frame_staging(self) -> None:
        """Release disk-backed captured frames after every export completion path."""
        window = self.window
        window._stop_export_storage_monitor()
        window._cancel_export_png_pipeline()
        if self.frames.metrics is not None:
            summary = self.frames.metrics.snapshot()
            self.frames.last_metrics = summary
            LOGGER.info(
                "Export frame staging summary: captures=%d files=%d reused=%d "
                "bytes=%d largest=%d (%dx%d) elapsed=%.3fs streams=%s",
                summary.capture_count,
                summary.unique_file_count,
                summary.reused_frame_count,
                summary.total_bytes,
                summary.largest_file_bytes,
                summary.largest_width,
                summary.largest_height,
                summary.elapsed_seconds,
                {
                    key: {
                        "files": summary.stream_file_counts[key],
                        "bytes": summary.stream_bytes.get(key, 0),
                    }
                    for key in sorted(summary.stream_file_counts)
                },
            )
        if self.frames.staging is not None:
            self.frames.staging.cleanup()
            self.frames.staging = None
        self.frames.index = 0
        self.frames.capture_count = 0
        self.frames.cache.clear()
        self.frames.metrics = None

    # -- main-form lock --------------------------------------------------

    def lock_main_form(self) -> None:
        """Block every main-form interaction while an export is in flight."""
        window = self.window
        if window._export_ui_lock_state is not None:
            return
        central_widget = window.centralWidget()
        menu_bar = window.menuBar()
        window._export_ui_lock_state = (
            central_widget.isEnabled(),
            menu_bar.isEnabled(),
            window.toolbar.isEnabled(),
            window.export_action.isEnabled(),
            window.acceptDrops(),
        )
        central_widget.setEnabled(False)
        menu_bar.setEnabled(False)
        window.toolbar.setEnabled(False)
        window.export_action.setEnabled(False)
        window.setAcceptDrops(False)

    def unlock_main_form(self) -> None:
        """Restore the main form after every successful, failed, or cancelled export."""
        window = self.window
        window._export_restore_pending = False
        state = window._export_ui_lock_state
        if state is None:
            return
        window._export_ui_lock_state = None
        central_enabled, menu_enabled, toolbar_enabled, export_enabled, accepts_drops = state
        window.centralWidget().setEnabled(central_enabled)
        window.menuBar().setEnabled(menu_enabled)
        window.toolbar.setEnabled(toolbar_enabled)
        window.export_action.setEnabled(export_enabled)
        window.setAcceptDrops(accepts_drops)

    # -- notifications -------------------------------------------------

    @staticmethod
    def notification_allowed(
        settings: AppSettings,
        step: str,
        application_active: bool,
    ) -> bool:
        """Apply the master, per-stage, and focus notification preferences."""
        if not settings.export_notifications_enabled:
            return False
        enabled_for_step = {
            "visuals": settings.export_notify_visuals,
            "audio": settings.export_notify_audio,
            "effects": settings.export_notify_effects,
            "encode": settings.export_notify_encode,
            "complete": settings.export_notify_complete,
            "failures": settings.export_notify_failures,
        }.get(step, False)
        if not enabled_for_step:
            return False
        return (
            settings.export_notification_mode == "always"
            or not application_active
        )

    def sync_notification_tray(self, settings: AppSettings) -> None:
        """Create a tray endpoint only while export notifications are enabled."""
        window = self.window
        if not settings.export_notifications_enabled:
            if window._notification_tray is not None:
                window._notification_tray.hide()
                window._notification_tray.deleteLater()
                window._notification_tray = None
            return
        self.ensure_notification_tray()

    def ensure_notification_tray(self) -> QSystemTrayIcon | None:
        window = self.window
        if window._notification_tray is not None:
            return window._notification_tray
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return None
        icon = QApplication.windowIcon()
        if icon.isNull():
            icon = window.style().standardIcon(QStyle.StandardPixmap.SP_ComputerIcon)
        tray = QSystemTrayIcon(icon, window)
        tray.setToolTip("Music Motion Studio")
        tray.messageClicked.connect(window._restore_from_export_notification)
        tray.show()
        window._notification_tray = tray
        return tray

    def restore_from_notification(self) -> None:
        """Bring the running export or completed workspace back to the user."""
        window = self.window
        if window.isMinimized():
            window.showNormal()
        else:
            window.show()
        window.raise_()
        window.activateWindow()
        if window._export_dialog is not None:
            window._export_restore_pending = False
            window._export_dialog.show()
            window._export_dialog.raise_()
            window._export_dialog.activateWindow()

    def show_system_notification(
        self,
        title: str,
        message: str,
        *,
        critical: bool = False,
    ) -> bool:
        window = self.window
        tray = self.ensure_notification_tray()
        if tray is None:
            return False
        icon = (
            QSystemTrayIcon.MessageIcon.Critical
            if critical else QSystemTrayIcon.MessageIcon.Information
        )
        tray.showMessage(title, message, icon, 7000)
        return True

    def notify_stage(self, stage: str) -> None:
        """Notify once when the export crosses into a user-facing phase."""
        window = self.window
        step = ExportProgressDialog._stage_key(stage)
        if step in window._export_notified_steps:
            return
        window._export_notified_steps.add(step)
        settings = window.settings_service.current
        application_active = (
            QApplication.applicationState() == Qt.ApplicationState.ApplicationActive
        )
        if not window._export_notification_allowed(
            settings, step, application_active,
        ):
            return
        korean = window.translator.is_korean
        names = {
            "visuals": "화면 준비" if korean else "Visual preparation",
            "audio": "오디오 준비" if korean else "Audio preparation",
            "effects": "효과 준비" if korean else "Effects preparation",
            "encode": "영상 만들기" if korean else "Creating video",
            "complete": "내보내기 완료" if korean else "Export complete",
        }
        if window._active_export_output_path and is_audio_export(window._active_export_output_path):
            names["encode"] = "오디오 저장" if korean else "Saving audio"
        name = names.get(step)
        if name is None:
            return
        output_name = (
            window._active_export_output_path.name
            if window._active_export_output_path is not None else ""
        )
        if step == "complete":
            title = "내보내기 완료" if korean else "Export complete"
            message = (
                f"{output_name} 파일을 만들었습니다."
                if korean else f"Created {output_name}."
            )
        else:
            title = "내보내기 진행" if korean else "Export progress"
            message = (
                f"{name} 단계를 시작했습니다."
                if korean else f"Started: {name}."
            )
        window._show_system_notification(title, message)

    def notify_problem(self, message: str, *, cancelled: bool = False) -> None:
        window = self.window
        settings = window.settings_service.current
        application_active = (
            QApplication.applicationState() == Qt.ApplicationState.ApplicationActive
        )
        if not window._export_notification_allowed(
            settings, "failures", application_active,
        ):
            return
        korean = window.translator.is_korean
        if cancelled:
            title = "내보내기 취소" if korean else "Export cancelled"
            detail = (
                "진행 중인 내보내기를 안전하게 취소했습니다."
                if korean else "The active export was cancelled safely."
            )
        else:
            title = "내보내기 오류" if korean else "Export failed"
            detail = message.strip().replace("\n", " ")[:220]
        window._show_system_notification(
            title, detail, critical=not cancelled,
        )

    def handle_render_progress(
        self,
        export_dialog: ExportProgressDialog,
        stage: str,
        fraction: float,
        message: str,
        preparation_weight: float = EXPORT_PREPARATION_PROGRESS_WEIGHT,
    ) -> None:
        """Keep progress UI, status activity, and notifications synchronized.

        ``preparation_weight`` is 0 for a live (piped) export, whose renderer
        progress already covers Canvas capture.
        """
        window = self.window
        overall = preparation_weight + (1.0 - preparation_weight) * fraction
        export_dialog.update_progress(stage, overall, message)
        window.activity_progress.update(
            "export", overall, export_dialog.status_line(stage, message),
            steps=export_dialog.step_progress(stage),
        )
        window._notify_export_stage(stage)

    @staticmethod
    def format_bytes(count: int) -> str:
        value = float(max(0, count))
        for unit in ("B", "KB", "MB", "GB"):
            if value < 1024.0:
                return f"{value:.1f} {unit}"
            value /= 1024.0
        return f"{value:.1f} TB"

    # -- storage monitor -------------------------------------------------

    def start_storage_monitor(self, output_path: str | Path) -> None:
        """Track export-owned files without walking large folders on the UI thread."""
        window = self.window
        window._stop_export_storage_monitor()
        monitor = ExportStorageMonitor(output_path, window)
        if self.frames.staging is not None:
            monitor.set_path("frames", self.frames.staging.name)
        monitor.snapshot_ready.connect(window._handle_export_storage_snapshot)
        window._export_storage_monitor = monitor
        monitor.start()
        dialog = window._export_dialog
        if dialog is not None:
            dialog.cancel_requested.connect(window._freeze_export_storage_monitor)

    def freeze_storage_monitor(self) -> None:
        """Stop live storage sampling the instant a cancel is confirmed.

        Cancellation stops the encoders quickly, but a still-polling monitor kept
        showing the last few numbers and made the export look like it was still
        writing. Halt sampling immediately; cleanup still runs in stop_...().
        """
        monitor = self.window._export_storage_monitor
        if monitor is not None:
            monitor.stop()

    def handle_storage_path(
        self, kind: str, path: str | Path | None,
    ) -> None:
        monitor = self.window._export_storage_monitor
        if monitor is not None:
            monitor.set_path(kind, path)

    def handle_storage_snapshot(self, snapshot: object) -> None:
        dialog = self.window._export_dialog
        if dialog is not None:
            dialog.update_storage_snapshot(snapshot)

    def stop_storage_monitor(self) -> None:
        window = self.window
        monitor = window._export_storage_monitor
        window._export_storage_monitor = None
        if monitor is None:
            return
        monitor.stop()
        if not monitor.wait(3000):
            LOGGER.warning("Export storage monitor did not stop within three seconds.")
        monitor.deleteLater()

    # -- staging space / preflight ---------------------------------------

    def prepare_staging_space(
        self, render_settings: RenderSettings, duration_seconds: float,
        layer_count: int, use_streamed_visuals: bool, korean: bool,
        piped_visuals: bool = False,
    ) -> bool:
        """Redirect frame staging to the output drive if the temp drive is short,
        and warn before starting when neither drive has comfortable room.

        Returns ``False`` only when the user declines to continue anyway.
        """
        window = self.window
        raw_frame_bytes = max(
            1, render_settings.output_width * render_settings.output_height * 3
        )
        seconds = max(0.0, duration_seconds)
        # ffv1 / libx264rgb (or deflated PNGs) on Canvas content: conservatively
        # ~40% of raw RGB, once per visual layer. Live capture pipes the Canvas
        # into the final encoder, leaving only a few still PNGs per layer.
        intermediate = (
            int(raw_frame_bytes * 0.4 * 4 * max(1, layer_count))
            if piped_visuals else
            int(
                raw_frame_bytes * render_settings.fps * seconds
                * 0.4 * max(1, layer_count if use_streamed_visuals else 1)
            )
        )
        final_video = int(raw_frame_bytes * render_settings.fps * seconds * 0.08)
        temp_need = int(intermediate * 1.3)
        output_need = int(intermediate * 0.4) + final_video

        def free_bytes(location: Path) -> int | None:
            try:
                return shutil.disk_usage(location).free
            except OSError:
                return None

        system_temp = Path(tempfile.gettempdir())
        output_parent = (
            window._active_export_output_path.parent
            if window._active_export_output_path is not None else None
        )
        staging_dir: Path | None = None
        temp_free = free_bytes(system_temp)
        if (
            temp_free is not None
            and temp_free < int(temp_need * 1.15)
            and output_parent is not None
        ):
            output_free = free_bytes(output_parent)
            if (
                output_free is not None
                and output_free > int((temp_need + output_need) * 1.2)
            ):
                staging_dir = output_parent
                LOGGER.info(
                    "Staging export frames on the output drive (%s); the system "
                    "temporary drive is short on space.", output_parent,
                )
        window._clear_export_frame_staging()
        self.frames.staging = TemporaryDirectory(
            prefix="playlist-video-frames-",
            dir=str(staging_dir) if staging_dir is not None else None,
        )
        self.frames.index = 0

        checks = [(Path(self.frames.staging.name), temp_need)]
        if output_parent is not None:
            checks.append((output_parent, output_need))
        shortfalls: list[str] = []
        for location, required in checks:
            free = free_bytes(location)
            if free is not None and free < int(required * 1.15):
                drive = location.anchor or str(location)
                shortfalls.append(
                    f"{drive}  —  {window._format_bytes(free)} free / "
                    f"~{window._format_bytes(required)} needed"
                )
        if not shortfalls:
            return True
        detail = "\n".join(shortfalls)
        answer = QMessageBox.warning(
            window,
            "저장 공간 부족 가능성" if korean else "Low disk space",
            (
                "무손실 중간 파일과 최종 영상을 저장할 임시/출력 공간이 부족할 수 "
                "있습니다. 내보내는 도중 공간이 모자라면 실패할 수 있습니다.\n\n"
                f"{detail}\n\n그래도 계속 진행할까요?"
                if korean else
                "The temporary or output drive may not have enough room for the "
                "lossless intermediate files and the final video, so the export "
                "could fail partway through.\n\n"
                f"{detail}\n\nContinue anyway?"
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def report_preparation_progress(
        self, fraction: float, detail: str,
    ) -> None:
        """Show one Canvas-preparation progress update from the export session."""
        window = self.window
        if window._export_dialog is None:
            return
        window._export_dialog.update_progress(
            "Preparing visual frames", fraction, detail,
        )
        window.activity_progress.update(
            "export", fraction, detail, steps=window._export_dialog.step_progress("Preparing visual frames"),
        )

    def stop_live_preparation_workers(self, cancel_streams) -> None:
        """Stop pending live workers; reject reentrant cleanup while pumping Qt."""
        if self._live_cleanup_in_progress:
            raise RenderError("Final render cleanup is already in progress.")
        self._live_cleanup_in_progress = True
        try:
            self._stop_live_preparation_workers(cancel_streams)
        finally:
            self._live_cleanup_in_progress = False

    def _stop_live_preparation_workers(self, cancel_streams) -> None:
        """Stop all pending live workers, retaining any whose join fails."""
        failures = []

        def attempt(label, action):
            try:
                action()
                return True
            except Exception as error:
                LOGGER.exception("Live export cleanup failed: %s", label)
                failures.append(error)
                return False

        for worker in tuple(self._pending_live_workers):
            attempt("request final render cancellation", worker.cancel)
        # Close Canvas inputs even if cancellation itself failed; FFmpeg may
        # be blocked reading them. Still attempt every worker join on error.
        attempt("cancel capture streams", cancel_streams)

        def join(worker):
            # Keep Qt paints and cancellation timers flowing without
            # relinquishing the worker or accepting user input mid-cleanup.
            if not wait_for_qthread_bounded(worker, 5000):
                raise RenderError("Final render worker shutdown could not be confirmed.")
            stop_qthread_now(worker)

        for worker in tuple(self._pending_live_workers):
            if attempt("join final render worker", lambda worker=worker: join(worker)):
                self._pending_live_workers.remove(worker)
        if failures:
            raise failures[0]

    def cancel_active_session(self) -> None:
        """Stop capture streams and any final encoder not yet handed over."""
        window = self.window
        session = window._active_export_session
        cancel_streams = (session.cancel_streams if session is not None
                          else window._cancel_export_png_pipeline)
        if self._pending_live_workers:
            self.stop_live_preparation_workers(cancel_streams)
        else:
            cancel_streams()
        # A failed shutdown may still own staging or a live process.
        # Keep the session reachable until all cleanup has succeeded.
        if window._active_export_session is session:
            window._active_export_session = None

    def abort_capture_preparation(self, error: Exception, *, cancelled: bool = False) -> None:
        """Keep the preparation reservation and staging until streams stop.

        The progress dialog owns an explicit retry action after capture has
        unwound. Never start fallback or unlock the form on an unconfirmed stop.
        """
        window = self.window
        korean = window.translator.is_korean
        token = window._export_preparation_cancel
        if token is not None:
            token.set()
        try:
            self.cancel_active_session()
        except Exception as cleanup_error:
            LOGGER.exception("Capture preparation shutdown could not be confirmed")
            message = (
                "내보내기 작업 종료를 확인하지 못했습니다. 임시 파일은 보존됩니다. "
                "정리 다시 시도를 눌러 주세요."
                if korean else
                "Export shutdown could not be confirmed. Temporary files are retained. "
                "Select Retry cleanup to try again."
            )
            dialog = window._export_dialog

            def retry():
                if window._export_preparation_cancel is token:
                    self.abort_capture_preparation(error, cancelled=cancelled)

            if dialog is not None:
                dialog.show_cleanup_retry(message, str(cleanup_error), retry)
            window.statusBar().showMessage(message)
            return

        self.cleanup_aborted_preparation()
        window._active_export_output_path = None
        try:
            if cancelled:
                self.notify_problem("Export preparation was cancelled.", cancelled=True)
                window.statusBar().showMessage(
                    "내보내기를 취소했습니다." if korean else "Export cancelled.", 5000
                )
            else:
                if not isinstance(error, RenderError):
                    report_unexpected_error("Preparing export frames", error)
                self.notify_problem(str(error))
                QMessageBox.critical(
                    window, "내보내기 오류" if korean else "Export error", str(error)
                )
        finally:
            window._resume_close_after_export_cancel()

    def resolve_render_settings(
        self, renderer: "FFmpegRenderer", requested_app_settings: AppSettings,
        output: str, save_as_default: bool,
    ) -> tuple[list, RenderSettings, AppSettings, str, bool] | None:
        """Resolve the encoder and run the export preflight.

        Returns ``(active_tracks, render_settings, effective_app_settings,
        encoder_label, automatic)`` on success, or ``None`` when the user
        cancelled or the preflight failed (a dialog was already shown).
        """
        window = self.window
        korean = window.translator.is_korean
        automatic_encoder = (
            requested_app_settings.video_codec == AUTO_VIDEO_ENCODER
        )
        effective_encoder = (
            VideoEncoderAdvisor.automatic_encoder()
            if automatic_encoder else requested_app_settings.video_codec
        )
        selected_app_settings = replace(
            requested_app_settings, video_codec=effective_encoder,
        )
        active_tracks = [track for track in window.playlist_service.tracks if track.enabled]
        if not active_tracks:
            QMessageBox.warning(
                window,
                "내보내기 오류" if korean else "Export error",
                "내보낼 음악을 하나 이상 선택하세요."
                if korean else "Select at least one music track to export.",
            )
            return None
        width, height = selected_app_settings.resolution
        selected_app_settings = replace(
            selected_app_settings,
            # Workload is selected from the actual export cost so the user
            # does not need to tune a machine-specific setting before export.
            work_mode=ExportPolicy.choose_work_mode(
                width, height, selected_app_settings.fps,
            ),
        )
        render_settings = selected_app_settings.render_settings()
        try:
            renderer.preflight_export(active_tracks, output, render_settings)
        except EncoderUnavailableError as error:
            if not (
                automatic_encoder
                and effective_encoder == NVIDIA_H264_ENCODER
            ):
                QMessageBox.critical(
                    window,
                    "내보내기 사전 검사 실패" if korean else "Export preflight failed",
                    str(error),
                )
                return None
            answer = QMessageBox.warning(
                window,
                "NVIDIA 인코더 사용 실패" if korean else "NVIDIA encoder failed",
                (
                    "NVIDIA GPU를 감지하여 NVENC 인코더를 자동으로 시도했지만 "
                    "사용할 수 없습니다. 그래픽 드라이버, 다른 프로그램의 GPU 인코딩 "
                    "사용 또는 FFmpeg 호환성 문제일 수 있습니다.\n\n"
                    f"오류 내용:\n{error}\n\n"
                    "CPU H.264 인코더로 다시 검사하고 내보내기를 계속할까요? "
                    "속도는 느릴 수 있지만 결과 영상의 해상도와 FPS는 유지됩니다."
                )
                if korean else
                (
                    "An NVIDIA GPU was detected and NVENC was tried automatically, "
                    "but it could not be used. The GPU driver, another application's "
                    "encoder session, or FFmpeg compatibility may be the cause.\n\n"
                    f"Error:\n{error}\n\n"
                    "Retry the preflight and continue export with CPU H.264? It may "
                    "be slower, but the output resolution and FPS will be preserved."
                ),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return None
            effective_encoder = CPU_H264_ENCODER
            # Preserve the workload policy resolved for this export. Only
            # the encoder changes; the persisted defaults may have an
            # unrelated work mode from a previous, smaller project.
            selected_app_settings = replace(
                selected_app_settings, video_codec=effective_encoder,
            )
            render_settings = selected_app_settings.render_settings()
            try:
                renderer.preflight_export(active_tracks, output, render_settings)
            except RenderError as cpu_error:
                QMessageBox.critical(
                    window,
                    "CPU 인코더 검사 실패" if korean else "CPU encoder check failed",
                    str(cpu_error),
                )
                return None
        except RenderError as error:
            QMessageBox.critical(
                window, "내보내기 사전 검사 실패" if korean else "Export preflight failed",
                str(error),
            )
            return None
        if save_as_default:
            # Preserve "Automatic" as the preference; the concrete encoder is
            # selected again for the hardware available at the next export.
            window.settings_service.save(requested_app_settings)
        encoder_name = next(
            (
                label for label, codec in VIDEO_ENCODERS.items()
                if codec == selected_app_settings.video_codec
            ),
            selected_app_settings.video_codec,
        )
        if automatic_encoder:
            encoder_name = (
                f"자동 선택 → {encoder_name}"
                if korean else f"Automatic → {encoder_name}"
            )
        return (
            active_tracks, render_settings, selected_app_settings,
            encoder_name, automatic_encoder,
        )

    # -- core export orchestration -----------------------------------------

    def export_video(self, _options=None, *, _force_ffmpeg=False) -> None:
        """Render the static Canvas and enabled playlist tracks to an MP4 file."""
        window = self.window
        korean = window.translator.is_korean
        if window._render_worker is not None or window._export_preparation_cancel is not None:
            return
        if _options is not None and Path(_options.output_path).exists():
            QMessageBox.warning(
                window, "내보내기 파일 충돌" if korean else "Output file conflict",
                "출력 파일이 이미 존재합니다. 다른 이름을 선택해 주세요." if korean
                else "Output now exists; choose a new filename before retrying.",
            )
            return
        # Offer the empty-playlist fix before FFmpeg setup, so a new project
        # on a machine without FFmpeg still gets the "add music" recovery.
        active_tracks = [track for track in window.playlist_service.tracks if track.enabled]
        if not active_tracks:
            if not window._offer_music_for_empty_playlist(
                "영상 내보내기" if korean else "Export video"
            ):
                return
            active_tracks = [track for track in window.playlist_service.tracks if track.enabled]
        invalid_track = next(
            (track for track in active_tracks if track.duration_seconds <= 0.0), None
        )
        if invalid_track is not None:
            QMessageBox.warning(
                window,
                "음원 길이 오류" if korean else "Invalid audio duration",
                (f"'{invalid_track.title}' 곡의 길이를 확인할 수 없습니다. "
                 "FFmpeg 설정과 원본 음원을 확인한 뒤 다시 추가해 주세요.")
                if korean else
                (f"The duration of '{invalid_track.title}' could not be determined. "
                 "Check FFmpeg and the source audio, then add the track again."),
            )
            return
        project_defaults, saved_export = settings_for_project(
            window.settings_service.current, window.project_settings,
        )
        output_directory = project_defaults.output_directory
        default_directory = (
            Path(output_directory) if output_directory
            else window.settings_service.default_output_directory()
        )
        project = window.project_settings
        export_options = _options or ExportSettingsDialog(
            project_defaults,
            len(active_tracks),
            window._playlist_duration(active_tracks),
            window.translator,
            default_directory / f"{project_export_stem(project.title)}.mp4",
            window,
            canvas_size=(
                round(window.canvas.scene_model.artboard_rect.width()),
                round(window.canvas.scene_model.artboard_rect.height()),
            ),
            project_info={
                "title": project.title,
                "author": project.author,
                "created_at": project.created_at,
                "created_app_version": project.created_app_version,
                "path": str(window.current_project_path or ""),
            },
            project_thumbnail=window._project_thumbnail_image(),
            initial_export=saved_export,
        )
        if _options is None and export_options.exec() != export_options.DialogCode.Accepted:
            return
        requested_app_settings = export_options.app_settings
        output = str(export_options.output_path)
        # Persist each confirmed project's choices immediately without
        # changing defaults for a different project.
        backend_combo = getattr(export_options, "compositor_backend_combo", None)
        compositor_backend = str(backend_combo.currentData() or "auto") if backend_combo is not None else "auto"
        needs_document_save = not _force_ffmpeg and remember_export_preferences(
            window.project_settings, requested_app_settings,
            engine="native_gpu",
            compositor_backend=compositor_backend,
            kind=str(export_options.export_type_combo.currentData() or "video"),
            file_format=export_options.output_format,
        )
        if needs_document_save:
            # Unknown legacy creation identities have no safe QSettings key.
            # Use ordinary edit tracking so autosave, undo and close prompts
            # preserve the confirmed settings even if rendering later fails.
            window._schedule_history()
        sequential_subtitles = is_subtitle_export(output) and window.project_settings.transition_mode == "none"
        if sequential_subtitles and (not uses_gapless_playlist(active_tracks)
                                     or not all(Path(track.file_path).is_file() for track in active_tracks)):
            self.export_subtitles(active_tracks, output)
            return
        try:
            configured_path = window.settings_service.current.ffmpeg_path or None
            renderer = FFmpegRenderer(configured_path)
            # A competing process may create the chosen filename after the
            # dialog closes. Never replace that new file silently.
            renderer.prevent_output_overwrite = True
        except FFmpegNotFoundError:
            if sequential_subtitles:
                # Keep metadata-only subtitle export available offline. Exact
                # sample boundaries are optional when no decoder is installed.
                self.export_subtitles(active_tracks, output)
                return
            answer = QMessageBox.warning(
                window, "FFmpeg 필요" if korean else "FFmpeg required",
                (
                    "영상·오디오 내보내기와 믹싱 시간 확인에는 FFmpeg 설치가 필요합니다.\n\n"
                    "확인을 누르면 설정의 FFmpeg 설치 화면으로 이동합니다. "
                    "자동 설치를 사용하거나 기존 ffmpeg.exe를 선택해 주세요."
                ) if korean else (
                    "FFmpeg is required to export video/audio or resolve mix timing.\n\n"
                    "Click OK to open the FFmpeg setup page. Use automatic "
                    "installation or select an existing ffmpeg executable."
                ),
                QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Ok,
            )
            if answer == QMessageBox.StandardButton.Ok:
                window._show_settings(focus_ffmpeg=True)
            return
        if is_subtitle_export(output):
            self.export_subtitles(active_tracks, output, renderer)
            return
        if is_audio_export(output):
            render_settings = RenderSettings(audio_bitrate=requested_app_settings.audio_bitrate)
            try:
                renderer.preflight_export(active_tracks, output, render_settings)
            except RenderError as error:
                QMessageBox.critical(
                    window, "내보내기 사전 검사 실패" if korean else "Export preflight failed", str(error),
                )
                return
            if export_options.save_as_default:
                window.settings_service.save(requested_app_settings)
            self.start_audio_export(renderer, active_tracks, output, render_settings)
            return
        if not _force_ffmpeg:
            renderer.prevent_output_overwrite = True
            if self.start_gpu_export(renderer, active_tracks, output, export_options):
                return
            # Fallback consent applies only to this export, not saved preferences.
            if Path(output).exists():
                QMessageBox.warning(
                    window, "내보내기 파일 충돌" if korean else "Output file conflict",
                    "출력 파일이 이미 존재합니다. 다른 이름을 선택해 주세요." if korean
                    else "Output now exists; choose a new filename before retrying.",
                )
                return
        resolved = self.resolve_render_settings(
            renderer, requested_app_settings, output,
            not _force_ffmpeg and export_options.save_as_default,
        )
        if resolved is None:
            return
        (
            active_tracks, render_settings, selected_app_settings,
            encoder_name, automatic_encoder,
        ) = resolved
        render_scale = canvas_render_scale(
            window.canvas.scene_model, render_settings,
        )
        upscale_warnings = window._export_upscale_warnings(
            active_tracks, render_settings, render_scale, korean,
        )
        if upscale_warnings:
            listed = "\n".join(upscale_warnings[:5])
            if QMessageBox.question(
                window,
                "낮은 해상도 이미지" if korean else "Low-resolution images",
                (
                    "다음 이미지 소스는 원본 해상도보다 크게 표시되어 흐릿할 수 "
                    f"있습니다:\n\n{listed}\n\n더 큰 이미지를 사용하면 화질이 "
                    "좋아집니다. 그대로 내보낼까요?"
                    if korean else
                    "These image sources are shown larger than their source "
                    f"resolution and may look soft:\n\n{listed}\n\nUsing larger "
                    "images improves quality. Export anyway?"
                ),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                return
        font_warnings = self.font_warnings(korean)
        if font_warnings:
            listed = "\n".join(font_warnings[:5])
            if QMessageBox.question(
                window,
                "대체 폰트 확인" if korean else "Check fallback fonts",
                (
                    "다음 텍스트 요소의 폰트를 내보내기 환경에서 찾지 못할 수 있습니다:\n\n"
                    f"{listed}\n\n계속 내보낼까요?"
                    if korean else
                    "These text elements may use a fallback font during export:\n\n"
                    f"{listed}\n\nContinue export?"
                ),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            ) != QMessageBox.StandardButton.Yes:
                return
        work_mode_name = {
            WORK_MODE_STABLE: "안정" if korean else "Stable",
            WORK_MODE_AUTO: "자동" if korean else "Automatic",
            WORK_MODE_MAX_SPEED: "최대 속도" if korean else "Maximum speed",
        }.get(
            render_settings.work_mode,
            "자동" if korean else "Automatic",
        )
        settings_summary = (
            (
                f"해상도 {render_settings.output_width} × {render_settings.output_height}"
                f" · {selected_app_settings.fps} FPS\n"
                f"엔진 FFmpeg · 비디오 인코더 {encoder_name}\n"
                f"작업 모드 {work_mode_name} · CRF {selected_app_settings.crf}"
                f" · 인코딩 속도 {selected_app_settings.preset}"
                f" · 오디오 AAC {selected_app_settings.audio_bitrate}"
            )
            if korean else
            (
                f"Resolution {render_settings.output_width} × {render_settings.output_height}"
                f" · {selected_app_settings.fps} FPS\n"
                f"Engine FFmpeg · Video encoder {encoder_name}\n"
                f"Work mode {work_mode_name} · CRF {selected_app_settings.crf}"
                f" · Encoding speed {selected_app_settings.preset}"
                f" · Audio AAC {selected_app_settings.audio_bitrate}"
            )
        )
        window._export_notified_steps.clear()
        window._active_export_output_path = Path(output).expanduser().resolve()
        window._pending_export_result = None
        preparation_cancel = threading.Event()
        window._export_preparation_cancel = preparation_cancel
        window._export_dialog = ExportProgressDialog(window)
        window._export_dialog.set_korean(korean)
        window._export_dialog.set_export_details(
            len(active_tracks), window._playlist_duration(active_tracks),
            settings_summary, output,
        )
        initial_storage_estimate = estimate_export_storage(
            render_settings.output_width, render_settings.output_height,
            render_settings.fps, window._playlist_duration(active_tracks),
            selected_app_settings.crf, selected_app_settings.audio_bitrate,
            min(3, max(1, len(window.store.sources()))),
            piped=piped_export_supported(),
        )
        window._export_dialog.set_storage_estimate(initial_storage_estimate)
        window._export_dialog.set_busy(
            "Preparing visual frames",
            "캔버스와 애니메이션 프레임을 준비하고 있습니다."
            if korean else "Capturing Canvas and animation frames.",
        )
        request_preparation_cancel = preparation_cancel.set
        window._export_dialog.cancel_requested.connect(request_preparation_cancel)
        window._export_dialog.minimize_requested.connect(
            window._minimize_during_export
        )
        window._export_dialog.setWindowModality(Qt.WindowModality.WindowModal)
        window._lock_main_form_for_export()
        # Start after user confirmation dialogs and before export preparation.
        self._video_export_started_at = monotonic()
        window.activity_progress.begin(
            "export", "영상 내보내기" if korean else "Exporting video",
            detail="화면 프레임 준비 중" if korean else "Preparing visual frames",
        )
        window._notify_export_stage("Preparing visual frames")
        window.statusBar().showMessage(
            "화면 프레임 준비 중..." if korean else "Preparing visual frames..."
        )
        try:
            window._export_dialog.show()
            QApplication.processEvents()
            self.clear_audio_staging()
            window._clear_export_frame_staging()
            self.frames.staging = TemporaryDirectory(
                prefix="playlist-video-frames-"
            )
            self.frames.index = 0
        except Exception as error:
            self.cleanup_aborted_preparation()
            report_unexpected_error("Starting export preparation", error)
            self.notify_problem(str(error))
            window._active_export_output_path = None
            QMessageBox.critical(
                window, "내보내기 오류" if korean else "Export error", str(error)
            )
            window._resume_close_after_export_cancel()
            return
        window._active_export_session = None
        try:
            prepared_audio_path, compiled_plan = self.prepare_transition_audio(
                renderer, active_tracks, render_settings, preparation_cancel,
                lambda stage, fraction, message: window._export_dialog.set_busy(stage, message),
            )
            if (window.project_settings.transition_mode != "none"
                    and compiled_plan is not None and not compiled_plan.audio.transitions
                    and sum(track.enabled for track in active_tracks) > 1):
                # The mix fell back to back-to-back audio (a failed AutoMix
                # render, or no pair could be blended): say so instead of
                # letting the export look like the chosen transitions.
                window._export_dialog.log_output.add_detail(
                    "곡 전환을 만들지 못해 곡을 순서대로 이어서 내보냅니다."
                    if korean else
                    "No transitions could be made; the tracks are exported back to back."
                )
            animation_fps = window._export_animation_sample_rate(render_settings.fps)
            playlist_duration = (compiled_plan.duration_seconds if compiled_plan is not None
                                 else window._playlist_duration(active_tracks))
            window._export_dialog.set_export_details(
                len(active_tracks), playlist_duration, settings_summary, output,
            )
            visualizers = window._export_visualizers(active_tracks, render_scale, compiled_plan)
            video_clips = (
                self.video_clips(active_tracks, playlist_duration, render_settings.work_mode,
                                render_scale, compiled_plan)
                if compiled_plan is not None else
                window._export_video_clips(active_tracks, playlist_duration,
                                           render_settings.work_mode, render_scale)
            )
            plan = build_export_plan(
                window.canvas.scene_model, active_tracks, window.store.sources(),
                render_settings, playlist_duration, visualizers, video_clips,
                renderer, animation_fps, compiled_plan,
            )
            if not window._prepare_export_staging_space(
                render_settings, playlist_duration, len(plan.z_bands),
                plan.use_streamed_visuals, korean,
                piped_visuals=plan.use_piped_visuals,
            ):
                raise RenderCancelledError("Export cancelled at the disk-space check.")
            actual_storage_estimate = estimate_export_storage(
                render_settings.output_width, render_settings.output_height,
                render_settings.fps, playlist_duration,
                selected_app_settings.crf, selected_app_settings.audio_bitrate,
                max(1, len(plan.z_bands)),
                piped=plan.use_piped_visuals,
            )
            window._export_dialog.set_storage_estimate(actual_storage_estimate)
            self.start_storage_monitor(output)
            track_tempos = prepare_track_tempos(
                active_tracks, window.store.sources(), renderer.executable, preparation_cancel,
                pump_ui=QApplication.processEvents,
                on_start=lambda: self.report_preparation_progress(
                    0, "음악 템포 분석 중" if korean else "Analyzing music tempo",
                ),
            )
            stream_root = (
                Path(self.frames.staging.name)
                if (plan.use_streamed_visuals or plan.use_piped_visuals)
                and self.frames.staging is not None
                else None
            )

            def make_session(session_plan, bass_envelopes=None) -> ExportSession:
                return ExportSession(
                    scene=window.canvas.scene_model,
                    renderer=renderer,
                    plan=session_plan,
                    render_settings=render_settings,
                    active_tracks=active_tracks,
                    stream_root=stream_root,
                    preparation_cancel=preparation_cancel,
                    korean=korean,
                    staging=PngStaging(
                        stage_frame=window._stage_export_frame,
                        start_pipeline=lambda capacity: self.start_png_pipeline(
                            preparation_cancel, queue_capacity=capacity,
                        ),
                        finish_pipeline=self.finish_png_pipeline,
                        cancel_pipeline=window._cancel_export_png_pipeline,
                        pending_frames=lambda: (
                            self.frames.png_pipeline.pending_frames
                            if self.frames.png_pipeline is not None else 0
                        ),
                        queue_capacity=window._export_png_queue_capacity(render_settings),
                    ),
                    layer_worker_count=lambda count: window._export_layer_worker_count(
                        render_settings, count,
                    ),
                    report_progress=self.report_preparation_progress,
                    pump_ui=QApplication.processEvents,
                    shutdown_wait_callback=lambda: QApplication.processEvents(
                        QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents
                    ),
                    bass_envelopes=bass_envelopes,
                    track_tempos=track_tempos,
                )

            export_session = make_session(plan)
            window._active_export_session = export_session
            if plan.use_piped_visuals:
                if self.run_piped_export(
                    export_session,
                    lambda frames, static_layers: self.create_render_worker(
                        renderer, frames, static_layers, output, render_settings,
                        visualizers, video_clips, compiled_plan,
                        prepared_audio_path, preparation_weight=0.0,
                    ),
                    preparation_cancel,
                    request_preparation_cancel,
                    korean,
                ):
                    return
                # Nothing to pipe, or the live path failed: capture again
                # into the proven intermediate files. Those need far more room
                # than the live estimate checked above, so check again (this
                # also gives the fallback a fresh staging folder).
                plan = replace(plan, use_piped_visuals=False)
                if not window._prepare_export_staging_space(
                    render_settings, playlist_duration, len(plan.z_bands),
                    plan.use_streamed_visuals, korean,
                ):
                    raise RenderCancelledError(
                        "Export cancelled at the disk-space check."
                    )
                window._export_dialog.set_storage_estimate(estimate_export_storage(
                    render_settings.output_width, render_settings.output_height,
                    render_settings.fps, playlist_duration,
                    selected_app_settings.crf, selected_app_settings.audio_bitrate,
                    max(1, len(plan.z_bands)),
                ))
                # The recheck replaced the staging folder and stopped the
                # storage monitor along with the old one.
                self.start_storage_monitor(output)
                stream_root = (
                    Path(self.frames.staging.name)
                    if plan.use_streamed_visuals and self.frames.staging is not None
                    else None
                )
                export_session = make_session(plan, export_session.bass_envelopes)
                window._active_export_session = export_session
            artifacts = export_session.run()
            frames = artifacts.frames
            static_layers = artifacts.static_layers
        except RenderCancelledError as error:
            self.abort_capture_preparation(error, cancelled=True)
            return
        except Exception as error:
            self.abort_capture_preparation(error)
            return
        # Capture completed; the prepared artifacts now belong to staging,
        # not to the session. Retain the preparation reservation until the
        # final worker has accepted ownership.
        window._active_export_session = None
        self.start_prepared_worker(
            lambda: self.create_render_worker(
                renderer, frames, static_layers, output, render_settings,
                visualizers, video_clips, compiled_plan, prepared_audio_path,
            ),
            preparation_cancel, request_preparation_cancel, korean,
        )

    def start_prepared_worker(
        self, make_worker, preparation_cancel: threading.Event,
        request_preparation_cancel, korean: bool, *, audio_only: bool = False,
        before_start=None,
    ) -> None:
        """Hand prepared video or audio to a final worker, or abort safely."""
        context = "Starting audio export" if audio_only else "Starting video export"
        window = self.window
        worker = None
        start_attempted = False
        try:
            if preparation_cancel.is_set():
                raise RenderCancelledError("Export preparation was cancelled.")
            dialog = window._export_dialog
            # Keep preparation cancellation connected until start succeeds.
            # A cancel during dialog callbacks must prevent a new worker.
            if korean and not audio_only:
                dialog.setWindowTitle("내보내기 진행 상황")
                dialog.cancel_button.setText("취소")
            # Preserve the measured preparation result until render progress.
            worker = make_worker()
            window._render_worker = worker
            worker.succeeded.connect(window._export_succeeded)
            worker.failed.connect(window._export_failed)
            worker.cancelled.connect(window._export_cancelled)
            worker.finished.connect(window._export_finished)
            dialog.cancel_requested.connect(worker.cancel)
            if before_start is not None:
                before_start()
            if not audio_only:
                window.statusBar().showMessage("렌더링 중..." if korean else "Rendering...")
            if preparation_cancel.is_set():
                raise RenderCancelledError("Export preparation was cancelled.")
            start_attempted = True
            worker.start()
        except Exception as error:
            if (start_attempted and worker is not None
                    and (worker.isRunning() or worker.isFinished())):
                # A worker may have started before a wrapper raised. Its
                # terminal signals own cleanup; never delete its input files.
                self.terminal._finish_step("report worker start failure",
                    lambda: report_unexpected_error(context, error))
                self.terminal._finish_step("cancel started export worker", worker.cancel)
                window._export_preparation_cancel = None
                return
            self.abort_unstarted_worker(worker, preparation_cancel, error, context)
            return
        # Transfer any cancellation during start to the worker's own event.
        if preparation_cancel.is_set():
            self.terminal._finish_step("cancel newly started worker", worker.cancel)
        try:
            dialog.cancel_requested.disconnect(request_preparation_cancel)
        except (RuntimeError, TypeError):
            pass
        window._export_preparation_cancel = None

    def abort_unstarted_worker(self, worker, preparation_cancel, error, context: str) -> None:
        """Recover from setup failure only when the worker has not started."""
        window = self.window
        if worker is not None and window._render_worker is worker:
            self.terminal._finish_step("release unstarted render worker", self.release_render_worker)
        self.cleanup_aborted_preparation()
        window._active_export_output_path = None
        window._pending_export_result = None
        cancelled = isinstance(error, RenderCancelledError) or preparation_cancel.is_set()
        try:
            if cancelled:
                self.cancelled()
            else:
                self.terminal._finish_step("report worker setup failure",
                    lambda: report_unexpected_error(context, error))
                self.failed(str(error))
        finally:
            window._resume_close_after_export_cancel()

    def start_gpu_export(self, renderer, tracks, output, options) -> bool:
        """Return False only for an approved legacy FFmpeg fallback.

        True means GPU handling is complete or ongoing (including refusal).
        Retain the GUI bridge through queued close.
        """
        from copy import deepcopy
        from app.renderer.native_project_export import resolve_native_executable
        from app.renderer.native_project_support import validate_project_for_gpu_capture
        from app.renderer.native_project_video import native_video_setting_issues
        from app.renderer.native_dynamic_layers import build_dynamic_stack
        from app.renderer.native_project_frames import GuiProjectFrameSource
        from app.renderer.native_gpu_optimizations import NativeGpuOptimizations

        from app.services.video_encoder_service import (
            AUTO_VIDEO_ENCODER, NVIDIA_H264_ENCODER,
        )

        window = self.window
        requested = options.app_settings
        retry_options = _RetryExportOptions(requested, Path(output).resolve())
        automatic_encoder = requested.video_codec == AUTO_VIDEO_ENCODER
        selected_codec = NVIDIA_H264_ENCODER if automatic_encoder else requested.video_codec
        encoder_selection = (
            "auto" if automatic_encoder
            else "nvenc" if selected_codec == NVIDIA_H264_ENCODER
            else "explicit"
        )
        settings = replace(requested, video_codec=selected_codec).render_settings()
        project = deepcopy(window._project_document())
        optimization_profile = NativeGpuOptimizations.for_profile("automatic")
        width, height = project.canvas.width, project.canvas.height
        scale = settings.output_width / width
        try:
            if not 1 <= settings.fps <= 120:
                raise RenderError("Rust GPU supports 1–120 FPS.")
            if Path(output).suffix.lower().lstrip(".") not in {"mp4", "mov", "mkv"} or Path(output).exists():
                raise RenderError(
                    "Rust GPU requires a new MP4, MOV, or MKV filename; existing output will not be overwritten."
                )
            if round(height * scale) != settings.output_height:
                raise RenderError("GPU output must preserve the project Canvas aspect ratio.")
            validate_project_for_gpu_capture(project, scale=scale, source_policy="dynamic-audio",
                                             gpu_video=optimization_profile.gpu_video)
            build_dynamic_stack(project, scale, gpu_video=optimization_profile.gpu_video)
            resolve_native_executable()
        except (RenderError, ValueError) as error:
            # Show only the selected language, not a mixed Korean/English
            # diagnostic copied into a production dialog. Preserve the
            # original technical exception in application logs.
            logging.warning("Native GPU export preflight rejected: %s", error)
            korean = window.translator.is_korean
            reason = str(error)
            if "output scale must be" in reason:
                detail_ko = "선택한 출력 배율은 GPU 렌더러의 지원 범위를 벗어났습니다."
                detail_en = "The selected output scale is outside the GPU renderer limits."
            elif "Scaled project Canvas must be even" in reason:
                detail_ko = (
                    "GPU 내보내기는 가로·세로가 짝수인 64×64~3840×2160 "
                    "해상도를 지원합니다."
                )
                detail_en = (
                    "GPU export requires even dimensions between 64×64 and 3840×2160."
                )
            elif "preserve the project Canvas aspect ratio" in reason:
                detail_ko = "출력 해상도는 프로젝트 캔버스와 가로·세로 비율이 같아야 합니다."
                detail_en = "The output resolution must match the project Canvas aspect ratio."
            elif "new MP4 filename" in reason or "MP4, MOV, or MKV" in reason:
                detail_ko = "GPU 내보내기는 기존 파일을 덮어쓰지 않는 새 MP4, MOV 또는 MKV 파일이 필요합니다."
                detail_en = "GPU export requires a new MP4, MOV, or MKV file and cannot overwrite existing files."
            elif "supports 1–120 FPS" in reason:
                detail_ko = "GPU 내보내기 프레임률은 1~120FPS여야 합니다."
                detail_en = "GPU export supports 1–120 FPS."
            elif "no enabled tracks" in reason.lower():
                detail_ko = "내보낼 수 있는 활성 재생 목록이 없습니다."
                detail_en = "There are no enabled playlist tracks to export."
            elif ("unsupported project sources" in reason
                  or "native_video_frame_provider_unavailable" in reason
                  or "requires_separate_export_overlay" in reason
                  or "contains separately-rendered dynamic sources" in reason):
                detail_ko = "현재 프로젝트에 GPU 내보내기에서 지원하지 않는 영상 또는 효과가 있습니다."
                detail_en = "This project contains a video or effect not supported by GPU export."
                if "native_video_frame_provider_unavailable" in reason:
                    rejected = [
                        s.name or s.id for s in project.sources
                        if s.visible and s.source_type is SourceType.VIDEO
                        and native_video_setting_issues(s)
                    ]
                    if rejected:
                        names = ", ".join(rejected)
                        detail_ko += f"\n지원하지 않는 설정이 있는 영상 요소: {names}"
                        detail_en += f"\nVideo sources with unsupported settings: {names}"
                    detail_ko += "\n엔진 비교 도움말에서 영상 소스와 효과의 지원 범위를 확인하세요."
                    detail_en += "\nSee the engine comparison help for supported video sources and effects."
            elif "Image asset not found" in reason:
                detail_ko = "프로젝트에서 사용하는 이미지 파일을 찾을 수 없습니다."
                detail_en = "An image required by this project could not be found."
            elif "missing" in reason.lower() and "executable" in reason.lower():
                if getattr(sys, "frozen", False):
                    detail_ko = (
                        "MotionCore 내보내기에 필요한 렌더링 엔진 실행 파일이 없습니다.\n"
                        "설정 → 유지 관리에서 무결성 검사를 실행하고, "
                        "누락 또는 손상이 확인되면 강제 재설치로 복구해 주세요."
                    )
                    detail_en = (
                        "The MotionCore rendering engine executable is missing.\n"
                        "Open Settings → Maintenance and run Integrity check. "
                        "If missing or damaged files are detected, use Force reinstall."
                    )
                else:
                    detail_ko = (
                        "MotionCore 내보내기에 필요한 렌더링 엔진 실행 파일이 없습니다.\n"
                        "개발 환경에서는 프로그램을 종료한 뒤 VS Code에서 main.py를 "
                        "F5로 다시 실행하면 누락된 실행 파일을 자동으로 빌드합니다. "
                        "빌드에 실패하면 디버그 터미널의 Cargo 오류를 확인해 주세요."
                    )
                    detail_en = (
                        "The MotionCore rendering engine executable is missing.\n"
                        "In a source checkout, close the app and start main.py again "
                        "with F5 in VS Code to build the missing worker automatically. "
                        "If the build fails, check the Cargo error in the debug terminal."
                    )
            else:
                detail_ko = "현재 프로젝트 또는 설정은 GPU 내보내기에서 지원되지 않습니다."
                detail_en = reason
            canvas_size = f"{width}×{height}"
            output_size = f"{settings.output_width}×{settings.output_height}"
            if korean:
                title = "GPU 내보내기를 사용할 수 없음"
                message = (
                    f"{detail_ko}\n\n"
                    f"프로젝트 캔버스: {canvas_size}\n"
                    f"선택한 출력 해상도: {output_size}\n\n"
                    "이번 내보내기만 기존 FFmpeg 방식으로 계속할까요?"
                )
            else:
                title = "GPU export unavailable"
                message = (
                    f"{detail_en}\n\n"
                    f"Project Canvas: {canvas_size}\n"
                    f"Selected output: {output_size}\n\n"
                    "Continue this export only with the legacy FFmpeg engine?"
                )
            if Path(output).exists():
                QMessageBox.warning(window, title, detail_ko if korean else detail_en)
                return True
            answer = QMessageBox.question(
                window, title, message,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            return answer != QMessageBox.StandardButton.Yes

        # Exactly two user-facing render engines: FFmpeg or Rust GPU.
        # The Rust GPU engine automatically enables its proven pipeline/ROI
        # optimizations and adaptively offloads large BGRA conversion jobs.
        # No per-export GUI speed selector or global environment mutation.
        cancel = threading.Event()
        source = worker = None
        korean = window.translator.is_korean
        window._export_preparation_cancel = cancel
        window._export_dialog = None

        def abort_gpu_setup(error):
            # No worker has started: close on the GUI thread, then release
            # the bridge. There can be no in-flight frame request.
            if source is not None:
                self.terminal._finish_step("close unstarted GPU frame source", source.close)
                self.terminal._finish_step("release unstarted GPU frame source", source.deleteLater)
            self.abort_unstarted_worker(worker, cancel, error, "Starting GPU export")

        try:
            window._export_notified_steps.clear()
            window._active_export_output_path = retry_options.output_path
            window._pending_export_result = None
            source = GuiProjectFrameSource(
                project, fps=settings.fps, scale=scale, cancel_event=cancel,
                optimizations=optimization_profile,
            )
            worker = RenderWorker(
                renderer, QImage(), tracks, output, settings,
                native_project=project, native_frame_source=source,
                native_scale=scale, cancel_event=cancel,
                native_optimizations=optimization_profile,
            )
            window._render_worker = worker
            worker.native_encoder_selection = encoder_selection
            backend_combo = getattr(options, "compositor_backend_combo", None)
            worker.native_compositor_backend = (
                str(backend_combo.currentData() or "auto") if backend_combo is not None else "auto"
            )
            dialog = ExportProgressDialog(window)
            window._export_dialog = dialog
            dialog.cancel_requested.connect(cancel.set)
            dialog.set_korean(korean)
            dialog.set_native_gpu_export(True)
        except Exception as error:
            abort_gpu_setup(error)
            return True

        def show_encoder(codec, worker_arguments=None):
            if codec is None:
                name = "자동 선택 (확인 중)" if korean else "Automatic (checking)"
                quality = speed = "확인 중" if korean else "Checking"
            else:
                name = next((label for label, value in VIDEO_ENCODERS.items() if value == codec), codec)
                if automatic_encoder:
                    name = f"자동 선택 → {name}" if korean else f"Automatic → {name}"
                if codec == NVIDIA_H264_ENCODER:
                    quality = f"CQ {settings.native_nvenc_cq}" if settings.native_nvenc_cq else ("자동" if korean else "Auto")
                    speed = settings.native_nvenc_preset.upper()
                else:
                    if worker_arguments and "--ffmpeg-encoder-args" in worker_arguments:
                        index = worker_arguments.index("--ffmpeg-encoder-args")
                        args = json.loads(worker_arguments[index + 1])
                    else:
                        args = FFmpegRenderer._video_encoding_arguments(replace(settings, video_codec=codec))

                    def option(flag):
                        return args[args.index(flag) + 1] if flag in args else None

                    quality = next((
                        f"{label} {option(flag)}" for flag, label in (
                            ("-crf", "CRF"), ("-cq", "CQ"), ("-global_quality", "ICQ"),
                            ("-qp_i", "QP"), ("-b:v", "bit/s"),
                        ) if option(flag) is not None
                    ), "자동" if korean else "Auto")
                    speed = option("-preset") or option("-quality") or ("자동" if korean else "Auto")
            backend = runtime_meta.get("backend")
            adapter = runtime_meta.get("adapter")
            if backend == "warp":
                engine_desc = "MotionCore (CPU · WARP)"
            elif adapter:
                engine_desc = f"MotionCore (GPU · {adapter})"
            else:
                engine_desc = "MotionCore"
            gpu_label = (
                f"해상도 {settings.output_width} × {settings.output_height} · {settings.fps} FPS\n"
                f"엔진 {engine_desc} · {name}\n화질 {quality} · 인코딩 속도 {speed} · 오디오 AAC {settings.audio_bitrate}"
                if korean else
                f"Resolution {settings.output_width} × {settings.output_height} · {settings.fps} FPS\n"
                f"Engine {engine_desc} · {name}\nQuality {quality} · Encoding speed {speed} · AAC audio {settings.audio_bitrate}"
            )
            dialog.set_export_details(len(tracks), window._playlist_duration(tracks), gpu_label, output)

        runtime_meta: dict[str, str] = {"backend": "", "adapter": ""}
        last_encoder: dict[str, object] = {"codec": None, "args": ()}

        def on_encoder_resolved(codec: str, worker_arguments=()) -> None:
            last_encoder["codec"] = codec
            last_encoder["args"] = worker_arguments
            show_encoder(codec, worker_arguments)

        def on_runtime_info(info: dict) -> None:
            runtime_meta["backend"] = str(info.get("compositor_backend") or "")
            runtime_meta["adapter"] = str(info.get("adapter_name") or "")
            show_encoder(last_encoder["codec"], last_encoder["args"])

        try:
            show_encoder(None if automatic_encoder else settings.video_codec)
            worker.native_encoder_resolved.connect(on_encoder_resolved, Qt.ConnectionType.QueuedConnection)
            if hasattr(worker, "native_runtime_info"):
                worker.native_runtime_info.connect(on_runtime_info, Qt.ConnectionType.QueuedConnection)
            checking_gpu = "선택한 내보내기 설정 확인 중" if korean else "Checking selected export settings"
            dialog.set_busy("Checking GPU", checking_gpu)
            dialog.setWindowModality(Qt.WindowModality.WindowModal)
            dialog.minimize_requested.connect(window._minimize_during_export)
            worker.progress.connect(lambda stage, fraction, message: self.handle_render_progress(
                dialog, stage, fraction, message, 0.0,
            ))
            worker.storage_path_changed.connect(window._handle_export_storage_path)
        except Exception as error:
            abort_gpu_setup(error)
            return True
        state = {
            "closed": False, "finished": False, "finalized": False,
            "outcome": None, "error": None, "gpu_unavailable": False,
        }

        def finish_when_closed():
            if (state["finalized"] or not state["closed"] or not state["finished"]
                    or state["outcome"] is None):
                return
            # Latch before dialogs or callbacks can re-enter the Qt event loop.
            state["finalized"] = True
            retry = False
            outcome, value = state["outcome"]
            if outcome == "success":
                # The renderer already committed the MP4. A late request is
                # not a terminal cancellation and must not clear this result.
                self.succeeded(value)
            elif outcome == "cancelled":
                self.cancelled()
            elif state["error"] is not None:
                if cancel.is_set():
                    self.cancelled()
                elif not Path(output).exists():
                    logging.warning("Native GPU export failed: %s", state["error"])
                    if state["gpu_unavailable"]:
                        title = "MotionCore 내보내기를 사용할 수 없음" if korean else "MotionCore export unavailable"
                        message = (
                            "선택한 설정이나 영상 소스로 MotionCore 내보내기를 시작할 수 없습니다.\n"
                            "그래픽 드라이버(NVIDIA·AMD·Intel), 다른 프로그램의 GPU 인코딩 사용 여부, "
                            "선택한 출력 설정 및 영상 소스를 확인해 주세요."
                            if korean else
                            "MotionCore export could not start with the selected settings or video sources.\n"
                            "Check the graphics driver (NVIDIA, AMD or Intel), other applications using GPU encoding, "
                            "the selected output settings, and video sources."
                        )
                    else:
                        title = "MotionCore 렌더링 오류" if korean else "MotionCore rendering error"
                        message = ("MotionCore 내보내기에 실패했습니다. 자세한 오류는 로그에서 확인할 수 있습니다."
                                   if korean else "MotionCore export failed. See the application log for technical details.")
                    retry = QMessageBox.question(
                        window, title,
                        message + ("\n\n이번 내보내기만 기존 FFmpeg 방식으로 다시 시도할까요?"
                                   if korean else "\n\nRetry this export only with the legacy FFmpeg engine?"),
                        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                        QMessageBox.StandardButton.No,
                    ) == QMessageBox.StandardButton.Yes
                    # The modal question runs a nested Qt event loop. A
                    # cancellation or window-close request can arrive there.
                    retry = retry and not cancel.is_set()
                    if retry:
                        if window._export_dialog:
                            window._export_dialog.complete(False)
                            window._export_dialog = None
                    else:
                        self.cancelled()
                else:
                    logging.warning("Native GPU export failed: %s", state["error"])
                    self.failed("출력 파일이 이미 존재하여 다시 시도할 수 없습니다." if korean
                                else "Output exists; retry is disabled.")
            # Keep the existing reservation across terminal cleanup as well
            # as the queued handoff. Unlock/cleanup can invoke UI callbacks.
            if not retry:
                window._export_preparation_cancel = None
            self.finished()
            source.deleteLater()
            if retry:
                window._lock_main_form_for_export()

                def retry_ffmpeg():
                    if window._export_preparation_cancel is not cancel:
                        return
                    # The two zero-delay callbacks have no ordering contract.
                    # Both lifetime signals were received, so release this
                    # completed worker here if its queued release is pending.
                    # Never release or retry over a replacement worker.
                    if window._render_worker is worker:
                        self.release_render_worker()
                    window._export_preparation_cancel = None
                    try:
                        if window._render_worker is None and not cancel.is_set():
                            self.export_video(retry_options, _force_ffmpeg=True)
                    finally:
                        if window._render_worker is None and window._export_preparation_cancel is None:
                            window._unlock_main_form_after_export()
                            if cancel.is_set():
                                window._resume_close_after_export_cancel()

                QTimer.singleShot(0, retry_ffmpeg)

        def mark_closed():
            state["closed"] = True
            finish_when_closed()

        def mark_finished():
            state["finished"] = True
            finish_when_closed()

        def record_outcome(kind, value=None, *, gpu_unavailable=False):
            # RenderWorker emits exactly one terminal signal. Ignore duplicate
            # or stale terminal notifications rather than repeating teardown.
            if state["outcome"] is not None:
                return
            state["outcome"] = (kind, value)
            if kind == "error":
                state["error"] = value
                state["gpu_unavailable"] = gpu_unavailable
            finish_when_closed()

        def record_error(message):
            record_outcome("error", message)

        def record_probe_error(message):
            logging.warning("Native GPU hardware preflight rejected: %s", message)
            record_outcome("error", message, gpu_unavailable=True)

        try:
            source.closed.connect(mark_closed)
            worker.finished.connect(mark_finished)
            worker.failed.connect(record_error)
            worker.native_preflight_failed.connect(record_probe_error)
            worker.succeeded.connect(lambda result: record_outcome("success", result))
            worker.cancelled.connect(lambda: record_outcome("cancelled"))
            window._lock_main_form_for_export()
            self._video_export_started_at = monotonic()
            window.activity_progress.begin("export", "GPU export", detail=checking_gpu)
        except Exception as error:
            abort_gpu_setup(error)
            return True

        start_attempted = False
        try:
            if cancel.is_set():
                raise RenderCancelledError("GPU export preparation was cancelled.")
            if options.save_as_default:
                window.settings_service.save(options.app_settings)
            self.start_storage_monitor(output)
            dialog.show()
            if cancel.is_set():
                raise RenderCancelledError("GPU export preparation was cancelled.")
            start_attempted = True
            worker.start()
        except Exception as error:
            if start_attempted and (worker.isRunning() or worker.isFinished()):
                # A wrapper can raise after start. The running worker and
                # bridge still own their normal terminal/lifetime signals.
                self.terminal._finish_step("report GPU worker startup failure",
                    lambda: report_unexpected_error("Starting GPU export", error))
                self.terminal._finish_step("cancel started GPU worker", worker.cancel)
                return True
            if isinstance(error, RenderCancelledError) or cancel.is_set():
                record_outcome("cancelled")
            else:
                record_error(str(error))
            state["finished"] = True
            source.close()
            finish_when_closed()
        return True

    def export_subtitles(
        self, tracks: list, output: str, renderer: FFmpegRenderer | None = None,
    ) -> None:
        """Use the actual rendered mix plan so subtitle overlaps follow audio playback."""
        window = self.window
        korean = window.translator.is_korean
        if not any(track.lyrics for track in tracks):
            QMessageBox.warning(
                window, "자막 내보내기" if korean else "Export subtitles",
                "내보낼 가사가 없습니다. 곡에 시간 정보가 있는 가사를 등록하세요."
                if korean else "No lyrics are available. Attach timed lyrics to the tracks first.",
            )
            return
        plan = None
        lyric_sources = [source for source in window.store.sources()
                         if source.visible and source.source_type is SourceType.LYRICS]
        selected_source = window.store.selected
        timing_source = selected_source if selected_source in lyric_sources else next(iter(lyric_sources), None)
        if len(lyric_sources) > 1:
            labels = [f"{index + 1}. {source.name} ({source.subtitle_timing_offset:+.2f}s)"
                      for index, source in enumerate(lyric_sources)]
            choice, accepted = QInputDialog.getItem(
                window, "자막 시간 기준" if korean else "Subtitle timing source",
                "시간 보정을 사용할 가사 요소" if korean else "Lyrics element whose timing offset to use",
                labels, lyric_sources.index(timing_source), False,
            )
            if not accepted:
                return
            timing_source = lyric_sources[labels.index(choice)]
        cancel = threading.Event()
        progress = None
        try:
            if renderer is not None:
                progress = QProgressDialog(
                    "믹싱 자막 시간 확인 중…" if korean else "Resolving subtitle mix timing…",
                    "취소" if korean else "Cancel", 0, 0, window,
                )
                progress.setWindowModality(Qt.WindowModality.WindowModal)
                progress.canceled.connect(cancel.set)
                window._export_preparation_cancel = cancel
                window._lock_main_form_for_export()
                window.activity_progress.begin(
                    "export", "자막 내보내기" if korean else "Exporting subtitles",
                    detail="믹싱 시간 확인 중" if korean else "Resolving mix timing",
                )
                progress.show()
                with TemporaryDirectory(prefix="playlist-subtitle-timing-", ignore_cleanup_errors=True) as directory:
                    _, plan = prepare_audio_for_ui(
                        renderer, tracks, Path(directory), window.project_settings.transition_mode,
                        window.project_settings.crossfade_seconds, RenderSettings(), cancel,
                        lambda _stage, _fraction, message: progress.setLabelText(message),
                        automix_settings=automix_settings_for(window.project_settings),
                    )
            if cancel.is_set():
                raise RenderCancelledError("Subtitle export cancelled.")
            path = SubtitleExportService().export(
                tracks, output, plan, title=window.project_settings.title,
                artist=window.project_settings.author,
                timing_offset=timing_source.subtitle_timing_offset if timing_source else 0.0,
            )
        except RenderCancelledError:
            window.statusBar().showMessage("자막 내보내기를 취소했습니다." if korean else "Subtitle export cancelled.", 5000)
            return
        except (LyricsError, RenderError) as error:
            message = (
                "선택한 믹싱 구간에 내보낼 가사가 없습니다. 가사와 곡의 재생 구간을 확인하세요."
                if korean and str(error) == "No timed lyrics were found in the selected audio timeline." else str(error)
            )
            QMessageBox.warning(window, "자막 내보내기 오류" if korean else "Subtitle export error", message)
            return
        finally:
            if progress is not None:
                progress.close()
                progress.deleteLater()
                window._export_preparation_cancel = None
                window._unlock_main_form_after_export()
                window.activity_progress.finish("export")
                window._resume_close_after_export_cancel()
        window.statusBar().showMessage(
            f"자막 내보내기 완료: {path}" if korean else f"Subtitles exported: {path}", 7000,
        )
        self.show_complete_dialog(RenderResult(path, len(tracks)))

    def start_audio_export(
        self, renderer: FFmpegRenderer, tracks: list, output: str, settings: RenderSettings,
    ) -> None:
        """Start only the audio worker and share the existing cancel/completion lifecycle."""
        window = self.window
        korean = window.translator.is_korean
        window._export_notified_steps.clear()
        window._active_export_output_path = Path(output).resolve()
        window._pending_export_result = None
        preparation_cancel = threading.Event()
        request_preparation_cancel = preparation_cancel.set
        window._export_preparation_cancel = preparation_cancel
        window._export_dialog = None
        try:
            dialog = ExportProgressDialog(window)
            window._export_dialog = dialog
            dialog.cancel_requested.connect(request_preparation_cancel)
            dialog.set_korean(korean)
            dialog.set_audio_only(True)
            format_name = Path(output).suffix.lstrip(".").upper()
            quality = "무손실" if korean else "Lossless"
            if format_name not in {"WAV", "FLAC"}:
                quality = settings.audio_bitrate
            dialog.set_export_details(
                len(tracks), window._playlist_duration(tracks),
                f"{'오디오만 내보내기' if korean else 'Audio only'} · {format_name} · {quality}", output,
            )
            dialog.set_storage_estimate(estimate_audio_export_storage(
                window._playlist_duration(tracks), format_name.lower(), settings.audio_bitrate,
            ))
            dialog.set_busy("Preparing audio", "오디오 준비 중" if korean else "Preparing audio")
            dialog.minimize_requested.connect(window._minimize_during_export)
            dialog.setWindowModality(Qt.WindowModality.WindowModal)
            window._lock_main_form_for_export()
            window.activity_progress.begin(
                "export", "오디오 내보내기" if korean else "Exporting audio",
                detail="오디오 준비 중" if korean else "Preparing audio",
            )
        except Exception as error:
            self.abort_unstarted_worker(None, preparation_cancel, error, "Starting audio export")
            return

        def show_audio_progress():
            self.start_storage_monitor(output)
            dialog.show()

        self.start_prepared_worker(
            lambda: self.create_render_worker(
                renderer, QImage(), [], output, settings, [], [], None, None,
                preparation_weight=0.0,
            ),
            preparation_cancel, request_preparation_cancel, korean,
            audio_only=True, before_start=show_audio_progress,
        )

    def create_render_worker(
        self, renderer: "FFmpegRenderer", frames: object, static_layers: list,
        output: str, render_settings: RenderSettings,
        visualizers: list, video_clips: list, compiled_plan: object,
        prepared_audio_path: Path | None, *,
        preparation_weight: float = EXPORT_PREPARATION_PROGRESS_WEIGHT,
    ) -> RenderWorker:
        """Build the final-render worker with progress and storage wired up."""
        window = self.window
        project_title = window.project_settings.title.strip()
        export_metadata = ExportMetadata(
            title=(
                "" if project_title in ("", "Untitled Project", "제목 없는 프로젝트")
                else project_title
            ),
            artist=window.project_settings.author.strip(),
            comment=window.project_settings.description.strip(),
        )
        worker = RenderWorker(
            renderer,
            frames,
            window.playlist_service.tracks,
            output,
            render_settings,
            visualizers,
            static_layers,
            video_clips,
            export_metadata,
            transition_mode=window.project_settings.transition_mode,
            crossfade_seconds=window.project_settings.crossfade_seconds,
            compiled_plan=compiled_plan,
            prepared_audio_path=prepared_audio_path,
            automix_settings=automix_settings_for(window.project_settings),
            audio_effects=window.project_settings.audio_effects,
        )
        export_dialog = window._export_dialog
        worker.progress.connect(
            lambda stage, fraction, message: self.handle_render_progress(
                export_dialog, stage, fraction, message, preparation_weight,
            )
        )
        storage_path_signal = getattr(worker, "storage_path_changed", None)
        if storage_path_signal is not None:
            storage_path_signal.connect(window._handle_export_storage_path)
        return worker

    def run_piped_export(
        self,
        session: ExportSession,
        make_worker,
        preparation_cancel: threading.Event,
        request_preparation_cancel,
        korean: bool,
    ) -> bool:
        """Capture the Canvas straight into a running final encoder.

        Returns ``True`` once the final render owns the export (its normal
        completion handlers take over), or ``False`` when nothing could be
        piped or the live path failed in a way intermediate files can
        survive; the caller then captures again the proven way. Cancellation
        and unrecoverable errors propagate to the caller's handlers.
        """
        window = self.window
        if self._pending_live_workers:
            raise RenderError("A previous final render worker still requires cleanup.")
        gate = RenderOutcomeGate(window)

        def start_final_render(artifacts) -> None:
            worker = make_worker(artifacts.frames, artifacts.static_layers)
            # Take durable ownership before signal wiring, which can fail.
            self._pending_live_workers.append(worker)
            gate.watch(worker)
            worker.start()

        def stop_final_render() -> None:
            # Suppress stale UI events before stopping the producer/consumer.
            # A failed join leaves the worker reachable for preparation retry.
            gate.discard()
            try:
                self.stop_live_preparation_workers(session.cancel_streams)
            finally:
                gate.deleteLater()

        try:
            artifacts = session.run_piped(start_final_render, gate.failure_message)
        except RenderCancelledError:
            stop_final_render()
            raise
        except Exception as error:
            try:
                reached_encoder = session.live_encoder_reached
            finally:
                stop_final_render()
            if preparation_cancel.is_set():
                raise RenderCancelledError(
                    "Export preparation was cancelled."
                ) from error
            if not self.piped_failure_is_recoverable(error, reached_encoder):
                raise
            LOGGER.warning(
                "Live Canvas capture failed; retrying with intermediate files: %s",
                error,
            )
            dialog = window._export_dialog
            if dialog is not None:
                dialog.log_output.add_detail(
                    "실시간 캡처를 쓸 수 없어 중간 파일 방식으로 다시 준비합니다."
                    if korean else
                    "Live capture was unavailable; preparing again with "
                    "intermediate files."
                )
            return False
        if artifacts is None:
            if self._pending_live_workers:
                stop_final_render()
            else:
                gate.discard()
                gate.deleteLater()
            return False

        worker = self._pending_live_workers[0]
        try:
            dialog = window._export_dialog
            if dialog is not None:
                dialog.cancel_requested.connect(worker.cancel)
            if preparation_cancel.is_set():
                worker.cancel()
            window.statusBar().showMessage("렌더링 중..." if korean else "Rendering...")
        except Exception:
            stop_final_render()
            raise
        if dialog is not None:
            try:
                dialog.cancel_requested.disconnect(request_preparation_cancel)
            except (RuntimeError, TypeError):
                pass
        # Commit handoff before replaying buffered outcomes.
        window._render_worker = worker
        self._pending_live_workers.remove(worker)
        window._active_export_session = None
        window._export_preparation_cancel = None
        gate.open(
            succeeded=window._export_succeeded,
            failed=window._export_failed,
            cancelled=window._export_cancelled,
            finished=window._export_finished,
        )
        return True

    @staticmethod
    def piped_failure_is_recoverable(error: BaseException, reached_encoder: bool) -> bool:
        """Whether retrying with intermediate files can fix a live-capture failure.

        Pipe errors and stalls can. A final render that failed after it
        started reading the Canvas may be a pipe problem too, unless the disk
        is full (intermediate files need more room, not less). A render that
        failed before opening its pipes (audio, visualizers) would fail the
        same way again.
        """
        if isinstance(error, CanvasPipeError):
            return True
        if isinstance(error, FinalRenderStoppedError):
            message = str(error).lower()
            if any(marker in message for marker in (
                "no space left", "disk full", "not enough space",
            )):
                return False
            return reached_encoder
        return False

    def minimize_during_export(self) -> None:
        """Minimize the app while keeping preparation or rendering active."""
        window = self.window
        if window._export_dialog is None or window._export_ui_lock_state is None:
            return
        window._export_restore_pending = True
        window._export_dialog.hide()
        window.showMinimized()

    def restore_dialog_after_minimize(self) -> None:
        """Bring the modal progress UI back when the taskbar window is restored."""
        window = self.window
        if not window._export_restore_pending or window.isMinimized():
            return
        window._export_restore_pending = False
        if window._export_dialog is None or window._export_ui_lock_state is None:
            return
        window._export_dialog.show()
        window._export_dialog.raise_()
        window._export_dialog.activateWindow()

    @staticmethod
    def playlist_duration(tracks: list) -> float:
        """Return the full timeline duration, including any user-created gaps."""
        return compile_playlist(tracks, enabled_only=True).duration_seconds

    def upscale_warnings(
        self, active_tracks: list, render_settings: RenderSettings,
        render_scale: float, korean: bool,
    ) -> list[str]:
        """List raster sources FFmpeg would visibly enlarge past their pixels.

        Vector content is now rasterised at the export resolution, so a
        low-resolution album cover or imported image is the remaining soft spot.
        A source is flagged once its on-screen area exceeds 1.5x its native area.
        """
        window = self.window
        output_w = max(1, render_settings.output_width)
        output_h = max(1, render_settings.output_height)

        def native_size(path: str) -> tuple[int, int]:
            if not path:
                return (0, 0)
            size = QImageReader(path).size()
            return (max(0, size.width()), max(0, size.height()))

        # Every album-art source shares the track covers; rate the weakest one.
        cover_native = (0, 0)
        for track in active_tracks:
            pixmap = extract_track_cover(track.file_path, track.cover_path)
            if pixmap.isNull():
                continue
            current = (pixmap.width(), pixmap.height())
            cover_native = current if cover_native == (0, 0) else (
                min(cover_native[0], current[0]),
                min(cover_native[1], current[1]),
            )

        warnings: list[str] = []
        for source in window.store.sources():
            if not source.visible:
                continue
            stype = source.source_type
            element_shown = (
                round(source.width * source.scale * render_scale),
                round(source.height * source.scale * render_scale),
            )
            if stype in {SourceType.IMAGE, SourceType.LOGO, SourceType.WATERMARK}:
                native, shown = native_size(source.content_path), element_shown
            elif stype is SourceType.ALBUM_COVER:
                native = (
                    native_size(source.content_path)
                    if source.content_path else cover_native
                )
                shown = element_shown
            elif stype is SourceType.BACKGROUND and source.background_mode == "image":
                native, shown = native_size(source.content_path), (output_w, output_h)
            elif stype is SourceType.BACKGROUND and source.background_mode == "album_art":
                native, shown = cover_native, (output_w, output_h)
            else:
                continue
            if native[0] <= 0 or native[1] <= 0:
                continue
            scale_up = (
                shown[0] * shown[1] / (native[0] * native[1])
            ) ** 0.5
            if scale_up < 1.5:
                continue
            label = source.name or stype.value
            warnings.append(
                f"· {label}: {native[0]}×{native[1]} → "
                + (
                    f"약 {shown[0]}×{shown[1]} ({scale_up:.1f}배 확대)"
                    if korean else
                    f"about {shown[0]}×{shown[1]} ({scale_up:.1f}x upscale)"
                )
            )
        return warnings

    def font_warnings(self, korean: bool) -> list[str]:
        """Detect custom fonts that are missing or no longer loadable."""
        window = self.window
        installed = set(QFontDatabase.families())
        warnings: list[str] = []
        for source in window.store.sources():
            if not source.visible or not source.font_family:
                continue
            if source.font_path and not Path(source.font_path).is_file():
                warnings.append(
                    f"· {source.name or 'Text'}: {source.font_family} (font file missing)"
                    if not korean else
                    f"· {source.name or '텍스트'}: {source.font_family} (폰트 파일 없음)"
                )
            elif source.font_family not in installed:
                warnings.append(
                    f"· {source.name or 'Text'}: {source.font_family} (not installed)"
                    if not korean else
                    f"· {source.name or '텍스트'}: {source.font_family} (설치되지 않음)"
                )
        return warnings

    def visualizers(
        self, tracks: list | None = None, render_scale: float = 1.0, compiled_plan=None,
    ) -> list[VisualizerOverlay]:
        """Build the same reactive overlays as native GPU export."""
        window = self.window
        active_tracks = list(tracks) if tracks is not None else [
            track for track in window.playlist_service.tracks if track.enabled
        ]
        return visualizer_overlays(window.store.sources(), active_tracks, render_scale, compiled_plan)

    @staticmethod
    def layer_worker_count(
        render_settings: RenderSettings, stream_count: int,
    ) -> int:
        """Bound Canvas-layer encoders according to the selected work mode."""
        if stream_count <= 0:
            return 0
        mode = render_settings.work_mode
        if mode == WORK_MODE_STABLE:
            return 1
        if mode == WORK_MODE_MAX_SPEED:
            pixels = render_settings.output_width * render_settings.output_height
            cap = 2 if pixels >= 3840 * 2160 else 3
            return min(stream_count, cap)
        return min(stream_count, 2)

    @staticmethod
    def png_queue_capacity(render_settings: RenderSettings) -> int:
        """Bound staged 4K QImages according to the selected work mode."""
        if render_settings.work_mode == WORK_MODE_STABLE:
            return 1
        if render_settings.work_mode == WORK_MODE_MAX_SPEED:
            pixels = render_settings.output_width * render_settings.output_height
            return 2 if pixels >= 3840 * 2160 else 5
        return 3

    def video_clips(
        self, tracks: list, playlist_duration: float,
        work_mode: str = WORK_MODE_AUTO, render_scale: float = 1.0,
        compiled_plan=None,
    ) -> list[VideoClipOverlay]:
        """Expand visible video elements into deterministic FFmpeg clip intervals.

        ``render_scale`` (>= 1.0) lifts clip geometry onto the export's final
        pixel grid to stay aligned with the up-rendered base Canvas stream.
        """
        window = self.window
        clips: list[VideoClipOverlay] = []
        duration_cache: dict[str, float] = {}

        track_by_id = {track.id: track for track in tracks}
        plan = compiled_plan or compile_playlist(tracks)
        track_windows = [
            (track_by_id[item.track_id], item.timeline_start,
             min(item.timeline_end, chapter.end) - item.timeline_start)
            for item, chapter in zip(plan.presentation.windows, plan.metadata.chapters, strict=True)
        ]

        planned_sources: list[tuple[Source, list[tuple[list[str], float, float]]]] = []
        ordered_paths: list[str] = []
        seen_paths: set[str] = set()
        for source in window.store.sources():
            if source.source_type is not SourceType.VIDEO or not source.visible:
                continue
            if (source.animation_in not in {"none", "fade", "custom"}
                    or source.animation_out not in {"none", "fade", "custom"} or source.loop_motion != "none"):
                raise RenderError(
                    f"영상 요소 '{source.name}'는 없음·페이드·사용자 지정 키프레임 효과를 내보낼 수 있습니다. 속성에서 효과를 바꾸고 반복 모션을 꺼 주세요."
                    if window.translator.is_korean else
                    f"Video element '{source.name}' supports None, Fade and custom keyframe motion for export. Choose these effects and turn off loop motion in Properties."
                )
            raw_schedules: list[tuple[list[str], float, float]] = []
            if source.video_timing_mode == "track":
                raw_schedules.extend(
                    (list(track.video_paths), start, duration)
                    for track, start, duration in track_windows if track.video_paths
                )
            else:
                start = min(playlist_duration, max(0.0, source.timeline_start))
                available = (
                    min(source.timeline_duration, playlist_duration - start)
                    if source.timeline_duration > 0.0 else playlist_duration - start
                )
                raw_schedules.append((list(source.video_paths), start, available))
            schedules: list[tuple[list[str], float, float]] = []
            for paths, start, available in raw_schedules:
                visibility_start = max(start, source.timeline_start)
                visibility_end = start + available
                if source.timeline_duration > 0.0:
                    visibility_end = min(
                        visibility_end,
                        source.timeline_start + source.timeline_duration,
                    )
                start = visibility_start
                available = max(0.0, visibility_end - visibility_start)
                if available <= 0.0 or not paths:
                    continue
                schedules.append((paths, start, available))
                for path in paths:
                    if path not in seen_paths:
                        seen_paths.add(path)
                        ordered_paths.append(path)
            if schedules:
                planned_sources.append((source, schedules))

        media_paths: list[Path] = []
        for path in ordered_paths:
            media_path = Path(path)
            if not media_path.is_file():
                raise RenderError(f"Video file is missing: {path}")
            media_paths.append(media_path)
        # FFprobe startup dominates projects with several per-track videos.
        # Probe independent files concurrently, while keeping the small global
        # cap used by the rest of the export pipeline.
        if work_mode == WORK_MODE_STABLE:
            worker_count = min(1, len(media_paths))
        elif work_mode == WORK_MODE_MAX_SPEED:
            worker_count = min(5, len(media_paths))
        else:
            worker_count = min(3, len(media_paths))
        if worker_count:
            with ThreadPoolExecutor(
                max_workers=worker_count, thread_name_prefix="export-video-probe",
            ) as executor:
                probed = list(executor.map(PlaylistService._probe_duration, media_paths))
            for path, probed_duration in zip(ordered_paths, probed, strict=True):
                if probed_duration <= 0.0:
                    raise RenderError(f"Video duration could not be determined: {path}")
                duration_cache[path] = probed_duration

        for source, schedules in planned_sources:
            if source.timeline_start > 0 or source.timeline_duration > 0:
                animation_windows = ((source.timeline_start,
                    source.timeline_start + source.timeline_duration if source.timeline_duration > 0 else playlist_duration,
                    source.animation_in_duration, source.animation_out_duration if source.timeline_duration > 0 else 0.0),)
            else:
                animation_windows = tuple(
                    (segment.start, segment.end,
                     segment.mix_in_seconds if source.animation_fit_mix and segment.mix_in_seconds > 0 else source.animation_in_duration,
                     segment.mix_out_seconds if source.animation_fit_mix and segment.mix_out_seconds > 0 else source.animation_out_duration)
                    for segment in visual_segments(plan)
                )
            for paths, start, available in schedules:
                durations = {path: duration_cache[path] for path in paths}
                for occurrence in build_video_occurrences(
                    source, paths, durations, start, available,
                ):
                    overlay_width = max(8, round(source.width * source.scale))
                    overlay_height = max(8, round(source.height * source.scale))
                    # ``round(int * 1.0) == int`` keeps this identical when the
                    # export matches the canvas resolution.
                    clip_x = round(source.x + (source.width - overlay_width) / 2.0)
                    clip_y = round(source.y + (source.height - overlay_height) / 2.0)
                    clips.append(VideoClipOverlay(
                        keyframe_binding=KeyframeRenderBinding.build(source, plan, render_scale, sources=window.store.sources()),
                        path=Path(occurrence.path),
                        timeline_start=occurrence.timeline_start,
                        duration_seconds=occurrence.duration_seconds,
                        media_start_seconds=occurrence.media_start_seconds,
                        x=round(clip_x * render_scale),
                        y=round(clip_y * render_scale),
                        width=max(8, round(overlay_width * render_scale)),
                        height=max(8, round(overlay_height * render_scale)),
                        z_index=source.z_index,
                        rotation=source.rotation,
                        opacity=1.0 if source.keyframes.animated else source.opacity,
                        fit_mode=source.image_fit_mode,
                        fill_color=source.fill_color,
                        border_radius=source.border_radius * source.scale * render_scale,
                        brightness=source.brightness,
                        contrast=source.contrast,
                        saturation=source.video_saturation,
                        grayscale=source.video_grayscale,
                        blur=source.blur * render_scale,
                        speed=source.video_speed,
                        loop_input=occurrence.loop_media,
                        animation_in="none" if source.animation_in == "custom" else source.animation_in,
                        animation_out="none" if source.animation_out == "custom" else source.animation_out,
                        animation_windows=animation_windows,
                        flip_horizontal=source.flip_horizontal,
                        flip_vertical=source.flip_vertical,
                        frame_width=source.frame_width * source.scale * render_scale,
                        frame_color=source.frame_color,
                        frame_inset=source.frame_inset * source.scale * render_scale,
                    ))
        return sorted(clips, key=lambda clip: (clip.z_index, clip.timeline_start))

    # -- completion handlers -----------------------------------------------

    def succeeded(self, result: RenderResult) -> None:
        self.terminal.succeeded(result)

    def failed(self, message: str) -> None:
        self.terminal.failed(message)

    def cancelled(self) -> None:
        self.terminal.cancelled()

    def finished(self) -> None:
        self.terminal.finished()

    def show_complete_dialog(self, result: RenderResult) -> None:
        self.terminal.show_complete_dialog(result)

    def resume_close_after_cancel(self) -> None:
        self.terminal.resume_close_after_cancel()

    def release_render_worker(self) -> None:
        self.terminal.release_render_worker()
