"""Cue motion and typography shared by Canvas preview and video export."""

from bisect import bisect_left, bisect_right
from functools import lru_cache
from math import cos, pi, sin
import re
from typing import TYPE_CHECKING

import numpy as np
from PySide6.QtCore import QPoint, QPointF, QRectF, QSizeF, QTextBoundaryFinder, Qt
from PySide6.QtGui import (
    QColor, QFont, QImage, QLinearGradient, QPainter, QPainterPath, QPen, QTextLayout, QTextOption, QTransform,
)

from app.animation.lyrics import (
    cascade_slot_count, context_style_at_distance, cue_effect_pose,
    intro_exit_pose, role_style, stagger_progress,
)
from app.animation.curves import clamp_progress, ease_in_out_cubic, ease_out_cubic, music_reactive_pose
from app.canvas.renderers.base import device_pixel_ratio, paint_background, paint_selection_guide

if TYPE_CHECKING:
    from app.canvas.source_item import SourceItem

_ALIGNMENTS = {"left": Qt.AlignmentFlag.AlignLeft, "right": Qt.AlignmentFlag.AlignRight}
_VISIBLE = 0.004
_MIN_FIT = 0.55
_TRANSLATION_GAP_RATIO = 0.6
_KARAOKE_TILE_MIN_GLYPH = 16.0
_KARAOKE_TILE_LIMIT = 24


@lru_cache(maxsize=512)
def lyric_display_lines(text: str) -> tuple[str, ...]:
    return tuple(line for line in text.splitlines() if line.strip())


def render(item: "SourceItem", painter: QPainter, option: object, widget: object | None = None) -> None:
    rect, _fill, _pen = paint_background(item, painter)
    painter.drawRoundedRect(rect, item.source.border_radius, item.source.border_radius)
    paint_lines(item, painter, rect)
    paint_selection_guide(item, painter, rect)


def _mix(start: QColor, end: QColor, amount: float) -> QColor:
    return QColor.fromRgbF(*(a + (b - a) * amount for a, b in zip(start.getRgbF(), end.getRgbF())))


def _line_font_size(source, line: dict) -> float:
    size = float(line.get("font_size", source.font_size + float(line.get("font_size_offset", 0))))
    return max(8.0, min(120.0, size))


def _line_style(source, role: str, line: dict, karaoke_line=True) -> dict:
    style = role_style(source, role)
    style["color"] = (
        source.subtitle_accent_color if role == "current" and source.subtitle_accent_enabled
        and not source.subtitle_karaoke_enabled
        else line.get("color", source.outline_color)
    )
    if source.subtitle_karaoke_enabled and karaoke_line:
        style["color"] = source.subtitle_accent_color if role == "previous" else pending_color(source).name(QColor.NameFormat.HexArgb)
    style["size"] = _line_font_size(source, line) * float(style["scale"])
    style["font_weight"] = line.get("font_weight", source.font_weight)
    style["italic"] = line.get("italic", source.text_italic)
    return style


def lyric_line_overrides(source, style_index: int) -> dict:
    if style_index < 0:
        return source.subtitle_translation_style
    return source.subtitle_line_styles[style_index] if 0 <= style_index < len(source.subtitle_line_styles) else {}


def _display_line_style(source, role, overrides, style_index, karaoke=True):
    style = _line_style(source, role, overrides, karaoke)
    if style_index < 0:
        # Role motion/opacity still follows the cue, but source-line accent and
        # word highlighting must never override the translation's own typography.
        style["color"] = overrides.get("color", source.outline_color)
    return style


def pending_color(source) -> QColor:
    """Dim RGB channels, keeping opacity and the completed lyric's hue unchanged."""
    if source.subtitle_karaoke_pending_mode == "custom":
        return QColor(source.subtitle_karaoke_pending_color)
    color = QColor(source.subtitle_accent_color)
    brightness = source.subtitle_karaoke_pending_brightness
    return QColor.fromRgbF(color.redF() * brightness, color.greenF() * brightness,
                          color.blueF() * brightness, color.alphaF())


def lyric_wrap_width(source) -> float:
    if not source.subtitle_wrap_to_source:
        return source.subtitle_wrap_width
    if source.subtitle_flow_direction in {"left", "right"}:
        # Include the current cue as well as the previous/upcoming cues.
        slots = ((source.subtitle_context_lines if source.subtitle_context_lines >= 0 else 1)
                 + (source.subtitle_next_lines if source.subtitle_next_lines >= 0 else 1) + 1)
        return max(16.0, source.width / slots - source.subtitle_cue_spacing)
    return max(16.0, source.width - 24)


def lyric_wrapped_rows(item, text: str, style_index: int = 0) -> tuple[tuple[str, int], ...]:
    """Return whole-word rows and their character offsets in the original line.

    Measure at the largest cue role so a transition cannot change line breaks.
    Offsets keep TTML highlighting attached to the original text and timings.
    """
    source = item.source
    if not source.subtitle_auto_wrap:
        return ((text, 0),)
    width = lyric_wrap_width(source)
    overrides = lyric_line_overrides(source, style_index)
    # Wrapping depends on typography and role scales, not on cue motion,
    # colours or opacity. Check the cache before resolving any Qt fonts.
    size = _line_font_size(source, overrides)
    sizes = tuple(max(8, round(size * float(source.subtitle_role_styles.get(role, {}).get(
        "scale", source.subtitle_current_scale if role == "current" else 1.0,
    )))) for role in ("previous", "current", "next"))
    family = str(overrides.get("font_family", ""))
    weight = int(overrides.get("font_weight", source.font_weight))
    italic = bool(overrides.get("italic", source.text_italic))
    key = (text, width, sizes, family or source.font_family, weight, italic, item._typography_key())
    cache = item._lyric_wrap_cache
    if key in cache:
        return cache[key]
    fonts = tuple(item._lyric_font(size, weight, italic, family) for size in dict.fromkeys(sizes))
    words = list(re.finditer(r"\S+", text))
    rows = []
    if words:
        start, end = words[0].start(), words[0].end()
        for word in words[1:]:
            candidate = text[start:word.end()]
            if max(item._lyric_text_advance(font, candidate) for font in fonts) + 2 > width:
                rows.append((text[start:end], start))
                start = word.start()
            end = word.end()
        rows.append((text[start:end], start))
    result = tuple(rows) or ((text, 0),)
    if len(cache) >= 256:
        cache.pop(next(iter(cache)))
    cache[key] = result
    return result


@lru_cache(maxsize=128)
def _wrapped_row_layout(original_layout, origins, height, line_spacing, style_indices=(), cue_spacing=None, cue_ids=()):
    """Compact wraps and original-to-translation gaps within the same cue.

    Positions use normal lyric-row units, including fractional units for
    compact continuations. Cue centers and motion then share the same geometry.
    """
    continuation_step = max(1.0, height - max(0.0, line_spacing)) / height
    cue_spacing = line_spacing if cue_spacing is None else cue_spacing
    # Half the inter-cue gap belongs to each block. Including that padding in
    # extents keeps automatic context, anchoring and transition scroll aligned.
    padding = (cue_spacing - line_spacing) / (2 * height)
    positions = [padding]
    for index in range(1, len(origins)):
        previous, current = origins[index - 1], origins[index]
        step = continuation_step if current == previous else 1.0
        different_cue = (
            original_layout[current][0] != original_layout[previous][0]
            or (cue_ids and current < len(cue_ids) and previous < len(cue_ids)
                and cue_ids[current] != cue_ids[previous])
        )
        if different_cue:
            step = 1 + 2 * padding
        elif (current != previous
                and current < len(style_indices) and previous < len(style_indices)
                and style_indices[previous] >= 0 and style_indices[current] < 0):
            step = (height - max(0.0, line_spacing) * (1 - _TRANSLATION_GAP_RATIO)) / height
        positions.append(positions[-1] + step)
    starts, ends = {}, {}
    for origin, position in zip(origins, positions):
        slot = original_layout[origin][0]
        starts.setdefault(slot, position - padding)
        ends[slot] = position + 1.0 + padding
    layout = tuple((original_layout[origin][0], position - starts[original_layout[origin][0]],
                    ends[original_layout[origin][0]] - starts[original_layout[origin][0]])
                   for origin, position in zip(origins, positions))
    centers = {slot: (starts[slot] + end) / 2 for slot, end in ends.items()}
    return layout, centers, positions[-1] + 1.0 + padding


def lyric_cue_extent(item, cue) -> float:
    """Measure a cue in the same row units used by the scrolling strip."""
    from app.services.lyrics_service import LyricsService

    lines = lyric_display_lines(LyricsService.decode_line_breaks(cue.get("text", "")))
    positions = cue.get("display_line_positions", tuple(range(len(lines))))
    source = item.source
    cue_spacing = source.subtitle_line_spacing if source.subtitle_flow_direction in {"left", "right"} else source.subtitle_cue_spacing
    if (not source.subtitle_auto_wrap and not any(index < 0 for index in positions)
            and cue_spacing == source.subtitle_line_spacing):
        return float(max(1, len(lines)))
    height = item._lyric_line_height()
    origins = tuple(index for index, line in enumerate(lines)
                    for _part in lyric_wrapped_rows(item, line, positions[index]))
    layout = tuple((0, index, len(lines)) for index in range(len(lines)))
    return _wrapped_row_layout(layout, origins, height, source.subtitle_line_spacing, tuple(positions), cue_spacing)[2]


