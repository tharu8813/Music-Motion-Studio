"""Prepare compact GPU bar-visualizer geometry from the shared CPU audio envelope."""
from collections.abc import Iterator, Sequence
from math import isfinite
from struct import Struct
from threading import Event

import numpy as np
from PySide6.QtGui import QColor

from app.animation.curves import ease_in_out_cubic
from app.preview.native_canvas_layer_packets import NativeCanvasRoundedRectLayer
from app.renderer.ffmpeg_renderer import RenderCancelledError, VisualizerOverlay
from app.renderer.python_visualizer import PythonVisualizerRenderer
from app.utils.visualizer_geometry import clamp_visualizer_bars


GPU_BAR_STYLES = frozenset({
    "bars", "center", "capsule", "spectrum", "mirror", "led", "dots",
})
_MAX_GPU_ROUNDED_RECTS = 768
_MAX_RECTS_PER_BAR = {
    "led": 8,
    "dots": 7,
    "mirror": 2,
}
_RECT = Struct("<fffffI")


def supports_native_bars(overlay: VisualizerOverlay, width: int, height: int) -> bool:
    """Return True when a bar-style visualizer can be drawn by the D3D11 shader."""
    if not (
        overlay.kind == "visualizer"
        and overlay.style in GPU_BAR_STYLES
        and overlay.animation_in in {"none", "fade"}
        and overlay.animation_out in {"none", "fade"}
        and overlay.loop_motion == overlay.mask_shape == "none"
        and not (overlay.keyframe_binding or overlay.frame_width or overlay.rotation)
        and 8 <= overlay.width <= 3840 and 8 <= overlay.height <= 3840
        and overlay.width * overlay.height <= 3840 * 2160
        and -overlay.width < overlay.x < width
        and -overlay.height < overlay.y < height
        and isfinite(overlay.line_width)
    ):
        return False
    count = clamp_visualizer_bars(overlay.bar_count)
    return count * _MAX_RECTS_PER_BAR.get(overlay.style, 1) <= _MAX_GPU_ROUNDED_RECTS


def _bar_rects(
    width: float, height: float, levels: np.ndarray, *,
    style: str, base_color: QColor, spectrum_colors: tuple[int, ...],
    flip_horizontal: bool, flip_vertical: bool, left: int, top: int,
    roundness: float = 1.0,
) -> list[tuple[float, float, float, float, float, int]]:
    """Build (x0, y0, x1, y1, radius, rgba) tuples matching draw_visualizer_content."""
    count = len(levels)
    if count == 0:
        return []
    bar_roundness = max(0.0, min(1.0, float(roundness)))
    gap = max(1.0, width * 0.012 / count)
    bar_width = max(1.0, (width - gap * (count - 1)) / count)
    rgba = base_color.rgba()
    base_alpha = base_color.alpha()
    base_rgb = (base_color.red() << 16) | (base_color.green() << 8) | base_color.blue()
    rects: list[tuple[float, float, float, float, float, int]] = []
    for index, raw_level in enumerate(levels):
        value = float(raw_level)
        x = index * (bar_width + gap)
        color = spectrum_colors[index] if style == "spectrum" else rgba
        if style == "led":
            segments = 8
            segment_gap = max(1.0, height * 0.025)
            segment_height = (height - segment_gap * (segments - 1)) / segments
            active = max(1, round(value * segments))
            led_radius = 2.0 * bar_roundness
            for segment in range(active):
                y0 = height - (segment + 1) * segment_height - segment * segment_gap
                alpha = max(80, base_alpha - segment * 9)
                rects.append((
                    x, y0, x + bar_width, y0 + segment_height, led_radius,
                    (alpha << 24) | base_rgb,
                ))
        elif style == "center":
            bar_height = height * value
            if bar_height > 0.0:
                rects.append((
                    x, height - bar_height, x + bar_width, height,
                    (bar_width / 2.0) * bar_roundness, color,
                ))
        elif style == "mirror":
            bar_height = height * value * 0.48
            if bar_height > 0.0:
                cy = height / 2.0
                radius = (bar_width / 2.0) * bar_roundness
                rects.append((x, cy - bar_height, x + bar_width, cy, radius, color))
                rects.append((x, cy, x + bar_width, cy + bar_height, radius, color))
        elif style == "dots":
            dot_size = max(3.0, min(bar_width * 1.35, height * 0.16))
            for dot_index in range(max(1, int(value * 7))):
                y0 = height - dot_size - dot_index * (dot_size + 3.0)
                rects.append((x, y0, x + dot_size, y0 + dot_size, dot_size / 2.0, color))
        else:
            bar_height = height * value
            if bar_height > 0.0:
                draw_width = bar_width * 0.62 if style == "capsule" else bar_width
                bx = x + (bar_width - draw_width) / 2.0
                y0 = height / 2.0 - bar_height / 2.0
                rects.append((
                    bx, y0, bx + draw_width, y0 + bar_height,
                    (draw_width / 2.0) * bar_roundness, color,
                ))
    if not (flip_horizontal or flip_vertical or left or top):
        return rects
    transformed: list[tuple[float, float, float, float, float, int]] = []
    for x0, y0, x1, y1, radius, color in rects:
        if flip_horizontal:
            x0, x1 = width - x1, width - x0
        if flip_vertical:
            y0, y1 = height - y1, height - y0
        transformed.append((x0 + left, y0 + top, x1 + left, y1 + top, radius, color))
    return transformed


