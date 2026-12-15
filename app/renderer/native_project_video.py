"""Plan native video commands on the same clock as preview and export.

Each visible video source keeps its own media clock. The same file used by
two sources, or by one source at two different speeds, is a separate decoder
asset so neither clock seeks the other. Files are opened when a frame asks
for them. The whole file is not decoded into memory up front.
"""
from concurrent.futures import CancelledError
from dataclasses import dataclass
from fractions import Fraction
import json
from math import ceil, cos, floor, radians, sin
from pathlib import Path
import subprocess

from PySide6.QtCore import QRectF
from PySide6.QtGui import QColor

from app.animation.keyframes import curve_maximum, evaluate as evaluate_keyframes, resolve_keyframe_transform
from app.animation.curves import AnimationPose, source_loop_pose
from app.animation.custom_motion import CustomMotion, compose_source_edge_pose, has_custom_motion, motion_curves
from app.animation.custom_motion_render import CustomMotionRenderBinding
from app.preview.album_art import adjust_personal_color, extract_track_personal_color
from app.preview.frame_state import resolve_source_edge_animation
from app.models.source import LOOP_MOTIONS, SourceType
from app.preview.native_canvas_layer_packets import (
    MAX_NATIVE_VIDEO_ASSETS, NATIVE_VIDEO_MASK_SHAPES, NativeCanvasVideoLayer,
)
from app.renderer.ffmpeg_renderer import RenderCancelledError, RenderError
from app.renderer.native_video_sw_decoder import (
    normalize_video_to_sdr_cfr_h264, probe_video_stream, supports_sw_video_container,
)
from app.services.export_validation_service import _find_ffprobe
from app.utils.cancellable_subprocess import run_probe
from app.utils.source_decoration import frame_geometry
from app.video.frame_filter import box_blur_radius, video_filter_extent, video_filter_target
from app.video.timeline import (
    VideoClipOccurrence, build_video_occurrences, video_cycle_position, video_source_window,
)
from app.timeline.render_plan import visual_segments


# Windows Media Foundation's MPEG-4 file source supports all three
# containers. The actual stream still must pass the strict H.264 probe.
_NATIVE_VIDEO_SUFFIXES = frozenset({".mp4", ".mov", ".m4v"})


def video_preflight_reason(source):
    issues = native_video_setting_issues(source)
    detail = ", ".join(issues) if issues else "output geometry or scale"
    return (
        f"{source.name or source.id} [video; {source.id}]: "
        f"native_video_frame_provider_unavailable ({detail}). "
        "Use the existing FFmpeg export engine for the entire project."
    )


def _animated_keyframe_names(source):
    animation = source.keyframes
    groups = [animation.global_curves, *animation.single_track_curves.values(),
              *animation.per_track_curves.values()]
    return {name for curves in groups for name, points in curves.items() if points}


_NATIVE_VIDEO_KEYFRAMES = {"x", "y", "scale", "rotation", "opacity"}
_TRANSFORM_KEYFRAMES = {"x", "y", "scale", "rotation"}


def video_keyframes_fit_native(source):
    """Transform and opacity may change every frame. Other animated fields still fail closed."""
    # The shared evaluator keeps legacy curves saved but inactive during
    # Custom entrance/exit. Do not reject inactive properties.
    if has_custom_motion(source) or not source.keyframes.animated:
        return True
    return _animated_keyframe_names(source) <= _NATIVE_VIDEO_KEYFRAMES


def _wrap_rotation(degrees):
    """Fold an evaluated angle into the packet range without changing its pose."""
    wrapped = (float(degrees) + 180.0) % 360.0 - 180.0
    return 180.0 if wrapped == -180.0 else wrapped


@dataclass(frozen=True, slots=True)
class VideoRenderPose:
    """Effective video pose at one presentation instant.

    Preview and export both read this from ``keyframes.evaluate``. Rust receives
    the evaluated placement; it does not implement a second interpolation.
    """

    x: float
    y: float
    scale: float
    rotation: float
    opacity: float


def resolved_video_pose(source, seconds, track_id="", local_seconds=None):
    values = evaluate_keyframes(source, seconds, track_id, local_seconds)
    transform = resolve_keyframe_transform(source, values)
    return VideoRenderPose(
        x=float(transform.x),
        y=float(transform.y),
        scale=float(transform.scale),
        rotation=_wrap_rotation(transform.rotation),
        opacity=max(0.0, min(1.0, float(transform.opacity))),
    )


def resolved_video_opacity(source, seconds, track_id="", local_seconds=None):
    return resolved_video_pose(source, seconds, track_id, local_seconds).opacity


def _frame_supported(source):
    """The framed path implements solid fill/gradient, outline, video and stroke."""
    if not source.frame_width:
        return True
    return (
        QColor(source.fill_color).isValid()
        and QColor(source.frame_color).isValid()
    )


