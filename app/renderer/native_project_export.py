"""UI-callable full project GPU export, independent of developer tools.

On a render worker pass a GuiProjectFrameSource created by the GUI, sharing
cancel_event. On the GUI/CLI thread the default lazy producer can be used
directly. No editor scenes or source models are mutated or passed to workers.
"""
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import replace
import logging
import math
from time import monotonic
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
from uuid import uuid4

from app.automix.settings import automix_settings_for
from app.models.source import FLASH_FIELDS, SourceType
from app.utils.native_staging_owner import record_native_staging_process, native_child_scope
from app.renderer.ffmpeg_renderer import (
    FFmpegRenderer, ExportMetadata, RenderSettings, RenderError, RenderCancelledError,
    uses_gapless_playlist,
)
from app.renderer.motioncore_capabilities import parse_adapter_list
from app.renderer.native_bar_layers import GPU_BAR_STYLES
from app.renderer.native_gpu_stream import NativeGpuPreflightError, probe_native_gpu, render_native_gpu_playlist
from app.renderer.native_project_frames import produce_complete_project_frames, _check_cancel
from app.renderer.native_parallel_frames import (
    ParallelCanvasStartupError, ParallelProjectFrameSource, choose_canvas_worker_count,
)
from app.renderer.native_dynamic_layers import prepare_project_frame_audio
from app.services.lyrics_intro_service import prepare_instrumental_spans
from app.services.track_tempo_service import prepare_track_tempos
from app.renderer.native_dynamic_layers import build_dynamic_stack
from app.renderer.native_project_support import native_crossfade_plan, validate_mix_plan, validate_project_for_gpu_capture
from app.renderer.native_text_layers import supports_gpu_text
from app.renderer.native_project_video import prepare_native_video_sources
from app.services.video_encoder_service import DEFAULT_NATIVE_NVENC_PRESET
from app.timeline.compiler import compile_playlist


NATIVE_EXECUTABLE = "MusicMotionRenderEngine.exe"
LOGGER = logging.getLogger(__name__)


class _ParallelFramesWithFallback:
    """Use parallel Canvas workers; before the first frame, fall back in-process.

    A worker start-up failure (spawn error, missing font environment, pickling)
    must not fail the Rust GPU export. Once a parallel frame was delivered the
    stream cannot switch producers, so later failures propagate unchanged.
    """

    def __init__(self, parallel, make_serial):
        self._parallel = parallel
        self._make_serial = make_serial
        self._active = parallel
        self.fallback_reason = None

    @property
    def raster_counters(self):
        counters = getattr(self._active, "raster_counters", None)
        return counters if counters is not None else {}

    def __iter__(self):
        return self

    def __next__(self):
        if self._active is self._parallel:
            try:
                return next(self._parallel)
            except ParallelCanvasStartupError as error:
                LOGGER.warning("Parallel Canvas workers unavailable, using one Qt producer: %s", error)
                self.fallback_reason = str(error)
                self._parallel.close()
                self._active = iter(self._make_serial())
        return next(self._active)

    def close(self):
        self._parallel.close()
        if self._active is not self._parallel:
            close = getattr(self._active, "close", None)
            if callable(close):
                close()


def _require_developer_runtime(*, checkout_worker=True):
    if not getattr(sys, "frozen", False):
        from scripts.rust_prerequisites import (
            RustPrerequisiteError, ensure_gpu_export_worker, require_developer_environment,
        )
        try:
            require_developer_environment()
            # Rust sources may have changed since the GUI started: rebuild
            # rather than export with a worker built from older sources.
            if checkout_worker:
                ensure_gpu_export_worker()
        except RustPrerequisiteError as error:
            raise RenderError(f"Rust development prerequisite: {error}") from error
    from PySide6.QtGui import QFontDatabase
    from PySide6.QtWidgets import QApplication
    if not isinstance(QApplication.instance(), QApplication):
        raise RenderError("Create a QApplication before native Canvas export.")
    if not QFontDatabase.families():
        raise RenderError("Qt has no fonts available. On Windows use QT_QPA_PLATFORM=windows, "
                          "or remove the offscreen override before exporting; missing glyphs cannot be exported safely.")