def _karaoke_countdown_colors(source, is_start: bool) -> tuple[QColor, QColor, QColor, QColor]:
    """Return (fill, border, text, shadow) colors harmonized with the lyric palette."""
    if source.uses_karaoke_palette:
        if is_start:
            return QColor("#FFB800"), QColor("#FFFFFF"), QColor("#0F1D3A"), QColor("#06359D")
        return QColor("#0064EC"), QColor("#FFFFFF"), QColor("#FFFFFF"), QColor("#06359D")
    accent = QColor(source.subtitle_accent_color) if source.subtitle_accent_enabled else QColor("#2D7FF9")
    if not accent.isValid():
        accent = QColor("#2D7FF9")
    if is_start:
        return QColor("#FFB800"), QColor("#FFFFFF"), QColor("#141926"), QColor(0, 0, 0, 140)
    return accent, QColor("#FFFFFF"), QColor("#FFFFFF"), QColor(0, 0, 0, 140)


def _paint_karaoke_countdown(
    item, painter: QPainter, anchor_x: float, bottom_y: float,
    max_width: float, badge_height: float, label: str,
) -> None:
    source = item.source
    style_name = getattr(source, "subtitle_break_countdown_style", "circle")
    is_start = not label.isdigit()
    fill, border, text_color, shadow = _karaoke_countdown_colors(source, is_start)

    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    offset = int(getattr(source, "subtitle_break_countdown_font_size_offset", 0) or 0)
    if offset != 0:
        font_size = max(6, min(int(round(source.font_size + offset)), max(6, int(round(badge_height * 0.82)))))
    else:
        font_size = max(10, int(round(badge_height * (0.50 if is_start else 0.58))))
    font = item._lyric_font(font_size, 800, False, "")
    painter.setFont(font)
    metrics = painter.fontMetrics()
    text_width = metrics.horizontalAdvance(label)
    top_y = bottom_y - badge_height

    if style_name == "text":
        box = QRectF(anchor_x, top_y, min(max_width, text_width + badge_height * 0.4), badge_height)
        align = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextSingleLine
        painter.setPen(shadow)
        painter.drawText(box.translated(1.5, 2.0), align, label)
        painter.setPen(QColor("#FFD43B") if is_start else QColor("#FFFFFF"))
        painter.drawText(box, align, label)
        painter.restore()
        return

    if style_name == "dots":
        total = max(1, min(12, round(source.subtitle_break_count)))
        remaining = total if is_start else max(0, min(total, int(label)))
        dot_d = max(8.0, badge_height * 0.48)
        spacing = dot_d * 0.42
        cy = top_y + badge_height / 2.0
        cursor = anchor_x
        for idx in range(total):
            lit = idx < remaining
            dot_rect = QRectF(cursor, cy - dot_d / 2.0, dot_d, dot_d)
            if lit:
                glow = QColor(fill)
                glow.setAlpha(95)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(glow)
                painter.drawEllipse(dot_rect.adjusted(-2.5, -2.5, 2.5, 2.5))
                painter.setBrush(fill)
                painter.setPen(QPen(border, max(1.2, dot_d * 0.12)))
                painter.drawEllipse(dot_rect)
            else:
                dim_fill = QColor(255, 255, 255, 45)
                dim_border = QColor(255, 255, 255, 130)
                painter.setBrush(dim_fill)
                painter.setPen(QPen(dim_border, max(1.0, dot_d * 0.10)))
                painter.drawEllipse(dot_rect)
            cursor += dot_d + spacing
        label_x = cursor + spacing * 0.5
        if is_start:
            pill_w = min(max(badge_height * 1.4, text_width + badge_height * 0.7), max(24.0, max_width - (label_x - anchor_x)))
            pill_rect = QRectF(label_x, top_y + badge_height * 0.08, pill_w, badge_height * 0.84)
            painter.setBrush(fill)
            painter.setPen(QPen(border, max(1.2, badge_height * 0.06)))
            painter.drawRoundedRect(pill_rect, pill_rect.height() / 2.0, pill_rect.height() / 2.0)
            painter.setPen(text_color)
            painter.drawText(pill_rect, Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextSingleLine, label)
        else:
            num_rect = QRectF(label_x, top_y, min(max(badge_height, text_width + 8.0), max(16.0, max_width - (label_x - anchor_x))), badge_height)
            align = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextSingleLine
            painter.setPen(shadow)
            painter.drawText(num_rect.translated(1.0, 1.5), align, label)
            painter.setPen(QColor("#FFFFFF"))
            painter.drawText(num_rect, align, label)
        painter.restore()
        return

    # Shared badge geometry for "circle", "pill", and "ring".
    if style_name == "pill" or is_start:
        pad_x = badge_height * (0.42 if style_name == "pill" else 0.36)
        badge_w = min(max_width, max(badge_height * (1.35 if style_name == "pill" else 1.2), text_width + 2.0 * pad_x))
    else:
        badge_w = min(max_width, max(badge_height, text_width + badge_height * 0.45))
    badge_rect = QRectF(anchor_x, top_y, badge_w, badge_height)
    radius = badge_height / 2.0
    stroke_w = max(1.5, badge_height * 0.075)

    if style_name == "ring":
        halo = QColor(fill)
        halo.setAlpha(85)
        painter.setPen(QPen(halo, stroke_w * 2.4))
        painter.setBrush(QColor(10, 16, 32, 165))
        painter.drawRoundedRect(badge_rect, radius, radius)
        painter.setPen(QPen(fill if not is_start else QColor("#FFD43B"), stroke_w))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(badge_rect, radius, radius)
        painter.setPen(QColor("#FFD43B") if is_start else QColor("#FFFFFF"))
        painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextSingleLine, label)
        painter.restore()
        return

    if style_name == "pill":
        pill_fill = QColor(fill)
        pill_fill.setAlpha(225 if is_start else 210)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(0, 0, 0, 85))
        painter.drawRoundedRect(badge_rect.translated(1.0, 2.0), radius, radius)
        painter.setBrush(pill_fill)
        painter.setPen(QPen(border, stroke_w))
        painter.drawRoundedRect(badge_rect, radius, radius)
        painter.setPen(text_color)
        painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextSingleLine, label)
        painter.restore()
        return

    # Default: "circle" (crisp filled circle for digits, rounded capsule for "시작!").
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(0, 0, 0, 95))
    painter.drawRoundedRect(badge_rect.translated(1.5, 2.5), radius, radius)
    painter.setBrush(fill)
    painter.setPen(QPen(border, stroke_w))
    painter.drawRoundedRect(badge_rect, radius, radius)
    painter.setPen(text_color)
    painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextSingleLine, label)
    painter.restore()


def _paint_solid_glyphs(item, painter, key, glyph_pixels, paint):
    """Paint one opaque single-colour glyph pass, reusing its raster while it holds still.

    ``paint`` draws exactly one path in one solid colour. Qt blends such a pass
    and its unscaled premultiplied raster with the same integer arithmetic, so
    the reused raster gives identical pixels. Everything else -- soft clips,
    group opacity, resampling, tiny text whose dense outline makes Qt's
    rasterizer split its spans -- keeps the direct path.
    """
    device, transform = painter.device(), painter.worldTransform()
    if (glyph_pixels < _KARAOKE_TILE_MIN_GLYPH or not isinstance(device, QImage)
            or device.format() not in (QImage.Format.Format_ARGB32_Premultiplied, QImage.Format.Format_RGB32)
            or device.devicePixelRatio() != 1.0 or painter.opacity() != 1.0
            or painter.viewTransformEnabled()
            or painter.compositionMode() != QPainter.CompositionMode.CompositionMode_SourceOver
            or transform.type().value > QTransform.TransformationType.TxScale.value):
        paint(painter)
        return
    width, height, hints = device.width(), device.height(), painter.renderHints()
    key = (key, width, height, int(hints.value), transform.m11(), transform.m22(),
           transform.dx(), transform.dy())
    cache = item._karaoke_tile_cache
    if key not in cache:
        # A moving line never repeats its key: build a tile only on reuse.
        while len(cache) >= _KARAOKE_TILE_LIMIT:
            del cache[next(iter(cache))]
        cache[key] = None
        paint(painter)
        return
    tile = cache.pop(key)
    if tile is None:
        raster = QImage(width, height, QImage.Format.Format_ARGB32_Premultiplied)
        raster.fill(0)
        tile_painter = QPainter(raster)
        try:
            tile_painter.setRenderHints(hints)
            tile_painter.setTransform(transform)
            paint(tile_painter)
        finally:
            tile_painter.end()
        pixels = np.frombuffer(raster.constBits(), "<u4").reshape(height, width)
        rows = np.flatnonzero(np.bitwise_or.reduce(pixels, axis=1))
        if rows.size:
            top, bottom = int(rows[0]), int(rows[-1]) + 1
            columns = np.flatnonzero(np.bitwise_or.reduce(pixels[top:bottom], axis=0))
            left, right = int(columns[0]), int(columns[-1]) + 1
            tile = QPoint(left, top), raster.copy(left, top, right - left, bottom - top)
        else:
            tile = QPoint(), QImage()
    cache[key] = tile
    origin, image = tile
    if not image.isNull():
        painter.save()
        painter.resetTransform()
        painter.drawImage(origin, image)
        painter.restore()