def _frame_parameters(source, width, height, scale):
    """Resolve the same clamped inside stroke as Qt, in output pixels."""
    if not source.frame_width:
        return 0.0, 0.0, (0.0, 0.0, 0.0, 0.0)
    box, stroke = frame_geometry(QRectF(0, 0, width, height),
                                 source.frame_width * scale, source.frame_inset * scale)
    if stroke <= 0:
        return 0.0, 0.0, (0.0, 0.0, 0.0, 0.0)
    inset = max(0.0, box.left() - stroke / 2)
    return float(stroke), float(inset), tuple(QColor(source.frame_color).getRgbF())


def _blur_supported(source):
    if not source.blur:
        return True
    # Qt's keyframe_source/resolved_source deliberately leave source.scale
    # unchanged: the animated scale is applied to the graphics item, not
    # to its video filter request. Keep the per-asset decode/filter extent
    # at base scale and animate only the destination geometry.
    return 0 < source.blur <= 40 and source.image_fit_mode in {"stretch", "cover", "contain"}


def _shadow_supported(source):
    if not source.shadow.enabled:
        return True
    shadow = source.shadow
    return (
        QColor(source.fill_color).isValid()
        and QColor(shadow.color).isValid()
        and 0 <= shadow.opacity <= 1 and 0 <= shadow.blur_radius <= 50
        and -100 <= shadow.offset_x <= 100 and -100 <= shadow.offset_y <= 100
    )


def _shadow_parameters(source, scale, *, shadow_color_override=None):
    if source is None or not source.shadow.enabled:
        return (0.0, 0.0, 0.0), (0.0,) * 4
    shadow = source.shadow
    r, g, b, a = QColor(shadow_color_override or shadow.color).getRgbF()
    return (shadow.offset_x * scale, shadow.offset_y * scale,
            max(0.0, shadow.blur_radius * 0.18 * scale)), (r, g, b, a * shadow.opacity)


# Built-in edge poses plus Custom's compiled hold/binding contract.
_NATIVE_VIDEO_EDGE_STYLES = frozenset({
    "none", "fade", "slide_left", "slide_right", "slide_up", "slide_down",
    "zoom", "zoom_out", "pop", "rotate", "rise", "bounce", "drop", "spin", "swing", "flip", "custom",
})


def has_video_edge_motion(source):
    return source.animation_in != "none" or source.animation_out != "none"


def video_has_window(source):
    return source.timeline_start > 0.0 or source.timeline_duration > 0.0


def _edge_supported(source):
    if source.animation_in not in _NATIVE_VIDEO_EDGE_STYLES or source.animation_out not in _NATIVE_VIDEO_EDGE_STYLES:
        return False
    if not has_video_edge_motion(source):
        return True
    # A fading video needs the same per-draw fill/texture alpha as Qt.
    return (
        QColor(source.fill_color).isValid()
        and 0 <= source.animation_in_duration <= 86400
        and 0 <= source.animation_out_duration <= 86400
    )


def video_edge_pose(source, seconds, frame_state=None, *, custom_binding=None):
    """Same compiled custom hold and preset composition as CanvasSnapshot."""
    if not has_video_edge_motion(source):
        return AnimationPose()
    if video_has_window(source):
        edge = resolve_source_edge_animation(
            source, seconds, None, elapsed_seconds=0.0, track_duration=0.0,
        )
    else:
        if frame_state is None:
            raise RenderError("Native video track edge requires the compiled frame state")
        edge = resolve_source_edge_animation(
            source, seconds, frame_state["animation_phase"],
            elapsed_seconds=frame_state["track_elapsed_seconds"],
            track_duration=frame_state["track"].duration_seconds,
            phase_progress=frame_state["animation_progress"],
            phase_duration=frame_state["animation_phase_duration"],
            junction=frame_state.get("junction"),
        )
    compiled_pose = None
    if has_custom_motion(source):
        if custom_binding is None:
            raise RenderError("Native video custom motion requires the compiled binding")
        compiled_pose = custom_binding.pose(seconds)
    return compose_source_edge_pose(
        source, edge, AnimationPose(), compiled=True, compiled_pose=compiled_pose,
    )


def has_video_loop_motion(source):
    return source.loop_motion != "none" and source.loop_motion_amount > 0.0


def _loop_supported(source):
    if source.loop_motion not in LOOP_MOTIONS:
        return False
    if source.loop_motion == "none":
        return True
    if not (0.2 <= source.loop_motion_period <= 60.0
            and 0.0 <= source.loop_motion_amount <= 5.0):
        return False
    if not has_video_loop_motion(source):
        return True
    # Like edge motion, use separate Qt-style draws rather than applying
    # the animated opacity to a flattened fill/texture.
    return (
        not source.uses_tempo_sync
        and QColor(source.fill_color).isValid()
    )


def video_motion_pose(source, seconds, frame_state=None, *, custom_binding=None):
    """Compose the same absolute-time idle pose and edge pose as Qt."""
    loop = source_loop_pose(source, seconds, 0.0, None)
    return video_edge_pose(source, seconds, frame_state,
                           custom_binding=custom_binding).combined(loop)