def resolve_native_executable(explicit=None):
    """Find bundled executable or this checkout's release build; never PATH."""
    if explicit is not None:
        candidates = [Path(explicit)]
    elif getattr(sys, "frozen", False):
        roots = [Path(sys.executable).parent]
        bundle = getattr(sys, "_MEIPASS", None)
        if bundle:
            roots.insert(0, Path(bundle))
        candidates = [root / "native" / NATIVE_EXECUTABLE for root in roots]
    else:
        root = Path(__file__).resolve().parents[2]
        candidates = [root / "native/gpu_export_core/target/release" / NATIVE_EXECUTABLE]
    for candidate in candidates:
        if candidate.is_file() and not candidate.is_symlink():
            return candidate.resolve()
    raise RenderError("Native GPU executable is missing. Expected: " + ", ".join(map(str, candidates)))


def export_project_document(
    project, output_path, *, native_exe=None, fps=60, scale=0.5,
    ffmpeg=None, cancel_event=None, progress_callback=None, frame_source=None,
    mux_progress_callback=None, audio_bitrate="192k", storage_path_callback=None,
    preparation_progress_callback=None, optimizations=None, encoder_resolved_callback=None,
    runtime_info_callback=None, compositor_backend: str | None = None,
    native_nvenc_preset=DEFAULT_NATIVE_NVENC_PRESET, native_nvenc_cq=0,
    video_codec="h264_nvenc", encoder_selection="auto", crf=18, preset="medium",
):
    """Render a detached project; always release the supplied GUI frame source."""
    try:
        return _export_project_document(
            project, output_path, native_exe=native_exe, fps=fps, scale=scale,
            ffmpeg=ffmpeg, cancel_event=cancel_event,
            progress_callback=progress_callback, frame_source=frame_source,
            mux_progress_callback=mux_progress_callback, audio_bitrate=audio_bitrate,
            storage_path_callback=storage_path_callback,
            preparation_progress_callback=preparation_progress_callback,
            encoder_resolved_callback=encoder_resolved_callback,
            runtime_info_callback=runtime_info_callback,
            compositor_backend=compositor_backend,
            optimizations=optimizations,
            native_nvenc_preset=native_nvenc_preset, native_nvenc_cq=native_nvenc_cq,
            video_codec=video_codec, encoder_selection=encoder_selection,
            crf=crf, preset=preset,
        )
    finally:
        if frame_source is not None:
            frame_source.close()