def _paint_karaoke(item, painter, rect):
    source = item.source
    rows = item._karaoke_rows
    if rows is None:
        return
    countdown_label = None
    if rows and rows[0][3] == "count":
        countdown_label = rows[0][1]
        rows = rows[1:]
    if not rows:
        lines = lyric_display_lines(item._render_text() or source.subtitle_fallback)
        current = max(0, min(len(lines) - 1, source.subtitle_current_line))
        first = min(current, max(0, len(lines) - 2))
        rows = tuple((i % 2, lines[i], 0, "current" if i == current else "previous" if i < current else "next",
                      len(lines[i]) if i <= current else 0, None)
                     for i in range(first, min(first + 2, len(lines))))

    painter.save()
    painter.setClipRect(rect, Qt.ClipOperation.IntersectClip)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)

    placed = []
    for side, text, index, role, reveal, highlights in rows:
        overrides = lyric_line_overrides(source, index)
        highlight = index >= 0 and (not source.subtitle_karaoke_lines or index in source.subtitle_karaoke_lines)
        style = _display_line_style(source, role, overrides, index, highlight)
        preset = source.uses_karaoke_palette
        size = source.font_size if preset else style["size"]
        font = item._lyric_font(max(1, round(size)), 800 if preset else style["font_weight"],
                                False if preset else style["italic"], str(overrides.get("font_family", "")))
        painter.setFont(font)
        metrics = painter.fontMetrics()
        pad = max(2, size * .13)
        width = metrics.horizontalAdvance(text) + 2 * pad
        height = metrics.height() + 2 * pad
        scale = min(1., rect.width() * .85 / width, rect.height() * .48 / height)
        x = rect.right() - rect.width() * .04 - width * scale if side else rect.left() + rect.width() * .04
        y = rect.center().y() + (1 if side else -1) * min(rect.height() * .25, height * scale * .55)
        top = y - height * scale / 2
        placed.append((side, text, index, role, reveal, highlights, style, preset, size, font, width, height, scale, x, top, highlight))

    left_anchor_x = rect.left() + rect.width() * .04
    left_row = next((entry for entry in placed if entry[0] == 0), None)
    left_top = left_row[14] if left_row is not None else (
        min((entry[14] for entry in placed), default=rect.center().y())
    )
    if left_row is not None:
        left_anchor_x = left_row[13]

    if countdown_label is not None:
        countdown_offset = int(getattr(source, "subtitle_break_countdown_font_size_offset", 0) or 0)
        base_badge = source.font_size * .92 if countdown_offset == 0 else max(10.0, (source.font_size + countdown_offset) * 1.45)
        badge_h = max(18.0, min(base_badge, rect.height() * .35 if countdown_offset != 0 else rect.height() * .24))
        gap = max(6.0, badge_h * .18)
        available = max(0.0, left_top - (rect.top() + 2.0))
        if badge_h + gap > available:
            gap = min(gap, max(2.0, available * 0.16))
            badge_h = max(12.0, available - gap)
        _paint_karaoke_countdown(
            item, painter,
            left_anchor_x,
            left_top - gap,
            max(24.0, rect.right() - left_anchor_x - rect.width() * .04),
            badge_h,
            countdown_label,
        )

    for side, text, index, role, reveal, highlights, style, preset, size, font, width, height, scale, x, top, highlight in placed:
        painter.save()
        painter.setFont(font)
        painter.translate(x, top)
        painter.scale(scale, scale)
        row = QRectF(0, 0, width, height)
        flags = Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextSingleLine
        if preset:
            geometry, (positions, path) = _word_geometry(item, painter, row, flags, text)
            glyph_pixels = size * abs(painter.worldTransform().m22())
            for sung, fill, border in ((False, "#FFFFFF", "#06359D"), (True, "#0064EC", "#FFFFFF")):
                soft_clip = sung and highlights is not None
                if sung:
                    if highlights is not None:
                        if not highlights:
                            break
                        clip = QPainterPath()
                        clip.setFillRule(Qt.FillRule.WindingFill)
                        for start, end in highlights:
                            left = 0. if start <= 0 else _cursor_x(positions, start)
                            right = width if end >= len(text) else _cursor_x(positions, end)
                            clip.addRect(QRectF(min(left, right), 0, abs(right - left), height))
                        painter.setClipPath(clip, Qt.ClipOperation.IntersectClip)
                    elif reveal <= 0:
                        break
                    elif reveal < len(text):
                        painter.setClipRect(QRectF(0, 0, _cursor_x(positions, reveal), height),
                                            Qt.ClipOperation.IntersectClip)
                pen = QPen(QColor(border), max(1.5, size * .18))
                pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
                for name, paint in (
                    (("stroke", border, pen.widthF()), lambda target: target.strokePath(path, pen)),
                    (("fill", fill), lambda target: target.fillPath(path, QColor(fill))),
                ):
                    if soft_clip:
                        paint(painter)
                    else:
                        _paint_solid_glyphs(item, painter, (geometry, name), glyph_pixels, paint)
        else:
            painter.setPen(QColor(style["color"]))
            painter.setOpacity(painter.opacity() * style["opacity"])
            item._draw_text(painter, row, flags, text)
            if source.subtitle_karaoke_enabled and highlight and role == "current":
                paint_word_reveal(item, painter, row, flags, text, reveal, highlight_ranges=highlights)
        painter.restore()
    painter.restore()


def paint_lines(item: "SourceItem", painter: QPainter, rect: QRectF) -> None:
    # Text-only media cannot carry a clickable logo. Keep the documented
    # Papago text attribution visible with its translated result in both
    # preview and export; interactive review screens also provide the link.
    attribution = (any(row[2] == -2 for row in (item._karaoke_rows or ()))
                   if item.source.subtitle_design == "karaoke" else -2 in item._subtitle_line_style_indices)
    content = rect.adjusted(0, 0, 0, -20) if attribution and rect.height() > 40 else rect
    if item.source.subtitle_design == "karaoke":
        _paint_karaoke(item, painter, content)
    else:
        _paint_lines(item, painter, content)
    if attribution:
        painter.save()
        painter.setClipRect(rect, Qt.ClipOperation.IntersectClip)
        font = QFont()
        font.setPixelSize(11)
        painter.setFont(font)
        painter.setPen(QColor("#B8C4D4"))
        painter.drawText(QRectF(rect.left() + 8, rect.bottom() - 18, max(0, rect.width() - 16), 16),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, "Translated by Papago")
        painter.restore()


def _held_cue_extent(layout, held_slot):
    """First matching row's extent, including fractional wrapped geometry."""
    return next((total for slot, _inner, total in layout if slot == held_slot), None)