def _loop_scale_peak(source):
    if not has_video_loop_motion(source):
        return 1.0
    return 1.0 + {
        "breathe": 0.035, "pulse": 0.06, "wobble": 0.02,
    }.get(source.loop_motion, 0.0) * source.loop_motion_amount


def supports_native_video(source):
    """Return whether this source can take the GPU decoder path.

    Timeline mode needs at least one file. Track mode reads files from the
    playlist, so a source list may be empty. Several files and several video
    sources are scheduled independently. Effects the GPU video shader does not
    draw yet still fail closed instead of being dropped.
    """
    return not native_video_setting_issues(source)


def _fit_mode_supported(source):
    return source.image_fit_mode in {"stretch", "cover", "contain"}


def _contain_decode_size(source_size, max_box):
    """Aspect-preserving even decoder dimensions fitting inside ``max_box``."""
    src_w, src_h = source_size
    max_w, max_h = max_box
    if src_w <= 0 or src_h <= 0 or max_w <= 0 or max_h <= 0:
        return (max(8, max_w - max_w % 2), max(8, max_h - max_h % 2))
    ratio = src_w / src_h
    if ratio > max_w / max_h:
        w = max_w
        h = max(8, round(w / ratio))
    else:
        h = max_h
        w = max(8, round(h * ratio))
    w = max(8, min(3840, w + w % 2))
    h = max(8, min(3840, h + h % 2))
    while w * h > 3840 * 2160 and (w > 8 or h > 8):
        w = max(8, (w - 2))
        h = max(8, (h - 2))
    return (w, h)


def _contain_inner_rect(rect, src_w, src_h):
    """Aspect-preserving contain rect inside ``rect``, matching base.py."""
    x, y, w, h = rect
    if src_w <= 0 or src_h <= 0 or w <= 0 or h <= 0:
        return rect
    ratio = src_w / src_h
    rect_ratio = w / h
    if ratio > rect_ratio:
        inner_w = w
        inner_h = max(8, round(w / ratio))
        inner_x = x
        inner_y = round(y + (h - inner_h) / 2)
    else:
        inner_h = h
        inner_w = max(8, round(h * ratio))
        inner_x = round(x + (w - inner_w) / 2)
        inner_y = y
    return (inner_x, inner_y, inner_w, inner_h)


def native_video_setting_issues(source):
    """Name the actual rejected settings; keep the existing support contract."""
    if source.video_timing_mode not in {"timeline", "track"}:
        return ("video timing mode",)
    if source.video_timing_mode == "timeline" and not source.video_paths:
        return ("missing timeline video files",)
    checks = (
        ("repeat mode", source.video_repeat_mode in {"once", "loop_one", "sequence", "random"}),
        ("video audio", source.video_muted),
        ("playback speed", 0.05 <= source.video_speed <= 5.0),
        ("fit mode", _fit_mode_supported(source)),
        ("loop motion", _loop_supported(source)),
        ("entrance/exit motion", _edge_supported(source)),
        ("mask", source.mask_shape in NATIVE_VIDEO_MASK_SHAPES),
        ("keyframes", video_keyframes_fit_native(source)),
        ("frame decoration", _frame_supported(source)),
        ("blur", _blur_supported(source)),
        ("shadow", _shadow_supported(source)),
        ("music reaction", not (source.music_reactive_enabled or source.uses_bass_reaction)),
        ("brightness", -100.0 <= source.brightness <= 100.0),
        ("contrast", -100.0 <= source.contrast <= 100.0),
        ("rotation", -360.0 <= source.rotation <= 360.0),
        ("saturation", 0.0 <= source.video_saturation <= 3.0),
    )
    return tuple(name for name, supported in checks if not supported)


@dataclass(frozen=True, slots=True)
class NativeVideoAsset:
    """One decoder input. The index is the worker `--video-source` position."""

    index: int
    path: Path
    duration: float
    filter_size: tuple[int, int] | None = None
    source_size: tuple[int, int] | None = None