def _export_project_document(
    project, output_path, *, native_exe=None, fps=60, scale=0.5,
    ffmpeg=None, cancel_event=None, progress_callback=None, frame_source=None,
    mux_progress_callback=None, audio_bitrate="192k", storage_path_callback=None,
    preparation_progress_callback=None, optimizations=None, encoder_resolved_callback=None,
    runtime_info_callback=None, compositor_backend: str | None = None,
    native_nvenc_preset=DEFAULT_NATIVE_NVENC_PRESET, native_nvenc_cq=0,
    video_codec="h264_nvenc", encoder_selection="auto", crf=18, preset="medium",
):
    """Render the entire detached document and return the usual RenderResult.

    progress_callback receives (accepted_frames, total_frames). Cancellation
    is cooperative. Worker callers must supply the GUI-owned frame bridge and
    keep the Qt event loop processing until its closed signal is delivered.
    """
    started = monotonic()
    cancel = cancel_event or Event()
    _check_cancel(cancel)
    from app.services.export_formats import VIDEO_FORMATS
    from app.services.video_encoder_service import NATIVE_VIDEO_ENCODERS, NVIDIA_H264_ENCODER

    output = Path(output_path)
    if output.suffix.lower().lstrip(".") not in VIDEO_FORMATS or output.exists():
        raise ValueError(
            "Choose a new .mp4, .mov, or .mkv output path; existing videos will not be overwritten"
        )
    if video_codec not in NATIVE_VIDEO_ENCODERS:
        raise ValueError(f"Unsupported Rust GPU encoder: {video_codec}")
    if encoder_selection not in {"auto", "nvenc", "explicit"}:
        raise ValueError(f"Unsupported encoder selection: {encoder_selection}")
    if encoder_selection == "nvenc" and video_codec != NVIDIA_H264_ENCODER:
        raise ValueError("The in-process NVENC path only encodes H.264.")
    if encoder_selection == "explicit" and video_codec == NVIDIA_H264_ENCODER:
        raise ValueError("In-process NVENC is selected with encoder_selection='nvenc'.")
    if not isinstance(fps, int) or isinstance(fps, bool) or not 1 <= fps <= 120:
        raise ValueError("Full native export FPS must be 1..120")
    project = deepcopy(project)
    gpu_video = bool(optimizations and optimizations.gpu_video)
    validate_project_for_gpu_capture(project, scale=scale, source_policy="dynamic-audio", gpu_video=gpu_video)
    has_video = gpu_video and any(s.visible and s.source_type is SourceType.VIDEO for s in project.sources)
    stack = build_dynamic_stack(project, scale, gpu_video=has_video)
    if frame_source is not None and (
        frame_source.project.to_dict() != project.to_dict()
        or frame_source.fps != fps or frame_source.scale != scale
        or frame_source.cancel_event is not cancel
    ):
        raise RenderError("Frame source must match the export snapshot, settings and cancellation event.")
    _require_developer_runtime(checkout_worker=native_exe is None)
    executable = resolve_native_executable(native_exe)
    renderer = FFmpegRenderer(ffmpeg)
    tracks = [t for t in project.playlist if t.enabled and t.duration_seconds > 0]
    automix = project.settings.transition_mode == "automix"
    crossfade = project.settings.transition_mode == "crossfade"
    plan = (native_crossfade_plan(project) if crossfade
            else compile_playlist(project.playlist, enabled_only=True))
    video_staging_stack = ExitStack()
    try:
        video_staging = (
            Path(video_staging_stack.enter_context(TemporaryDirectory(prefix="mms-native-video-")))
            if has_video else None
        )
        try:
            video_sources = (
                prepare_native_video_sources(
                    project, plan, scale, renderer.executable, cancel,
                    staging_dir=video_staging, target_fps=fps,
                ) if has_video else {}
            )
        except RenderCancelledError:
            raise
        except RenderError as error:
            raise NativeGpuPreflightError(str(error)) from error
        return _export_prepared_project_document(
            project, output, started=started, fps=fps, scale=scale, ffmpeg=ffmpeg, native_exe=native_exe,
            cancel=cancel, frame_source=frame_source, renderer=renderer, executable=executable,
            tracks=tracks, automix=automix, crossfade=crossfade, plan=plan, stack=stack,
            video_sources=video_sources, audio_bitrate=audio_bitrate,
            native_nvenc_preset=native_nvenc_preset, native_nvenc_cq=native_nvenc_cq,
            video_codec=video_codec, encoder_selection=encoder_selection, crf=crf, preset=preset,
            optimizations=optimizations, progress_callback=progress_callback,
            mux_progress_callback=mux_progress_callback,
            preparation_progress_callback=preparation_progress_callback,
            storage_path_callback=storage_path_callback,
            encoder_resolved_callback=encoder_resolved_callback,
            runtime_info_callback=runtime_info_callback,
            video_staging_dir=video_staging,
            compositor_backend=compositor_backend,
        )
    finally:
        video_staging_stack.close()