def _paint_lines(item: "SourceItem", painter: QPainter, rect: QRectF) -> None:
    source = item.source
    painter.save()
    painter.setClipRect(rect, Qt.ClipOperation.IntersectClip)
    lines = lyric_display_lines(item._render_text() or source.subtitle_fallback)
    current = (source.subtitle_current_line if item._music_preview_current_line is None
               else item._music_preview_current_line)
    count = max(1, source.subtitle_current_line_count)
    has_current = 0 <= current < len(lines)
    anchor = item._subtitle_anchor_line
    original_anchor = anchor
    anchored = 0 <= anchor < len(lines)
    anchor_count = max(1, item._subtitle_anchor_line_count)
    boundary = current if has_current else (anchor if anchored else -1)
    height = item._lyric_line_height()
    t = max(0.0, min(1.0, item._subtitle_transition_progress))
    transitioning = t < 1.0 and source.subtitle_animation != "none"
    effect = source.subtitle_animation
    layout = item._subtitle_cue_layout
    if len(layout) != len(lines):
        layout = tuple((index, 0, 1) for index in range(len(lines)))
    anchor_slot = layout[anchor][0] if anchored else (layout[current][0] if has_current else 0)
    last_slot = layout[-1][0] if layout else 0
    horizontal = source.subtitle_flow_direction in {"left", "right"}
    strip_window = item._subtitle_strip_window
    if strip_window is not None:
        last_slot = strip_window[3] - 1
    sign = -1.0 if source.subtitle_flow_direction in {"down", "right"} else 1.0
    slots = max(1, (source.subtitle_context_lines if source.subtitle_context_lines >= 0 else 1)
                + (source.subtitle_next_lines if source.subtitle_next_lines >= 0 else 1) + 1)
    step = rect.width() / slots if horizontal else height
    width = max(16.0, step - source.subtitle_cue_spacing) if horizontal else max(16.0, rect.width() - 24)
    # Expand display rows without changing the cue data or its original indices.
    original_layout = layout
    original_style_indices = item._subtitle_line_style_indices
    overlap_cue_ids = item._subtitle_overlap_cue_ids if len(item._subtitle_overlap_cue_ids) == len(lines) else ()
    compact_layout = (source.subtitle_auto_wrap or any(index < 0 for index in original_style_indices)
        or not horizontal and (source.subtitle_cue_spacing != source.subtitle_line_spacing or bool(overlap_cue_ids)))
    block_extent = float(len(lines))
    if compact_layout and lines:
        expanded, origins, offsets, boundaries = [], [], [], [0]
        for index, line in enumerate(lines):
            style_index = original_style_indices[index] if index < len(original_style_indices) else index
            for part, offset in lyric_wrapped_rows(item, line, style_index):
                expanded.append(part)
                origins.append(index)
                offsets.append(offset)
            boundaries.append(len(expanded))
        wrapped_layout, centers, block_extent = _wrapped_row_layout(
            original_layout, tuple(origins), height, source.subtitle_line_spacing, original_style_indices,
            source.subtitle_line_spacing if horizontal else source.subtitle_cue_spacing,
            overlap_cue_ids)
        if has_current:
            count = boundaries[min(len(lines), current + count)] - boundaries[current]
            current = boundaries[current]
        if anchored:
            anchor_count = boundaries[min(len(lines), anchor + anchor_count)] - boundaries[anchor]
            anchor = boundaries[anchor]
        boundary = current if has_current else (anchor if anchored else -1)
        lines, layout = expanded, tuple(wrapped_layout)
    else:
        centers = {slot: index - inner + total / 2 for index, (slot, inner, total) in enumerate(layout)}
        origins = range(len(lines))
        offsets = (0,) * len(lines)
        boundaries = range(len(lines) + 1)
    # The active group holds all simultaneous phrases, but the newest one
    # should occupy the normal current cue position, not the group's midpoint.
    prior_rows = max(0, item._subtitle_overlap_prior_rows) if anchored and has_current else 0
    if prior_rows:
        first = max(0, original_anchor)
        prior_rows = boundaries[min(len(boundaries) - 1, first + prior_rows)] - boundaries[first]
    overlap_shift = prior_rows * height / 2 - item._subtitle_overlap_camera_shift * height
    axis = rect.width() if horizontal else rect.height()
    anchor_extent = layout[anchor][2] if anchored else (
        layout[current][2] if compact_layout and has_current else anchor_count)
    scroll_anchor_extent = max(1.0, anchor_extent - item._subtitle_overlap_docked_extent)
    def anchor_at(extent):
        guard = min(axis / 2, step / 2 if horizontal else height * extent / 2)
        return max(guard, min(axis - guard, axis * source.subtitle_anchor))

    base_anchor_position = anchor_at(anchor_extent)
    anchor_position = base_anchor_position - (0.0 if horizontal else overlap_shift)
    alignment = _ALIGNMENTS.get(source.text_alignment, Qt.AlignmentFlag.AlignHCenter)
    flags = alignment | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextSingleLine
    pixel_ratio = device_pixel_ratio(painter)
    base_opacity = painter.opacity()
    previous_count = item._subtitle_previous_line_count if transitioning else 0
    leaving = item._subtitle_leaving_line_count if transitioning else 0
    visible_end = len(original_layout) - item._subtitle_prefetch_line_count
    prepared_end = visible_end + item._subtitle_prefetch_entry_line_count
    entering = visible_end - item._subtitle_entering_line_count if transitioning else visible_end
    if compact_layout:
        old_boundary = origins[boundary] if boundary >= 0 else -1
        if previous_count and old_boundary >= 0:
            previous_count = boundaries[old_boundary] - boundaries[max(0, old_boundary - previous_count)]
        leaving = boundaries[min(leaving, len(boundaries) - 1)]
        entering = boundaries[max(0, entering)]
        visible_end = boundaries[visible_end]
        prepared_end = boundaries[prepared_end]
    if visible_end < len(lines):
        last_slot = layout[visible_end - 1][0]
        block_extent = centers[last_slot] + layout[visible_end - 1][2] / 2
    intro = item._subtitle_intro_state
    previous_extent = layout[boundary - 1][2] if previous_count and boundary > 0 else previous_count
    if strip_window is not None and previous_count:
        # A tall wrapped cue can push the anchor away from an edge. That
        # adjustment belongs to the shared scroll, including its first frame.
        anchor_position = (
            anchor_at(previous_extent) * (1 - t) + base_anchor_position * t
            - (0.0 if horizontal else overlap_shift)
        )
    strip_scroll = (previous_extent + scroll_anchor_extent) / 2 * (1 - t) if previous_count else 0.0
    current_extent = layout[current][2] if has_current else count
    untimed = not item._subtitle_cue_layout and not has_current and intro is None
    intro_y = rect.center().y() if horizontal else rect.top() + anchor_position
    held_slot = intro.held_slot if intro is not None else anchor_slot
    # Only the temporary intro cue consumes held geometry. Find the first
    # matching row, preserving its extent even for fractional wrapped rows.
    held_extent = (_held_cue_extent(layout, held_slot) if intro is not None else None)
    held_end = centers[held_slot] + held_extent / 2 if held_extent is not None else 0
    if strip_window is not None and intro is None:
        old_first, old_last, new_first, new_last = strip_window
        extents = {slot: total for slot, _inner, total in layout}

        def window_edges(first, last, current_slot, position):
            first_y = (rect.top() + position + sign * (centers[first] - centers[current_slot]) * height
                       - sign * extents[first] * height / 2)
            last_y = (rect.top() + position + sign * (centers[last - 1] - centers[current_slot]) * height
                      + sign * extents[last - 1] * height / 2)
            return (first_y, last_y) if sign > 0 else (last_y, first_y)

        old_slot = anchor_slot - 1 if previous_count else anchor_slot
        old_edges = window_edges(old_first, old_last, old_slot,
                                 anchor_at(previous_extent if previous_count else anchor_extent))
        new_edges = window_edges(new_first, new_last, anchor_slot, anchor_at(anchor_extent))
        top, bottom = (a * (1 - t) + b * t for a, b in zip(old_edges, new_edges))
        top_setting, bottom_setting = (source.subtitle_context_lines, source.subtitle_next_lines)
        if sign < 0:
            top_setting, bottom_setting = bottom_setting, top_setting
        # Explicit context counts define a smaller viewport. Cues pass under
        # its edges in strip coordinates instead of fading into an empty slot.
        top = max(rect.top(), top) if top_setting >= 0 else rect.top()
        bottom = min(rect.bottom(), bottom) if bottom_setting >= 0 else rect.bottom()
        painter.setClipRect(QRectF(rect.left(), top, rect.width(), max(0.0, bottom - top)),
                            Qt.ClipOperation.IntersectClip)
    if intro is not None:
        # The indicator is a temporary cue: enter/leave on the same clock and
        # direction as the surrounding lyrics. Its inner dot cycle is independent.
        painter.save()
        travel, scale, _glow, _reveal, opacity = cue_effect_pose(
            source, intro.progress, intro.opacity, current=not intro.exiting,
            previous=intro.exiting, incoming_visible=False, transitioning=intro.raw_progress < 1,
        )
        if intro.exiting:
            # The marker has its own monotone exit; do not replay the lyric's
            # pulse, bounce or zoom underneath it.
            travel, scale, opacity = 0.0, 1.0, 1.0
        distance = step if horizontal else height
        next_distance = (current_extent + 1) / 2 if not horizontal and has_current and anchor_slot > held_slot else 1.0
        departure = -distance * next_distance * intro.progress if intro.exiting else (
            0.0 if intro.before_first else distance * (1 - intro.progress)
            * (1 if horizontal else ((held_extent if held_extent is not None else 0) + 1) / 2)
        )
        painter.translate(sign * (departure + travel) if horizontal else 0,
                          sign * (departure + travel) if not horizontal else 0)
        intro_rect = QRectF(rect.left() + anchor_position - width / 2, rect.top(), width, rect.height()) if horizontal else rect
        painter.translate(intro_rect.center().x(), intro_y)
        painter.scale(scale, scale)
        painter.translate(-intro_rect.center().x(), -intro_y)
        painter.setOpacity(base_opacity * opacity)
        paint_intro(item, painter, intro_rect, intro_y)
        painter.restore()

    # Without a transition and with a single visible line there is nothing to
    # show between cues, except a karaoke glow still fading out after its cue
    # ended. Previous/next lines (more than one slot) stay visible in gaps.
    if (effect == "none" and slots <= 1 and not has_current and not untimed
            and not item._subtitle_timed_words):
        painter.restore()
        return

    # The tail may have fewer real rows, but the cascade clock must not
    # contract with the virtual window (or the next lyric slows down).
    cascade_last = anchor_slot + cascade_slot_count(
        source, axis, height, cue_extent=anchor_extent,
    )
    recorder = getattr(item, "_export_text_quads", None)
    for index, line in enumerate(lines):
        slot, inner, total = layout[index]
        original_index = origins[index]
        overlap_blend = item._subtitle_overlap_row_blends.get(original_index)
        is_overlap_entering = overlap_blend is not None and overlap_blend[0] == "next"
        is_overlap_exiting = overlap_blend is not None and overlap_blend[0] == "previous"
        if transitioning and effect == "cascade" and slot > anchor_slot:
            p = stagger_progress(source, item._subtitle_transition_raw, slot, anchor_slot + 1, cascade_last)
        elif transitioning and effect == "cascade" and is_overlap_entering:
            # Docked cue was just in anchor_slot + 1 on the previous frame; blend smoothly
            # from its staggered scroll position into the anchor scroll to avoid any jump.
            stagger_p = stagger_progress(source, item._subtitle_transition_raw, anchor_slot + 1, anchor_slot + 1, cascade_last)
            p = stagger_p + (t - stagger_p) * overlap_blend[1]
        else:
            p = t
        line_index = original_style_indices[original_index] if original_index < len(original_style_indices) else original_index
        overrides = lyric_line_overrides(source, line_index)
        karaoke_line = line_index >= 0 and (not source.subtitle_karaoke_lines or line_index in source.subtitle_karaoke_lines)
        if untimed:
            # A fallback message has no cue role. Keep subtitle-role blur,
            # opacity and typography from treating it as an upcoming lyric.
            previous = active = upcoming = {
                "color": source.outline_color, "size": source.font_size,
                "font_weight": source.font_weight, "italic": source.text_italic,
                "scale": 1.0, "opacity": 1.0, "blur": 0.0,
            }
        else:
            previous = _display_line_style(source, "previous", overrides, line_index, karaoke_line)
            active = _display_line_style(source, "current", overrides, line_index, karaoke_line)
            upcoming = _display_line_style(source, "next", overrides, line_index, karaoke_line)
        if slot < anchor_slot:
            span = source.subtitle_context_lines if source.subtitle_context_lines >= 0 else anchor_slot - bool(leaving)
            distance = anchor_slot - slot - (1.0 - t if previous_count else 0.0)
            if strip_window is not None and source.subtitle_context_lines < 0:
                span = (anchor_position if sign > 0 else axis - anchor_position) / height
                distance = centers[anchor_slot] - centers[slot] - strip_scroll
            previous = context_style_at_distance(previous, active, distance, span, source.subtitle_previous_distance_fade)
        if slot > anchor_slot or (slot == anchor_slot and previous_count) or is_overlap_entering:
            span = source.subtitle_next_lines if source.subtitle_next_lines >= 0 else last_slot - anchor_slot
            distance = (1.0 if is_overlap_entering else slot - anchor_slot) + (1.0 - p if previous_count else 0.0)
            if strip_window is not None and source.subtitle_next_lines < 0:
                span = (axis - anchor_position if sign > 0 else anchor_position) / height
                if is_overlap_entering:
                    distance = 1.0 + (strip_scroll if previous_count else 0.0)
                else:
                    distance = centers[slot] - centers[anchor_slot] + strip_scroll
            upcoming = context_style_at_distance(upcoming, active, distance, span, source.subtitle_next_distance_fade)
        is_current = has_current and current <= index < current + count
        original_inner = original_layout[original_index][1]
        karaoke_current = (is_current and source.subtitle_karaoke_enabled and karaoke_line
                           and original_inner < len(item._subtitle_word_reveal))
        karaoke_alpha = float(active["opacity"]) * item._subtitle_emphasis if karaoke_current else 0.0
        was_current = 0 <= boundary - previous_count <= index < boundary
        if overlap_blend is not None:
            from_role, blend = overlap_blend
            if from_role == "current":
                start = end = active
                blend = 1.0
            elif from_role == "next":
                start, end = upcoming, active
            else:
                start, end = previous, active
        elif is_current:
            start, end = (upcoming, active) if transitioning else (previous, active)
            blend = p if transitioning else item._subtitle_emphasis
        elif was_current:
            start, end = previous, active
            blend = item._subtitle_previous_emphasis * (1.0 - p)
        else:
            # A retained anchor has finished singing. It is history, even
            # though its row remains centered until a successor appears.
            held = anchored and not has_current and not item._subtitle_before_first and slot == anchor_slot
            start = end = previous if index < boundary or held else upcoming
            blend = 0.0
        color = _mix(QColor(str(start["color"])), QColor(str(end["color"])), blend)
        size = float(start["size"]) + (float(end["size"]) - float(start["size"])) * blend
        alpha = float(start["opacity"]) + (float(end["opacity"]) - float(start["opacity"])) * blend
        blur = float(start["blur"]) + (float(end["blur"]) - float(start["blur"])) * blend
        weight = round(float(start["font_weight"]) + (float(end["font_weight"]) - float(start["font_weight"])) * blend)
        italic = bool((end if blend >= 0.5 else start)["italic"])
        if is_current and transitioning and item._subtitle_emphasis < 1.0:
            # A held short cue can finish scrolling while its highlight
            # releases. Blend the moving row toward history independently
            # of the scroll clock so it does not flash at the final frame.
            released = 1.0 - item._subtitle_emphasis
            color = _mix(color, QColor(str(previous["color"])), released)
            size += (float(previous["size"]) - size) * released
            alpha += (float(previous["opacity"]) - alpha) * released
            blur += (float(previous["blur"]) - blur) * released
            weight = round(weight + (float(previous["font_weight"]) - weight) * released)
            if released >= .5:
                italic = bool(previous["italic"])
        # Gap readability is the underlying lyric state. Blend the temporary
        # row's previous/next styling AFTER it, so a held cue does not stay
        # sharp while the marker occupies the current position.
        if item._subtitle_gap_unblurred and slot == anchor_slot:
            blur = 0.0
        if (original_index in item._subtitle_blur_restore_lines
                and (intro is None or not intro.exiting)):
            # During an interlude the held cue has already acquired its
            # previous-role blur. Replaying the gap restoration would dip
            # that blur again halfway through the marker's exit.
            blur *= item._subtitle_blur_restore_progress
        waiting_amount = 0.0
        if intro is not None:
            role = "next" if intro.before_first or slot > held_slot else "previous"
            distance = slot + 1 if intro.before_first else (
                slot - held_slot if role == "next" else held_slot - slot + 1
            )
            if intro.before_first:
                span = source.subtitle_next_lines + 1 if source.subtitle_next_lines >= 0 else last_slot + 1
            elif role == "next":
                span = source.subtitle_next_lines if source.subtitle_next_lines >= 0 else last_slot - held_slot
            else:
                span = source.subtitle_context_lines + 1 if source.subtitle_context_lines >= 0 else held_slot + 1
            waiting = context_style_at_distance(
                _display_line_style(source, role, overrides, line_index, karaoke_line), active, distance, span,
                source.subtitle_next_distance_fade if role == "next" else source.subtitle_previous_distance_fade,
            )
            amount = intro.opacity
            if effect == "cascade" and role == "next" and not is_current:
                delayed = stagger_progress(source, intro.raw_progress, slot, max(0, held_slot + 1), last_slot)
                amount = 1 - delayed if intro.exiting else delayed
            waiting_amount = amount
            color = _mix(color, QColor(str(waiting["color"])), amount)
            size += (float(waiting["size"]) - size) * amount
            alpha += (float(waiting["opacity"]) - alpha) * amount
            blur += (float(waiting["blur"]) - blur) * amount
            weight = round(weight + (float(waiting["font_weight"]) - weight) * amount)
            if amount >= 0.5:
                italic = bool(waiting["italic"])
        if is_current and transitioning and not item._subtitle_incoming_visible:
            alpha *= p
        if index < leaving:
            alpha *= 1.0 - p
        pose_p = (
            p if transitioning else
            overlap_blend[1] if is_overlap_entering else
            (1.0 - overlap_blend[1]) if is_overlap_exiting else p
        )
        offset, extra_scale, glow, reveal, opacity = cue_effect_pose(
            source, pose_p, blend,
            current=(is_current and not (transitioning and is_overlap_entering)) or (is_overlap_entering and not transitioning),
            previous=was_current or is_overlap_exiting,
            incoming_visible=item._subtitle_incoming_visible,
            transitioning=transitioning or is_overlap_entering or is_overlap_exiting,
        )
        if intro is None or not intro.exiting:
            offset *= 1 - waiting_amount
        extra_scale = 1 + (extra_scale - 1) * (1 - waiting_amount)
        glow *= 1 - waiting_amount
        reveal *= 1 - waiting_amount
        alpha *= 1 + (opacity - 1) * (1 - waiting_amount)
        if strip_window is not None:
            old_first, old_last, new_first, new_last = strip_window
            old_visible = old_first <= slot < old_last
            new_visible = new_first <= slot < new_last
            if not old_visible and not new_visible:
                continue
        row_pose = item._subtitle_row_fades.get(original_index)
        overlap_pose = item._subtitle_overlap_row_poses.get(original_index)
        row_fade = row_pose.opacity if row_pose is not None else 1.0
        if overlap_pose is not None:
            row_fade *= overlap_pose.opacity
        if was_current and transitioning and source.subtitle_fade_out:
            # A faded cue must not flash back as the strip begins scrolling.
            row_fade *= p if source.subtitle_context_lines else 0.0
        alpha *= row_fade
        karaoke_alpha *= row_fade
        if row_pose is not None:
            blur += row_pose.blur
            extra_scale *= row_pose.scale
        if overlap_pose is not None:
            blur += overlap_pose.blur
            extra_scale *= overlap_pose.scale
        cue_release, timed_words = item._subtitle_timed_words.get(original_index, (None, ()))
        if max(alpha, karaoke_alpha) <= _VISIBLE and (
            cue_release is None or not was_current
        ):
            continue

        scroll = source.subtitle_scroll_offset
        if compact_layout and transitioning and not horizontal:
            scroll = (previous_extent + scroll_anchor_extent) / 2 * height * (1 - t) if previous_count else 0.0
        if transitioning and effect == "cascade":
            scroll = (previous_extent + scroll_anchor_extent) / 2 * height * (1.0 - p) if previous_count else 0.0
        if horizontal:
            scroll = (step * (1.0 - p) if previous_count else 0.0) if transitioning else 0.0
        if intro is not None and intro.exiting:
            # The virtual cue already moved the held lyric aside. Interpolate
            # once toward the new layout, rather than applying two scrolls.
            scroll = 0.0
        layout_offset = 0.0 if intro is not None else offset
        if horizontal:
            x = rect.left() + anchor_position + sign * ((slot - anchor_slot) * step + scroll + layout_offset)
            row = QRectF(x - width / 2, rect.center().y() + (inner - total / 2) * height - overlap_shift, width, height)
        elif anchored:
            distance = (centers[slot] - centers[anchor_slot]) * height
            row = QRectF(rect.left() + 12, rect.top() + anchor_position + sign * (
                distance + scroll + layout_offset
            ) + (inner - total / 2) * height, width, height)
        else:
            row = QRectF(rect.left() + 12, rect.top() + anchor_position + sign * (
                centers[slot] - block_extent / 2
            ) * height + (inner - total / 2) * height + sign * layout_offset, width, height)
        if intro is not None:
            if horizontal:
                relative = slot + 1 if intro.before_first else slot - held_slot - (1 if slot <= held_slot else 0)
                waiting_x = rect.left() + anchor_position + sign * relative * step
                row.translate((waiting_x - row.center().x()) * waiting_amount, 0)
            else:
                relative = centers[slot] + (1 if intro.before_first or slot > held_slot else 0) - held_end - 0.5
                waiting_y = intro_y + sign * relative * height + (inner - (total - 1) / 2) * height
                row.translate(0, (waiting_y - row.center().y()) * waiting_amount)
            row.translate(sign * offset if horizontal else 0, sign * offset if not horizontal else 0)
            if horizontal:
                x = row.center().x()

        if strip_window is not None:
            # Replacing an offscreen prefix must not change Qt's subpixel
            # raster origin through floating-point cancellation.
            row.moveTop(round(row.top(), 6))

        # A stable glyph size lets the role scale interpolate without rebuilding
        # the same blur raster for every intermediate font size.
        font_size = max(float(previous["size"]), float(active["size"]), float(upcoming["size"]))
        font = item._lyric_font(max(8, round(font_size)), weight, italic,
                                str(overrides.get("font_family", "")))
        painter.setFont(font)
        advance = item._lyric_text_advance(font, line) + 2
        fit = min(1.0, width / max(1.0, advance * size / font_size)) if source.subtitle_auto_shrink else 1.0
        fit = max(0.01 if source.subtitle_auto_wrap else (0.1 if horizontal else _MIN_FIT), fit)
        glyph_width = max(width, advance)
        row.setWidth(glyph_width)
        if alignment == Qt.AlignmentFlag.AlignRight:
            row.moveLeft((x + width / 2 if horizontal else rect.right() - 12) - glyph_width)
            pivot_x = x + width / 2 if horizontal else rect.right() - 12
        elif alignment == Qt.AlignmentFlag.AlignLeft:
            pivot_x = row.left()
        else:
            pivot_x = x if horizontal else rect.center().x()
            row.moveLeft(pivot_x - glyph_width / 2)
        painter.save()
        if index >= entering and strip_window is None:
            # New upcoming cues travel through the clipped edge at their normal
            # opacity, rather than materializing in the empty tail area. Every
            # physical line in a cue shares the same translation.
            padding = max(0.0, float(role_style(source, "next")["blur"])) * 3 + 2
            # Prefetched rows wait beyond the edge using the same entry origin
            # as a newly displayed cue, without adding any scroll distance.
            prefetch = index >= visible_end
            entry_index = visible_end if prefetch else entering
            # Advance only cues that will be visible in the following window;
            # other staged cues remain outside, ready for later boundaries.
            entry_progress = (item._subtitle_prefetch_progress if prefetch and index < prepared_end
                              else 0.0 if prefetch else p)
            entry_slot, _entry_inner, entry_total = layout[entry_index]
            if horizontal:
                entry_x = x + sign * (entry_slot - slot) * step
                distance = (rect.right() - (entry_x - width / 2) + padding if sign > 0 else
                            entry_x + width / 2 - rect.left() + padding)
                painter.translate(sign * max(0.0, distance) * (1 - entry_progress), 0)
            else:
                entry_center = (row.center().y() - (inner - (total - 1) / 2) * height
                                + sign * (centers[entry_slot] - centers[slot]) * height)
                distance = (rect.bottom() - (entry_center - entry_total * height / 2) + padding
                            if sign > 0 else entry_center + entry_total * height / 2 - rect.top() + padding)
                painter.translate(0, sign * max(0.0, distance) * (1 - entry_progress))
        if is_current and source.uses_bass_reaction:
            pose = music_reactive_pose(source.music_reactive_effect, item._music_reaction_level,
                                       source.music_reactive_strength, float(active["size"]))
            # Every physical line of the current cue shares one pivot.
            center = QPointF(pivot_x, row.center().y() + ((total - 1) / 2 - inner) * height)
            painter.translate(pose.dx, pose.dy)
            painter.translate(center)
            painter.rotate(pose.rotation)
            painter.scale(pose.scale * pose.scale_x, pose.scale)
            painter.translate(-center)
        if row_pose is not None and (row_pose.dx or row_pose.dy):
            painter.translate(row_pose.dx, row_pose.dy)
        if overlap_pose is not None and (overlap_pose.dx or overlap_pose.dy):
            painter.translate(overlap_pose.dx, overlap_pose.dy)
        scale = size / font_size * extra_scale * fit
        pivot = QPointF(pivot_x, row.center().y())
        painter.translate(pivot)
        painter.scale(scale, scale)
        painter.translate(-pivot)
        if row_pose is not None and (row_pose.clip_left > 0.0 or row_pose.clip_right < 1.0):
            text_span = max(1.0, advance)
            if alignment == Qt.AlignmentFlag.AlignRight:
                text_left = pivot_x - text_span
            elif alignment == Qt.AlignmentFlag.AlignLeft:
                text_left = pivot_x
            else:
                text_left = pivot_x - text_span / 2
            clip_x = text_left + text_span * row_pose.clip_left
            clip_w = max(0.0, text_span * (row_pose.clip_right - row_pose.clip_left))
            painter.setClipRect(
                QRectF(clip_x, row.top() - height, clip_w, row.height() + height * 2),
                Qt.ClipOperation.IntersectClip,
            )
        revealed, highlights = 0.0, None
        if karaoke_alpha > _VISIBLE:
            revealed = max(0.0, item._subtitle_word_reveal[original_inner] - offsets[index])
            highlights = (item._subtitle_word_highlight_ranges[original_inner]
                          if original_inner < len(item._subtitle_word_highlight_ranges) else None)
            if highlights is not None:
                # A wrapped row covers only part of its original lyric line.
                # Intersect every independently active word with that slice.
                highlights = tuple(
                    (max(0.0, a - offsets[index]), min(float(len(line)), b - offsets[index]))
                    for a, b in highlights
                    if b > offsets[index] and a < offsets[index] + len(line)
                )
        held_lift = (not has_current and anchored and slot == anchor_slot and karaoke_line
                     and source.subtitle_karaoke_lift > 0)

        row_blurs = []
        for radius, opacity in (
            (source.subtitle_glow_radius, alpha * (reveal + glow)),
            (blur, alpha * (1.0 - reveal)),
        ):
            if opacity > _VISIBLE and radius > 0:
                pixmap, margin = item._lyric_blur_pixmap(
                    line, color, radius, glyph_width, height, pixel_ratio, flags, font,
                )
                origin = QPointF(row.left() - margin, row.top() - margin)
                row_blurs.append((origin, pixmap, base_opacity * min(1.0, opacity)))
        sharp = alpha * (1.0 - reveal) if blur <= 0.0 else 0.0

        def paint_row(soft_edges=()):
            for origin, pixmap, opacity in row_blurs:
                painter.setOpacity(opacity)
                if recorder is None:
                    painter.drawPixmap(origin, pixmap)
                else:
                    recorder.pixmap(painter, origin, pixmap)
            if sharp > _VISIBLE:
                painter.setOpacity(base_opacity * sharp)
                painter.setPen(color)
                item._draw_text(painter, row, flags, line)
            # Sung words follow the audio clock even while the row fades or unblurs.
            if karaoke_alpha > _VISIBLE:
                painter.setOpacity(base_opacity * karaoke_alpha)
                if soft_edges:
                    paint_word_reveal(item, painter, row, flags, line, revealed,
                                      highlight_ranges=highlights, soft_edges=soft_edges)
                elif highlights is None:
                    paint_word_reveal(item, painter, row, flags, line, revealed)
                else:
                    paint_word_reveal(item, painter, row, flags, line, revealed, highlight_ranges=highlights)

        row_offset = offsets[index]
        if any(b > row_offset and a < row_offset + len(line) for a, b, _, _ in timed_words):
            _paint_karaoke_effects(item, painter, row, flags, line, row_offset, timed_words,
                                   base_opacity * karaoke_alpha, paint_row,
                                   lift_active=karaoke_current or held_lift,
                                   timed_glow_opacity=base_opacity * float(active["opacity"]) * row_fade,
                                   cue_release=cue_release)
        else:
            paint_row()
        painter.restore()
    painter.restore()