@dataclass(frozen=True, slots=True)
class NativeVideoSource:
    index: int
    path: Path
    duration: float
    occurrence: VideoClipOccurrence | None
    occurrences: tuple[VideoClipOccurrence, ...]
    assets: tuple[NativeVideoAsset, ...]
    rect: tuple[int, int, int, int]
    clip: tuple[int, int, int, int]
    speed: float
    opacity: float
    crop: bool
    flip_horizontal: bool
    flip_vertical: bool
    border_radius: float
    saturation: float
    brightness: float
    contrast: float
    rotation: float
    source: object
    output_scale: float
    canvas: tuple[int, int]
    drawable: bool
    transform_animated: bool
    opacity_animated: bool
    decode_size: tuple[int, int]
    custom_binding: CustomMotionRenderBinding | None = None

    def layer_at(self, seconds, track_id="", local_seconds=None, *, frame_state=None):
        occurrence = next((
            item for item in self.occurrences
            if item.timeline_start - 1e-9 <= seconds
            < item.timeline_start + item.duration_seconds - 1e-9
        ), None)
        media_time = None
        media_limit = None
        asset = self.index
        decode_size = self.decode_size
        selected = None
        if occurrence is not None:
            selected = next(item for item in self.assets if str(item.path) == occurrence.path)
            asset = selected.index
            if selected.filter_size is not None:
                decode_size = selected.filter_size
            elapsed = max(0.0, seconds - occurrence.timeline_start) * self.speed
            if occurrence.loop_media:
                _, elapsed = video_cycle_position(elapsed, selected.duration)
            else:
                media_limit = round(occurrence.duration_seconds * self.speed * 10_000_000)
            media_time = round((occurrence.media_start_seconds + elapsed) * 10_000_000)
        rect, clip, rotation, radius, opacity = (
            self.rect, self.clip, self.rotation, self.border_radius, self.opacity,
        )
        is_contain = self.source.image_fit_mode == "contain"
        if is_contain and selected is not None and selected.source_size is not None and selected.filter_size is None:
            decode_size = _contain_decode_size(selected.source_size, decode_size)
        drawable = self.drawable
        frame_scale = self.source.scale * self.output_scale
        motion = video_motion_pose(self.source, seconds, frame_state, custom_binding=self.custom_binding)
        if self.transform_animated or self.opacity_animated or not motion.is_identity:
            pose = resolved_video_pose(self.source, seconds, track_id, local_seconds)
            opacity = pose.opacity * motion.opacity
            if self.transform_animated or not motion.is_identity:
                scale = pose.scale * motion.scale
                rotation = _wrap_rotation(pose.rotation + motion.rotation)
                rect, clip = placement_for(
                    pose.x + motion.dx, pose.y + motion.dy, self.source.width, self.source.height, scale,
                    rotation, self.output_scale, self.canvas, source=self.source, scale_x=motion.scale_x,
                )
                if not video_content_fits(rect):
                    raise RenderError(video_scale_keyframe_reason(self.source, self.output_scale)
                                      or video_preflight_reason(self.source))
                frame_scale = scale * self.output_scale
                radius = max(0.0, min(
                    self.source.border_radius * frame_scale,
                    min(rect[2], rect[3]) / 2,
                ))
                drawable = clip is not None
                if clip is None:
                    clip = self.clip
        if not drawable:
            media_time = None
            media_limit = None
        x, y, w, h = rect
        if not drawable:
            # Hidden geometry need not fit the signed packet coordinate bound.
            x, y = 0, 0
        stroke, inset, rgba = _frame_parameters(self.source, w, h, frame_scale)
        # Resolve track personal color when enabled (matches canvas_snapshot.py).
        fill_color_str = self.source.fill_color
        grad_enabled = bool(self.source.gradient.enabled)
        grad_start_str = self.source.gradient.start_color
        grad_end_str = self.source.gradient.end_color
        shadow_color_str = self.source.shadow.color
        if self.source.uses_personal_color and frame_state is not None:
            track = frame_state.get("track")
            if track is not None:
                pcolor = extract_track_personal_color(track.file_path, track.cover_path)
                if pcolor.isValid():
                    if self.source.personal_color_enabled:
                        fill_color_str = adjust_personal_color(
                            pcolor, fill_color_str,
                            brightness=self.source.personal_color_brightness,
                            saturation=self.source.personal_color_saturation,
                            hue_shift=self.source.personal_color_hue_shift,
                            strength=self.source.personal_color_strength,
                        )
                        if grad_enabled:
                            grad_start_str = adjust_personal_color(
                                pcolor, grad_start_str,
                                brightness=self.source.personal_color_brightness,
                                saturation=self.source.personal_color_saturation,
                                hue_shift=self.source.personal_color_hue_shift,
                                strength=self.source.personal_color_strength,
                            )
                            grad_end_str = adjust_personal_color(
                                pcolor, grad_end_str,
                                brightness=self.source.personal_color_brightness,
                                saturation=self.source.personal_color_saturation,
                                hue_shift=self.source.personal_color_hue_shift,
                                strength=self.source.personal_color_strength,
                            )
                    if self.source.shadow.enabled and self.source.shadow.personal_color_enabled:
                        shadow_color_str = adjust_personal_color(
                            pcolor, shadow_color_str,
                            brightness=self.source.shadow.personal_color_brightness,
                            saturation=self.source.shadow.personal_color_saturation,
                            hue_shift=self.source.shadow.personal_color_hue_shift,
                            strength=self.source.shadow.personal_color_strength,
                        )
        outline_width = float(self.source.outline_width * frame_scale) if self.source.outline_width > 0 else 0.0
        outline_rgba = tuple(QColor(self.source.outline_color).getRgbF()) if outline_width > 0 else (0.0,) * 4
        # Qt paints shadow, fill/gradient, outline, video and stroke with the evaluated
        # item opacity separately. Precompose these draws, then use outer opacity 1.
        separate_draws = bool(
            self.source.frame_width or self.source.shadow.enabled
            or grad_enabled or outline_width > 0.0 or is_contain
            or has_video_edge_motion(self.source) or has_video_loop_motion(self.source)
        )
        draw_opacity = opacity if separate_draws else 1.0
        fill_rgba = tuple(QColor(fill_color_str).getRgbF()) if separate_draws else (0.0,) * 4
        grad_start_rgba = tuple(QColor(grad_start_str).getRgbF()) if grad_enabled else (0.0,) * 4
        grad_end_rgba = tuple(QColor(grad_end_str).getRgbF()) if grad_enabled else (0.0,) * 4
        grad_angle = float(self.source.gradient.angle) if grad_enabled else 0.0
        shadow_geometry, shadow_rgba = _shadow_parameters(
            self.source, frame_scale, shadow_color_override=shadow_color_str,
        )
        return NativeCanvasVideoLayer(
            "pending", 1, 1, b"", 1.0 if separate_draws else opacity, clip=clip,
            asset=asset, media_time=media_time, media_limit=media_limit, crop=self.crop,
            flip_horizontal=self.flip_horizontal, flip_vertical=self.flip_vertical,
            border_radius=radius,
            saturation=self.saturation,
            brightness=self.brightness, contrast=self.contrast, rotation=rotation,
            origin_x=x, origin_y=y, content_width=w, content_height=h,
            decode_width=decode_size[0], decode_height=decode_size[1],
            mask_shape=self.source.mask_shape,
            frame_width=stroke, frame_inset=inset, frame_rgba=rgba,
            frame_draw_opacity=draw_opacity, frame_fill_rgba=fill_rgba,
            blur_radius=box_blur_radius(self.source.blur),
            shadow_geometry=shadow_geometry, shadow_rgba=shadow_rgba, scale_x=motion.scale_x,
            contain=is_contain,
            gradient_start_rgba=grad_start_rgba,
            gradient_end_rgba=grad_end_rgba,
            gradient_angle=grad_angle,
            outline_width=outline_width,
            outline_rgba=outline_rgba,
        )


