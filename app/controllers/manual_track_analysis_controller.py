"""Manual track analysis requests and GUI-thread activity presentation."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QObject

from app.controllers.automix_analysis_controller import AutoMixAnalysisController
from app.renderer.ffmpeg_renderer import FFmpegNotFoundError, FFmpegRenderer

if TYPE_CHECKING:
    from app.dialogs.track_details_dialog import TrackDetailsDialog
    from app.ui.main_window import MainWindow

TRACK_ANALYSIS_ACTIVITY = "track_analysis"


class ManualTrackAnalysisController(QObject):
    """Own the independent manual analysis pass and its UI lifecycle."""

    def __init__(self, window: MainWindow) -> None:
        super().__init__(window)
        self.window = window
        self.analysis = AutoMixAnalysisController(self)
        self.track_id = ""
        self.analysis.analyses_updated.connect(window._automix_analyses_received)
        self.analysis.structures_updated.connect(window._automix_structures_received)
        self.analysis.track_step_changed.connect(self.track_step)
        self.analysis.analyses_failed.connect(self.analyses_failed)
        self.analysis.running_changed.connect(self.running_changed)

    def analyze(self, track_id: str, dialog: TrackDetailsDialog | None = None) -> None:
        """Analyze one track now, whatever the transition mode (Track information's button)."""
        track = next((entry for entry in self.window.playlist_service.tracks if entry.id == track_id), None)
        if track is None:
            return
        korean = self.window.translator.is_korean
        try:
            ffmpeg_executable = FFmpegRenderer(self.window.settings_service.current.ffmpeg_path or None).executable
        except FFmpegNotFoundError:
            ffmpeg_executable = None
        # Same analyzer and cache as AutoMix, so Preview/Export reuse the result.
        self.analysis.start(
            [track], ffmpeg_executable, provider_id="auto", enable_structure_analysis=True,
        )
        self.track_id = track_id
        self.window.activity_progress.begin(
            TRACK_ANALYSIS_ACTIVITY,
            f"곡 분석 · {track.title}" if korean else f"Analyzing · {track.title}",
            0.0,
        )
        if dialog is not None:
            dialog.begin_analysis()

    def track_step(self, track_id: str, step: str, fraction: float) -> None:
        from app.widgets.track_analysis_panel import STEP_NAMES, STEPS

        if track_id != self.track_id:
            return
        korean = self.window.translator.is_korean
        name = STEP_NAMES[step][0 if korean else 1] if step in STEPS else (
            "저장된 결과 불러오기" if korean else "Loading the stored result")
        self.window.activity_progress.update(
            TRACK_ANALYSIS_ACTIVITY, 0.9 if step == STEPS[-1] else 0.85 * fraction, detail=name,
        )

    def analyses_failed(self, failures: dict[str, str]) -> None:
        if self.track_id in failures:
            korean = self.window.translator.is_korean
            self.window.statusBar().showMessage(
                f"곡을 분석하지 못했습니다: {failures[self.track_id]}" if korean
                else f"Could not analyze the track: {failures[self.track_id]}",
                8000,
            )

    def running_changed(self, running: bool) -> None:
        if running:
            return
        self.window.activity_progress.finish(TRACK_ANALYSIS_ACTIVITY)
        track_id, self.track_id = self.track_id, ""
        track = next((entry for entry in self.window.playlist_service.tracks if entry.id == track_id), None)
        if track is not None and track_id in self.window.automix_analyses:
            self.window.statusBar().showMessage(
                f"'{track.title}' 분석을 마쳤습니다." if self.window.translator.is_korean
                else f"Finished analyzing '{track.title}'.",
                5000,
            )

    def bind_dialog(self, track_id: str, dialog: TrackDetailsDialog) -> None:
        """Connect a track-details dialog for its lifetime, including reopen."""
        controller = self.analysis
        dialog.analysis_requested.connect(lambda: self.analyze(track_id, dialog))
        controller.track_step_changed.connect(dialog.analysis_step)
        controller.analyses_updated.connect(dialog.analyses_received)
        controller.structures_updated.connect(dialog.structures_received)
        controller.analyses_failed.connect(dialog.analyses_failed)
        controller.running_changed.connect(dialog.analysis_running_changed)
        if controller.is_running and self.track_id == track_id:
            dialog.begin_analysis()  # reopened while its analysis still runs

    def shutdown(self) -> None:
        self.analysis.shutdown()
