"""Complete project native frames. Qt scenes and iterators stay on the GUI thread.

Workers consume GuiProjectFrameSource: a pull requests exactly one immutable
BGRA packet, with no speculative frame production or GUI-owned Qt objects.
The GUI event loop must remain running until close has been delivered.
"""
from __future__ import annotations
from collections.abc import Iterator
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import replace
import math
from pathlib import Path
from threading import Event, Lock
from time import monotonic
from PySide6.QtCore import QObject, QThread, Signal, Slot, Qt
from PySide6.QtWidgets import QApplication
from app.animation.curves import TrackTempo
from app.canvas.live_canvas import CanvasScene
from app.canvas.source_item import SourceItem
from app.models.project import ProjectDocument
from app.models.source import SourceType
from app.preview.native_canvas_layer_packets import (
    MAX_NATIVE_CANVAS_LAYERS, NativeCanvasFrame, capture_native_canvas_track_frame,
)
from app.renderer.ffmpeg_renderer import RenderError, RenderCancelledError
from app.renderer.native_dynamic_layers import (
    DYNAMIC_TYPES, analyze_reactive_canvas_tracks, build_dynamic_stack,
    canvas_reaction_at, interleave_dynamic_layers, real_audio_dynamic_frames,
    prepare_project_frame_audio, PreparedProjectFrameAudio,
)
from app.renderer.native_project_support import (
    validate_mix_plan,
    TimelineValidationError, build_native_frame_lookup, resolve_project_frame,
    validate_project_for_gpu_capture,
)
from app.timeline.compiler import compile_playlist
from app.services.lyrics_intro_service import prepare_instrumental_spans
from app.services.track_tempo_service import prepare_track_tempos
from app.renderer.native_layer_cache import (
    NativeRasterCache, split_gpu_background_bands, split_gpu_cover_bands, split_resident_bands,
)
from app.renderer.native_gpu_optimizations import NativeGpuOptimizations
from app.renderer.native_text_layers import split_gpu_text_bands
from app.renderer.native_project_video import NativeVideoSource, resolved_video_opacity
from app.renderer.export_timeline import ExportTimelinePlanner
from app.renderer.cfr_sample_pruning import iter_cfr_emitting_samples
from app.utils.native_staging_owner import current_native_child_scope, use_native_child_scope

def _check_cancel(cancel):
    if cancel.is_set():
        raise RenderCancelledError("Native GPU export was cancelled.")


def describe_native_frame_layers(stack, band_source_items, project_sources):
    """Match output packet keys to types only, without user paths or names.

    This is an export-final diagnostic. The native packet still contains the
    same pixels, ordering, checksums, and input schema.
    """
    by_id = {source.id: source for source in project_sources}
    result = {}
    for position, (kind, index) in enumerate(stack.order):
        key = "base" if position == 0 else f"layer:{position - 1}"
        if kind == "canvas":
            items = band_source_items[index]
            result[key] = {
                "kind": "qt_canvas",
                "source_types": sorted({
                    item.source.source_type.value for item in items
                }),
                "source_count": len(items),
            }
        elif kind == "dynamic":
            source = by_id[stack.source_ids[index]]
            result[key] = {
                "kind": "dynamic",
                "source_types": [source.source_type.value],
                "source_count": 1,
            }
        else:
            raise ValueError("Unknown native layer ordering kind")
    return result


