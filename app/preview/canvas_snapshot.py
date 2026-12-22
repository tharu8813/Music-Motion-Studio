"""Rasterize the current Qt canvas artboard for the FFmpeg renderer."""

from __future__ import annotations

from app.utils.performance import timed
from app.preview.gpu_canvas_capture import capture_canvas_opengl

from collections import OrderedDict
from collections.abc import Callable, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from functools import wraps
from math import ceil, floor
import os
from pathlib import Path
from time import monotonic

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap, QTransform

from app.canvas.live_canvas import CanvasScene
from app.animation.lyrics import LyricCueAnimationPose, lyric_progress
from app.animation.keyframes import (
    evaluate as evaluate_keyframes, active_track_keyframe_seconds, resolve_keyframe_transform,
)
from app.animation.custom_motion import compose_source_edge_pose, has_custom_motion
from app.animation.canvas_keyframes import keyframe_source
from app.canvas.source_item import SourceItem
from app.canvas.renderers.lyrics_renderer import lyric_cue_extent, lyric_display_lines, lyric_wrapped_rows
from app.animation.curves import (
    AnimationPose, TrackTempo, animation_pose, ease_in_out_cubic, motion_padding,
    music_reactive_extent, music_reactive_pose, source_loop_pose,
)
from app.models.playlist import PlaylistTrack
from app.models.source import Source, SourceType
from app.preview.album_art import (
    AMBIENT_FLOW_HZ,
    adjust_personal_color,
    create_cached_ambient_background,
    extract_track_cover,
    extract_track_personal_color,
)
from app.preview.frame_state import (
    ExportCueIndex,
    MixJunction, album_disc_angle, album_disc_label, resolve_source_edge_animation, resolve_lyrics_cue_animations, resolve_lyrics_cue_state, resolve_lyrics_intro_state,
    resolve_lyrics_word_reveal, resolve_lyrics_overlapping_word_ranges, resolve_lyrics_timed_words,
    lyrics_display_groups, resolve_lyrics_prefetch_progress,
    resolve_now_playing_duration,
    resolve_now_playing_exit_state,
)
from app.preview.text_template import (
    RESOLVED_TEXT_TOKEN_NAMES,
    expand_track_template,
    resolve_cycled_text,
    text_template_tokens,
)
from app.services.lyrics_service import LyricsService
from app.services.lyrics_translation_service import display_cue
from app.services.karaoke_break import break_events, resolve_karaoke_beats, resolve_karaoke_bpm
from app.services.lyrics_intro_service import instrumental_spans
from app.utils.title_format import format_display_title

# Text template tokens whose resolved value changes during an export: every
# token the renderer substitutes except ``track_total``, which is constant for
# the whole playlist.  Unknown ``%tokens%`` are preserved verbatim, so they are
# constant too and do not appear here.
_VOLATILE_TEXT_TOKENS: frozenset[str] = RESOLVED_TEXT_TOKEN_NAMES - {
    "track_total",
}

# Editor preview never asks for more than the artboard resolution, but export
# renders the vector scene at the target output resolution so text and shapes
# stay crisp instead of being bicubic-upscaled by FFmpeg afterwards. Custom
# projects may be as small as 64 px while export can reach 4K, which needs a
# 60x raster scale; the cap leaves a small margin for the supported outputs.
_MAX_CAPTURE_SCALE = 64.0


# Track-driven album covers and ambient backgrounds are re-injected on every
# captured frame. Filtering them there would re-run the colour/blur pass in the
# playback loop, so the filtered result is memoised per (artwork, filter) key.
_FILTERED_TRACK_PIXMAP_CACHE: OrderedDict[tuple, QPixmap] = OrderedDict()
_FILTERED_TRACK_PIXMAP_BUDGET = 64 * 1024 * 1024