def bar_layers(
    overlay: VisualizerOverlay, levels: np.ndarray, start: int, fps: int,
    windows: Sequence[tuple[float, ...]], cancel: Event, *,
    output_size: tuple[int, int], step: int = 1,
) -> Iterator[NativeCanvasRoundedRectLayer]:
    """Yield per-frame GPU rounded-rect packets for a bar-style visualizer."""
    if start < 0 or (start > 0 and start >= len(levels)):
        raise ValueError("Requested overlay start frame exceeds the analyzed audio")
    if type(step) is not int or step < 1:
        raise ValueError("Overlay frame step must be a positive integer")
    if cancel.is_set():
        raise RenderCancelledError("Native GPU export was cancelled.")
    count = clamp_visualizer_bars(overlay.bar_count)
    processed = PythonVisualizerRenderer.process_level_sequence(levels, overlay, count, fps=fps)
    left, top = overlay.x, overlay.y
    width, height = overlay.width, overlay.height
    clip = (max(0, left), max(0, top),
            min(output_size[0], left + width), min(output_size[1], top + height))
    base_color = QColor(str(overlay.color))
    track_colors = tuple(QColor(str(color)) for color in overlay.personal_colors)
    spectrum_colors = tuple(
        QColor.fromHsv(int(300 * i / max(1, count - 1)), 210, 245).rgba()
        for i in range(count)
    )
    opacity = round(255 * max(0.0, min(1.0, overlay.opacity))) / 255
    for frame in range(start, len(processed), step):
        if cancel.is_set():
            raise RenderCancelledError("Native GPU export was cancelled.")
        seconds = frame / fps
        layer_opacity = opacity
        if (seconds < overlay.timeline_start or (overlay.timeline_duration > 0
                and seconds >= overlay.timeline_start + overlay.timeline_duration)):
            layer_opacity = 0.0
        elif state := PythonVisualizerRenderer._animation_state(seconds, windows, overlay):
            _, progress, entering = state
            eased = ease_in_out_cubic(progress)
            layer_opacity *= eased if entering else 1.0 - eased
        color = base_color
        if track_colors:
            track = PythonVisualizerRenderer._track_index_at(seconds, windows)
            if 0 <= track < len(track_colors):
                color = track_colors[track]
        rects = (
            _bar_rects(
                float(width), float(height), processed[frame],
                style=overlay.style, base_color=color, spectrum_colors=spectrum_colors,
                flip_horizontal=bool(overlay.flip_horizontal),
                flip_vertical=bool(overlay.flip_vertical),
                left=left, top=top,
                roundness=float(getattr(overlay, "roundness", 1.0)),
            )
            if layer_opacity > 0.0 else []
        )
        if not rects:
            pixels = _RECT.pack(float(left), float(top), float(left), float(top), 0.0, 0)
            yield NativeCanvasRoundedRectLayer("pending", 6, 1, pixels, 0.0, clip=clip)
            continue
        pixels = bytearray(len(rects) * _RECT.size)
        for i, (x0, y0, x1, y1, radius, rgba) in enumerate(rects):
            _RECT.pack_into(pixels, i * _RECT.size, x0, y0, x1, y1, radius, rgba)
        yield NativeCanvasRoundedRectLayer(
            "pending", 6, len(rects), bytes(pixels), layer_opacity, clip=clip,
        )
