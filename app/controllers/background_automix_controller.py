"""GUI-thread scheduling and progress presentation for background AutoMix."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, QTimer

from app.controllers.automix_analysis_controller import AutoMixAnalysisController
from app.renderer.ffmpeg_renderer import FFmpegNotFoundError, FFmpegRenderer

if TYPE_CHECKING:
    from app.ui.main_window import MainWindow

AUTOMIX_ANALYSIS_ACTIVITY = "automix_analysis"


class BackgroundAutoMixController(QObject):
    """Own the debounce and delayed activity timers, not the analysis engine."""

    def __init__(self, window: MainWindow, analysis: AutoMixAnalysisController) -> None:
        super().__init__(window)
        self.window = window
        self.analysis = analysis
        # Cached passes are short; only display progress if still running.
        self.activity_timer = QTimer(self)
        self.activity_timer.setSingleShot(True)
        self.activity_timer.setInterval(600)
        self.activity_timer.timeout.connect(lambda: self.update_activity(show=True))
        self.analysis_timer = QTimer(self)
        self.analysis_timer.setSingleShot(True)
        self.analysis_timer.setInterval(500)
        self.analysis_timer.timeout.connect(self.start_if_useful)
        window.playlist_service.playlist_changed.connect(self.analysis_timer.start)
        analysis.progress_changed.connect(lambda _stages: self.update_activity())
        analysis.running_changed.connect(self.running_changed)

    def pause_for_preview(self) -> None:
        self.analysis_timer.stop()
        self.analysis.cancel()

    def resume_after_preview(self) -> None:
        self.analysis_timer.start()

    def shutdown(self) -> None:
        self.analysis_timer.stop()
        self.analysis.shutdown()
        self.activity_timer.stop()

    def start_if_useful(self) -> None:
        """Kick off background AutoMix analysis when it can produce something useful.

        FFmpeg is available as a fallback for sources the local decoder cannot read.
        """
        if self.window.safe_mode:
            # Avoid automatic heavy decoders after an interrupted prior session.
            # Manual track analysis remains explicitly available to the user.
            return
        if self.window.project_settings.transition_mode != "automix":
            return
        tracks = [track for track in self.window.playlist_service.tracks if track.enabled]
        if not tracks:
            return
        try:
            ffmpeg_executable = FFmpegRenderer(
                self.window.settings_service.current.ffmpeg_path or None
            ).executable
        except FFmpegNotFoundError:
            ffmpeg_executable = None
        # "auto": the light default analyzer (see analysis/registry.py) -- the
        # same policy FFmpegRenderer._render_automix_audio_segments uses for
        # Preview/Export, so this playlist-badge analysis and the render path
        # can never disagree on which analyzer produced a given result.
        # enable_structure_analysis=True: Sonara (optional, ~2 MB, no
        # heavyweight ML runtime unlike Beat This!) runs after rhythm
        # analysis in the same background worker when installed; when it
        # is not, this is a no-op (see _AutoMixAnalysisWorker._run_structure_analysis) --
        # this Commit B phase only collects structure data (intro/outro/
        # sections/energy curve) for a future planner, it does not yet
        # change AutoMix's actual transition choices.
        self.analysis.start(
            tracks, ffmpeg_executable, provider_id="auto", enable_structure_analysis=True,
        )

    def running_changed(self, running: bool) -> None:
        if running:
            self.activity_timer.start()
        else:
            self.activity_timer.stop()
            self.window.activity_progress.finish(AUTOMIX_ANALYSIS_ACTIVITY)

    def update_activity(self, show: bool = False) -> None:
        """Mirror the background AutoMix analysis pass in the status-bar progress.

        ``show`` adds it (after the pass outlived activity_timer);
        otherwise only an already shown entry is refreshed.
        """
        key = AUTOMIX_ANALYSIS_ACTIVITY
        controller = self.analysis
        if not controller.is_running or not (show or key in self.window.activity_progress.active_keys):
            return
        from app.controllers.automix_analysis_controller import RHYTHM_STAGE, STRUCTURE_STAGE

        korean = self.window.translator.is_korean
        stages = controller.stages
        names = {
            RHYTHM_STAGE: "박자·보컬 분석" if korean else "Beats & vocals",
            STRUCTURE_STAGE: "곡 구조 분석" if korean else "Song structure",
        }
        steps = [
            (names[stage], completed / total if total else 1.0,
             f"{completed} / {total}{'곡' if korean else ''}")
            for stage, (completed, total) in stages.items()
        ]
        done = sum(completed for completed, _total in stages.values())
        total = sum(count for _completed, count in stages.values())
        self.window.activity_progress.update(
            key, done / total if total else None,
            detail=("편집은 계속할 수 있습니다. 결과는 저장되어 미리보기와 내보내기에서 다시 쓰입니다."
                    if korean else "You can keep editing; results are cached for Preview and Export."),
            label="AutoMix 곡 분석" if korean else "AutoMix track analysis",
            steps=steps,
        )