def _pixmap_bytes(pixmap: QPixmap) -> int:
    # Logical storage estimate; Qt/driver bookkeeping and external references
    # are not included. Round each pixel up for low-depth platform pixmaps.
    return pixmap.width() * pixmap.height() * ((pixmap.depth() + 7) // 8)


def _lyric_cue_line_count(cue: dict[str, object], graphics_item: SourceItem | None = None) -> int:
    """Count the physical display rows occupied by one lyric cue."""
    text = LyricsService.decode_line_breaks(cue.get("text", ""))
    lines = lyric_display_lines(text)
    if graphics_item is not None and graphics_item.source.subtitle_auto_wrap:
        positions = cue.get("display_line_positions", tuple(range(len(lines))))
        return max(1, sum(len(lyric_wrapped_rows(graphics_item, line, positions[index]))
                          for index, line in enumerate(lines)))
    return max(1, len(lines))


_KARAOKE_ANCHOR_CACHE: dict[tuple[object, ...], int] = {}


def _karaoke_anchor_index(
    lyrics, index: int, source, karaoke_bpm, karaoke_beats,
) -> int:
    if index <= 0:
        return 0
    key = (
        id(lyrics),
        len(lyrics),
        index,
        source.subtitle_break_gap,
        source.subtitle_break_hold,
        source.subtitle_break_preview,
        source.subtitle_break_count,
        karaoke_bpm,
        id(karaoke_beats) if karaoke_beats is not None else 0,
    )
    cached = _KARAOKE_ANCHOR_CACHE.get(key)
    if cached is not None:
        return cached
    anchor = 0
    for pos in range(index, 0, -1):
        if break_events(
            source,
            float(lyrics[pos - 1]["end"]),
            float(lyrics[pos]["start"]),
            bpm=karaoke_bpm,
            beats=karaoke_beats,
        ):
            anchor = pos
            break
    if len(_KARAOKE_ANCHOR_CACHE) >= 256:
        _KARAOKE_ANCHOR_CACHE.clear()
    _KARAOKE_ANCHOR_CACHE[key] = anchor
    return anchor


def _karaoke_rows(track, source, elapsed, state, *, track_tempo=None):
    """Keep each cue on its own alternating side, even after a seek."""
    index = state.latest_started_cue_index
    if index is None or index < 0:
        index = state.cue_index or 0
    if not track.lyrics:
        return ()
    lyric_time = elapsed + track.lyrics_timing_offset_seconds + source.subtitle_timing_offset
    clock = max(0., lyric_time + source.subtitle_karaoke_offset)
    rows = []
    upcoming = 0 if state.before_first else index + 1
    waiting = False
    hide_next = False
    timing_offset = track.lyrics_timing_offset_seconds + source.subtitle_timing_offset
    karaoke_bpm = resolve_karaoke_bpm(track=track, track_tempo=track_tempo)
    karaoke_beats = resolve_karaoke_beats(track=track, track_tempo=track_tempo, timing_offset=timing_offset)
    if upcoming < len(track.lyrics):
        start = float(track.lyrics[upcoming]["start"])
        end = float(track.lyrics[index]["end"]) if upcoming else None
        events = break_events(
            source, end, start,
            bpm=karaoke_bpm,
            beats=karaoke_beats,
        )
        hide_next = bool(events) and lyric_time < events[0][0]
        if events and events[0][0] <= lyric_time < start:
            label = next(value for time, value in reversed(events) if time <= lyric_time)
            if label is None:
                return None  # Intentional blank, distinct from the editor fallback.
            index = upcoming
            waiting = True
            if label:
                rows.append((2, label, 0, "count", 0, None))
    anchor_index = _karaoke_anchor_index(
        track.lyrics, index, source, karaoke_bpm, karaoke_beats,
    )
    limit = len(rows) + 2
    partner = index + 1
    if partner >= len(track.lyrics):
        partner = -1 if waiting or state.before_first else index - 1
    for position in (index, -1 if hide_next else partner):
        if position < 0:
            break
        cue = track.lyrics[position]
        shown = display_cue(cue) if source.subtitle_translation_enabled else cue
        lines = lyric_display_lines(LyricsService.decode_line_breaks(shown["text"]).strip())
        styles = shown.get("display_line_positions", range(len(lines)))
        timed, ranges = (), ()
        if cue.get("format") == "ttml" and cue.get("words") and not waiting:
            selected = tuple(source.subtitle_karaoke_lines)
            timed = LyricsService.word_reveal(cue, clock, line_positions=selected)
            if LyricsService.has_overlapping_words(cue):
                ranges = LyricsService.word_highlight_ranges(cue, clock, line_positions=selected)
        start, end = float(cue["start"]), float(cue["end"])
        fraction = min(1., max(0., (clock - start) / max(.001, end - start)))
        for inner, line in enumerate(lines):
            side = inner if position == index and len(lines) > 1 else (position - anchor_index) % 2
            if waiting:
                reveal = 0
            elif inner < len(timed):
                reveal = timed[inner]
            elif source.uses_karaoke_palette or source.subtitle_karaoke_enabled:
                if position < index:
                    reveal = len(line)
                elif position > index or state.before_first:
                    reveal = 0
                else:
                    reveal = fraction * len(line)
            else:
                reveal = len(line)
            role = "previous" if position < index else "next" if position > index or state.before_first or waiting else "current"
            highlights = ranges[inner] if inner < len(ranges) else None
            rows.append((side, line, styles[inner], role, reveal, highlights))
            if len(rows) == limit:
                return tuple(rows)
    return tuple(rows)


def _effective_lyric_context(
    graphics_item: SourceItem,
    cues: Sequence[dict[str, object]],
    cue_index: int,
) -> tuple[int, int]:
    """Fill each side of the anchor using the actual compact cue heights."""
    source = graphics_item.source
    previous_setting = int(source.subtitle_context_lines)
    next_setting = int(source.subtitle_next_lines)
    if source.subtitle_flow_direction in {"left", "right"}:
        return max(0, previous_setting) if previous_setting >= 0 else 1, max(0, next_setting) if next_setting >= 0 else 1
    if previous_setting >= 0 and next_setting >= 0:
        return previous_setting, next_setting

    height = graphics_item._lyric_line_height()
    extent = lyric_cue_extent(graphics_item, cues[cue_index])
    half = min(source.height / 2, extent * height / 2)
    anchor = max(half, min(source.height - half, source.height * source.subtitle_anchor))
    budgets = (anchor, source.height - anchor)
    if source.subtitle_flow_direction == "down":
        budgets = budgets[::-1]
    counts = []
    for setting, direction, budget in zip((previous_setting, next_setting), (-1, 1), budgets):
        if setting >= 0:
            counts.append(min(setting, cue_index if direction < 0 else len(cues) - cue_index - 1))
            continue
        # Include partial cues and one row of effect overscan. A long phrase
        # must never prevent a visible fragment from being prepared.
        used = extent * height / 2
        count = 0
        candidate = cue_index + direction
        while 0 <= candidate < len(cues) and used < budget + height:
            used += lyric_cue_extent(graphics_item, cues[candidate]) * height
            count += 1
            candidate += direction
        counts.append(count)
    return counts[0], counts[1]


def _filtered_track_pixmap(
    graphics_item: SourceItem,
    base: QPixmap | Callable[[], QPixmap],
    key: tuple,
    *,
    include_blur: bool = True,
    prefiltered: bool = False,
) -> QPixmap:
    """Apply the source's brightness/contrast/blur to a track pixmap, memoised.

    ``base`` may be a callable so an expensive source pixmap (a re-scaled
    ambient background, a decoded cover) is only built on a cache miss;
    ``prefiltered``: it already carries the filters, only memoise it.
    """
    cached = _FILTERED_TRACK_PIXMAP_CACHE.get(key)
    if cached is not None:
        _FILTERED_TRACK_PIXMAP_CACHE.move_to_end(key)
        return cached
    source_pixmap = base() if callable(base) else base
    result = source_pixmap if prefiltered else graphics_item._apply_image_filters(
        source_pixmap, include_blur=include_blur,
    )
    size = _pixmap_bytes(result)
    if size <= _FILTERED_TRACK_PIXMAP_BUDGET:
        retained = sum(_pixmap_bytes(pixmap) for pixmap in _FILTERED_TRACK_PIXMAP_CACHE.values())
        while _FILTERED_TRACK_PIXMAP_CACHE and (
            len(_FILTERED_TRACK_PIXMAP_CACHE) >= 96
            or retained + size > _FILTERED_TRACK_PIXMAP_BUDGET
        ):
            _, removed = _FILTERED_TRACK_PIXMAP_CACHE.popitem(last=False)
            retained -= _pixmap_bytes(removed)
        _FILTERED_TRACK_PIXMAP_CACHE[key] = result
    return result


def _crossfade_pixmaps(
    previous: QPixmap, current: QPixmap, progress: float,
) -> QPixmap:
    """Return ``previous`` dissolving into ``current`` at ``progress`` in [0, 1]."""
    if previous.isNull() or current.isNull() or progress >= 1.0:
        return current
    if previous.size() != current.size():
        previous = previous.scaled(
            current.size(), Qt.AspectRatioMode.IgnoreAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
    merged = QPixmap(current.size())
    merged.fill(Qt.GlobalColor.transparent)
    painter = QPainter(merged)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    painter.drawPixmap(0, 0, previous)
    painter.setOpacity(max(0.0, min(1.0, progress)))
    painter.drawPixmap(0, 0, current)
    painter.end()
    return merged


@contextmanager
def _use_resolved_lyric_source(item: SourceItem, resolved: Source):
    """Temporarily apply a worker-owned settings copy to a Canvas item.

    The source is restored even if capture raises or gets cancelled. Callers
    may reuse this source *only* when working with an immutable export copy
    of the project, never for live editing with mutable inspector settings.
    """
    original = item.source
    item.source = resolved
    try:
        yield resolved
    finally:
        item.source = original


def _with_lyric_settings(capture):
    @wraps(capture)
    def resolved(scene, *args, **kwargs):
        # The optional cache is used only by a spawned Canvas worker, which
        # owns an immutable deserialized copy of the export project's sources.
        # Never reuse settings while painting the interactive editor scene.
        frozen_lyric_cache = kwargs.pop("_frozen_lyric_settings_cache", None)
        # Cover state evaluation as well as painting: even a failed evaluation
        # must return each item to its original editable basic model.
        with ExitStack() as settings:
            items = kwargs.get("band_source_items")
            for item in scene.items() if items is None else items:
                if isinstance(item, SourceItem) and item.source.subtitle_advanced_categories:
                    if frozen_lyric_cache is None:
                        settings.enter_context(item.lyric_settings())
                        continue
                    original = item.source
                    identity = id(original)
                    entry = frozen_lyric_cache.get(identity)
                    if entry is None or entry[0] is not original:
                        resolved_source = original.resolved_lyrics()
                        frozen_lyric_cache[identity] = (original, resolved_source)
                    else:
                        resolved_source = entry[1]
                    settings.enter_context(_use_resolved_lyric_source(item, resolved_source))
            return capture(scene, *args, **kwargs)
    return resolved


class CanvasSnapshot:
    """Captures only the export artboard, without editor handles or workspace chrome."""

    @staticmethod
    def _keyframes_change_capture_bounds(source: Source) -> bool:
        """Opacity-only keys cannot move or enlarge a source's visible pixels.

        KeyframeAnimation can retain curves in scopes other than the selected
        mode. Inspect every scope conservatively: if any active non-opacity
        curve is stored, the full-frame fallback remains in force. This avoids
        accidentally cropping width, blur or shadow animation in a future
        project or after switching a keyframe mode.
        """
        animation = source.keyframes
        if not animation.animated:
            return False
        # The existing full-frame path remains available for diagnosis and
        # pixel parity A/B comparisons without reverting or editing projects.
        if os.environ.get("PLAYLIST_CANVAS_DISABLE_OPACITY_KEYFRAME_ROI", "").strip().lower() in {
            "1", "true", "yes",
        }:
            return True
        curves_by_scope = (
            animation.global_curves,
            *animation.single_track_curves.values(),
            *animation.per_track_curves.values(),
        )
        return any(
            name != "opacity" and bool(points)
            for curves in curves_by_scope
            for name, points in curves.items()
        )

    @staticmethod
    @timed("canvas.qt_scene_paint_seconds")
    def _paint_scene(scene: CanvasScene, painter: QPainter, target: QRectF, source: QRectF) -> None:
        scene.render(painter, target, source, Qt.AspectRatioMode.IgnoreAspectRatio)

    @staticmethod
    @timed("canvas.scene_render_seconds")
    def capture(scene: CanvasScene, output_scale: float = 1.0,
                z_min: float | None = None, z_max: float | None = None,
                transparent: bool = False, image_buffer: QImage | None = None,
                capture_rect: QRectF | None = None, background_image: QImage | None = None,
                capture_stage_metrics: dict[str, float] | None = None, *,
                output_size: QSize | None = None) -> QImage:
        """Render all or one Z-index band of the artboard at project resolution.

        Transparent Z bands are the basis for interleaving static Canvas content
        with audio-reactive video layers during export.
        ``background_image`` seeds a full-size preview capture with its cached
        base. Transparent scene painting leaves that base underneath the items.
        ``output_size`` sets the raster dimensions directly for thumbnails.
        """
        capture_started = monotonic() if capture_stage_metrics is not None else None
        artboard = scene.artboard_rect
        requested_rect = capture_rect if capture_rect is not None else artboard
        source_rect = requested_rect.intersected(artboard)
        if source_rect.isEmpty():
            source_rect = QRectF(artboard.left(), artboard.top(), 1.0, 1.0)
        if output_size is None:
            scale = max(0.25, min(_MAX_CAPTURE_SCALE, output_scale))
            width = max(1, round(source_rect.width() * scale))
            height = max(1, round(source_rect.height() * scale))
        else:
            width = max(1, output_size.width())
            height = max(1, output_size.height())
        image_format = (
            QImage.Format.Format_ARGB32_Premultiplied
            if transparent else QImage.Format.Format_RGB32
        )
        # Do not allocate/fill a system-memory 4K QImage on each GPU frame.
        # The CPU raster is allocated only if the experimental OpenGL renderer
        # has not been selected or must fall back after a context failure.
        reusable_image = (
            image_buffer
            if (image_buffer is not None
                and image_buffer.size().width() == width
                and image_buffer.size().height() == height
                and image_buffer.format() == image_format)
            else None
        )
        selected_items = scene.selectedItems()
        grid_visible = scene.show_grid
        guide_x, guide_y = scene.guide_x, scene.guide_y
        background_suppressed = scene.suppress_render_background
        hidden_items: list[SourceItem] = []
        signals_were_blocked = scene.blockSignals(True)
        try:
            scene.clearSelection()
            scene.show_grid = False
            scene.guide_x = None
            scene.guide_y = None
            scene.suppress_render_background = transparent
            if z_min is not None or z_max is not None:
                for item in scene.items():
                    if not isinstance(item, SourceItem) or not item.isVisible():
                        continue
                    z_value = item.source.z_index
                    if ((z_min is not None and z_value < z_min)
                            or (z_max is not None and z_value > z_max)):
                        hidden_items.append(item)
                        item.setVisible(False)
            target = QRectF(0, 0, width, height)
            accelerated = (capture_canvas_opengl(scene, target, source_rect, transparent)
                           if background_image is None else None)
            if accelerated is not None:
                image = accelerated
            else:
                image_started = monotonic() if capture_stage_metrics is not None else None
                if background_image is not None:
                    image = background_image.copy()
                else:
                    image = reusable_image if reusable_image is not None else QImage(width, height, image_format)
                    image.fill(Qt.GlobalColor.transparent if transparent else Qt.GlobalColor.black)
                if capture_stage_metrics is not None:
                    capture_stage_metrics["image_prepare_seconds"] = monotonic() - image_started
                painter = QPainter(image)
                try:
                    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                    scene_started = monotonic() if capture_stage_metrics is not None else None
                    try:
                        CanvasSnapshot._paint_scene(scene, painter, target, source_rect)
                    finally:
                        if capture_stage_metrics is not None:
                            capture_stage_metrics["scene_render_seconds"] = monotonic() - scene_started
                finally:
                    painter.end()
        finally:
            for item in hidden_items:
                item.setVisible(True)
            for item in selected_items:
                item.setSelected(True)
            scene.show_grid = grid_visible
            scene.guide_x = guide_x
            scene.guide_y = guide_y
            scene.suppress_render_background = background_suppressed
            scene.blockSignals(signals_were_blocked)
        if capture_stage_metrics is not None:
            capture_stage_metrics["capture_total_seconds"] = monotonic() - capture_started
        return image

    @staticmethod
    def _paint_can_extend_beyond_crop(source: Source) -> bool:
        # The text painter can stroke/blur glyphs beyond the layout rect. Lyric
        # motion also moves individual rows without changing the item's bounds.
        return source.source_type is SourceType.LYRICS or (
            source.source_type in {SourceType.TEXT, SourceType.TIME, SourceType.TRACK_LIST}
            and (source.text_stroke_width > 0 or (source.shadow.enabled and source.text_shadow_glyph))
        )

    @staticmethod
    def _dynamic_band_capture_rect(
        scene: CanvasScene,
        z_min: float | None,
        z_max: float | None,
        *,
        transformed_preview: bool = False,
        source_items: Sequence[SourceItem] | None = None,
    ) -> QRectF | None:
        """Return pixel-aligned bounds for the currently visible band items."""
        artboard = scene.artboard_rect
        bounds = QRectF()
        found = False
        for item in source_items if source_items is not None else scene.items():
            if not isinstance(item, SourceItem) or not item.isVisible():
                continue
            source = item.source
            if (
                not source.visible
                or (z_min is not None and source.z_index < z_min)
                or (z_max is not None and source.z_index > z_max)
            ):
                continue
            if CanvasSnapshot._paint_can_extend_beyond_crop(source):
                return None
            if not transformed_preview and (
                CanvasSnapshot._keyframes_change_capture_bounds(source)
                or has_custom_motion(source)
            ):
                # Opacity-only keyframes do not move the content, but other
                # animated properties may expand it beyond its base bounds.
                return None
            item_bounds = item.mapRectToScene(item.content_rect())
            if transformed_preview and source.source_type is SourceType.SHAPE:
                item_bounds = item_bounds.united(item.mapRectToScene(item.boundingRect()))
            # SourceItem paints a few effects beyond its nominal content.  The
            # item transform already includes current animation movement,
            # scale, and rotation; this scene-space padding covers antialiasing,
            # outlines, shadows, and lyric reveal blur without clipping them.
            shadow_padding = 0.0
            if source.shadow.enabled:
                shadow_padding = (
                    abs(source.shadow.offset_x)
                    + abs(source.shadow.offset_y)
                    + source.shadow.blur_radius * 0.25
                )
            visual_padding = max(
                3.0,
                source.outline_width + 2.0,
                shadow_padding + 2.0,
                source.subtitle_previous_blur * 2.0 + 2.0
                if source.source_type is SourceType.LYRICS else 0.0,
            ) * max(1.0, abs(item.scale()))
            item_bounds = item_bounds.adjusted(
                -visual_padding,
                -visual_padding,
                visual_padding,
                visual_padding,
            )
            bounds = item_bounds if not found else bounds.united(item_bounds)
            found = True
        if not found:
            return QRectF(artboard.left(), artboard.top(), 1.0, 1.0)
        bounds = bounds.intersected(artboard)
        if bounds.isEmpty():
            return QRectF(artboard.left(), artboard.top(), 1.0, 1.0)
        left = max(artboard.left(), floor(bounds.left()))
        top = max(artboard.top(), floor(bounds.top()))
        right = min(artboard.right(), ceil(bounds.right()))
        bottom = min(artboard.bottom(), ceil(bounds.bottom()))
        return QRectF(
            left,
            top,
            max(1.0, right - left),
            max(1.0, bottom - top),
        )

    @staticmethod
    def band_capture_envelope(
        scene: CanvasScene,
        z_min: float | None,
        z_max: float | None,
        *,
        maximum_area_ratio: float = 0.9,
        source_items: Sequence[SourceItem] | None = None,
    ) -> QRectF | None:
        """Return one safe fixed crop for a complete transparent Z stream."""
        artboard = scene.artboard_rect
        bounds = QRectF()
        found = False
        slide_styles = {
            "slide_left", "slide_right", "slide_up", "slide_down",
        }
        for item in source_items if source_items is not None else scene.items():
            if not isinstance(item, SourceItem) or not item.isVisible():
                continue
            source = item.source
            if (
                not source.visible
                or (z_min is not None and source.z_index < z_min)
                or (z_max is not None and source.z_index > z_max)
            ):
                continue
            if (CanvasSnapshot._keyframes_change_capture_bounds(source)
                    or has_custom_motion(source)
                    or CanvasSnapshot._paint_can_extend_beyond_crop(source)):
                # An opacity fade needs no larger fixed export rectangle.
                # Position/size/rotation/blur/shadow keyframes still fall back.
                return None
            item_bounds = item.mapRectToScene(item.content_rect())
            scale = max(1.0, abs(item.scale()))
            shadow_padding = 0.0
            if source.shadow.enabled:
                shadow_padding = (
                    abs(source.shadow.offset_x)
                    + abs(source.shadow.offset_y)
                    + source.shadow.blur_radius * 0.25
                )
            padding = max(
                3.0,
                source.outline_width + 2.0,
                shadow_padding + 2.0,
                source.subtitle_previous_blur * 2.0 + 2.0
                if source.source_type is SourceType.LYRICS else 0.0,
            ) * scale
            padding += motion_padding(
                {source.animation_in, source.animation_out},
                source.loop_motion, source.loop_motion_amount,
                source.width, source.height,
            ) * scale
            if source.source_type is not SourceType.LYRICS and source.uses_music_reaction:
                padding += (
                    max(source.width, source.height, music_reactive_extent(source))
                    * source.music_reactive_strength * scale
                )
            if source.source_type is SourceType.NOW_PLAYING:
                if source.now_playing_exit_animation in slide_styles:
                    padding += 24.0 * scale
                elif source.now_playing_exit_animation == "zoom":
                    padding += max(source.width, source.height) * 0.04 * scale
            item_bounds = item_bounds.adjusted(
                -padding, -padding, padding, padding,
            )
            bounds = item_bounds if not found else bounds.united(item_bounds)
            found = True
        if not found:
            return None
        bounds = bounds.intersected(artboard)
        if bounds.isEmpty():
            return None
        left = max(artboard.left(), floor(bounds.left()))
        top = max(artboard.top(), floor(bounds.top()))
        right = min(artboard.right(), ceil(bounds.right()))
        bottom = min(artboard.bottom(), ceil(bounds.bottom()))
        envelope = QRectF(
            left,
            top,
            max(1.0, right - left),
            max(1.0, bottom - top),
        )
        artboard_area = max(1.0, artboard.width() * artboard.height())
        if envelope.width() * envelope.height() >= (
            artboard_area * max(0.1, min(1.0, maximum_area_ratio))
        ):
            return None
        return envelope

    @staticmethod
    def align_preview_crop(
        rect: QRectF, artboard: QRectF, scale: float, *, tile: int = 1,
    ) -> QRectF:
        """Use the same raster grid as a full artboard capture."""
        sx = max(1, round(artboard.width() * scale)) / artboard.width()
        sy = max(1, round(artboard.height() * scale)) / artboard.height()
        left = floor((rect.left() - artboard.left()) * sx / tile) * tile / sx
        right = ceil((rect.right() - artboard.left()) * sx / tile) * tile / sx
        top = floor((rect.top() - artboard.top()) * sy / tile) * tile / sy
        bottom = ceil((rect.bottom() - artboard.top()) * sy / tile) * tile / sy
        return QRectF(
            artboard.left() + left, artboard.top() + top, right - left, bottom - top,
        ).intersected(artboard)

    @staticmethod
    def _expand_partial_capture(
        partial_image: QImage,
        capture_rect: QRectF,
        artboard: QRectF,
        output_scale: float,
    ) -> QImage:
        """Place a cropped transparent render into a full-size export frame."""
        scale = max(0.25, min(_MAX_CAPTURE_SCALE, output_scale))
        image = QImage(
            max(1, round(artboard.width() * scale)),
            max(1, round(artboard.height() * scale)),
            QImage.Format.Format_ARGB32_Premultiplied,
        )
        image.fill(Qt.GlobalColor.transparent)
        target_x = round((capture_rect.left() - artboard.left()) * scale)
        target_y = round((capture_rect.top() - artboard.top()) * scale)
        painter = QPainter(image)
        painter.drawImage(target_x, target_y, partial_image)
        painter.end()
        return image

    @staticmethod
    def z_bands(
        scene: CanvasScene, dynamic_source_ids: set[str], *,
        external_z: tuple[float, ...] = (),
    ) -> list[tuple[float | None, float | None]]:
        """Return static Z-index intervals separated by reactive source layers."""
        dynamic_z = sorted(set(external_z) | {item.source.z_index for item in scene.items()
                            if isinstance(item, SourceItem) and item.isVisible()
                            and item.source.visible and item.source.id in dynamic_source_ids})
        if not dynamic_z:
            return [(None, None)]
        bands: list[tuple[float | None, float | None]] = []
        lower: float | None = None
        for z_value in dynamic_z:
            bands.append((lower, z_value - 1e-6))
            # Put a static source sharing the same legacy Z value into the
            # foreground band. The former +epsilon lower bound excluded it
            # from every band, so it vanished only in the exported video.
            lower = z_value
        bands.append((lower, None))
        static_z = [
            item.source.z_index for item in scene.items()
            if isinstance(item, SourceItem) and item.isVisible() and item.source.visible
            and item.source.id not in dynamic_source_ids
        ]

        def contains_static(band: tuple[float | None, float | None]) -> bool:
            minimum, maximum = band
            return any(
                (minimum is None or z_value >= minimum)
                and (maximum is None or z_value <= maximum)
                for z_value in static_z
            )

        # The first band is always the opaque base video.  Later transparent
        # bands are useful only when they contain an actual static source.
        return [bands[0], *(band for band in bands[1:] if contains_static(band))]

    @staticmethod
    def source_is_capture_invariant(
        source: Source, playlist_duration_seconds: float,
    ) -> bool:
        """Return whether a source is identical for every export sample.

        This deliberately accepts only a small allow-list.  A false negative
        merely keeps the established sequential capture path, while a false
        positive could freeze a time-dependent element in the final video.
        """
        if (source.animation_in != "none" or source.animation_out != "none"
                or source.loop_motion != "none" or source.uses_bass_reaction or source.keyframes.animated):
            return False
        if source.uses_personal_color:
            return False
        if source.timeline_start > 0.0:
            return False
        if (
            source.timeline_duration > 0.0
            and source.timeline_start + source.timeline_duration
            < playlist_duration_seconds
        ):
            return False
        if source.source_type is SourceType.TEXT:
            if source.text_cycle_enabled:
                return False
            # Identical for the whole playlist only when every substituted token
            # is playlist-constant.  ``track_total`` and unknown tokens qualify;
            # title/artist/album/track/filename follow the current track and the
            # time tokens follow the clock.
            return text_template_tokens(source.text).isdisjoint(_VOLATILE_TEXT_TOKENS)
        if source.source_type is SourceType.ALBUM_COVER:
            return bool(source.content_path) and not source.spins_disc
        if source.source_type is SourceType.BACKGROUND:
            return source.background_mode != "album_art"
        return source.source_type in {
            SourceType.IMAGE,
            SourceType.SHAPE,
            SourceType.LOGO,
            SourceType.WATERMARK,
        }

    @staticmethod
    def source_is_preview_track_static(source: Source) -> bool:
        """A source whose pixels remain stable within one preview track.

        Track-specific covers and personal colours are safe because each
        track receives a separate cache. Timelines, custom motion, lyrics,
        reactive sources and time-dependent text are never cached.
        """
        if (
            source.animation_in != "none"
            or source.animation_out != "none"
            or source.loop_motion != "none"
            or source.keyframes.animated
            or source.uses_bass_reaction
            or source.timeline_start > 0.0
            or source.timeline_duration > 0.0
            or source.spins_disc
        ):
            return False
        if source.source_type is SourceType.TEXT:
            return not source.text_cycle_enabled and "%" not in source.text
        if source.source_type is SourceType.BACKGROUND:
            return not (
                source.background_ambient
                or source.background_bass_reactive
                or source.background_track_transition
            )
        return source.source_type in {
            SourceType.ALBUM_COVER,
            SourceType.IMAGE, SourceType.SHAPE,
            SourceType.LOGO, SourceType.WATERMARK,
        }

    @staticmethod
    def split_mixed_capture_bands(
        scene: CanvasScene,
        dynamic_source_ids: set[str],
        z_bands: list[tuple[float | None, float | None]],
        playlist_duration_seconds: float,
        *,
        max_streams: int = 12,
        preview_track: bool = False,
    ) -> list[tuple[float | None, float | None]]:
        """Split broad Z bands into consecutive invariant/dynamic sublayers.

        Sources sharing one Z value remain together so their QGraphicsScene
        stacking order cannot change.  A global cap prevents an alternating
        project from creating an unbounded number of lossless video streams.
        """
        visible_sources = [
            item.source for item in scene.items()
            if isinstance(item, SourceItem)
            and item.isVisible()
            and item.source.visible
            and item.source.id not in dynamic_source_ids
        ]
        split_by_original: list[list[dict[str, object]]] = []
        for original_min, original_max in z_bands:
            band_sources = [
                source for source in visible_sources
                if (original_min is None or source.z_index >= original_min)
                and (original_max is None or source.z_index <= original_max)
            ]
            grouped: dict[float, list[Source]] = {}
            for source in band_sources:
                grouped.setdefault(float(source.z_index), []).append(source)
            if not grouped:
                split_by_original.append([{
                    "minimum": original_min,
                    "maximum": original_max,
                    "invariant": True,
                    "source_count": 0,
                }])
                continue
            z_values = sorted(grouped)
            group_states = [
                all(
                    (CanvasSnapshot.source_is_preview_track_static(source)
                     if preview_track else
                     CanvasSnapshot.source_is_capture_invariant(
                         source, playlist_duration_seconds,
                     ))
                    for source in grouped[z_value]
                )
                for z_value in z_values
            ]
            runs: list[dict[str, object]] = []
            run_start = 0
            for group_index in range(1, len(z_values) + 1):
                at_end = group_index == len(z_values)
                if not at_end and group_states[group_index] == group_states[run_start]:
                    continue
                runs.append({
                    "minimum": (
                        original_min if run_start == 0 else z_values[run_start]
                    ),
                    "maximum": (
                        original_max if at_end else z_values[group_index - 1]
                    ),
                    "invariant": group_states[run_start],
                    "source_count": sum(
                        len(grouped[z_value])
                        for z_value in z_values[run_start:group_index]
                    ),
                })
                run_start = group_index
            split_by_original.append(runs)

        stream_limit = max(len(z_bands), max(1, int(max_streams)))

        def coalesce_equal_states(runs: list[dict[str, object]]) -> None:
            index = 0
            while index + 1 < len(runs):
                left, right = runs[index], runs[index + 1]
                if bool(left["invariant"]) != bool(right["invariant"]):
                    index += 1
                    continue
                left["maximum"] = right["maximum"]
                left["source_count"] = (
                    int(left["source_count"]) + int(right["source_count"])
                )
                runs.pop(index + 1)

        while sum(len(runs) for runs in split_by_original) > stream_limit:
            candidates: list[tuple[int, int, int, int, int]] = []
            for band_index, runs in enumerate(split_by_original):
                for run_index, (left, right) in enumerate(zip(runs, runs[1:])):
                    lost_invariant_sources = (
                        int(left["source_count"]) if bool(left["invariant"]) else 0
                    ) + (
                        int(right["source_count"]) if bool(right["invariant"]) else 0
                    )
                    candidates.append((
                        lost_invariant_sources,
                        int(left["source_count"]) + int(right["source_count"]),
                        band_index,
                        run_index,
                        len(runs),
                    ))
            if not candidates:
                break
            _lost, _size, band_index, run_index, _run_count = min(candidates)
            runs = split_by_original[band_index]
            left, right = runs[run_index], runs[run_index + 1]
            runs[run_index:run_index + 2] = [{
                "minimum": left["minimum"],
                "maximum": right["maximum"],
                "invariant": bool(left["invariant"]) and bool(right["invariant"]),
                "source_count": (
                    int(left["source_count"]) + int(right["source_count"])
                ),
            }]
            coalesce_equal_states(runs)

        return [
            (run["minimum"], run["maximum"])
            for runs in split_by_original
            for run in runs
        ]

    @staticmethod
    def invariant_stream_keys(
        scene: CanvasScene,
        dynamic_source_ids: set[str],
        z_bands: list[tuple[float | None, float | None]],
        playlist_duration_seconds: float,
        *, preview_track: bool = False,
    ) -> set[str]:
        """Find complete Z bands that are safe to capture only once.

        The scene itself always remains on the GUI thread.  Only bands whose
        every visible Canvas source is immutable are admitted to this cache;
        dynamic FFmpeg overlays are excluded because they are hidden during
        Canvas capture and composed later.
        """
        visible_sources = [
            item.source for item in scene.items()
            if isinstance(item, SourceItem)
            and item.isVisible()
            and item.source.visible
            and item.source.id not in dynamic_source_ids
        ]
        invariant: set[str] = set()
        for index, (z_min, z_max) in enumerate(z_bands):
            sources = [
                source for source in visible_sources
                if (z_min is None or source.z_index >= z_min)
                and (z_max is None or source.z_index <= z_max)
            ]
            if all(
                (CanvasSnapshot.source_is_preview_track_static(source)
                 if preview_track else
                 CanvasSnapshot.source_is_capture_invariant(
                     source, playlist_duration_seconds,
                 ))
                for source in sources
            ):
                invariant.add("base" if index == 0 else f"layer:{index - 1}")
        return invariant

    @staticmethod
    @timed("canvas.capture_seconds")
    @_with_lyric_settings
    def capture_track(scene: CanvasScene, track: PlaylistTrack, track_number: int,
                      track_total: int, start_seconds: float, animation_phase: str | None = None,
                      animation_progress: float = 1.0, elapsed_seconds: float = 0.0,
                      hide_visualizers: set[str] | None = None,
                      playlist_duration_seconds: float | None = None,
                      playlist_tracks: list[PlaylistTrack] | None = None,
                      output_scale: float = 1.0, z_min: float | None = None,
                      z_max: float | None = None, transparent: bool = False,
                      hide_source_ids: set[str] | None = None,
                      image_buffer: QImage | None = None,
                      capture_rect: QRectF | None = None,
                      timeline_seconds: float | None = None,
                      compiled_plan=None,
                      keyframe_active: bool = True,
                      animation_phase_duration: float | None = None,
                      partial_render: bool = False,
                      partial_render_pixel_aligned: bool = False,
                      partial_render_keep_cropped: bool = False,
                      render_metrics: dict[str, object] | None = None,
                      profile_source_state: bool = False,
                      profile_capture_paint: bool = False,
                      band_source_items: Sequence[SourceItem] | None = None,
                      background_image: QImage | None = None,
                      junction: MixJunction | None = None,
                      bass_level: float = 0.0,
                      music_levels: dict[str, float] | None = None,
                      track_tempo: TrackTempo | None = None,
                      motion_pose_overrides: dict[str, AnimationPose] | None = None,
                      compact_preview_band: bool = False,
                      lyric_instrumental_spans: tuple | None = None,
                      lyric_instrumental_spans_by_source: dict[str, tuple] | None = None,
                      personal_color_cache: dict[tuple[str, str], QColor] | None = None,
                      export_cue_index: ExportCueIndex | None = None,
                      render_prepared_band=None) -> QImage:
        """Capture one track state with metadata, cover art, and an optional Z band.

        ``junction``: the frame sits at a crossfade/AutoMix handover of the
        Canvas (see render_plan.visual_segments): sources play their mix
        entrance/exit, and on-screen clocks that start with a track (Now
        Playing, the album-art background cross-fade) start at the handover.
        """
        phase_started = monotonic() if render_metrics is not None else None
        screen_elapsed = (
            junction.visual_elapsed
            if junction is not None and junction.visual_elapsed is not None
            else elapsed_seconds
        )
        original_cards = []
        original_text: list[tuple[SourceItem, str]] = []
        original_text_cycles: list[tuple[SourceItem, tuple[str, str, float, str] | None]] = []
        original_keyframe_opacity = []
        original_editor_poses = []
        original_editor_sources = []
        keyframe_context = ExitStack()
        original_music_levels: list[tuple[SourceItem, float, int | None]] = []
        original_transforms: list[
            tuple[SourceItem, object, float, float, float, QTransform]
        ] = []
        original_progress: list[tuple[SourceItem, float]] = []
        original_covers: list[tuple[SourceItem, QPixmap]] = []
        original_discs: list[tuple[SourceItem, float, str | None]] = []
        original_backgrounds: list[tuple[SourceItem, QPixmap]] = []
        original_visibility: list[tuple[SourceItem, bool]] = []
        original_subtitle_lines: list[tuple[SourceItem, int, int, tuple]] = []
        original_subtitle_offsets: list[tuple[SourceItem, float]] = []
        original_subtitle_transitions: list[tuple[SourceItem, float]] = []
        original_subtitle_style_indices: list[tuple[SourceItem, tuple[int, ...]]] = []
        original_subtitle_motion = []
        original_subtitle_anchors: list[
            tuple[SourceItem, int, int, int, int]
        ] = []
        original_track_list_rows: list[tuple[SourceItem, int]] = []
        original_personal_colors: list[
            tuple[SourceItem, dict[str, str], tuple[str, str] | None]
        ] = []
        original_shadow_colors: list[tuple[SourceItem, str]] = []
        # Removed sources are deliberately retained as hidden Qt items for safe Undo.
        # They must never participate in preview/export captures after a preset swap.
        source_items = [
            item for item in (
                band_source_items
                if band_source_items is not None else scene.items()
            )
            if isinstance(item, SourceItem) and item.isVisible() and item.source.visible
            and (z_min is None or item.source.z_index >= z_min)
            and (z_max is None or item.source.z_index <= z_max)
        ]
        hidden_source_ids = set(hide_visualizers or ()) | set(hide_source_ids or ())
        original_sync_flags = {item: item._suppress_position_sync for item in source_items}
        global_seconds = (
            max(0.0, timeline_seconds)
            if timeline_seconds is not None
            else max(0.0, start_seconds + elapsed_seconds)
        )
        # The filtered-artwork cache usually already contains the image.
        # Avoid decoding/converting the full-size track cover to a QPixmap on
        # *every frame* just to discover that the cached filtered pixmap wins.
        # This also avoids loading full-resolution art for personal-color-only
        # sources, which use a separate cached color extraction.
        track_cover: QPixmap | None = None
        if os.environ.get(
            "PLAYLIST_CANVAS_DISABLE_LAZY_TRACK_COVER", ""
        ).strip().lower() in {"1", "true", "yes"}:
            # Preserve the exact prior eager artwork logic for controlled A/B
            # measurement or immediate rollback without changing project data.
            needs_embedded_cover = any(
                item.source.id not in hidden_source_ids
                and (
                    (item.source.source_type is SourceType.ALBUM_COVER
                     and not item.source.content_path)
                    or (item.source.source_type is SourceType.BACKGROUND
                        and item.source.background_mode == "album_art")
                    or (item.source.source_type is SourceType.NOW_PLAYING
                        and (item.source.now_playing_style == "karaoke_album"
                             or item.source.now_playing_show_cover))
                    or item.source.uses_personal_color
                )
                for item in source_items
            )
            track_cover = (
                extract_track_cover(track.file_path, track.cover_path)
                if needs_embedded_cover else QPixmap()
            )

        def cover_for_capture() -> QPixmap:
            nonlocal track_cover
            if track_cover is None:
                track_cover = extract_track_cover(track.file_path, track.cover_path)
            return track_cover
        personal_color = QColor()
        if any(item.source.uses_personal_color for item in source_items):
            if personal_color_cache is None:
                personal_color = extract_track_personal_color(track.file_path, track.cover_path)
            else:
                key = (track.file_path, track.cover_path)
                if key not in personal_color_cache:
                    personal_color_cache[key] = extract_track_personal_color(*key)
                personal_color = personal_color_cache[key]
        # Per-type state timing is developer-only; no source IDs, text or Qt
        # objects are retained in the diagnostic counters.
        state_type_costs = (
            {} if profile_source_state and render_metrics is not None else None
        )
        state_detail_costs = {} if state_type_costs is not None else None
        if state_type_costs is not None:
            render_metrics["state_preloop_seconds"] = monotonic() - phase_started
        for graphics_item in source_items:
            if not isinstance(graphics_item, SourceItem):
                continue
            source = graphics_item.source
            state_item_started = monotonic() if state_type_costs is not None else None
            hidden_for_capture = source.id in hidden_source_ids
            timing_end = source.timeline_start + source.timeline_duration
            outside_timing = (
                global_seconds < source.timeline_start
                or (source.timeline_duration > 0.0 and global_seconds >= timing_end)
            )
            if hidden_for_capture or outside_timing:
                original_visibility.append((graphics_item, graphics_item.isVisible()))
                graphics_item.setVisible(False)
                # A split preview pass deliberately excludes this source.  Do
                # not also expand templates, recreate cover backgrounds, or
                # mutate its animation state only to restore it immediately.
                if state_type_costs is not None:
                    bucket = state_type_costs.setdefault(
                        source.source_type.value, {"calls": 0, "seconds": 0.0},
                    )
                    bucket["calls"] += 1
                    bucket["seconds"] += monotonic() - state_item_started
                continue
            if getattr(graphics_item, "_editor_keyframe_pose", False):
                original_transforms.append((graphics_item, graphics_item.pos(), graphics_item.scale(),
                    graphics_item.rotation(), graphics_item.opacity(), graphics_item.transform()))
                original_editor_poses.append((graphics_item, graphics_item._editor_keyframe_opacity))
                del graphics_item._editor_keyframe_opacity
                graphics_item._suppress_position_sync = True
                original_editor_sources.append((graphics_item, source))
                source = graphics_item._editor_keyframe_base
                graphics_item.prepareGeometryChange()
                graphics_item.source = source
                graphics_item._sync_transform_origin()
                graphics_item.setPos(source.x, source.y)
                graphics_item.setScale(source.scale)
                graphics_item.setRotation(source.rotation)
            key_values = evaluate_keyframes(
                source, global_seconds, track.id,
                active_track_keyframe_seconds(global_seconds, start_seconds, elapsed_seconds,
                                              track.duration_seconds, active=keyframe_active),
            )
            # Most sources have no active numeric keyframes. Their scope
            # would only enter/leave an inert context manager every frame.
            # Preserve it for animated sources and editor blur restoration.
            if key_values or (
                getattr(graphics_item, "_editor_keyframe_pose", False)
                and "blur" in getattr(graphics_item, "_editor_keyframe_values", {})
            ):
                source = keyframe_context.enter_context(
                    keyframe_source(graphics_item, key_values)
                )
            if (source.source_type is SourceType.TIME
                    or (source.source_type is SourceType.TEXT
                        and ("%" in source.text or source.text_cycle_enabled))):
                original_text.append((graphics_item, source.text))
                template = (
                    source.text if "%" in source.text else "%current_time%"
                ) if source.source_type is SourceType.TIME else source.text
                time_fmt = source.time_format if source.source_type is SourceType.TIME else "HH:mm"
                if source.source_type is SourceType.TEXT and source.text_cycle_enabled:
                    original_text_cycles.append(
                        (graphics_item, graphics_item._text_cycle_transition)
                    )
                    cycle_state = resolve_cycled_text(
                        template,
                        screen_elapsed,
                        source.text_cycle_interval,
                        source.text_cycle_transition,
                        source.text_cycle_transition_duration,
                        lambda text_chunk, _tf=time_fmt: expand_track_template(
                            text_chunk, track, track_number, track_total,
                            global_seconds - elapsed_seconds,
                            elapsed_seconds, playlist_duration_seconds,
                            time_format=_tf,
                            title_feat_mode=source.title_feat_mode,
                            title_feat_max_artists=source.title_feat_max_artists,
                            playlist_tracks=playlist_tracks,
                        ),
                    )
                    source.text = cycle_state.text
                    graphics_item._text_cycle_transition = (
                        (
                            cycle_state.previous_text,
                            cycle_state.text,
                            cycle_state.transition_progress,
                            cycle_state.transition_style,
                        )
                        if cycle_state.transitioning and cycle_state.previous_text is not None
                        else None
                    )
                else:
                    source.text = expand_track_template(
                        template, track, track_number, track_total,
                        global_seconds - elapsed_seconds,
                        elapsed_seconds, playlist_duration_seconds,
                        time_format=time_fmt,
                        title_feat_mode=source.title_feat_mode,
                        title_feat_max_artists=source.title_feat_max_artists,
                        playlist_tracks=playlist_tracks,
                    )
                graphics_item.update()
            if source.source_type is SourceType.LYRICS:
                lyrics_started = monotonic() if state_detail_costs is not None else None
                original_text.append((graphics_item, source.text))
                original_subtitle_lines.append((
                    graphics_item, source.subtitle_current_line,
                    source.subtitle_current_line_count, graphics_item._karaoke_rows,
                ))
                original_subtitle_offsets.append((graphics_item, source.subtitle_scroll_offset))
                original_subtitle_transitions.append((
                    graphics_item, graphics_item._subtitle_transition_progress,
                ))
                original_subtitle_style_indices.append((
                    graphics_item, graphics_item._subtitle_line_style_indices,
                ))
                original_subtitle_motion.append((
                    graphics_item, graphics_item._subtitle_transition_raw, graphics_item._subtitle_cue_layout,
                    graphics_item._subtitle_intro_state,
                    graphics_item._subtitle_word_reveal,
                    graphics_item._subtitle_word_highlight_ranges,
                    graphics_item._subtitle_timed_words, graphics_item._subtitle_row_fades,
                    graphics_item._subtitle_overlap_prior_rows,
                    graphics_item._subtitle_overlap_camera_shift,
                    graphics_item._subtitle_overlap_docked_extent,
                    graphics_item._subtitle_overlap_row_poses,
                    graphics_item._subtitle_overlap_row_blends,
                    graphics_item._subtitle_overlap_cue_ids,
                    graphics_item._subtitle_gap_unblurred,
                    graphics_item._subtitle_before_first,
                    graphics_item._subtitle_blur_restore_lines,
                    graphics_item._subtitle_blur_restore_progress,
                    graphics_item._subtitle_prefetch_line_count,
                    graphics_item._subtitle_prefetch_progress,
                    graphics_item._subtitle_prefetch_entry_line_count,
                    graphics_item._subtitle_strip_window,
                ))
                graphics_item._subtitle_intro_state = resolve_lyrics_intro_state(
                    track, source, elapsed_seconds,
                    (lyric_instrumental_spans_by_source[source.id]
                     if lyric_instrumental_spans_by_source is not None else
                     instrumental_spans(track, source) if lyric_instrumental_spans is None else lyric_instrumental_spans),
                )
                original_subtitle_anchors.append((
                    graphics_item, graphics_item._subtitle_anchor_line,
                    graphics_item._subtitle_anchor_line_count,
                    graphics_item._subtitle_previous_line_count,
                    graphics_item._subtitle_leaving_line_count,
                    graphics_item._subtitle_entering_line_count,
                    graphics_item._subtitle_emphasis,
                    graphics_item._subtitle_previous_emphasis,
                    graphics_item._subtitle_incoming_visible,
                ))
                graphics_item._subtitle_transition_progress = 1.0
                graphics_item._subtitle_transition_raw = 1.0
                graphics_item._subtitle_cue_layout = ()
                graphics_item._subtitle_previous_line_count = 0
                graphics_item._subtitle_leaving_line_count = 0
                graphics_item._subtitle_entering_line_count = 0
                graphics_item._subtitle_prefetch_line_count = 0
                graphics_item._subtitle_prefetch_progress = 0.0
                graphics_item._subtitle_prefetch_entry_line_count = 0
                graphics_item._subtitle_strip_window = None
                graphics_item._subtitle_emphasis = 1.0
                graphics_item._subtitle_previous_emphasis = 1.0
                graphics_item._subtitle_incoming_visible = True
                cue_state = resolve_lyrics_cue_state(
                    track, elapsed_seconds,
                    track.lyrics_timing_offset_seconds, source.subtitle_timing_offset,
                    source.subtitle_animation, source.subtitle_animation_duration,
                    whole_lines=source.subtitle_karaoke_enabled,
                    overlap_mode=source.subtitle_overlap_mode,
                    export_cue_index=export_cue_index,
                )
                if source.subtitle_design == "karaoke":
                    graphics_item._karaoke_rows = _karaoke_rows(
                        track, source, elapsed_seconds, cue_state, track_tempo=track_tempo,
                    )
                active_cue_index = cue_state.active_cue_index
                display_cues, cue_index = lyrics_display_groups(
                    track, cue_state, translations=source.subtitle_translation_enabled)
                lyric_cue = display_cues[cue_index] if cue_index is not None else None
                graphics_item._subtitle_gap_unblurred = cue_state.gap_unblurred
                graphics_item._subtitle_before_first = cue_state.before_first
                graphics_item._subtitle_blur_restore_lines = frozenset()
                graphics_item._subtitle_blur_restore_progress = lyric_progress(source, cue_state.blur_restore_progress)
                graphics_item._subtitle_word_reveal = resolve_lyrics_word_reveal(
                    track, source, elapsed_seconds, cue_state, graphics_item._subtitle_intro_state,
                )
                graphics_item._subtitle_word_highlight_ranges = resolve_lyrics_overlapping_word_ranges(
                    track, source, elapsed_seconds, cue_state, graphics_item._subtitle_intro_state,
                    word_reveal=graphics_item._subtitle_word_reveal,
                )
                graphics_item._subtitle_timed_words = {}
                graphics_item._subtitle_row_fades = {}
                graphics_item._subtitle_overlap_camera_shift = 0.0
                graphics_item._subtitle_overlap_docked_extent = 0.0
                graphics_item._subtitle_overlap_row_poses = {}
                graphics_item._subtitle_overlap_row_blends = {}
                graphics_item._subtitle_overlap_cue_ids = ()
                fades = resolve_lyrics_cue_animations(track, source, elapsed_seconds, cue_state)
                timed_cues = {
                    index: (release, rows)
                    for index, release, rows in resolve_lyrics_timed_words(
                        track, source, elapsed_seconds, cue_state, graphics_item._subtitle_intro_state,
                    )
                }
                def _cue_row_count(original_index: int) -> int:
                    original_cue = track.lyrics[original_index]
                    if source.subtitle_translation_enabled:
                        original_cue = display_cue(original_cue)
                    cue_text = LyricsService.decode_line_breaks(
                        original_cue.get("text", "")
                    ).strip()
                    return max(1, sum(bool(row.strip()) for row in cue_text.splitlines()))

                # Compute overlap camera shift, per-cue poses, and per-cue style blends
                # according to source.subtitle_overlap_mode, using the configured lyric
                # animation curve and preserving original cue spacing.
                graphics_item._subtitle_overlap_prior_rows = 0
                overlap_cue_poses: dict[int, LyricCueAnimationPose] = {}
                overlap_cue_blends: dict[int, tuple[str, float]] = {}
                overlap_mode = cue_state.overlap_mode
                line_height = graphics_item._lyric_line_height()
                horizontal = source.subtitle_flow_direction in {"left", "right"}
                cue_spacing_val = (
                    source.subtitle_line_spacing if horizontal
                    else (source.subtitle_cue_spacing if source.subtitle_cue_spacing is not None
                          else source.subtitle_line_spacing)
                )
                cue_pad = (cue_spacing_val - source.subtitle_line_spacing) / (2.0 * max(1.0, line_height))

                if overlap_mode == "stack":
                    if len(cue_state.active_cue_indices) > 1 and lyric_cue is not None:
                        members = lyric_cue.get("display_cue_indices", ())
                        newest = cue_state.active_cue_indices[-1]
                        prior_rows = sum(_cue_row_count(idx) for idx in members if idx != newest)
                        newest_rows = _cue_row_count(newest)
                        prior_half = (prior_rows + 2.0 * cue_pad) / 2.0
                        newest_half = (newest_rows + 2.0 * cue_pad) / 2.0
                        eased_ov = lyric_progress(source, cue_state.overlap_progress)
                        graphics_item._subtitle_overlap_camera_shift = (
                            newest_half * (1.0 - eased_ov) - prior_half * eased_ov
                        )
                        if cue_state.overlap_progress < 1.0:
                            overlap_cue_blends[newest] = ("next", eased_ov)
                    elif (len(cue_state.active_cue_indices) <= 1
                          and cue_state.active_cue_index is not None
                          and cue_state.overlap_exit_cue_index is not None
                          and cue_state.overlap_exit_progress < 1.0):
                        eased_exit = lyric_progress(source, cue_state.overlap_exit_progress)
                        ended_idx = cue_state.overlap_exit_cue_index
                        surviving = cue_state.active_cue_index
                        overlap_cue_blends[ended_idx] = ("previous", 1.0 - eased_exit)
                        if ended_idx > surviving:
                            # Surviving earlier cue was one full cue-step above anchor; glide smoothly back.
                            ended_step = _cue_row_count(ended_idx) + 2.0 * cue_pad
                            graphics_item._subtitle_overlap_camera_shift = -ended_step * (1.0 - eased_exit)
                elif overlap_mode in {"center", "duet"}:
                    if len(cue_state.active_cue_indices) > 1:
                        eased_ov = lyric_progress(source, cue_state.overlap_progress)
                        newest = cue_state.active_cue_indices[-1]
                        newest_rows = _cue_row_count(newest)
                        newest_half = (newest_rows + 2.0 * cue_pad) / 2.0
                        graphics_item._subtitle_overlap_camera_shift = newest_half * (1.0 - eased_ov)
                        if cue_state.overlap_progress < 1.0:
                            overlap_cue_blends[newest] = ("next", eased_ov)
                        if overlap_mode == "duet":
                            align = source.text_alignment
                            if align == "left":
                                split_x = min(source.width * 0.20, 120.0)
                                offsets_x = (0.0, split_x)
                            elif align == "right":
                                split_x = min(source.width * 0.20, 120.0)
                                offsets_x = (-split_x, 0.0)
                            else:
                                split_x = min(source.width * 0.14, 72.0)
                                offsets_x = (-split_x, split_x)
                            for pos, original_index in enumerate(cue_state.active_cue_indices):
                                overlap_cue_poses[original_index] = LyricCueAnimationPose(
                                    dx=offsets_x[pos % 2] * eased_ov,
                                    scale=1.0 - 0.06 * eased_ov,
                                )
                    elif (len(cue_state.active_cue_indices) <= 1
                          and cue_state.active_cue_index is not None
                          and cue_state.overlap_exit_cue_index is not None
                          and cue_state.overlap_exit_progress < 1.0):
                        eased_exit = lyric_progress(source, cue_state.overlap_exit_progress)
                        ended_idx = cue_state.overlap_exit_cue_index
                        ended_half = (_cue_row_count(ended_idx) + 2.0 * cue_pad) / 2.0
                        surviving = cue_state.active_cue_index
                        camera_sign = 1.0 if ended_idx < surviving else -1.0
                        graphics_item._subtitle_overlap_camera_shift = (
                            camera_sign * ended_half * (1.0 - eased_exit)
                        )
                        overlap_cue_blends[ended_idx] = ("previous", 1.0 - eased_exit)
                        if overlap_mode == "duet":
                            align = source.text_alignment
                            if align == "left":
                                split_x = min(source.width * 0.20, 120.0)
                                surv_dx = 0.0 if surviving < ended_idx else split_x
                                ended_dx = 0.0 if ended_idx < surviving else split_x
                            elif align == "right":
                                split_x = min(source.width * 0.20, 120.0)
                                surv_dx = -split_x if surviving < ended_idx else 0.0
                                ended_dx = -split_x if ended_idx < surviving else 0.0
                            else:
                                split_x = min(source.width * 0.14, 72.0)
                                surv_dx = -split_x if surviving < ended_idx else split_x
                                ended_dx = -split_x if ended_idx < surviving else split_x
                            rem = 1.0 - eased_exit
                            overlap_cue_poses[surviving] = LyricCueAnimationPose(
                                dx=surv_dx * rem, scale=1.0 - 0.06 * rem,
                            )
                            overlap_cue_poses[ended_idx] = LyricCueAnimationPose(
                                dx=ended_dx * rem, scale=1.0 - 0.06 * rem,
                            )
                elif overlap_mode == "hold_camera":
                    if cue_state.docked_cue_indices:
                        docked_rows = sum(_cue_row_count(idx) for idx in cue_state.docked_cue_indices)
                        docked_extent = docked_rows + 2.0 * cue_pad
                        docked_half = docked_extent / 2.0
                        # Keep camera pinned at primary cue; only highlight overlapping next cues in place.
                        graphics_item._subtitle_overlap_camera_shift = docked_half
                        graphics_item._subtitle_overlap_docked_extent = docked_extent
                        eased_ov = lyric_progress(source, cue_state.overlap_progress)
                        if cue_state.overlap_progress < 1.0:
                            for original_index in cue_state.docked_cue_indices:
                                overlap_cue_blends[original_index] = ("next", eased_ov)
                    elif (cue_state.promote_progress < 1.0 and cue_state.active_cue_index is not None):
                        # Keep the already-highlighted cue at full current emphasis while camera scrolls to it.
                        overlap_cue_blends[cue_state.active_cue_index] = ("current", 1.0)
                    elif (cue_state.overlap_exit_cue_index is not None
                          and cue_state.overlap_exit_progress < 1.0):
                        eased_exit = lyric_progress(source, cue_state.overlap_exit_progress)
                        overlap_cue_blends[cue_state.overlap_exit_cue_index] = ("previous", 1.0 - eased_exit)
                elif overlap_mode == "sub_line":
                    flow_sign = -1.0 if source.subtitle_flow_direction == "down" else 1.0
                    extra_gap = max(0.0, cue_spacing_val - source.subtitle_line_spacing)
                    tuck = 0.0 if horizontal else (extra_gap + line_height * 0.14)
                    if cue_state.docked_cue_indices:
                        docked_rows = sum(_cue_row_count(idx) for idx in cue_state.docked_cue_indices)
                        docked_extent = docked_rows + 2.0 * cue_pad
                        docked_half = docked_extent / 2.0
                        # Pin the primary current cue at the anchor while docked cues tuck underneath & shrink.
                        graphics_item._subtitle_overlap_camera_shift = docked_half
                        graphics_item._subtitle_overlap_docked_extent = docked_extent
                        eased_dock = lyric_progress(source, cue_state.overlap_progress)
                        dock_scale = 1.0 - 0.28 * eased_dock
                        dock_dy = line_height * 0.12 * eased_dock if horizontal else (-flow_sign * tuck * eased_dock)
                        for original_index in cue_state.docked_cue_indices:
                            overlap_cue_poses[original_index] = LyricCueAnimationPose(
                                dy=dock_dy, scale=dock_scale,
                            )
                            if cue_state.overlap_progress < 1.0:
                                overlap_cue_blends[original_index] = ("next", eased_dock)
                    elif (cue_state.promote_progress < 1.0 and cue_state.active_cue_index is not None):
                        eased_promote = lyric_progress(source, cue_state.promote_progress)
                        reached_dock = lyric_progress(source, cue_state.promote_from_dock)
                        remaining = reached_dock * (1.0 - eased_promote)
                        promote_dy = (
                            line_height * 0.12 * remaining if horizontal
                            else (-flow_sign * tuck * remaining)
                        )
                        overlap_cue_poses[cue_state.active_cue_index] = LyricCueAnimationPose(
                            dy=promote_dy, scale=1.0 - 0.28 * remaining,
                        )
                        overlap_cue_blends[cue_state.active_cue_index] = ("current", 1.0)
                    elif (cue_state.overlap_exit_cue_index is not None
                          and cue_state.overlap_exit_progress < 1.0):
                        eased_exit = lyric_progress(source, cue_state.overlap_exit_progress)
                        overlap_cue_blends[cue_state.overlap_exit_cue_index] = ("previous", 1.0 - eased_exit)
                lyric = LyricsService.decode_line_breaks(
                    lyric_cue.get("text", "") if lyric_cue else ""
                )
                transitioning = cue_state.transitioning
                eased = 1.0
                if transitioning:
                    eased = lyric_progress(source, cue_state.transition_progress)
                    graphics_item._subtitle_transition_raw = cue_state.transition_progress
                if cue_index is not None:
                    context, next_context = _effective_lyric_context(
                        graphics_item, display_cues, cue_index,
                    )
                else:
                    context = max(0, source.subtitle_context_lines)
                    next_context = max(0, source.subtitle_next_lines)
                # Keep the cue leaving the top of the visible context for one
                # extra transition slot. Otherwise the oldest displayed row is
                # removed in one frame when the lyric window advances.
                extra_leading = (
                    1 if (
                        transitioning and eased < 1.0
                        and cue_index is not None and cue_index > context
                    ) else 0
                )
                strip = (source.subtitle_flow_direction in {"up", "down"}
                         and (source.subtitle_context_lines != 0 or source.subtitle_next_lines != 0))
                if cue_index is not None:
                    first = max(0, cue_index - context - extra_leading)
                    visible_last = min(len(display_cues), cue_index + next_context + 1)
                    # Prepare two future cue blocks before either becomes a
                    # displayed upcoming cue. They do not consume context slots.
                    last = min(len(display_cues), visible_last + (2 if next_context > 0 else 0))
                    if strip:
                        visible_first = max(0, cue_index - context)
                        old_first, old_last = visible_first, visible_last
                        if cue_index > 0 and transitioning and eased < 1:
                            old_context, old_next = _effective_lyric_context(graphics_item, display_cues, cue_index - 1)
                            old_first = max(0, cue_index - 1 - old_context)
                            old_last = min(len(display_cues), cue_index + old_next)
                        # Virtualize one continuous strip, including the old
                        # window until it has scrolled away and two cue blocks
                        # of overscan on BOTH sides. No staged cue gets its own
                        # translation or clock.
                        first = max(0, min(old_first, visible_first) - 2)
                        last = min(len(display_cues), max(old_last, visible_last) + 2)
                        graphics_item._subtitle_strip_window = (
                            old_first - first, old_last - first,
                            visible_first - first, visible_last - first,
                        )
                        extra_leading = 0
                    blocks = [
                        LyricsService.decode_line_breaks(cue.get("text", "")).strip()
                        for cue in display_cues[first:last]
                    ]
                    block_line_counts = [max(1, len(lyric_display_lines(block))) for block in blocks]
                    graphics_item._subtitle_prefetch_line_count = (0 if strip else
                        sum(block_line_counts[visible_last - first:]))
                    # Bring the nearest staged cue in before the next clock
                    # boundary, on every cue, rather than restarting its entry
                    # after the current lyric changes. Derive from audio time
                    # so seeking and export follow the same path as playback.
                    if (not strip and last > visible_last and cue_index + 1 < len(display_cues)
                            and source.subtitle_animation != "none" and not cue_state.before_first):
                        _, following_context = _effective_lyric_context(graphics_item, display_cues, cue_index + 1)
                        following_last = min(len(display_cues), cue_index + following_context + 2)
                        prepared_last = min(last, following_last)
                        graphics_item._subtitle_prefetch_entry_line_count = sum(
                            block_line_counts[visible_last - first:prepared_last - first])
                        graphics_item._subtitle_prefetch_progress = resolve_lyrics_prefetch_progress(
                            track, source, display_cues, cue_index, elapsed_seconds)
                    restored_rows = set()
                    if cue_state.blur_restore_cue_indices:
                        row_offset = 0
                        for display_index in range(first, last):
                            original_indices = display_cues[display_index].get("display_cue_indices", (display_index,))
                            for original_index in original_indices:
                                original_cue = track.lyrics[original_index]
                                if source.subtitle_translation_enabled:
                                    original_cue = display_cue(original_cue)
                                rows = max(1, len(lyric_display_lines(LyricsService.decode_line_breaks(
                                    original_cue.get("text", "")).strip())))
                                if original_index in cue_state.blur_restore_cue_indices:
                                    restored_rows.update(range(row_offset, row_offset + rows))
                                row_offset += rows
                    graphics_item._subtitle_blur_restore_lines = frozenset(restored_rows)
                    graphics_item._subtitle_line_style_indices = tuple(
                        line_index
                        for cue, line_count in zip(display_cues[first:last], block_line_counts)
                        for line_index in cue.get("display_line_positions", tuple(range(line_count)))
                    )
                    graphics_item._subtitle_cue_layout = tuple(
                        (slot, line_index, line_count)
                        for slot, line_count in enumerate(block_line_counts)
                        for line_index in range(line_count)
                    )
                    if any(len(display_cues[d].get("display_cue_indices", (d,))) > 1 for d in range(first, last)):
                        cue_ids: list[int] = []
                        for display_index, line_count in zip(range(first, last), block_line_counts):
                            originals = display_cues[display_index].get("display_cue_indices", (display_index,))
                            if len(originals) == 1:
                                cue_ids.extend((originals[0],) * line_count)
                            else:
                                for orig_idx in originals:
                                    cue_ids.extend((orig_idx,) * _cue_row_count(orig_idx))
                        graphics_item._subtitle_overlap_cue_ids = tuple(cue_ids)
                    if timed_cues or fades or overlap_cue_poses or overlap_cue_blends:
                        row_offset = 0
                        for display_index, line_count in zip(range(first, last), block_line_counts):
                            cue = display_cues[display_index]
                            originals = cue.get("display_cue_indices", (display_index,))
                            if not any(index in timed_cues or index in fades or index in overlap_cue_poses or index in overlap_cue_blends for index in originals):
                                row_offset += line_count
                                continue
                            for index in originals:
                                if index in timed_cues:
                                    release, rows = timed_cues[index]
                                    graphics_item._subtitle_timed_words.update(
                                        (row_offset + row, (release, words))
                                        for row, words in enumerate(rows) if words
                                    )
                                original = track.lyrics[index]
                                displayed = display_cue(original) if source.subtitle_translation_enabled else original
                                rows = lyric_display_lines(LyricsService.decode_line_breaks(displayed.get("text", "")))
                                row_span = max(1, len(rows))
                                if index in fades:
                                    for row in range(row_span):
                                        graphics_item._subtitle_row_fades[row_offset + row] = fades[index]
                                if index in overlap_cue_poses:
                                    for row in range(row_span):
                                        graphics_item._subtitle_overlap_row_poses[row_offset + row] = overlap_cue_poses[index]
                                if index in overlap_cue_blends:
                                    for row in range(row_span):
                                        graphics_item._subtitle_overlap_row_blends[row_offset + row] = overlap_cue_blends[index]
                                row_offset += row_span
                    # Empty timed cues still reserve a strip slot (block_line_counts uses max(1, ...)).
                    # Preserve that slot in rendered text with an invisible row; dropping it
                    # shifts every following slot and can crash window_edges (KeyError).
                    source.text = "\n".join(block if block else "\u200b" for block in blocks) or source.subtitle_fallback
                    relative_index = max(0, cue_index - first)
                    intro_state = graphics_item._subtitle_intro_state
                    if intro_state is not None and intro_state.held_cue_index is not None:
                        held_display_index = (display_cues.index_for_cue(intro_state.held_cue_index)
                            if hasattr(display_cues, "index_for_cue") else intro_state.held_cue_index)
                        graphics_item._subtitle_intro_state = replace(
                            intro_state, held_slot=held_display_index - first,
                        )
                    anchor_line = sum(block_line_counts[:relative_index])
                    graphics_item._subtitle_anchor_line = anchor_line
                    graphics_item._subtitle_anchor_line_count = block_line_counts[relative_index]
                    graphics_item._subtitle_leaving_line_count = (
                        block_line_counts[0] if extra_leading else 0
                    )
                    releasing = (
                        cue_state.release_progress is not None
                        and cue_state.release_progress < 1.0
                    )
                    if active_cue_index == cue_state.cue_index or releasing:
                        source.subtitle_current_line = anchor_line
                        source.subtitle_current_line_count = block_line_counts[relative_index]
                        if releasing:
                            # A gap follows: dim the held cue instead of cutting
                            # its highlight on the frame it ends.
                            graphics_item._subtitle_emphasis = 1.0 - ease_in_out_cubic(
                                cue_state.release_progress,
                            )
                    else:
                        source.subtitle_current_line = -1
                        source.subtitle_current_line_count = 1
                else:
                    source.text = lyric or source.text or source.subtitle_fallback
                    graphics_item._subtitle_line_style_indices = tuple(
                        range(max(1, len([
                            line for line in source.text.splitlines() if line.strip()
                        ])))
                    )
                    source.subtitle_current_line = -1
                    source.subtitle_current_line_count = 1
                    graphics_item._subtitle_anchor_line = -1
                    graphics_item._subtitle_anchor_line_count = 1
                    graphics_item._subtitle_leaving_line_count = 0
                if transitioning:
                    graphics_item._subtitle_transition_progress = eased
                    # Keep the lyric card/background stable. Only its text layout
                    # moves. Measure between cue centers so differing multiline
                    # cue heights stay continuous across the boundary.
                    previous_line_count = 0
                    if cue_index and cue_index > 0 and (context > 0 or extra_leading or strip):
                        previous_text = LyricsService.decode_line_breaks(
                            display_cues[cue_index - 1].get("text", "")
                        )
                        previous_line_count = max(
                            1, len(lyric_display_lines(previous_text))
                        )
                    graphics_item._subtitle_previous_line_count = previous_line_count
                    graphics_item._subtitle_previous_emphasis = cue_state.previous_emphasis
                    if cue_index is not None:
                        # Cue 0 is shown (dimmed) before it starts; later cues
                        # depend on the previous window, not on how many cues
                        # remain after the one that just became current.
                        previous_next = 0
                        if cue_index > 0:
                            _, previous_next = _effective_lyric_context(
                                graphics_item, display_cues, cue_index - 1,
                            )
                        graphics_item._subtitle_incoming_visible = (
                            cue_index == 0 or previous_next > 0
                        )
                        # Automatic context shrinks near the end. A tail cue
                        # already in the previous window must not enter again.
                        if not strip and cue_index > 0 and next_context > 0:
                            previous_last = min(len(display_cues), cue_index + previous_next)
                            # Up to two staged cues completed their entrances
                            # before this boundary. Keep their ordinary scroll
                            # instead of replaying an entrance from below.
                            entering_first = max(cue_index + 1, previous_last + 2)
                            if entering_first < visible_last:
                                graphics_item._subtitle_entering_line_count = sum(
                                    block_line_counts[entering_first - first:visible_last - first]
                                )
                    line_height = graphics_item._lyric_line_height()
                    source.subtitle_scroll_offset = (
                        (previous_line_count + graphics_item._subtitle_anchor_line_count) / 2
                        * line_height * (1.0 - eased) if previous_line_count else 0.0
                    )
                graphics_item.update()
                if state_detail_costs is not None:
                    details = state_detail_costs.setdefault("lyrics", {})
                    cost = details.setdefault("cue_state", {"calls": 0, "seconds": 0.0})
                    cost["calls"] += 1
                    cost["seconds"] += monotonic() - lyrics_started
            if source.source_type is SourceType.TRACK_LIST:
                original_text.append((graphics_item, source.text))
                original_track_list_rows.append(
                    (graphics_item, source.track_list_current_row)
                )
                tracks = playlist_tracks or [track]
                current_index = max(0, min(len(tracks) - 1, track_number - 1))
                count = graphics_item.effective_track_list_count()
                if source.track_list_window == "upcoming":
                    first = current_index
                elif source.track_list_window == "history":
                    first = max(0, current_index - count + 1)
                else:
                    first = max(0, current_index - count // 2)
                last = min(len(tracks), first + count)
                first = max(0, last - count)
                lines: list[str] = []
                marker = {
                    "play": "▶", "dot": "●", "line": "▌", "none": "",
                }.get(source.track_list_marker, "▶")
                for list_index in range(first, last):
                    entry = tracks[list_index]
                    title = format_display_title(
                        entry.title or Path(entry.file_path).stem,
                        mode=source.title_feat_mode,
                        max_artists=source.title_feat_max_artists,
                    )
                    prefix = f"{list_index + 1:02d}. " if source.track_list_show_number else ""
                    active_marker = marker if list_index == current_index else " " * len(marker)
                    details: list[str] = []
                    if source.track_list_show_artist and entry.artist:
                        details.append(entry.artist)
                    if source.track_list_show_album and entry.album:
                        details.append(entry.album)
                    suffix = f" — {' · '.join(details)}" if details else ""
                    lines.append(f"{active_marker} {prefix}{title}{suffix}".strip())
                source.track_list_current_row = max(0, current_index - first)
                source.text = "\n".join(lines)
                graphics_item.update()
            if source.source_type is SourceType.NOW_PLAYING:
                original_text.append((graphics_item, source.text))
                original_visibility.append((graphics_item, graphics_item.isVisible()))
                raw_template = source.text.strip()
                legacy_placeholders = {
                    "",
                    "Text",
                    "NOW PLAYING\nTrack title\nArtist",
                    "NOW PLAYING\n곡 제목\n아티스트",
                }
                if raw_template in legacy_placeholders:
                    title = format_display_title(
                        track.title or Path(track.file_path).stem,
                        mode=source.title_feat_mode,
                        max_artists=source.title_feat_max_artists,
                    )
                    artist = track.artist or "Unknown artist"
                    album = f"\n{track.album}" if track.album else ""
                    source.text = f"{title}\n{artist}{album}"
                else:
                    source.text = expand_track_template(
                        source.text, track, track_number, track_total,
                        global_seconds - elapsed_seconds,
                        elapsed_seconds, playlist_duration_seconds,
                        time_format=source.time_format,
                        title_feat_mode=source.title_feat_mode,
                        title_feat_max_artists=source.title_feat_max_artists,
                        playlist_tracks=playlist_tracks,
                    )
                original_label = source.now_playing_label
                if "%" in original_label:
                    source.now_playing_label = expand_track_template(
                        original_label, track, track_number, track_total,
                        global_seconds - elapsed_seconds,
                        elapsed_seconds, playlist_duration_seconds,
                        time_format=source.time_format,
                        title_feat_mode=source.title_feat_mode,
                        title_feat_max_artists=source.title_feat_max_artists,
                        playlist_tracks=playlist_tracks,
                    )
                lyric_offset = next(
                    (
                        item.source.subtitle_timing_offset
                        for item in source_items
                        if item.source.source_type is SourceType.LYRICS
                        and item.source.id not in hidden_source_ids
                    ),
                    0.0,
                )
                effective_duration = resolve_now_playing_duration(
                    source.now_playing_duration,
                    source.now_playing_duration_mode,
                    track,
                    lyric_timing_offset=lyric_offset,
                    min_duration=source.now_playing_min_duration,
                    max_duration=source.now_playing_max_duration,
                    lyric_lead=source.now_playing_lyric_lead,
                )
                exit_state = resolve_now_playing_exit_state(
                    screen_elapsed, effective_duration, source.now_playing_exit_duration,
                )
                original_cards.append((graphics_item, graphics_item.now_playing_frame,
                                       graphics_item.now_playing_resolved_duration,
                                       graphics_item.karaoke_info, graphics_item.karaoke_cover,
                                       original_label))
                if (source.now_playing_style == "karaoke_album" or source.now_playing_show_cover) and exit_state.visible:
                    graphics_item.karaoke_cover = cover_for_capture()
                graphics_item.karaoke_info = (track_number, track.pitch_semitones)
                graphics_item.now_playing_resolved_duration = effective_duration
                graphics_item.now_playing_frame = (screen_elapsed, exit_state.exit_progress or 0.0)
                graphics_item.setVisible(exit_state.visible)
                if exit_state.exit_progress is not None:
                    exit_progress = exit_state.exit_progress
                    # The previous quintic exit stayed almost fully opaque
                    # until the last few frames, which made moving cards look
                    # as if they popped out. Couple position/scale and opacity
                    # to a balanced curve so every exit style visibly fades
                    # while its configured motion continues.
                    exit_motion = ease_in_out_cubic(exit_progress)
                    exit_opacity = 1.0 - exit_motion
                    original_transforms.append((
                        graphics_item, graphics_item.pos(), graphics_item.scale(),
                        graphics_item.rotation(), graphics_item.opacity(),
                        graphics_item.transform(),
                    ))
                    graphics_item._suppress_position_sync = True
                    if source.now_playing_exit_animation == "fade":
                        graphics_item.setOpacity(exit_opacity)
                    elif source.now_playing_exit_animation == "slide_up":
                        graphics_item.setPos(graphics_item.pos().x(), graphics_item.pos().y() - 24.0 * exit_motion)
                        graphics_item.setOpacity(exit_opacity)
                    elif source.now_playing_exit_animation == "slide_down":
                        graphics_item.setPos(graphics_item.pos().x(), graphics_item.pos().y() + 24.0 * exit_motion)
                        graphics_item.setOpacity(exit_opacity)
                    elif source.now_playing_exit_animation == "zoom":
                        graphics_item.setScale(source.scale * (1.0 - exit_motion * 0.08))
                        graphics_item.setOpacity(exit_opacity)
                graphics_item.update()
            if source.source_type is SourceType.PROGRESS_BAR:
                original_progress.append((graphics_item, source.progress_value))
                if source.progress_mode == "video":
                    source.progress_value = max(0.0, min(
                        1.0,
                        global_seconds
                        / max(0.01, playlist_duration_seconds or track.duration_seconds),
                    ))
                else:
                    source.progress_value = max(0.0, min(
                        1.0, elapsed_seconds / max(0.01, track.duration_seconds)
                    ))
                graphics_item.update()
            filter_key = (
                track.file_path, track.cover_path,
                source.brightness, source.contrast,
                source.saturation, source.hue_shift, source.blur,
            )
            if source.source_type is SourceType.ALBUM_COVER and source.album_frame_style == "cd":
                original_discs.append((
                    graphics_item, graphics_item._disc_angle, graphics_item._disc_label,
                ))
                graphics_item._disc_angle = album_disc_angle(source, elapsed_seconds)
                graphics_item._disc_label = album_disc_label(track, source.album_disc_label)
                graphics_item.update()
            if source.source_type is SourceType.ALBUM_COVER and not source.content_path:
                original_covers.append((graphics_item, QPixmap(graphics_item._pixmap)))
                graphics_item._pixmap = _filtered_track_pixmap(
                    graphics_item, lambda: QPixmap(cover_for_capture()), ("cover", *filter_key),
                )
                graphics_item.update()
            if source.source_type is SourceType.BACKGROUND and source.background_mode == "album_art":
                background_started = monotonic() if state_detail_costs is not None else None
                original_backgrounds.append((graphics_item, QPixmap(graphics_item._pixmap)))
                if source.background_ambient:
                    ambient_motion = max(0.0, min(3.0, source.background_ambient_motion))
                    flow_step = round(global_seconds * ambient_motion * AMBIENT_FLOW_HZ)
                    ambient_style = source.background_ambient_style
                    ambient_bass_pulse = (
                        max(0.0, min(1.0, float(bass_level))) * (source.background_bass_strength / 0.06)
                        if source.background_bass_reactive and ambient_style != "flow" else 0.0
                    )
                    bass_step = round(max(0.0, min(3.5, ambient_bass_pulse)) * 32)
                    graphics_item._pixmap = _filtered_track_pixmap(
                        graphics_item,
                        lambda: create_cached_ambient_background(
                            track.file_path, max(1, round(source.width)),
                            max(1, round(source.height)), source.background_ambient_blur,
                            track.cover_path, phase=global_seconds,
                            motion=ambient_motion,
                            brightness=source.brightness, contrast=source.contrast,
                            saturation=source.saturation, hue_shift=source.hue_shift,
                            style=ambient_style, bass_pulse=ambient_bass_pulse,
                        ),
                        ("ambient", round(source.width), round(source.height),
                         round(source.background_ambient_blur, 2), flow_step,
                         ambient_style, bass_step, *filter_key),
                        prefiltered=True,
                    )
                else:
                    graphics_item._pixmap = _filtered_track_pixmap(
                        graphics_item, lambda: QPixmap(cover_for_capture()),
                        ("bgcover", *filter_key),
                    )
                previous_track = (
                    playlist_tracks[track_number - 2]
                    if (source.background_track_transition
                        and playlist_tracks is not None
                        and 2 <= track_number <= len(playlist_tracks))
                    else None
                )
                fade_seconds = max(0.05, source.background_track_transition_seconds)
                if previous_track is not None and 0.0 <= screen_elapsed < fade_seconds:
                    blend = ease_in_out_cubic(
                        max(0.0, min(1.0, screen_elapsed / fade_seconds))
                    )
                    filters = (
                        source.brightness, source.contrast,
                        source.saturation, source.hue_shift, source.blur,
                    )
                    if source.background_ambient:
                        previous_background = _filtered_track_pixmap(
                            graphics_item,
                            lambda: create_cached_ambient_background(
                                previous_track.file_path,
                                max(1, round(source.width)),
                                max(1, round(source.height)),
                                source.background_ambient_blur,
                                previous_track.cover_path, phase=global_seconds,
                                motion=ambient_motion,
                                brightness=source.brightness, contrast=source.contrast,
                                saturation=source.saturation, hue_shift=source.hue_shift,
                                style=ambient_style, bass_pulse=ambient_bass_pulse,
                            ),
                            ("ambient-prev", round(source.width),
                             round(source.height),
                             round(source.background_ambient_blur, 2), flow_step,
                             ambient_style, bass_step,
                             previous_track.file_path,
                             previous_track.cover_path, *filters),
                            prefiltered=True,
                        )
                    else:
                        previous_background = _filtered_track_pixmap(
                            graphics_item,
                            lambda: QPixmap(extract_track_cover(
                                previous_track.file_path,
                                previous_track.cover_path,
                            )),
                            ("bgcover-prev", previous_track.file_path,
                             previous_track.cover_path, *filters),
                        )
                    graphics_item._pixmap = _crossfade_pixmaps(
                        previous_background, graphics_item._pixmap, blend,
                    )
                graphics_item.update()
                if state_detail_costs is not None:
                    details = state_detail_costs.setdefault("background", {})
                    cost = details.setdefault("album_art", {"calls": 0, "seconds": 0.0})
                    cost["calls"] += 1
                    cost["seconds"] += monotonic() - background_started
            if source.personal_color_enabled and personal_color.isValid():
                fields = source.personal_color_fields
                original = {field: str(getattr(source, field)) for field in fields}
                gradient_original = (
                    (source.gradient.start_color, source.gradient.end_color)
                    if "fill_color" in fields and source.gradient.enabled else None
                )
                for field, fallback in original.items():
                    setattr(source, field, adjust_personal_color(
                        personal_color,
                        fallback,
                        brightness=source.personal_color_brightness,
                        saturation=source.personal_color_saturation,
                        hue_shift=source.personal_color_hue_shift,
                        strength=source.personal_color_strength,
                    ))
                if gradient_original is not None:
                    source.gradient.start_color = adjust_personal_color(
                        personal_color, gradient_original[0],
                        brightness=source.personal_color_brightness,
                        saturation=source.personal_color_saturation,
                        hue_shift=source.personal_color_hue_shift,
                        strength=source.personal_color_strength,
                    )
                    source.gradient.end_color = adjust_personal_color(
                        personal_color, gradient_original[1],
                        brightness=source.personal_color_brightness,
                        saturation=source.personal_color_saturation,
                        hue_shift=source.personal_color_hue_shift,
                        strength=source.personal_color_strength,
                    )
                original_personal_colors.append((
                    graphics_item, original, gradient_original,
                ))
                graphics_item.update()
            shadow = source.shadow
            if shadow.enabled and shadow.personal_color_enabled and personal_color.isValid():
                original_shadow_colors.append((graphics_item, shadow.color))
                shadow.color = adjust_personal_color(
                    personal_color, shadow.color,
                    brightness=shadow.personal_color_brightness,
                    saturation=shadow.personal_color_saturation,
                    hue_shift=shadow.personal_color_hue_shift,
                    strength=shadow.personal_color_strength,
                )
                graphics_item.update()
            edge = resolve_source_edge_animation(
                source, global_seconds, animation_phase, elapsed_seconds=elapsed_seconds,
                track_duration=track.duration_seconds, phase_progress=animation_progress,
                phase_duration=animation_phase_duration, junction=junction,
            )
            pose = source_loop_pose(source, global_seconds, elapsed_seconds, track_tempo)
            if (source.source_type is SourceType.BACKGROUND
                    and source.background_bass_reactive
                    and not (source.background_ambient and source.background_ambient_style != "flow")):
                level = max(0.0, min(1.0, float(bass_level)))
                bass_scale = 1.0 + level * source.background_bass_strength
                pose = pose.combined(AnimationPose(
                    dx=-source.width * (bass_scale - 1.0) * 0.5,
                    dy=-source.height * (bass_scale - 1.0) * 0.5,
                    scale=bass_scale,
                ))
            music_level = music_levels.get(source.id, 0.0) if music_levels is not None else bass_level
            if source.source_type is SourceType.LYRICS:
                original_music_levels.append((graphics_item, graphics_item._music_reaction_level,
                                              graphics_item._music_preview_current_line))
                graphics_item._music_preview_current_line = None
                graphics_item._music_reaction_level = music_level if source.uses_music_reaction else 0.0
            elif source.uses_music_reaction:
                pose = pose.combined(music_reactive_pose(
                    source.music_reactive_effect, music_level,
                    source.music_reactive_strength, music_reactive_extent(source),
                ))
            overridden = motion_pose_overrides is not None and source.id in motion_pose_overrides
            compiled_pose = None
            if not overridden and has_custom_motion(source) and compiled_plan is not None:
                from app.animation.custom_motion_render import CustomMotionRenderBinding, motion_windows
                project_sources = [item.source for item in scene.items() if isinstance(item, SourceItem) and item.source.visible]
                motion_binding = CustomMotionRenderBinding(source, motion_windows(source, compiled_plan, project_sources))
                compiled_pose = motion_binding.pose(global_seconds)
            pose = compose_source_edge_pose(
                source, edge, pose, compiled=compiled_plan is not None,
                compiled_pose=compiled_pose,
                override=motion_pose_overrides[source.id] if overridden else None,
            )
            if not pose.is_identity or key_values:
                original_transforms.append((
                    graphics_item, graphics_item.pos(), graphics_item.scale(),
                    graphics_item.rotation(), graphics_item.opacity(),
                    graphics_item.transform(),
                ))
                graphics_item._suppress_position_sync = True
                # Relative to the current placement, so a Now Playing exit
                # (applied above) and this pose compose instead of replacing.
                graphics_item.setOpacity(graphics_item.opacity() * pose.opacity)
                graphics_item.setScale(graphics_item.scale() * pose.scale)
                graphics_item.setRotation(graphics_item.rotation() + pose.rotation)
                graphics_item.setPos(
                    graphics_item.pos().x() + pose.dx, graphics_item.pos().y() + pose.dy,
                )
                if key_values:
                    transform = resolve_keyframe_transform(source, key_values)
                    graphics_item.setPos(graphics_item.x() + transform.x - source.x,
                                         graphics_item.y() + transform.y - source.y)
                    if "scale" in key_values:
                        graphics_item.setScale(graphics_item.scale() * transform.scale / source.scale
                                               if source.scale else transform.scale * pose.scale)
                    graphics_item.setRotation(graphics_item.rotation() + transform.rotation - source.rotation)
                    if "opacity" in key_values:
                        original_keyframe_opacity.append((source, source.opacity))
                        source.opacity = transform.opacity
                if pose.scale_x != 1.0:
                    center_x = source.width / 2.0
                    graphics_item.setTransform(
                        QTransform().translate(center_x, 0.0).scale(pose.scale_x, 1.0)
                        .translate(-center_x, 0.0),
                    )
            if state_type_costs is not None:
                bucket = state_type_costs.setdefault(
                    source.source_type.value, {"calls": 0, "seconds": 0.0},
                )
                bucket["calls"] += 1
                bucket["seconds"] += monotonic() - state_item_started
        if render_metrics is not None:
            render_metrics["state_setup_seconds"] = monotonic() - phase_started
            if state_type_costs is not None:
                render_metrics["state_source_type_costs"] = state_type_costs
                render_metrics["state_detail_costs"] = state_detail_costs
            phase_started = monotonic()
        try:
            if render_prepared_band is not None:
                layer = render_prepared_band()
                if layer is not None:
                    if render_metrics is not None:
                        render_metrics["paint_stage_seconds"] = monotonic() - phase_started
                    return layer
            effective_capture_rect = capture_rect
            used_partial_render = False
            if compact_preview_band and transparent and capture_rect is None:
                candidate = CanvasSnapshot._dynamic_band_capture_rect(
                    scene, z_min, z_max,
                    transformed_preview=True, source_items=source_items,
                )
                if candidate is not None:
                    effective_capture_rect = CanvasSnapshot.align_preview_crop(
                        candidate, scene.artboard_rect, output_scale, tile=32,
                    )
            if partial_render and transparent and capture_rect is None:
                candidate = CanvasSnapshot._dynamic_band_capture_rect(
                    scene, z_min, z_max,
                )
                artboard = scene.artboard_rect
                if candidate is not None:
                    artboard_area = max(1.0, artboard.width() * artboard.height())
                    candidate_area = candidate.width() * candidate.height()
                    # A near-full crop adds a blit without materially reducing
                    # scene painting. Keep the established full render there.
                    if candidate_area < artboard_area * 0.9:
                        # Native D3D11 exports require the cropped QImage
                        # to expand to the same full-frame output pixel grid.
                        # Existing FFmpeg capture semantics remain unchanged.
                        effective_capture_rect = (
                            CanvasSnapshot.align_preview_crop(
                                candidate, artboard, output_scale, tile=1,
                            ) if partial_render_pixel_aligned else candidate
                        )
                        used_partial_render = True
            capture_stage_metrics = (
                {} if profile_capture_paint and render_metrics is not None else None
            )
            captured = CanvasSnapshot.capture(
                scene, output_scale, z_min=z_min, z_max=z_max, transparent=transparent,
                image_buffer=(None if used_partial_render else image_buffer),
                capture_rect=effective_capture_rect,
                **({"background_image": background_image} if background_image is not None else {}),
                **({"capture_stage_metrics": capture_stage_metrics}
                   if capture_stage_metrics is not None else {}),
            )
            if (used_partial_render and effective_capture_rect is not None
                    and not partial_render_keep_cropped):
                captured = CanvasSnapshot._expand_partial_capture(
                    captured,
                    effective_capture_rect,
                    scene.artboard_rect,
                    output_scale,
                )
            if render_metrics is not None:
                if capture_stage_metrics is not None:
                    render_metrics["capture_stage_costs"] = capture_stage_metrics
                render_metrics["partial_render"] = used_partial_render
                render_metrics["capture_rect"] = effective_capture_rect
                render_metrics["paint_stage_seconds"] = monotonic() - phase_started
            return captured
        finally:
            restore_started = monotonic() if render_metrics is not None else None
            for item, opacity in original_editor_poses:
                item._editor_keyframe_opacity = opacity
            for source, opacity in original_keyframe_opacity:
                source.opacity = opacity
            for graphics_item, color in original_shadow_colors:
                graphics_item.source.shadow.color = color
                graphics_item.update()
            for graphics_item, level, current_line in original_music_levels:
                graphics_item._music_reaction_level = level
                graphics_item._music_preview_current_line = current_line
                graphics_item.update()
            for graphics_item, colors, gradient_colors in original_personal_colors:
                for field, value in colors.items():
                    setattr(graphics_item.source, field, value)
                if gradient_colors is not None:
                    graphics_item.source.gradient.start_color = gradient_colors[0]
                    graphics_item.source.gradient.end_color = gradient_colors[1]
                graphics_item.update()
            for graphics_item, frame, resolved_dur, info, cover, orig_label in original_cards:
                graphics_item.karaoke_cover = cover
                graphics_item.karaoke_info = info
                graphics_item.now_playing_frame = frame
                graphics_item.now_playing_resolved_duration = resolved_dur
                graphics_item.source.now_playing_label = orig_label
            for graphics_item, cycle_transition in original_text_cycles:
                graphics_item._text_cycle_transition = cycle_transition
            for graphics_item, text in original_text:
                graphics_item.source.text = text
                graphics_item.update()
            for graphics_item, current_line, line_count, rows in original_subtitle_lines:
                graphics_item._karaoke_rows = rows
                graphics_item.source.subtitle_current_line = current_line
                graphics_item.source.subtitle_current_line_count = line_count
                graphics_item.update()
            for graphics_item, scroll_offset in original_subtitle_offsets:
                graphics_item.source.subtitle_scroll_offset = scroll_offset
                graphics_item.update()
            for graphics_item, progress in original_subtitle_transitions:
                graphics_item._subtitle_transition_progress = progress
                graphics_item.update()
            for graphics_item, indices in original_subtitle_style_indices:
                graphics_item._subtitle_line_style_indices = indices
                graphics_item.update()
            for (graphics_item, raw, layout, intro_state, word_reveal, word_highlight_ranges, active_words, row_fades,
                 overlap_prior_rows, overlap_camera_shift, overlap_docked_extent, overlap_row_poses, overlap_row_blends, overlap_cue_ids,
                 gap_unblurred, before_first,
                 blur_restore_lines, blur_restore_progress, prefetch_line_count, prefetch_progress,
                 prefetch_entry_line_count, strip_window) in original_subtitle_motion:
                graphics_item._subtitle_transition_raw = raw
                graphics_item._subtitle_cue_layout = layout
                graphics_item._subtitle_intro_state = intro_state
                graphics_item._subtitle_word_reveal = word_reveal
                graphics_item._subtitle_word_highlight_ranges = word_highlight_ranges
                graphics_item._subtitle_timed_words = active_words
                graphics_item._subtitle_row_fades = row_fades
                graphics_item._subtitle_overlap_prior_rows = overlap_prior_rows
                graphics_item._subtitle_overlap_camera_shift = overlap_camera_shift
                graphics_item._subtitle_overlap_docked_extent = overlap_docked_extent
                graphics_item._subtitle_overlap_row_poses = overlap_row_poses
                graphics_item._subtitle_overlap_row_blends = overlap_row_blends
                graphics_item._subtitle_overlap_cue_ids = overlap_cue_ids
                graphics_item._subtitle_gap_unblurred = gap_unblurred
                graphics_item._subtitle_before_first = before_first
                graphics_item._subtitle_blur_restore_lines = blur_restore_lines
                graphics_item._subtitle_blur_restore_progress = blur_restore_progress
                graphics_item._subtitle_prefetch_line_count = prefetch_line_count
                graphics_item._subtitle_prefetch_progress = prefetch_progress
                graphics_item._subtitle_prefetch_entry_line_count = prefetch_entry_line_count
                graphics_item._subtitle_strip_window = strip_window
                graphics_item.update()
            for (
                graphics_item, anchor_line, anchor_count, previous_line_count,
                leaving_line_count, entering_line_count, emphasis,
                previous_emphasis, incoming_visible,
            ) in original_subtitle_anchors:
                graphics_item._subtitle_anchor_line = anchor_line
                graphics_item._subtitle_anchor_line_count = anchor_count
                graphics_item._subtitle_previous_line_count = previous_line_count
                graphics_item._subtitle_leaving_line_count = leaving_line_count
                graphics_item._subtitle_entering_line_count = entering_line_count
                graphics_item._subtitle_emphasis = emphasis
                graphics_item._subtitle_previous_emphasis = previous_emphasis
                graphics_item._subtitle_incoming_visible = incoming_visible
                graphics_item.update()
            for graphics_item, current_row in original_track_list_rows:
                graphics_item.source.track_list_current_row = current_row
                graphics_item.update()
            for graphics_item, progress in original_progress:
                graphics_item.source.progress_value = progress
                graphics_item.update()
            for graphics_item, pixmap in original_covers:
                graphics_item._pixmap = pixmap
                graphics_item.update()
            for graphics_item, angle, label in original_discs:
                graphics_item._disc_angle = angle
                graphics_item._disc_label = label
                graphics_item.update()
            for graphics_item, pixmap in original_backgrounds:
                graphics_item._pixmap = pixmap
                graphics_item.update()
            for graphics_item, visible in original_visibility:
                graphics_item.setVisible(visible)
            keyframe_context.close()
            for item in original_sync_flags:
                item._suppress_position_sync = True
            for item, source in original_editor_sources:
                item.prepareGeometryChange()
                item.source = source
                item._sync_transform_origin()
            # Newest first: an item changed twice ends on its oldest state.
            for (
                graphics_item, position, scale, rotation, opacity, transform,
            ) in reversed(original_transforms):
                graphics_item.setPos(position)
                graphics_item.setScale(scale)
                graphics_item.setRotation(rotation)
                graphics_item.setOpacity(opacity)
                graphics_item.setTransform(transform)
            for item, suppressed in original_sync_flags.items():
                item._suppress_position_sync = suppressed
            if render_metrics is not None:
                render_metrics["state_restore_seconds"] = monotonic() - restore_started