def _export_prepared_project_document(
    project, output, *, started, fps, scale, ffmpeg, native_exe, cancel, frame_source, renderer,
    executable, tracks, automix, crossfade, plan, stack, video_sources, audio_bitrate,
    native_nvenc_preset, native_nvenc_cq, video_codec, encoder_selection, crf, preset,
    optimizations, progress_callback, mux_progress_callback, preparation_progress_callback,
    storage_path_callback, encoder_resolved_callback, runtime_info_callback=None,
    video_staging_dir=None, compositor_backend=None,
):
    settings = RenderSettings(
        fps=fps, video_codec=video_codec, crf=crf, preset=preset,
        audio_bitrate=audio_bitrate,
        native_nvenc_preset=native_nvenc_preset, native_nvenc_cq=native_nvenc_cq,
        output_width=round(project.canvas.width * scale),
        output_height=round(project.canvas.height * scale),
    )
    required_schema = 2
    if optimizations is not None:
        if optimizations.gpu_particles and any(
            source.visible and source.source_type is SourceType.PARTICLE_OVERLAY
            and source.particle_style == "neon" for source in project.sources
        ):
            required_schema = 3
        if (optimizations.gpu_text and any(
            source.visible and supports_gpu_text(source) for source in project.sources
        )):
            required_schema = 4
        if optimizations.gpu_paint_recorder:
            # Recorded tiles patch GPU-resident text atlases (schema 8).
            required_schema = 8
    if video_sources:
        required_schema = max(required_schema, 5)
    query_radial = bool(
        optimizations is not None and optimizations.gpu_radial and any(
            source.visible and source.source_type is SourceType.AUDIO_VISUALIZER
            and source.visualizer_style == "radial" for source in project.sources
        )
    )
    query_bars = bool(
        optimizations is not None and optimizations.gpu_bars and any(
            source.visible and source.source_type is SourceType.AUDIO_VISUALIZER
            and source.visualizer_style in GPU_BAR_STYLES for source in project.sources
        )
    )
    query_unpremultiply = bool(optimizations is not None and optimizations.gpu_unpremultiply)
    query_fast_digest = bool(optimizations is not None and optimizations.fast_shared_digest)
    capabilities = {} if required_schema >= 4 or query_radial or query_bars or query_unpremultiply or query_fast_digest else None
    encoder: dict = {}
    adapter_luid = probe_native_gpu(
        executable, settings, cancel_event=cancel, required_canvas_schema=required_schema,
        ffmpeg=str(renderer.executable), encoder=encoder, selection=encoder_selection,
        **({"capabilities": capabilities} if capabilities is not None else {}),
        **({"video_sources": tuple(video_sources.values())} if video_sources else {}),
        **({"query_radial": True} if query_radial else {}),
        **({"query_bars": True} if query_bars else {}),
        **({"query_unpremultiply": True} if query_unpremultiply else {}),
        **({"query_fast_digest": True} if query_fast_digest else {}),
        **({"compositor_backend": compositor_backend} if compositor_backend is not None else {}),
    )
    chosen = str(encoder.get("name") or "nvenc")
    if chosen == "nvenc":
        actual_codec = "h264_nvenc"
    elif chosen.startswith("ffmpeg:"):
        actual_codec = chosen.split(":", 1)[1]
    else:
        raise NativeGpuPreflightError(f"Native GPU reported an unknown encoder: {chosen}")
    if encoder_selection == "auto":
        # Automatic mode may use the defined H.264 fallback. The file is then
        # checked as that encoder, not labeled as NVENC.
        if actual_codec != settings.video_codec:
            settings = replace(settings, video_codec=actual_codec)
    elif actual_codec != settings.video_codec:
        raise NativeGpuPreflightError(
            f"The selected encoder '{settings.video_codec}' was not used. "
            f"The worker reported '{actual_codec}'."
        )
    if encoder_resolved_callback is not None:
        encoder_resolved_callback(actual_codec, tuple(encoder.get("arguments", ())))
    if runtime_info_callback is not None:
        adapters = parse_adapter_list(encoder.get("available_adapters", ()))
        runtime_info_callback({
            "compositor_backend": str(encoder.get("compositor_backend") or "gpu"),
            "adapter_name": str(encoder.get("adapter_name") or ""),
            "video_encoder": actual_codec,
            "encoder_selection": encoder_selection,
            "hardware_adapters": [
                {"name": a.name, "vendor": a.vendor_name, "vram_mb": a.dedicated_video_memory_mb}
                for a in adapters
            ],
        })
    if capabilities is not None:
        layer_limit = (capabilities["canvas_layer_limit"] if required_schema >= 4
                       else optimizations.canvas_layer_limit)
        optimizations = replace(
            optimizations, canvas_layer_limit=layer_limit,
            # Unqueried flags stay as configured: no layer of that kind exists.
            gpu_radial=(capabilities.get("gpu_radial", False) if query_radial
                        else optimizations.gpu_radial),
            gpu_bars=(capabilities.get("gpu_bars", False) if query_bars
                      else optimizations.gpu_bars),
            gpu_unpremultiply=query_unpremultiply and capabilities.get("gpu_unpremultiply", False),
            fast_shared_digest=query_fast_digest and capabilities.get("fast_shared_digest", False),
            gpu_reactive_image=optimizations.gpu_reactive_image and capabilities.get("qt_nearest", False),
        )
        if video_sources and len(stack.order) > optimizations.canvas_layer_limit:
            raise NativeGpuPreflightError("This GPU has too few Canvas layers for the project's video and effect order.")
        if frame_source is not None:
            frame_source.optimizations = optimizations
            frame_source.video_sources = video_sources
    _check_cancel(cancel)
    output.parent.mkdir(parents=True, exist_ok=True)
    frames = frame_source
    raster_counters = frame_source.raster_counters if frame_source is not None else {}
    job_id = uuid4().hex
    try:
        with TemporaryDirectory(prefix="mms-native-audio-") as directory, native_child_scope(Path(directory), job_id):
            record_native_staging_process(Path(directory), job_id=job_id)
            if storage_path_callback is not None:
                storage_path_callback("audio", Path(directory))
            if preparation_progress_callback is not None:
                preparation_progress_callback("Preparing audio", 0.0, "Preparing GPU export audio and analysis")
            audio_started = monotonic()
            gapless = not (automix or crossfade) and uses_gapless_playlist(tracks)
            needs_plan = gapless or crossfade or automix
            resolved_plans = []
            audio = renderer.prepare_playlist_audio(
                tracks, Path(directory), settings, transition_mode=project.settings.transition_mode,
                cancel_event=cancel,
                **({"automix_settings": automix_settings_for(project.settings),
                    "require_automix": True} if automix else {}),
                **({"crossfade_seconds": project.settings.crossfade_seconds} if crossfade else {}),
                progress_callback=preparation_progress_callback,
                audio_effects=project.settings.audio_effects,
                **({"plan_callback": resolved_plans.append} if needs_plan else {}),
            )
            audio_seconds = monotonic() - audio_started
            _check_cancel(cancel)
            if crossfade:
                # Audio preparation can fall back to sequential audio. Never attach
                # overlap visuals or publish a silently shortened/extended export.
                if len(resolved_plans) != 1 or resolved_plans[0] != plan:
                    raise RenderError("Crossfade audio did not match the requested transition plan.")
                plan = resolved_plans[0]
            if automix:
                if len(resolved_plans) != 1:
                    raise RenderError("AutoMix did not return a resolved soundtrack plan.")
                plan = resolved_plans[0]
                validate_mix_plan(project, plan)
            if gapless:
                if len(resolved_plans) != 1:
                    raise RenderError("Gapless native export did not receive the resolved audio plan.")
                plan = resolved_plans[0]
                # Both GUI and direct producers use the corrected detached track
                # snapshot for source-local lyrics/animations as well as the plan.
                durations = {clip.track_id: clip.source_out - clip.source_in
                             for clip in plan.audio.clips}
                if set(durations) != {track.id for track in tracks}:
                    raise RenderError("Resolved native audio plan does not match playlist tracks.")
                project.playlist = [replace(track, duration_seconds=durations[track.id])
                                    if track.id in durations else track for track in project.playlist]
                tracks = [t for t in project.playlist if t.enabled and t.duration_seconds > 0]
            if (gapless or automix) and video_sources:
                # The preflight probes file paths only; rebuild occurrences
                # against the actual duration without changing the GPU inputs.
                video_sources = prepare_native_video_sources(
                    project, plan, scale, renderer.executable, cancel,
                    staging_dir=video_staging_dir, target_fps=fps,
                )
                if frame_source is not None:
                    frame_source.video_sources = video_sources
            if preparation_progress_callback is not None:
                preparation_progress_callback("Preparing visual frames", 1.0, "Analyzing audio for Canvas effects")
            total_frames = math.ceil(plan.duration_seconds * fps - 1e-9)
            worker_count = choose_canvas_worker_count(
                optimizations.canvas_workers if optimizations is not None else 0,
                total_frames=total_frames, fps=fps,
                width=settings.output_width, height=settings.output_height,
                layer_count=(optimizations.canvas_layer_limit if optimizations is not None else 8),
            )
            serial_frames = frames
            if serial_frames is None:
                def serial_frames_factory():
                    return produce_complete_project_frames(
                        project, fps=fps, scale=scale, prepared_audio=audio,
                        ffmpeg=str(renderer.executable), cancel_event=cancel,
                        raster_counters=raster_counters,
                        optimizations=optimizations,
                        video_sources=video_sources,
                        **({"compiled_plan": plan} if needs_plan else {}),
                    )
                if not worker_count:
                    frames = serial_frames_factory()
            else:
                frames.prepare(audio, str(renderer.executable),
                               **({"resolved_project": project, "compiled_plan": plan} if needs_plan else {}))

                def serial_frames_factory():
                    return serial_frames
            if worker_count:
                if serial_frames is not None:
                    # The GUI bridge already analyzed audio on this worker.
                    track_tempos = serial_frames._track_tempos
                    instrumental = serial_frames._instrumental_by_track
                    analysis = serial_frames._analysis
                else:
                    track_tempos = prepare_track_tempos(
                        tracks, project.sources, str(renderer.executable), cancel,
                    )
                    instrumental = prepare_instrumental_spans(
                        tracks,
                        (s for s in project.sources if s.visible and s.source_type is SourceType.LYRICS),
                        lambda: _check_cancel(cancel),
                    )
                    analysis = prepare_project_frame_audio(
                        project, plan, fps=fps, scale=scale, prepared_audio=audio,
                        ffmpeg=str(renderer.executable), cancel_event=cancel,
                    )
                try:
                    parallel = ParallelProjectFrameSource(
                        project, fps=fps, scale=scale, worker_count=worker_count,
                        total_frames=total_frames, prepared_audio=audio,
                        ffmpeg=str(renderer.executable), analysis=analysis,
                        instrumental_by_track=instrumental, track_tempos=track_tempos,
                        optimizations=optimizations, video_sources=video_sources,
                        compiled_plan=plan if needs_plan else None, cancel_event=cancel,
                    )
                except ParallelCanvasStartupError as error:
                    LOGGER.warning("Parallel Canvas workers unavailable, using one Qt producer: %s", error)
                    frames = serial_frames_factory()
                else:
                    frames = _ParallelFramesWithFallback(parallel, serial_frames_factory)
            result = render_native_gpu_playlist(
                renderer, frames, executable=executable, tracks=tracks,
                compiled_plan=plan, prepared_audio_path=audio,
                output_path=output, settings=settings, cancel_event=cancel,
                progress_callback=progress_callback,
                mux_progress_callback=mux_progress_callback,
                optimizations=optimizations,
                adapter_luid=adapter_luid,
                encoder_arguments=tuple(encoder.get("arguments", ())),
                screen_effects=tuple(
                    (
                        {"type": "side_flash", "params": [int(getattr(s, key)) for key in FLASH_FIELDS]}
                        if s.screen_effect_type == "side_flash" else
                        {
                            "type": s.screen_effect_type,
                            "intensity": int(s.screen_effect_intensity),
                            "size": int(s.screen_effect_size),
                            "softness": int(s.screen_effect_softness),
                            "speed": int(s.screen_effect_speed),
                        }
                    )
                    for s in sorted(
                        (entry for entry in project.sources if entry.visible and entry.is_screen_effect),
                        key=lambda entry: entry.z_index,
                    )
                ),
                **({"video_sources": tuple(video_sources.values())} if video_sources else {}),
                storage_path_callback=storage_path_callback,
                staging_job_id=job_id,
                metadata=ExportMetadata(title=project.settings.title,
                    artist=project.settings.author, comment=project.settings.description),
            )
            report = dict(result.native_report or {})
            if isinstance(frames, _ParallelFramesWithFallback):
                raster_counters = frames.raster_counters
                if frames.fallback_reason is not None:
                    report["parallel_canvas_fallback"] = frames.fallback_reason
            report.update(raster_cache=dict(raster_counters), audio_prepare_seconds=audio_seconds,
                          completed_wall_seconds=monotonic() - started)
            return replace(result, native_report=report)
    finally:
        if frames is not None:
            frames.close()