class _ProfiledNativeSourceItem(SourceItem):
    """Developer diagnostics only: measure actual Qt item renderer calls.

    This subclass is instantiated solely for detached native CLI profile
    exports. Normal GUI, preview, and production renderer objects remain
    the unchanged SourceItem implementation. Times include Python/Qt work
    inside each item paint; scene clear/fill/composite overhead is excluded.
    """

    def __init__(self, source, paint_costs: dict[str, dict[str, int | float]],
                 text_stage_costs: dict[str, dict[str, dict[str, int | float]]] | None = None,
                 shadow_cache_costs: dict[str, dict[str, dict[str, int | float]]] | None = None):
        super().__init__(source)
        self._native_paint_costs = paint_costs
        self._native_text_stage_costs = text_stage_costs
        self._native_shadow_cache_costs = shadow_cache_costs

    def _measure_text_stage(self, stage, callable_, *args):
        # The SourceItem base constructor may call a text helper before
        # these opt-in profiling fields exist. Preserve that path exactly.
        stages = getattr(self, "_native_text_stage_costs", None)
        if stages is None:
            return callable_(*args)
        started = monotonic()
        try:
            return callable_(*args)
        finally:
            category = self.source.source_type.value
            bucket = stages.setdefault(category, {})
            cost = bucket.setdefault(stage, {"calls": 0, "seconds": 0.0})
            cost["calls"] += 1
            cost["seconds"] += monotonic() - started

    def text_font(self, size, weight):
        return self._measure_text_stage("font", super().text_font, size, weight)

    def _render_text(self):
        return self._measure_text_stage("template", super()._render_text)

    def _draw_text(self, painter, rect, flags, text):
        return self._measure_text_stage(
            "draw_text", super()._draw_text, painter, rect, flags, text,
        )

    def _text_layout_path(self, painter, rect, flags, text):
        return self._measure_text_stage(
            "layout_path", super()._text_layout_path, painter, rect, flags, text,
        )

    def _draw_glyph_shadow(self, painter, rect, flags, text, stroke):
        cache_costs = getattr(self, "_native_shadow_cache_costs", None)
        if cache_costs is None:
            return self._measure_text_stage(
                "glyph_shadow", super()._draw_glyph_shadow, painter, rect, flags, text, stroke,
            )
        # SourceItem caches a new pixmap only on a raster miss; on reaching
        # its 64-entry cap it clears then inserts, so the size changes even
        # for the eviction case. No private cache keys or pixels are copied.
        entries_before = len(self._text_shadow_cache)
        started = monotonic()
        try:
            return self._measure_text_stage(
                "glyph_shadow", super()._draw_glyph_shadow, painter, rect, flags, text, stroke,
            )
        finally:
            kind = (
                "rasterized" if len(self._text_shadow_cache) != entries_before
                else "reused_or_empty"
            )
            stages = cache_costs.setdefault(self.source.source_type.value, {})
            cost = stages.setdefault(kind, {"calls": 0, "seconds": 0.0})
            cost["calls"] += 1
            cost["seconds"] += monotonic() - started

    def paint(self, painter, option, widget=None):
        category = self.source.source_type.value
        started = monotonic()
        try:
            return super().paint(painter, option, widget)
        finally:
            elapsed = monotonic() - started
            bucket = self._native_paint_costs.setdefault(
                category, {"calls": 0, "seconds": 0.0},
            )
            bucket["calls"] += 1
            bucket["seconds"] += elapsed