def native_video_asset_paths(sources) -> tuple[Path, ...]:
    """Worker input list, in the asset index order shared by every packet."""
    indexed = [
        (asset.index, asset.path)
        for source in sources
        for asset in getattr(source, "assets", ())
    ]
    indexed.sort()
    if [index for index, _path in indexed] != list(range(len(indexed))):
        raise RenderError("Native video asset indices are not contiguous")
    return tuple(path for _index, path in indexed)


def content_rect(x, y, item_width, item_height, item_scale, output_scale):
    """Unrotated content box. Scale is anchored at the item centre, as in preview."""
    width, height = max(8, round(item_width * item_scale)), max(8, round(item_height * item_scale))
    left = round(x + (item_width - width) / 2)
    top = round(y + (item_height - height) / 2)
    return (
        round(left * output_scale), round(top * output_scale),
        max(8, round(width * output_scale)), max(8, round(height * output_scale)),
    )


def native_video_rect(source, scale):
    return content_rect(source.x, source.y, source.width, source.height, source.scale, scale)


def _rotated_bounds(rect, rotation):
    x, y, width, height = rect
    if abs(rotation) < 1e-3:
        return (x, y, x + width, y + height)
    angle = radians(rotation)
    cosine, sine = cos(angle), sin(angle)
    center_x, center_y = x + width / 2, y + height / 2
    corners = []
    for local_x, local_y in ((0, 0), (width, 0), (width, height), (0, height)):
        offset_x, offset_y = local_x - width / 2, local_y - height / 2
        corners.append((
            _snap_pixel(center_x + offset_x * cosine - offset_y * sine),
            _snap_pixel(center_y + offset_x * sine + offset_y * cosine),
        ))
    left = floor(min(point[0] for point in corners))
    top = floor(min(point[1] for point in corners))
    right = ceil(max(point[0] for point in corners))
    bottom = ceil(max(point[1] for point in corners))
    left -= left % 2
    top -= top % 2
    if right % 2:
        right += 1
    if bottom % 2:
        bottom += 1
    return (left, top, right, bottom)


def _clip_even(left, top, right, bottom, canvas_width, canvas_height):
    """Enclose the visible intersection on the even grid, without losing edge pixels."""
    left, top = max(0, left), max(0, top)
    right, bottom = min(canvas_width, right), min(canvas_height, bottom)
    if right <= left or bottom <= top:
        return None
    return (left - left % 2, top - top % 2,
            min(canvas_width, right + right % 2),
            min(canvas_height, bottom + bottom % 2))


def _placeholder_clip(canvas):
    width, height = canvas
    span_w = width if width < 8 else 8
    span_h = height if height < 8 else 8
    span_w -= span_w % 2
    span_h -= span_h % 2
    if span_w < 2 or span_h < 2:
        raise RenderError("Native video canvas is too small to place a clipped source")
    return (0, 0, span_w, span_h)


def _snap_pixel(value):
    nearest = round(value)
    return nearest if abs(value - nearest) < 1e-4 else value


