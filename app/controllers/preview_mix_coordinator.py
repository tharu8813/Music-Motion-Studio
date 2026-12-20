"""Prepare and present the blended audio for the embedded preview.

The playback dialog adopts the running renderer and its temporary directory;
this coordinator only handles the non-blocking handoff and status activity.
"""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from app.utils.temp_cleanup import PreviewTemporaryDirectory

if TYPE_CHECKING:
    from app.ui.main_window import MainWindow

PREVIEW_MIX_ACTIVITY = "preview_mix"


class PreviewMixCoordinator:
    """Keep mix preparation and activity reporting separate from the player UI."""

    def __init__(self, window: MainWindow) -> None:
        self.window = window
        self._activity_generation = 0

    def finish_activity(self) -> None:
        """Invalidate old callbacks before closing or replacing a preview."""
        self._activity_generation += 1
        self.window.activity_progress.finish(PREVIEW_MIX_ACTIVITY)

    def prepare(
        self, tracks: list, executable, transition_mode: str, crossfade_seconds: float,
        automix_settings=None, *, audio_effects=None,
    ) -> tuple[tuple[Path, object] | None, object | None, TemporaryDirectory | None]:
        """Start rendering blended preview audio and hand it to Preview without waiting.

        Preview opens at once on per-track audio; the render's progress shows in
        the status-bar activity (track_progress) and Preview
        hot-swaps to the mix -- AutoMix: to each partial mix -- as it lands.
        Returns ``(preloaded, controller, temp_dir)``:

        - ``preloaded`` is ``(path, plan)`` when the render finished during
          ``start()`` itself, so Preview opens already on the final plan.
        - ``controller`` is otherwise the still-running controller, for
          ExportPreviewDialog to adopt (same worker, no duplicate render).
        - ``temp_dir`` backs whichever of the above is not None, and must
          stay alive (owned by ExportPreviewDialog from here on) for as long
          as the rendered file might still be read.

        When the render fails during ``start()``, returns ``(None, None,
        None)``: ExportPreviewDialog falls back to its normal best-effort
        background render, exactly as when a render fails mid-preview.
        """
        from app.controllers.preview_audio_controller import PreviewAudioController
        from app.preview.gapless_audio_cache import GAPLESS_PREVIEW_CACHE, preview_mix_key
        from app.renderer.ffmpeg_renderer import FFmpegRenderer

        window = self.window
        temp_dir = PreviewTemporaryDirectory(prefix="playlist-preview-audio-", ignore_cleanup_errors=True)
        cache_key = preview_mix_key(
            executable, tracks, transition_mode, crossfade_seconds,
            automix_settings, audio_effects,
        )
        cached_target = Path(temp_dir.name) / "playlist_audio.flac"
        cached_plan = GAPLESS_PREVIEW_CACHE.restore(cache_key, cached_target)
        if cached_plan is not None:
            return (cached_target, cached_plan), None, temp_dir
        if transition_mode == "automix":
            # Analysis lands per track; once Preview is open it plays AutoMix
            # as far as it is analyzed, then the unchanged export mix.
            from app.controllers.progressive_automix_controller import ProgressiveAutoMixController

            controller = ProgressiveAutoMixController(
                FFmpegRenderer(executable), window,
                korean=window.translator.is_korean,
            )
        else:
            controller = PreviewAudioController(FFmpegRenderer(executable), window)
        result: dict[str, object] = {}

        def on_ready(path_str: str, plan: object) -> None:
            result["preloaded"] = (Path(path_str), plan)

        def on_failed(_message: str) -> None:
            result["failed"] = True

        controller.audio_ready.connect(on_ready)
        controller.audio_failed.connect(on_failed)
        controller.start(tracks, Path(temp_dir.name), transition_mode, crossfade_seconds,
                         automix_settings=automix_settings, audio_effects=audio_effects)
        if getattr(controller, "progressive_ready", None) is not None:
            # Attach as a paused listener at 0 so partial mixes render right away.
            controller.report_playhead(0.0, False)
        controller.audio_ready.disconnect(on_ready)
        controller.audio_failed.disconnect(on_failed)

        if "preloaded" in result:
            # The render already finished and forgot its own worker; nothing
            # further to adopt, so release the empty controller shell.
            controller.deleteLater()
            return result["preloaded"], None, temp_dir
        if "failed" in result:
            # Nothing to hand off: ExportPreviewDialog tries its own normal
            # background render from scratch.
            controller.shutdown()
            temp_dir.cleanup()
            return None, None, None
        # Hand the running controller to Preview: analysis and rendering continue.
        return None, controller, temp_dir

    def track_progress(self, preview) -> None:
        """Mirror a still-running blended-audio render in the status bar progress.

        Preview plays the per-track audio meanwhile and hot-swaps to the mix
        when it lands (ExportPreviewDialog._on_blended_audio_ready); this only
        makes that background work visible until it finishes or Preview closes.
        """
        self.finish_activity()
        generation = self._activity_generation
        controller = getattr(preview, "_blended_audio_controller", None)
        if controller is None:
            return
        window = self.window
        korean = window.translator.is_korean
        gapless_pending = getattr(preview, "_gapless_preview_pending", False)
        window.activity_progress.begin(
            PREVIEW_MIX_ACTIVITY,
            "미리보기 믹스 준비" if korean else "Preparing preview mix",
            0.0,
            detail=(
                ("무간격 오디오 준비가 끝나면 재생할 수 있습니다." if korean else
                 "Playback will be available when gapless audio is ready.") if gapless_pending else
                ("준비되는 동안 개별 곡 오디오로 재생하고, 완료되면 믹스로 전환합니다." if korean else
                 "Playing per-track audio meanwhile; switches to the mix when ready.")
            ),
        )

        settled = False  # ready or failed: a late (coalesced) update must not revive the task

        def on_progress(_stage: str, fraction: float, message: str) -> None:
            if settled or generation != self._activity_generation:
                return
            # The live state ("Analyzing 3 / 12 ...", "AutoMix ready through track 4")
            # is the detail line of the status-bar popup; the title stays the task's name.
            # AutoMix also lists its stages (analysis, preview mix, final mix) with their own progress.
            window.activity_progress.update(
                PREVIEW_MIX_ACTIVITY, fraction, detail=message or None,
                steps=getattr(controller, "progress_steps", None) or None,
            )

        def on_ready(*_args: object) -> None:
            nonlocal settled
            if settled or generation != self._activity_generation:
                return
            settled = True
            window.activity_progress.finish(PREVIEW_MIX_ACTIVITY)
            window.statusBar().showMessage(
                getattr(controller, "fallback_message", None) or (
                    ("무간격 오디오 준비 완료" if korean else "Gapless audio ready") if gapless_pending else
                    ("미리보기 믹스가 준비되어 재생 중인 위치에서 전환했습니다." if korean else
                     "Preview mix ready; switched over at the current position.")),
                4000,
            )

        def on_failed(*_args: object) -> None:
            nonlocal settled
            if settled or generation != self._activity_generation:
                return
            settled = True
            window.activity_progress.finish(PREVIEW_MIX_ACTIVITY)
            window.statusBar().showMessage(
                "미리보기 믹스를 준비하지 못해 개별 곡 오디오로 계속 재생합니다." if korean else
                "Could not prepare the preview mix; continuing with per-track audio.",
                6000,
            )

        controller.progress.connect(on_progress)
        controller.audio_ready.connect(on_ready)
        controller.audio_failed.connect(on_failed)
        last = getattr(controller, "last_progress", None)
        if last is not None:
            on_progress(*last)  # continue from where the preparation popup was