def produce_complete_project_frames(
    project: ProjectDocument, *, fps: int, scale: float,
    prepared_audio: Path, ffmpeg: str, cancel_event: Event | None = None,
    analysis: PreparedProjectFrameAudio | None = None,
    instrumental_by_track: dict[str, dict[str, tuple]] | None = None,
    track_tempos: dict[str, TrackTempo] | None = None,
    raster_counters: dict | None = None,
    optimizations: NativeGpuOptimizations | None = None,
    video_sources: dict[str, NativeVideoSource] | None = None,
    compiled_plan=None,
    frame_start: int = 0,
    frame_step: int = 1,
) -> Iterator[NativeCanvasFrame]:
    """Yield *every* playlist CFR frame lazily in true source Z order.

    Unlike the diagnostic project probe, this function does not create
    reference PNGs, packet JSONs, an in-memory frame array or a 30-frame
    cap. The Rust transport takes each completed packet one at a time.

    ``frame_start``/``frame_step`` select the frames ``start, start+step, ...``
    for parallel Canvas worker processes. Every frame is evaluated from its
    absolute timeline position, so a strided producer yields exactly the
    same packets as the matching frames of a sequential producer.
    """
    app = QApplication.instance()
    if app is None or QThread.currentThread() != app.thread():
        raise RenderError("Native Canvas frames must be produced on the QApplication GUI thread.")
    cancel = cancel_event or Event()
    project = deepcopy(project)
    if not isinstance(fps, int) or isinstance(fps, bool) or not 1 <= fps <= 120:
        raise TimelineValidationError("Full native export FPS must be 1..120")
    if (type(frame_start) is not int or frame_start < 0
            or type(frame_step) is not int or frame_step < 1):
        raise TimelineValidationError("Native frame start/step must be non-negative/positive integers")
    _check_cancel(cancel)
    gpu_video = bool(video_sources)
    validate_project_for_gpu_capture(project, scale=scale, source_policy="dynamic-audio", gpu_video=gpu_video)
    validate_mix_plan(project, compiled_plan)
    if project.settings.transition_mode != "none" and prepared_audio is None:
        raise TimelineValidationError("Mixed frames require a prepared soundtrack")
    plan = compiled_plan if compiled_plan is not None else compile_playlist(project.playlist, enabled_only=True)
    tracks = [t for t in project.playlist if t.enabled and t.duration_seconds > 0]
    if not tracks or plan.duration_seconds <= 0:
        raise TimelineValidationError("A complete native export needs enabled playlist tracks")
    frame_lookup = build_native_frame_lookup(project, tracks)
    stack = build_dynamic_stack(project, scale, gpu_video=gpu_video)
    included = [
        s for s in project.sources
        if s.visible and s.source_type not in DYNAMIC_TYPES
        and (not gpu_video or s.source_type is not SourceType.VIDEO)
    ]
    if track_tempos is None:
        track_tempos = prepare_track_tempos(tracks, included, ffmpeg, cancel)
    reactive = [s for s in included if s.uses_bass_reaction]
    scene = CanvasScene()
    raster_cache = None
    # A per-export, bounded map indexed by enum source types, never by
    # project-specific names, IDs or contents. Only development CLI enables.
    profile_paint = bool(
        optimizations is not None and optimizations.profile_canvas_source_paint
    )
    paint_costs: dict[str, dict[str, int | float]] = {}
    text_stage_costs: dict[str, dict[str, dict[str, int | float]]] = {}
    shadow_cache_costs: dict[str, dict[str, dict[str, int | float]]] = {}
    try:
        scene.set_artboard_size(project.canvas.width, project.canvas.height)
        scene.show_grid = False
        for source in sorted(included, key=lambda item: item.z_index):
            scene.addItem(
                _ProfiledNativeSourceItem(source, paint_costs, text_stage_costs, shadow_cache_costs)
                if profile_paint else SourceItem(source)
            )
        layer_limit = (optimizations.canvas_layer_limit if gpu_video and optimizations is not None
                       else MAX_NATIVE_CANVAS_LAYERS)
        stack = split_resident_bands(scene, stack, plan.duration_seconds, layer_limit=layer_limit)
        schedule_bands = stack.bands
        schedule_owners = range(len(schedule_bands))
        background_split = False
        if optimizations is not None and optimizations.gpu_ambient_background and len(stack.order) < layer_limit:
            stack, schedule_owners, background_split = split_gpu_background_bands(scene, stack)
        if (not background_split and optimizations is not None
                and optimizations.gpu_album_cover_motion and len(stack.order) < layer_limit):
            stack, schedule_owners = split_gpu_cover_bands(scene, stack)
        if optimizations is not None and optimizations.gpu_text:
            stack, schedule_owners = split_gpu_text_bands(
                scene, stack, schedule_owners, optimizations.canvas_layer_limit,
            )
        raster_cache = NativeRasterCache(
            scene, stack.bands, plan.duration_seconds, optimizations=optimizations,
        )
        schedules = ExportTimelinePlanner.build_by_z_band(
            tracks, included, set(), schedule_bands, fps, plan, lazy=True,
        )
        band_schedules = [iter_cfr_emitting_samples(samples, fps) for samples in schedules.values()]
        band_samples = [next(schedule) for schedule in band_schedules]
        if instrumental_by_track is None:
            instrumental_by_track = prepare_instrumental_spans(
                tracks, (s for s in included if s.source_type is SourceType.LYRICS),
                lambda: _check_cancel(cancel),
            )
        before = project.to_dict()
        with ExitStack() as resources:
            overlays, dynamic_streams, _origin = resources.enter_context(
                real_audio_dynamic_frames(
                    project, plan, fps=fps, scale=scale, start_seconds=frame_start / fps,
                    frame_step=frame_step,
                    prepared_audio=prepared_audio, ffmpeg=ffmpeg, cancel_event=cancel, analysis=analysis,
                    gpu_particles=optimizations is not None and optimizations.gpu_particles,
                    gpu_radial=optimizations is not None and optimizations.gpu_radial,
                    gpu_bars=optimizations is not None and optimizations.gpu_bars,
                    gpu_unpremultiply=optimizations is not None and optimizations.gpu_unpremultiply,
                )
            )
            video_sources = video_sources or {}
            sources_by_id = {source.id: source for source in project.sources}
            if len(overlays) + len(video_sources) != len(stack.source_ids):
                raise TimelineValidationError("Dynamic overlay count differs from original project")
            envelopes = analysis.envelopes if analysis is not None else analyze_reactive_canvas_tracks(
                project, tracks, fps=fps, ffmpeg=ffmpeg, cancel_event=cancel,
            ) if reactive else {}
            total_frames = math.ceil(plan.duration_seconds * fps - 1e-9)
            if frame_start >= total_frames:
                raise TimelineValidationError("Native frame start exceeds the playlist")
            band_states = [None] * len(band_schedules)
            for frame_index in range(frame_start, total_frames, frame_step):
                _check_cancel(cancel)
                state = resolve_project_frame(
                    project, frame_index / fps, plan=plan, frame_lookup=frame_lookup,
                )
                bass, music = canvas_reaction_at(
                    state["track"], state["track_elapsed_seconds"], fps,
                    reactive, envelopes,
                )
                for index, schedule in enumerate(band_schedules):
                    while band_samples[index].cfr_target_frame_count <= frame_index:
                        next_sample = next(schedule, None)
                        if next_sample is None:
                            break
                        band_samples[index] = next_sample
                    sample = band_samples[index]
                    if band_states[index] is not None and band_states[index][0] is sample:
                        continue
                    band_bass, band_music = canvas_reaction_at(
                        sample.track, sample.elapsed_seconds, fps, reactive, envelopes,
                    )
                    # A held CFR sample keeps the same evaluated state object.
                    band_states[index] = (sample, band_bass, band_music,
                                          instrumental_by_track[sample.track.id])
                static = capture_native_canvas_track_frame(
                    scene, state["track"], stack.bands,
                    elapsed_seconds=state["track_elapsed_seconds"],
                    output_scale=scale,
                    track_number=state["track_number"],
                    track_total=len(state["tracks"]),
                    track_start_seconds=state["window_start_seconds"],
                    timeline_seconds=state["timeline_seconds"],
                    playlist_duration_seconds=plan.duration_seconds,
                    playlist_tracks=state["tracks"],
                    animation_phase=state["animation_phase"],
                    animation_progress=state["animation_progress"],
                    animation_phase_duration=state["animation_phase_duration"],
                    compiled_plan=plan,
                    bass_level=bass,
                    music_levels=music,
                    track_tempos=track_tempos,
                    lyric_instrumental_spans_by_source=instrumental_by_track[state["track"].id],
                    raster_cache=raster_cache,
                    band_states=[band_states[owner] for owner in schedule_owners],
                )
                try:
                    audio_layers = iter(zip(overlays, dynamic_streams, strict=True))
                    layers = []
                    for source_id in stack.source_ids:
                        if source_id in video_sources:
                            layer = video_sources[source_id].layer_at(frame_index / fps)
                            source = sources_by_id[source_id]
                            opacity = resolved_video_opacity(
                                source, state["timeline_seconds"], state["track"].id,
                                state["track_elapsed_seconds"],
                            )
                            if opacity != layer.opacity:
                                layer = replace(layer, opacity=opacity)
                            layers.append((None, layer))
                        else:
                            overlay, stream = next(audio_layers)
                            layers.append((overlay, next(stream)))
                except StopIteration as exc:
                    raise TimelineValidationError(
                        f"Audio-reactive overlay ended at frame {frame_index}/{total_frames}"
                    ) from exc
                _check_cancel(cancel)
                frame_packet = interleave_dynamic_layers(
                    static, stack, layers, seconds=state["timeline_seconds"],
                    output_scale=scale, gpu_affine=True,
                    raster_cache=raster_cache,
                )
                yield frame_packet
            if project.to_dict() != before:
                raise TimelineValidationError("Native export unexpectedly modified project sources")
    except Exception:
        _check_cancel(cancel)
        raise
    finally:
        if raster_cache is not None:
            if raster_counters is not None:
                raster_counters["frame_layer_source_types"] = describe_native_frame_layers(
                    stack, raster_cache.band_source_items, project.sources,
                )
            # Final report only: do not reconstruct 40+ diagnostic fields or
            # nested per-layer paint dictionaries for *every* exported frame.
            # Record resident bytes before clear() drops cache allocations.
            if raster_counters is not None:
                if profile_paint:
                    raster_counters["qt_canvas_capture_stage_costs"] = {
                        stage: dict(cost)
                        for stage, cost in raster_cache.qt_canvas_capture_stage_costs.items()
                    }
                    raster_counters["qt_canvas_source_type_paint"] = {
                        category: dict(costs)
                        for category, costs in paint_costs.items()
                    }
                    raster_counters["qt_canvas_text_stage_costs"] = {
                        category: {stage: dict(cost)
                                   for stage, cost in stages.items()}
                        for category, stages in text_stage_costs.items()
                    }
                    raster_counters["qt_canvas_glyph_shadow_cache_costs"] = {
                        category: {stage: dict(cost)
                                   for stage, cost in stages.items()}
                        for category, stages in shadow_cache_costs.items()
                    }
                if raster_cache.profile_state_setup:
                    raster_counters["qt_canvas_state_preloop_seconds"] = (
                        raster_cache.qt_canvas_state_preloop_seconds
                    )
                    raster_counters["qt_canvas_source_type_state_setup"] = {
                        category: dict(cost)
                        for category, cost in raster_cache.qt_canvas_source_type_state_setup.items()
                    }
                    raster_counters["qt_canvas_state_detail_costs"] = {
                        category: {stage: dict(cost) for stage, cost in stages.items()}
                        for category, stages in raster_cache.qt_canvas_state_detail_costs.items()
                    }
                raster_counters.update(
                    rasterizations=raster_cache.rasterizations,
                    reuse_hits=raster_cache.hits,
                    sample_reuse_hits=raster_cache.sample_reuse_hits,
                    gpu_canvas_translation_frames=raster_cache.translation_frames,
                    gpu_canvas_translation_textures=len(raster_cache.translation_textures),
                    gpu_canvas_translation_texture_bytes=raster_cache.translation_texture_bytes,
                    gpu_album_cover_frames=raster_cache.cover_motion_frames,
                    gpu_album_cover_texture_captures=raster_cache.cover_texture_captures,
                    gpu_album_cover_texture_bytes=raster_cache.cover_texture_bytes,
                    gpu_ambient_background_frames=raster_cache.background_frames,
                    gpu_ambient_background_uploads=raster_cache.background_texture_uploads,
                    gpu_ambient_background_fallback_frames=raster_cache.background_fallback_frames,
                    gpu_text_frames=raster_cache.text.frames,
                    gpu_text_fallbacks=raster_cache.text.fallbacks,
                    gpu_text_tile_renders=raster_cache.text.tile_renders,
                    gpu_text_atlases_built=raster_cache.text.atlas_uploads,
                    gpu_text_tile_hits=raster_cache.text.tile_hits,
                    gpu_text_empty_tile_hits=raster_cache.text.empty_tile_hits,
                    gpu_text_empty_tile_renders=raster_cache.text.empty_tile_renders,
                    gpu_text_tile_evictions=raster_cache.text.tile_evictions,
                    gpu_text_atlas_hits=raster_cache.text.atlas_hits,
                    gpu_text_atlas_evictions=raster_cache.text.atlas_evictions,
                    gpu_text_peak_tile_bytes=raster_cache.text.peak_tile_bytes,
                    gpu_text_peak_atlas_bytes=raster_cache.text.peak_atlas_bytes,
                    gpu_paint_recorder_bands=len(raster_cache.recorder.bands),
                    gpu_paint_recorder_frames=raster_cache.recorder.frames,
                    gpu_paint_recorder_fallbacks=raster_cache.recorder.fallbacks,
                    gpu_paint_recorder_fallback_reasons=dict(raster_cache.recorder.fallback_reasons),
                    gpu_paint_recorder_primitives=raster_cache.recorder.primitives,
                    gpu_paint_recorder_merged_runs=raster_cache.recorder.merged_runs,
                    gpu_paint_recorder_tile_renders=raster_cache.recorder.cache.tile_renders,
                    gpu_paint_recorder_tile_hits=raster_cache.recorder.cache.tile_hits,
                    gpu_paint_recorder_atlas_rebuilds=raster_cache.recorder.atlas_rebuilds,
                    gpu_paint_recorder_atlas_inserts=raster_cache.recorder.atlas_inserts,
                    gpu_paint_recorder_atlas_slot_reuses=raster_cache.recorder.atlas_slot_reuses,
                    gpu_paint_recorder_atlas_patch_bytes=raster_cache.recorder.atlas_patch_bytes,
                    cpu_parallel_bgra_enabled=raster_cache.parallel_bgra_enabled,
                    cpu_parallel_bgra_submissions=raster_cache.parallel_bgra_submissions,
                    cpu_parallel_bgra_peak_workers=raster_cache.parallel_bgra_peak_workers,
                    cpu_parallel_bgra_work_seconds=raster_cache.parallel_bgra_work_seconds,
                    adaptive_bgra_enabled=raster_cache.adaptive_bgra_enabled,
                    parallel_bgra_inline_small=raster_cache.parallel_bgra_inline_small,
                    parallel_bgra_inline_busy=raster_cache.parallel_bgra_inline_busy,
                    qt_canvas_capture_seconds=raster_cache.qt_canvas_capture_seconds,
                    qt_canvas_state_setup_seconds=raster_cache.qt_canvas_state_setup_seconds,
                    qt_canvas_paint_stage_seconds=raster_cache.qt_canvas_paint_stage_seconds,
                    qt_canvas_state_restore_seconds=raster_cache.qt_canvas_state_restore_seconds,
                    qt_canvas_inline_bgra_seconds=raster_cache.qt_canvas_inline_bgra_seconds,
                qt_canvas_band_timing={
                    key: dict(costs)
                    for key, costs in raster_cache.qt_canvas_band_timing.items()
                },
                alpha_trim_enabled=raster_cache.trim_transparent_bands,
                alpha_trim_band_timing={
                    key: dict(costs)
                    for key, costs in raster_cache.alpha_trim_band_timing.items()
                },
                    retained_bytes=raster_cache.retained_bytes,
                    peak_retained_bytes=raster_cache.peak_retained_bytes,
                    advanced_lyric_cache_entries=len(raster_cache.frozen_lyric_settings_cache),
                    partial_band_enabled=raster_cache.partial_band_enabled,
                    partial_band_captures=raster_cache.partial_band_captures,
                    compact_band_enabled=raster_cache.compact_band_enabled,
                    compact_band_captures=raster_cache.compact_band_captures,
                    compact_canvas_bytes_saved=raster_cache.compact_canvas_bytes_saved,
                    scene_render_source_pixels=raster_cache.scene_render_source_pixels,
                    full_frame_source_pixels=raster_cache.full_frame_source_pixels,
                )
            raster_cache.clear()
            if raster_counters is not None:
                # After the converter pool joins, report final worker totals
                # instead of a snapshot with the final BGRA packet pending.
                raster_counters.update(
                    retained_bytes=0,
                    cpu_parallel_bgra_enabled=raster_cache.parallel_bgra_enabled,
                    cpu_parallel_bgra_submissions=raster_cache.parallel_bgra_submissions,
                    cpu_parallel_bgra_peak_workers=raster_cache.parallel_bgra_peak_workers,
                    cpu_parallel_bgra_work_seconds=raster_cache.parallel_bgra_work_seconds,
                    adaptive_bgra_enabled=raster_cache.adaptive_bgra_enabled,
                    parallel_bgra_inline_small=raster_cache.parallel_bgra_inline_small,
                    parallel_bgra_inline_busy=raster_cache.parallel_bgra_inline_busy,
                    qt_canvas_capture_seconds=raster_cache.qt_canvas_capture_seconds,
                    qt_canvas_state_setup_seconds=raster_cache.qt_canvas_state_setup_seconds,
                    qt_canvas_paint_stage_seconds=raster_cache.qt_canvas_paint_stage_seconds,
                    qt_canvas_state_restore_seconds=raster_cache.qt_canvas_state_restore_seconds,
                    qt_canvas_inline_bgra_seconds=raster_cache.qt_canvas_inline_bgra_seconds,
                    qt_canvas_band_timing={
                        key: dict(costs)
                        for key, costs in raster_cache.qt_canvas_band_timing.items()
                    },
                )
        scene.clear()