def placement_for(x, y, item_width, item_height, item_scale, rotation, output_scale, canvas, *, source=None, scale_x=1.0):
    """Content box plus the canvas clip, including the transformed shadow and outline."""
    rect = content_rect(x, y, item_width, item_height, item_scale, output_scale)
    outline_pad = (
        ceil(source.outline_width * item_scale * output_scale / 2.0)
        if source is not None and getattr(source, "outline_width", 0.0) > 0.0
        else 0
    )
    if outline_pad > 0:
        rx, ry, rw, rh = rect
        left, top, right, bottom = _rotated_bounds(
            (rx - outline_pad, ry - outline_pad, rw + 2 * outline_pad, rh + 2 * outline_pad),
            rotation,
        )
    else:
        left, top, right, bottom = _rotated_bounds(rect, rotation)
    (dx, dy, spread), rgba = _shadow_parameters(source, item_scale * output_scale)
    if rgba[3] > 0:
        # Mirror the shadow offset in source space, then rotate around the
        # CONTENT centre (not the shadow's displaced centre).
        if source.flip_horizontal:
            dx = -dx
        if source.flip_vertical:
            dy = -dy
        angle = radians(rotation)
        sx, sy = dx*cos(angle)-dy*sin(angle), dx*sin(angle)+dy*cos(angle)
        rx, ry, rw, rh = rect
        bounds = _rotated_bounds((rx+sx-spread, ry+sy-spread,
                                  rw+2*spread, rh+2*spread), rotation)
        left, top = min(left, floor(bounds[0])), min(top, floor(bounds[1]))
        right, bottom = max(right, ceil(bounds[2])), max(bottom, ceil(bounds[3]))
    if scale_x != 1.0:
        # QGraphicsItem base transform is the centred horizontal squeeze;
        # its rotation/scale are composed inside that transform. Preserve
        # the uncompressed local dimensions and squeeze the rotated bounds.
        center_x = rect[0] + rect[2] / 2
        left = floor(_snap_pixel(center_x + (left-center_x)*scale_x))
        right = ceil(_snap_pixel(center_x + (right-center_x)*scale_x))
    canvas_width, canvas_height = canvas
    return rect, _clip_even(left, top, right, bottom, canvas_width, canvas_height)


def video_placement(source, scale, canvas):
    """Return the unrotated content box and the even draw clip.

    Rotation uses the same centre as the preview item. Content size, aspect
    and texture coordinates stay on that box. Only the draw clip is intersected
    with the canvas; a source fully outside the canvas draws nothing.
    """
    return placement_for(
        source.x, source.y, source.width, source.height, source.scale,
        source.rotation, scale, canvas, source=source,
    )


def video_content_fits(rect):
    _x, _y, width, height = rect
    return 8 <= width <= 3840 and 8 <= height <= 3840 and width * height <= 3840 * 2160


def video_decode_size(source, output_scale):
    """Reserve one even decoder target for the whole scale curve.

    Keep the per-frame content geometry independent of the GPU decode size.
    A zoom therefore does not reopen the media reader on each frame.
    """
    peak = source.scale
    if not has_custom_motion(source) and source.keyframes.animated and "scale" in _animated_keyframe_names(source):
        groups = [source.keyframes.global_curves, *source.keyframes.single_track_curves.values(),
                  *source.keyframes.per_track_curves.values()]
        for curves in groups:
            points = curves.get("scale")
            if points:
                # evaluate_keyframes clamps Bezier overshoot to the registry maximum.
                peak = max(peak, min(10.0, curve_maximum(points)))
    _, _, width, height = content_rect(source.x, source.y, source.width, source.height,
                                       peak, output_scale)
    return width + width % 2, height + height % 2


def video_scale_keyframe_reason(source, output_scale):
    """Reject a scale envelope larger than the supported placement."""
    width, height = video_decode_size(source, output_scale)
    # Custom interpolation may overshoot its keys; use the same curve
    # extrema and clamp as CustomMotion.at. A held intro can combine with
    # a preset exit, so multiply the conservative peak factors.
    custom_peak = 1.0
    for entering, style in ((True, source.animation_in), (False, source.animation_out)):
        if style == "custom":
            data = source.custom_intro_keyframes if entering else source.custom_outro_keyframes
            motion = data or CustomMotion.default(entering)
            custom_peak = max(custom_peak, min(10.0, curve_maximum(motion_curves(motion)["scale"])))
    preset_peak = 1.2 if {source.animation_in, source.animation_out} & {"zoom_out", "bounce"} else 1.0
    peak = custom_peak * preset_peak * _loop_scale_peak(source)
    if peak > 1.0:
        width, height = ceil(width * peak) + 2, ceil(height * peak) + 2
    if not (8 <= width <= 3840 and 8 <= height <= 3840 and width * height <= 3840 * 2160):
        return (
            f"{source.name or source.id} [video; {source.id}]: "
            "video scale exceeds the native 4K (3840×2160 / 2160×3840) decoder placement"
        )
    return None