@lru_cache(maxsize=512)
def _grapheme_boundaries(text: str) -> tuple[int, ...]:
    """Convert Qt's UTF-16 grapheme boundaries to the lyric file's character offsets."""
    offsets = {0: 0}
    cursor = 0
    for index, character in enumerate(text, 1):
        cursor += 2 if ord(character) > 0xFFFF else 1
        offsets[cursor] = index
    finder = QTextBoundaryFinder(QTextBoundaryFinder.BoundaryType.Grapheme, text)
    boundaries = [0]
    while (cursor := finder.toNextBoundary()) >= 0:
        boundaries.append(offsets[cursor])
    return tuple(boundaries)


def _character_glow_targets(text, graphemes, start, end, fill, duration, age):
    """Visit only graphemes overlapping the word's reached prefix.

    Keep original full-grapheme whitespace filtering and timing arithmetic,
    including words clipped by wrapping and partial grapheme boundaries.
    """
    if fill <= start or end <= start:
        return []
    first_index = max(0, bisect_right(graphemes, start) - 1)
    stop_index = min(len(graphemes) - 1, bisect_left(graphemes, min(end, fill)))
    targets = []
    for index in range(first_index, stop_index):
        first, last = graphemes[index], graphemes[index + 1]
        if last > start and first < end and fill > max(start, first) and text[first:last].strip():
            targets.append((
                max(start, first), min(end, last),
                duration * (min(end, last) - max(start, first)) / (end - start),
                age - duration * (max(start, first) - start) / (end - start),
            ))
    return targets