class GuiProjectFrameSource(QObject):
    """Create on GUI thread, prepare/consume/close from a single worker.

    No frame is produced until next() is called. At most one request/packet is
    in flight; consumers must not call next concurrently. close is nonblocking
    from a worker; keep this QObject alive until its closed signal is emitted.
    Never join a worker from the GUI while it is awaiting a packet.
    """

    requested = Signal()
    close_requested = Signal()
    closed = Signal()

    def __init__(self, project, *, fps, scale, cancel_event=None, request_timeout=90.0,
                 optimizations: NativeGpuOptimizations | None = None):
        app = QApplication.instance()
        if app is None or QThread.currentThread() != app.thread():
            raise RenderError("Create GuiProjectFrameSource on the GUI thread.")
        super().__init__()
        if not isinstance(fps, int) or isinstance(fps, bool) or not 1 <= fps <= 120:
            raise TimelineValidationError("Full native export FPS must be 1..120")
        if not math.isfinite(request_timeout) or request_timeout <= 0:
            raise ValueError("Frame request timeout must be positive and finite.")
        gpu_video = bool(optimizations and optimizations.gpu_video)
        validate_project_for_gpu_capture(project, scale=scale, source_policy="dynamic-audio", gpu_video=gpu_video)
        build_dynamic_stack(project, scale, gpu_video=gpu_video)
        self.project = deepcopy(project)
        self.fps, self.scale = fps, scale
        self.cancel_event = cancel_event or Event()
        self.request_timeout = request_timeout
        self.optimizations = optimizations
        self._ready = Event()
        self._closing = Event()
        self._lock = Lock()
        self._iterator = None
        self._audio = None
        self._ffmpeg = None
        self._analysis = None
        self._compiled_plan = None
        self.video_sources = None
        self._instrumental_by_track = None
        self._track_tempos = None
        self.raster_counters = {}
        self._result = None
        self._error = None
        self._closed = False
        self._child_scope = None
        self.requested.connect(self._produce, Qt.ConnectionType.QueuedConnection)
        self.close_requested.connect(self._close_gui, Qt.ConnectionType.QueuedConnection)

    def prepare(self, prepared_audio, ffmpeg, *, resolved_project=None, compiled_plan=None):
        """Set detached values before worker consumption begins."""
        if self._iterator is not None or self._closed:
            raise RenderError("Native frame source is already started or closed.")
        _check_cancel(self.cancel_event)
        try:
            validate_mix_plan(self.project, compiled_plan)
        except TimelineValidationError as error:
            raise RenderError(str(error)) from error
        if (resolved_project is None) != (compiled_plan is None):
            raise RenderError("Resolved native project and audio plan must be provided together.")
        if resolved_project is not None:
            self.project = deepcopy(resolved_project)
        self._compiled_plan = compiled_plan
        self._audio, self._ffmpeg = Path(prepared_audio), str(ffmpeg)
        self._child_scope = current_native_child_scope()
        try:
            tracks = [t for t in self.project.playlist if t.enabled and t.duration_seconds > 0]
            self._track_tempos = prepare_track_tempos(
                tracks, self.project.sources, self._ffmpeg, self.cancel_event,
            )
            self._instrumental_by_track = prepare_instrumental_spans(
                tracks,
                (s for s in self.project.sources if s.visible and s.source_type is SourceType.LYRICS),
                lambda: _check_cancel(self.cancel_event),
            )
            self._analysis = prepare_project_frame_audio(
                self.project, self._compiled_plan if self._compiled_plan is not None else
                compile_playlist(self.project.playlist, enabled_only=True),
                fps=self.fps, scale=self.scale, prepared_audio=self._audio, ffmpeg=self._ffmpeg,
                cancel_event=self.cancel_event,
            )
        except Exception:
            _check_cancel(self.cancel_event)
            raise

    def __iter__(self):
        return self

    def __next__(self):
        if QThread.currentThread() == self.thread():
            raise RenderError("Consume GuiProjectFrameSource from the render worker.")
        if not self._lock.acquire(blocking=False):
            raise RenderError("Concurrent native frame requests are unsupported.")
        try:
            _check_cancel(self.cancel_event)
            if self._closed:
                raise StopIteration
            self._result = self._error = None
            self._ready.clear()
            self.requested.emit()
            deadline = monotonic() + self.request_timeout
            while not self._ready.wait(0.05):
                _check_cancel(self.cancel_event)
                if monotonic() >= deadline:
                    self.close()
                    raise RenderError("Timed out waiting for the GUI to produce a native frame.")
            _check_cancel(self.cancel_event)
            if self._error is not None:
                raise self._error
            result, self._result = self._result, None
            if result is None:
                raise StopIteration
            return result
        finally:
            self._lock.release()

    @Slot()
    def _produce(self):
        try:
            _check_cancel(self.cancel_event)
            if self._closed or self._closing.is_set():
                self._close_gui()
                return
            if self._audio is None:
                raise RenderError("Prepare native frame source audio before consumption.")
            # Qt queued signals do not transport the render worker's ContextVar.
            with use_native_child_scope(self._child_scope):
                if self._iterator is None:
                    self._iterator = produce_complete_project_frames(
                        self.project, fps=self.fps, scale=self.scale,
                        prepared_audio=self._audio, ffmpeg=self._ffmpeg,
                        cancel_event=self.cancel_event,
                        analysis=self._analysis,
                        instrumental_by_track=self._instrumental_by_track,
                        track_tempos=self._track_tempos,
                        raster_counters=self.raster_counters,
                        optimizations=self.optimizations,
                        video_sources=self.video_sources,
                        **({"compiled_plan": self._compiled_plan} if self._compiled_plan is not None else {}),
                    )
                self._result = next(self._iterator)
        except StopIteration:
            self._close_gui()
        except Exception as error:
            self._error = error
            self._close_gui()
        finally:
            self._ready.set()

    def close(self):
        self._closing.set()
        if QThread.currentThread() == self.thread():
            self._close_gui()
        else:
            self.close_requested.emit()

    @Slot()
    def _close_gui(self):
        if self._closed:
            return
        self._closed = True
        try:
            if self._iterator is not None:
                with use_native_child_scope(self._child_scope):
                    self._iterator.close()
        finally:
            self._child_scope = None
            self._iterator = None
            self._result = None
            self._analysis = None
            self._instrumental_by_track = None
            self._track_tempos = None
            self._ready.set()
            self.closed.emit()