def blur_filter_box(source, output_scale):
    """Base-scale filter request, as SourceItem._video_filter_key uses.

    Transform keyframes are evaluated separately in layer_at; the saved
    source scale remains unchanged in Qt's resolved_source. Do not reserve
    the animation's peak scale here or resize the decoder on every frame.
    """
    return video_filter_target(
        round(source.width * source.scale * output_scale),
        round(source.height * source.scale * output_scale),
    )


def _visibility_window(source, start, end):
    visible_start, visible_end = video_source_window(source, start, end)
    available = visible_end - visible_start
    if available <= 1e-6:
        return None
    return visible_start, available


def _source_windows(source, project, plan):
    """Timeline spans and the file list playing in each span."""
    if source.video_timing_mode == "timeline":
        window = _visibility_window(source, 0.0, plan.duration_seconds)
        if window is None or not source.video_paths:
            return []
        return [(list(source.video_paths), *window)]
    track_by_id = {track.id: track for track in project.playlist}
    windows = []
    for segment in visual_segments(plan):
        if segment.end <= segment.start:
            continue
        track = track_by_id.get(segment.track_id)
        if track is None or not track.video_paths:
            continue
        # segment.start is the visual handover, not the audio overlap start.
        window = _visibility_window(source, segment.start, segment.end)
        if window is None:
            continue
        windows.append((list(track.video_paths), *window))
    return windows


def _single_file_timeline_occurrences(source, path, duration, start, available):
    """Keep one looping command for a single timeline file.

    Sequence and random with one file already match ``resolve_video_position``
    when the command loops and the cycle limit shortens the span. Several files
    use ``build_video_occurrences`` instead, because each file is its own asset.
    """
    if source.video_repeat_mode in {"sequence", "random"}:
        if not source.video_cycle_unlimited:
            available = min(available, duration / source.video_speed * source.video_cycle_count)
        if available <= 0:
            return []
        return [VideoClipOccurrence(str(path), start, available, loop_media=True)]
    return build_video_occurrences(
        source, [str(path)], {str(path): duration}, start, available,
    )


def prepare_native_video_sources(
    project, plan, scale, ffmpeg, cancel, *, staging_dir: Path | None = None, target_fps: int = 30,
):
    sources = [source for source in project.sources
               if source.visible and source.source_type is SourceType.VIDEO]
    if not sources:
        return {}
    probe = _find_ffprobe(ffmpeg)
    if probe is None:
        raise RenderError("FFprobe is required to validate native H.264 video sources.")
    prepared, probed_cache = {}, {}
    registry = {}

    def register(source, raw_path):
        path = Path(raw_path).resolve()
        key = (source.id, str(path))
        if key in registry:
            return registry[key]
        if not path.is_file():
            raise RenderError(f"Native video requires a local video file: {path.name}")
        if staging_dir is None and path.suffix.lower() not in _NATIVE_VIDEO_SUFFIXES:
            raise RenderError(f"Native video requires a local H.264 MP4, MOV or M4V file: {path.name}")
        if staging_dir is not None and not supports_sw_video_container(path):
            raise RenderError(f"Unsupported video container for MotionCore: {path.name}")
        filter_box = blur_filter_box(source, scale) if source.blur else None
        cache_key = (path, filter_box, staging_dir is not None, target_fps, source.image_fit_mode == "contain")
        if cache_key not in probed_cache:
            if staging_dir is None and source.image_fit_mode != "contain":
                probed = (_probe_video(probe, path, cancel, filter_box=filter_box)
                          if filter_box is not None else _probe_video(probe, path, cancel))
                if filter_box is None:
                    duration, filter_size = probed, None
                else:
                    duration, filter_size = probed
                probed_cache[cache_key] = (path, duration, filter_size, None)
            else:
                info = probe_video_stream(probe, path, cancel)
                effective_path = path
                if not info.is_direct_dxva_compatible:
                    if staging_dir is None:
                        raise RenderError(
                            f"Native video requires one progressive SDR H.264 stream in {path.name}: "
                            "Unsupported video format or timing"
                        )
                    effective_path = normalize_video_to_sdr_cfr_h264(
                        ffmpeg, info, staging_dir, target_fps=target_fps, cancel=cancel,
                    )
                    info = probe_video_stream(probe, effective_path, cancel)
                filter_size = None
                if filter_box is not None:
                    fw, fh = video_filter_extent(info.width, info.height, *filter_box)
                    if not (8 <= fw <= 1920 and 8 <= fh <= 1920 and fw * fh <= 1920 * 1080 and fw % 2 == fh % 2 == 0):
                        raise RenderError(
                            f"Native video requires one progressive SDR H.264 stream in {path.name}: "
                            "Native blur requires even aspect-preserving filter dimensions of at least 8 pixels"
                        )
                    filter_size = (fw, fh)
                probed_cache[cache_key] = (effective_path, info.duration, filter_size, (info.width, info.height))
        effective_path, duration, filter_size, source_size = probed_cache[cache_key]
        if len(registry) >= MAX_NATIVE_VIDEO_ASSETS:
            raise RenderError(
                f"Native video supports at most {MAX_NATIVE_VIDEO_ASSETS} decoder inputs"
            )
        asset = NativeVideoAsset(len(registry), effective_path, duration, filter_size, source_size)
        registry[key] = asset
        return asset

    for source in sources:
        if not supports_native_video(source):
            raise RenderError(video_preflight_reason(source))
        reason = video_scale_keyframe_reason(source, scale)
        if reason:
            raise RenderError(reason)
        occurrences = []
        assets = []
        seen_assets = set()
        for raw_paths, start, available in _source_windows(source, project, plan):
            resolved = [register(source, raw) for raw in raw_paths]
            for asset in resolved:
                if asset.index not in seen_assets:
                    seen_assets.add(asset.index)
                    assets.append(asset)
            path_strings = [str(asset.path) for asset in resolved]
            local_durations = {str(asset.path): asset.duration for asset in resolved}
            if source.video_timing_mode == "timeline" and len(resolved) == 1:
                occurrences.extend(_single_file_timeline_occurrences(
                    source, resolved[0].path, resolved[0].duration, start, available,
                ))
            else:
                occurrences.extend(build_video_occurrences(
                    source, path_strings, local_durations, start, available,
                ))
        first = assets[0] if assets else None
        canvas = (round(project.canvas.width * scale), round(project.canvas.height * scale))
        reason = video_scale_keyframe_reason(source, scale)
        if reason:
            raise RenderError(reason)
        rect, clip = video_placement(source, scale, canvas)
        if not video_content_fits(rect):
            raise RenderError(video_preflight_reason(source))
        drawable = clip is not None
        names = (_animated_keyframe_names(source)
                 if source.keyframes.animated and not has_custom_motion(source) else set())
        prepared[source.id] = NativeVideoSource(
            first.index if first is not None else 0,
            first.path if first is not None else Path(),
            first.duration if first is not None else 0.0,
            next(iter(occurrences), None),
            tuple(occurrences),
            tuple(assets),
            rect, clip if drawable else _placeholder_clip(canvas),
            source.video_speed, source.opacity, source.image_fit_mode == "cover",
            source.flip_horizontal, source.flip_vertical,
            max(0.0, min(source.border_radius * source.scale * scale, min(rect[2:]) / 2)),
            0.0 if source.video_grayscale else source.video_saturation,
            source.brightness, source.contrast, source.rotation,
            source, scale, canvas, drawable,
            bool(names & _TRANSFORM_KEYFRAMES), "opacity" in names,
            (first.filter_size if first is not None else (8, 8))
            if source.blur else video_decode_size(source, scale),
            CustomMotionRenderBinding.build(source, plan, sources=project.sources)
            if has_custom_motion(source) else None,
        )
    return prepared