def _paint_karaoke_effects(
    item, painter, row, flags, text, offset, timed_words, opacity, paint_row, *,
    lift_active, timed_glow_opacity, cue_release,
):
    source = item.source
    key, (positions, path) = _word_geometry(item, painter, row, flags, text)
    graphemes = _grapheme_boundaries(text)
    accent = QColor(source.subtitle_accent_color)
    glow_strength = source.subtitle_karaoke_glow_strength if source.uses_character_karaoke_glow else 0.0
    edge_width = source.subtitle_karaoke_edge_blur if opacity > _VISIBLE else 0.0
    lift_height = source.subtitle_karaoke_lift if lift_active else 0.0
    timed_mode = source.subtitle_karaoke_blur_mode
    timed_radius = source.subtitle_karaoke_blur_radius
    timed_glow = source.uses_timed_karaoke_glow
    fade_in = source.subtitle_karaoke_glow_fade_in
    fade_out = source.subtitle_karaoke_glow_fade_out
    active_radius = max(1.0, min(6.0, painter.font().pixelSize() * 0.075))
    glows, lifts, soft_edges = [], {}, []

    def unit_band(first, last):
        return tuple(sorted((_cursor_x(positions, first), _cursor_x(positions, last))))

    def glow_boundary(first, last):
        if last >= len(text):
            return None
        x_end = _cursor_x(positions, last)
        return x_end, x_end >= _cursor_x(positions, first)

    for a, b, age, duration in timed_words:
        start, end = a - offset, b - offset
        if end <= 0 or start >= len(text):
            continue
        progress = min(1.0, age / duration)
        fill = start + (end - start) * progress
        char = None
        if progress < 1 and 0 <= fill < len(text):
            index = bisect_right(graphemes, fill) - 1
            first, last = graphemes[index:index + 2]
            if text[first:last].strip():
                first, last = max(start, first), min(end, last)
                char = first, last, (fill - first) / (last - first)
        word_band = unit_band(start, end)
        character_band = unit_band(*char[:2]) if char else None
        if lift_height > 0:
            if source.subtitle_karaoke_lift_unit == "word":
                lifts[word_band] = lift_height * ease_out_cubic(progress)
            else:
                done = bisect_right(graphemes, min(fill, end)) - 1
                if done >= 0 and graphemes[done] > max(0, start):
                    lifts[unit_band(start, graphemes[done])] = lift_height
                if character_band:
                    lifts[character_band] = lift_height * ease_out_cubic(char[2])
        character_targets = []
        if cue_release is not None and timed_glow_opacity > _VISIBLE and (
            glow_strength > 0 or (timed_glow and source.subtitle_karaoke_blur_unit == "character")
        ):
            character_targets = _character_glow_targets(
                text, graphemes, start, end, fill, duration, age,
            )
            if glow_strength > 0:
                for first, last, seconds, unit_age in character_targets:
                    strength = _karaoke_glow_envelope(
                        "filling", seconds, unit_age, 0.0, cue_release,
                        fade_in=fade_in, fade_out=fade_out,
                    )
                    if strength > 0:
                        brightness = timed_glow_opacity * glow_strength * strength
                        glows.append((*unit_band(first, last), active_radius, brightness, glow_boundary(first, last)))
        if cue_release is not None and timed_glow_opacity > _VISIBLE and timed_glow:
            if source.subtitle_karaoke_blur_unit == "word":
                targets = [(start, end, duration, age)]
            else:
                targets = character_targets
            for first, last, seconds, unit_age in targets:
                strength = _karaoke_glow_envelope(
                    timed_mode, seconds, unit_age, source.subtitle_karaoke_blur_min_duration, cue_release,
                    fade_in=fade_in, fade_out=fade_out,
                )
                if strength > 0:
                    reached = min(last, fill)
                    if reached <= first:
                        continue
                    # Do not overwrite the fill's grapheme index: edge blur below
                    # still needs it, even when the glow reaches the last boundary.
                    glow_boundary_index = min(len(graphemes) - 1, bisect_left(graphemes, reached))
                    active_end = min(last, graphemes[glow_boundary_index])
                    completed = min(reached, max(first, graphemes[max(0, glow_boundary_index - 1)]))
                    if reached == active_end:
                        completed = reached
                    # The full halo ends at the active grapheme. Its own halo
                    # fades in with the fill, keeping untouched glyphs unlit.
                    boundary = glow_boundary(first, active_end)
                    brightness = timed_glow_opacity * strength
                    if completed > first:
                        glows.append((*unit_band(first, completed), timed_radius, brightness, boundary))
                    if active_end > completed:
                        fraction = (reached - completed) / (active_end - completed)
                        glows.append((*unit_band(completed, active_end), timed_radius, brightness * fraction, boundary))
        if edge_width > 0 and progress < 1 and 0 < fill < len(text):
            x = _cursor_x(positions, fill)
            # Follow the local writing direction (which may change within a span).
            first, last = graphemes[index:index + 2]
            glyph_start, glyph_end = _cursor_x(positions, first), _cursor_x(positions, last)
            direction = 1 if glyph_end >= glyph_start else -1
            row_start, row_end = positions[0], positions[-1]
            before = min(edge_width / 2, max(0.0, direction * (x - row_start)))
            after = min(edge_width / 2, max(0.0, direction * (row_end - x)))
            if before > 0.01 and after > 0.01:
                soft_edges.append((x - direction * before, x + direction * after,
                                   before / (before + after)))

    segments = []
    if lifts:
        edges = sorted({edge for band in lifts for edge in band})
        for left, right in zip(edges, edges[1:]):
            lift = max((height for (a, b), height in lifts.items() if a <= left and right <= b), default=0.0)
            if lift > 0 and right - left > 0.01:
                if segments and segments[-1][1:] == (left, lift):
                    segments[-1] = (segments[-1][0], right, lift)
                else:
                    segments.append((left, right, lift))
    if glows:
        ratio = device_pixel_ratio(painter)
        glow_layers = {}
        for left, right, radius, brightness, boundary in glows:
            key_at_fill = (left, right, radius, boundary)
            glow_layers[key_at_fill] = max(brightness, glow_layers.get(key_at_fill, 0.0))
        for (left, right, radius, boundary), brightness in glow_layers.items():
            if right - left <= 0.01 or brightness <= _VISIBLE:
                continue
            painter.save()
            if boundary is not None:
                x, forward = boundary
                padding = radius * 3 + lift_height + 2
                clip = row.adjusted(-padding, -padding, padding, padding)
                if forward:
                    clip.setRight(row.left() + x)
                else:
                    clip.setLeft(row.left() + x)
                painter.setClipRect(clip, Qt.ClipOperation.IntersectClip)
            cursor = left
            for start, end, lift in segments:
                if start >= right:
                    break
                if end <= cursor:
                    continue
                if start > cursor:
                    _paint_lyric_halo(item, painter, row, key, path, accent, ratio, radius,
                                      cursor, start, 0.0, brightness)
                cursor = min(end, right)
                _paint_lyric_halo(item, painter, row, key, path, accent, ratio, radius,
                                  max(left, start), cursor, lift, brightness)
            if cursor < right:
                _paint_lyric_halo(item, painter, row, key, path, accent, ratio, radius,
                                  cursor, right, 0.0, brightness)
            painter.restore()
    if not segments:
        paint_row(soft_edges)
        return

    bounds = path.boundingRect().translated(row.topLeft()).united(row)
    margin = max(source.text_stroke_width, source.subtitle_glow_radius, 12.0) * 3 + lift_height + 2
    bounds.adjust(-margin, -margin, margin, margin)
    rest = QPainterPath()
    rest.addRect(bounds)
    for left, right, _lift in segments:
        band = QPainterPath()
        band.addRect(QRectF(row.left() + left, bounds.top(), right - left, bounds.height()))
        rest = rest.subtracted(band)
    painter.save()
    painter.setClipPath(rest, Qt.ClipOperation.IntersectClip)
    paint_row(soft_edges)
    painter.restore()
    for left, right, lift in segments:
        painter.save()
        band = QRectF(row.left() + left, bounds.top(), right - left, bounds.height())
        painter.setClipRect(band, Qt.ClipOperation.IntersectClip)
        painter.translate(0, -lift)
        paint_row(soft_edges)
        painter.restore()


def _paint_lyric_halo(item, painter, row, key, path, color, ratio, radius, left, right, lift, opacity):
    if right - left <= 0.01:
        return
    glow_key = ("karaoke glow", key, left, right, color.getRgbF(), radius, ratio)
    cached = item._get_lyric_ghost(glow_key)
    if cached is None:

        def paint_glyph(raster):
            raster.translate(-left, 0)
            raster.setClipRect(QRectF(left, 0, right - left, row.height()))
            raster.fillPath(path, color)

        cached = item._blurred_raster(
            paint_glyph, QSizeF(right - left, row.height()), radius, ratio, solid_color=color,
        )
        item._remember_lyric_ghost(glow_key, cached)
    pixmap, margin = cached
    painter.setOpacity(opacity)
    painter.drawPixmap(QPointF(row.left() + left - margin, row.top() - margin - lift), pixmap)


def _karaoke_glow_envelope(mode, duration, age, minimum, cue_release=0.0, *, fade_in, fade_out):
    released_for = cue_release if mode == "continuous" else cue_release + max(0.0, age - duration)
    if fade_out == 0 and mode != "continuous" and age >= duration:
        return 0.0
    fade = 1.0 - ease_in_out_cubic(released_for / fade_out) if fade_out else 1.0
    attack = ease_out_cubic(min(age, duration) / fade_in) if fade_in else 1.0
    if mode == "long":
        peak = clamp_progress((duration - minimum) / (2 * minimum))
        return peak * ease_in_out_cubic(age / duration) * attack * fade
    return attack * fade