def _probe_video(probe, path, cancel, *, filter_box=None):
    try:
        result = run_probe([
            str(probe), "-v", "error", "-select_streams", "v",
            "-show_entries", "stream=codec_name,pix_fmt,width,height,sample_aspect_ratio,field_order,"
            "color_space,color_transfer,color_range,start_time,duration:stream_side_data=rotation",
            "-of", "json", str(path),
        ], cancel_event=cancel, timeout=15)
        if result.returncode:
            raise ValueError("Could not read media metadata")
        video, = json.loads(result.stdout)["streams"]
        width, height = video["width"], video["height"]
        duration = float(Fraction(video["duration"]))
        if not (
            video["codec_name"] == "h264" and video["pix_fmt"] in {"yuv420p", "yuvj420p"}
            and 0 < width <= 3840 and 0 < height <= 3840 and width * height <= 3840 * 2160 and width % 2 == height % 2 == 0
            and video.get("field_order") in (None, "unknown", "progressive")
            and video.get("sample_aspect_ratio") in (None, "N/A", "1:1")
            and video.get("color_space") in (None, "unknown", "bt709", "smpte170m", "bt470bg")
            and video.get("color_transfer") in (None, "unknown", "bt709", "smpte170m", "bt470bg")
            and video.get("color_range") in (None, "unknown", "tv", "pc")
            and all(item.get("rotation", 0) == 0 for item in video.get("side_data_list", ()))
            and abs(float(video.get("start_time", "0"))) < 1e-6
            and 0 < duration <= 86400
        ):
            raise ValueError("Unsupported video format or timing")
        if filter_box is not None:
            fw, fh = video_filter_extent(width, height, *filter_box)
            if not (8 <= fw <= 1920 and 8 <= fh <= 1920 and fw * fh <= 1920 * 1080 and fw % 2 == fh % 2 == 0):
                raise ValueError("Native blur requires even aspect-preserving filter dimensions of at least 8 pixels")
            return duration, (fw, fh)
        return duration
    except CancelledError as error:
        raise RenderCancelledError("Native GPU export was cancelled.") from error
    except (ValueError, TypeError, KeyError, ZeroDivisionError, OSError, subprocess.TimeoutExpired) as error:
        raise RenderError(f"Native video requires one progressive SDR H.264 stream in {path.name}: {error}") from error