def _qtextline_cursor_x(line, cursor: int) -> float:
    """Handle scalar and (x, adjusted-cursor) Qt/PySide6 return variants.

    The track-details TTML widget supports both forms already; the shared
    Canvas/MP4 karaoke renderer must not crash on the scalar-only binding.
    """
    result = line.cursorToX(cursor)
    return float(result[0] if isinstance(result, tuple) else result)


def _word_geometry(item, painter, row, flags, text):
    key = (painter.font().key(), text, row.width(), row.height(), str(flags), item._line_spacing(flags))
    cached = item._lyric_reveal_cache.get(key)
    if cached is None:
        if len(item._lyric_reveal_cache) >= 64:
            item._lyric_reveal_cache.clear()
        layout = QTextLayout(text, painter.font())
        option = QTextOption()
        option.setAlignment(flags & (Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignRight
                                     | Qt.AlignmentFlag.AlignHCenter))
        option.setWrapMode(QTextOption.WrapMode.NoWrap)
        layout.setTextOption(option)
        layout.beginLayout()
        line = layout.createLine()
        line.setLineWidth(row.width())
        layout.endLayout()
        positions, cursor = [_qtextline_cursor_x(line, 0)], 0
        for char in text:
            cursor += 2 if ord(char) > 0xFFFF else 1
            positions.append(_qtextline_cursor_x(line, cursor))
        path = item._text_layout_path(painter, QRectF(0, 0, row.width(), row.height()), flags, text)
        cached = (tuple(positions), path)
        item._lyric_reveal_cache[key] = cached
    return key, cached


def _cursor_x(positions, position):
    position = max(0.0, min(float(len(positions) - 1), position))
    index = int(position)
    x = positions[index]
    return x + (positions[index + 1] - x) * (position - index) if index + 1 < len(positions) else x


def paint_word_reveal(item, painter: QPainter, row: QRectF, flags, text: str, revealed: float,
                      *, highlight_ranges: tuple[tuple[float, float], ...] | None = None,
                      soft_edges=()) -> None:
    """Reuse shaped glyphs while supporting multiple simultaneously sung words."""
    if revealed <= 0 and not highlight_ranges:
        return
    key, (positions, path) = _word_geometry(item, painter, row, flags, text)
    accent = QColor(item.source.subtitle_accent_color)
    recorder = getattr(item, "_export_text_quads", None)

    def draw_accent():
        if recorder is None:
            painter.fillPath(path, accent)
        else:
            recorder.accent(painter, path, accent, key)

    painter.save()
    painter.translate(row.topLeft())
    if soft_edges:
        painter.save()
        clip = QPainterPath()
        clip.addRect(path.boundingRect().adjusted(-1, -1, 1, 1))
        for start, end, _stop in soft_edges:
            band = QPainterPath()
            band.addRect(QRectF(min(start, end), 0, abs(end - start), row.height()))
            clip = clip.subtracted(band)
        painter.setClipPath(clip, Qt.ClipOperation.IntersectClip)
    if highlight_ranges is None:
        # Preserve the established prefix renderer exactly for ordinary lyrics,
        # including bidi text whose cursor endpoints do not bound the glyphs.
        whole = min(len(text), int(revealed))
        left, boundary = positions[0], positions[whole]
        if whole < len(text):
            boundary += (positions[whole + 1] - boundary) * (revealed - whole)
            painter.save()
            painter.setClipRect(QRectF(min(left, boundary), 0, abs(boundary - left), row.height()),
                                Qt.ClipOperation.IntersectClip)
        draw_accent()
        if whole < len(text):
            painter.restore()
    else:
        for start, end in highlight_ranges:
            if end <= start:
                continue
            left, right = _cursor_x(positions, start), _cursor_x(positions, end)
            painter.save()
            painter.setClipRect(QRectF(min(left, right), 0, abs(right - left), row.height()),
                                Qt.ClipOperation.IntersectClip)
            draw_accent()
            painter.restore()
    if soft_edges:
        painter.restore()
        transparent = QColor(accent)
        transparent.setAlpha(0)
        for start, end, stop in soft_edges:
            painter.save()
            painter.setClipRect(QRectF(min(start, end), 0, abs(end - start), row.height()),
                                Qt.ClipOperation.IntersectClip)
            gradient = QLinearGradient(start, 0.0, end, 0.0)
            gradient.setColorAt(0.0, accent)
            middle = QColor(accent)
            middle.setAlphaF(accent.alphaF() * 0.5)
            gradient.setColorAt(stop, middle)
            gradient.setColorAt(1.0, transparent)
            painter.fillPath(path, gradient)
            painter.restore()
    painter.restore()


def paint_intro(item: "SourceItem", painter: QPainter, rect: QRectF, y: float) -> None:
    """Small vector indicators: brightness, breathing, travel, height and rotation."""
    source, state = item.source, item._subtitle_intro_state
    style = role_style(source, "current")
    unit = max(4.0, source.font_size * float(style["scale"]) * source.subtitle_intro_scale)
    radius = min(unit * 0.095, rect.width() / 18, rect.height() / 8)
    spacing = radius * 4.8
    kind = source.subtitle_intro_style
    count = 5 if kind == "bars" else 3
    width = radius * 8 if kind in {"ring", "orbit", "ripple"} else (count - 1) * spacing + radius * 2
    x = rect.center().x()
    x = max(rect.left() + width / 2 + 12, min(rect.right() - width / 2 - 12, x))
    y = max(rect.top() + radius * 3, min(rect.bottom() - radius * 3, y))
    if source.text_alignment != "center":
        x = rect.left() + width / 2 + 12 if source.text_alignment == "left" else rect.right() - width / 2 - 12
    # Hold the last waiting pose during departure, preventing a new pulse
    # from brightening a dot that is already fading away.
    phase_time = state.elapsed - max(0.0, -state.remaining) if state.exiting else state.elapsed
    phase = (phase_time / source.subtitle_intro_period) % 1.0
    color = QColor(str(style["color"]))
    exit_pose = intro_exit_pose(source.subtitle_intro_exit, state.raw_progress) if state.exiting else None
    base = painter.opacity() * float(style["opacity"]) * (exit_pose.opacity if exit_pose else state.opacity)
    if exit_pose:
        horizontal = source.subtitle_flow_direction in {"left", "right"}
        sign = -1 if source.subtitle_flow_direction in {"down", "right"} else 1
        painter.translate(sign * exit_pose.travel * unit if horizontal else 0,
                          sign * exit_pose.travel * unit if not horizontal else 0)
        painter.translate(x, y)
        painter.scale(exit_pose.scale * exit_pose.spread, exit_pose.scale * exit_pose.spread)
        painter.translate(-x, -y)
        if exit_pose.reveal < 1:
            painter.setClipRect(QRectF(x - width / 2, y - radius * 4,
                                      width * exit_pose.reveal, radius * 8), Qt.ClipOperation.IntersectClip)
    painter.setPen(Qt.PenStyle.NoPen)
    if kind == "orbit":
        painter.setBrush(color)
        for index in range(3):
            angle = 2 * pi * (phase + index / 3)
            painter.setOpacity(base * (1 - index * .22))
            painter.drawEllipse(QPointF(x + cos(angle) * radius * 2.8, y + sin(angle) * radius * 2.8),
                                radius * .7, radius * .7)
        return
    if kind == "ripple":
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(color, max(1.0, radius * .5)))
        for index in range(3):
            pulse = (phase + index / 3) % 1
            painter.setOpacity(base * sin(pi * pulse) ** 2)
            size = radius * (.4 + 3.1 * pulse)
            painter.drawEllipse(QPointF(x, y), size, size)
        return
    if kind == "comet":
        painter.setBrush(color)
        for index in range(5):
            pulse = (phase - index * .07) % 1
            painter.setOpacity(base * (1 - index / 6) * sin(pi * pulse) ** 2)
            size = radius * (1 - index * .12)
            painter.drawEllipse(QPointF(x + (pulse - .5) * spacing * 2, y), size, size)
        return
    if kind == "ring":
        ring = QRectF(x - radius * 3, y - radius * 3, radius * 6, radius * 6)
        pen = QPen(color, max(1.0, radius * 0.7), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setOpacity(base * 0.18)
        painter.drawEllipse(ring)
        painter.setOpacity(base)
        painter.drawArc(ring, round((90 - phase * 360) * 16), -100 * 16)
        return
    from app.animation.curves import ease_in_out_cubic
    for index in range(count):
        pulse = (1 + sin(2 * pi * (phase - index * 0.13))) / 2
        brightness, shift, scale = 0.25 + 0.75 * pulse, 0.0, 1.0
        if kind == "dots":
            light = ease_in_out_cubic((phase - 0.1 - index * 0.17) / 0.18)
            light *= 1 - ease_in_out_cubic((phase - 0.8) / 0.2)
            brightness = 0.18 + 0.82 * light
        elif kind == "breathing":
            pulse = (1 - sin(2 * pi * phase + pi / 2)) / 2
            brightness, scale = 0.2 + 0.8 * pulse, 0.85 + 0.15 * pulse
        elif kind == "wave":
            shift = -radius * 1.8 * pulse
        painter.setOpacity(base * brightness)
        painter.setBrush(color)
        center = QPointF(x + (index - (count - 1) / 2) * spacing, y + shift)
        if kind == "bars":
            height = radius * (2 + 4 * pulse)
            painter.drawRoundedRect(QRectF(center.x() - radius * 0.55, y - height / 2,
                                          radius * 1.1, height), radius * 0.55, radius * 0.55)
        else:
            painter.drawEllipse(center, radius * scale, radius * scale)
