"""Canvas renderer for SourceType.NOW_PLAYING, split out of
SourceItem._paint_legacy."""

from __future__ import annotations

from math import pi, sin
from typing import TYPE_CHECKING

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor, QFont, QFontMetricsF, QLinearGradient, QPainter, QPainterPath, QPen, QRadialGradient,
)

from app.animation.now_playing import KARAOKE_STYLES, MOTION_STYLES, clip_exit, paint_art
from app.canvas.renderers.base import paint_background, paint_selection_guide
from app.preview.text_template import expand_placeholder_labels
from app.utils.now_playing_style_paint import paint_now_playing_surface

if TYPE_CHECKING:
    from app.canvas.source_item import SourceItem


def render(
    item: "SourceItem", painter: QPainter, option: object, widget: object | None = None,
) -> None:
    painter.save()
    if item.now_playing_frame:
        clip_exit(painter, item.boundingRect(), item.source.now_playing_exit_animation,
                  item.now_playing_frame[1])
    rect, _fill, _pen = paint_background(item, painter)
    paint_card(item, painter, rect)
    painter.restore()
    paint_selection_guide(item, painter, rect)


def _resolve_ink(hex_value: str, fallback: QColor, alpha_scale: float = 1.0) -> QColor:
    if hex_value:
        custom = QColor(hex_value)
        if custom.isValid():
            return custom
    color = QColor(fallback)
    if alpha_scale < 1.0:
        color.setAlpha(max(0, min(255, round(color.alpha() * alpha_scale))))
    return color


def _parse_card_content(item: "SourceItem") -> tuple[str, str, list[str]]:
    """Return (label, title, detail_lines) honoring custom multi-line templates."""
    source = item.source
    label = source.now_playing_label.strip()
    if label and "%" in label and item.now_playing_frame is None:
        korean = bool(getattr(item.scene(), "placeholder_labels_korean", False))
        label = expand_placeholder_labels(label, korean)

    rendered = item._render_text() or ""
    lines = [line.strip() for line in rendered.splitlines() if line.strip()]
    # Preserve backward compatibility with legacy 3-line "NOW PLAYING\nTitle\nArtist" text.
    if len(lines) >= 2 and lines[0].upper() == "NOW PLAYING":
        lines = lines[1:]

    title = lines[0] if lines else source.name
    detail_lines = lines[1:] if len(lines) > 1 else []
    return label, title, detail_lines


def _scaled_font(
    item: "SourceItem",
    size_px: float,
    weight: int,
    *,
    tracking: float | None = None,
) -> QFont:
    font = item.text_font(max(1, round(size_px)), weight)
    font.setPixelSize(max(1, round(size_px)))
    if tracking is not None and abs(tracking) > 0.01:
        font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, tracking)
    return font


def _paint_cover_thumbnail(
    item: "SourceItem",
    painter: QPainter,
    area: QRectF,
    *,
    circular: bool,
    ink: QColor,
    accent: QColor | None,
) -> None:
    """Paint the track's album cover (or a restrained disc placeholder on canvas)."""
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    radius = area.width() / 2.0 if circular else min(10.0, area.width() * 0.14)
    clip = QPainterPath()
    if circular:
        clip.addEllipse(area)
    else:
        clip.addRoundedRect(area, radius, radius)
    painter.setClipPath(clip, Qt.ClipOperation.IntersectClip)

    cover = item.karaoke_cover
    if cover is not None and not cover.isNull():
        side = min(cover.width(), cover.height())
        crop = QRectF((cover.width() - side) / 2.0, (cover.height() - side) / 2.0, side, side)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.drawPixmap(area, cover, crop)
    else:
        # Restrained architectural disc placeholder when editing on canvas.
        bg = QLinearGradient(area.topLeft(), area.bottomRight())
        bg.setColorAt(0.0, QColor("#1D222D"))
        bg.setColorAt(1.0, QColor("#11141B"))
        painter.fillRect(area, bg)
        center = area.center()
        outer_r = area.width() * 0.34
        ring_color = QColor(ink)
        ring_color.setAlpha(48)
        painter.setPen(QPen(ring_color, max(1.0, area.width() * 0.016)))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(center, outer_r, outer_r)
        painter.drawEllipse(center, outer_r * 0.62, outer_r * 0.62)
        dot_color = QColor(accent) if (accent is not None and accent.isValid()) else QColor(ink)
        dot_color.setAlpha(140)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(dot_color)
        painter.drawEllipse(center, max(2.0, outer_r * 0.18), max(2.0, outer_r * 0.18))
    painter.restore()

    # Subtle 1px rim for clean separation against any card surface.
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    rim = QColor(ink)
    rim.setAlpha(42)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(QPen(rim, 1.0))
    if circular:
        painter.drawEllipse(area.adjusted(0.5, 0.5, -0.5, -0.5))
    else:
        painter.drawRoundedRect(area.adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)
    painter.restore()


def paint_card(item: "SourceItem", painter: QPainter, rect: QRectF) -> None:
    source = item.source
    style = source.now_playing_style
    accent = QColor(source.now_playing_accent_color) if source.now_playing_accent_color else None
    if accent is not None and not accent.isValid():
        accent = None

    text_color = QColor(source.outline_color)
    if style not in KARAOKE_STYLES:
        text_color = paint_now_playing_surface(
            painter, rect, style,
            QColor(source.fill_color), QColor(source.outline_color), source.border_radius,
            accent=accent,
        )

    label, title, detail_lines = _parse_card_content(item)
    align = {
        "center": Qt.AlignmentFlag.AlignHCenter,
        "right": Qt.AlignmentFlag.AlignRight,
    }.get(source.now_playing_align, Qt.AlignmentFlag.AlignLeft)

    if style in KARAOKE_STYLES:
        _paint_karaoke(item, painter, rect, label, title, detail_lines, align, accent)
        return

    label_color = _resolve_ink(source.now_playing_label_color, text_color, 0.64)
    subtitle_color = _resolve_ink(source.now_playing_subtitle_color, text_color, 0.72)
    base_size = max(10.0, float(source.font_size))
    title_weight = max(100, min(900, int(source.font_weight or 700)))
    label_weight = max(400, min(700, title_weight))
    subtitle_weight = max(300, min(500, title_weight - 200))

    if style in MOTION_STYLES:
        elapsed = item.now_playing_frame[0] if item.now_playing_frame else 1.0
        cover = item.karaoke_cover if source.now_playing_show_cover else None
        area = paint_art(
            painter, rect, style, elapsed, text_color, accent=accent, cover=cover,
        )
        details = " · ".join(detail_lines) if detail_lines else ""
        rows = [
            (label, source.now_playing_label_scale, label_weight, label_color, source.now_playing_label_tracking),
            (title, 1.15, title_weight, text_color, None),
            (details, source.now_playing_subtitle_scale, subtitle_weight, subtitle_color, None),
        ]
        active = [row for row in rows if row[0]]
        if not active or area.width() <= 4.0 or area.height() <= 4.0:
            return
        gap = max(2.0, min(float(source.now_playing_line_gap), area.height() * 0.12))
        heights = []
        fonts = []
        for _text, factor, weight, _color, tracking in active:
            px = max(9.0, base_size * factor * 1.12)
            font = _scaled_font(item, px, weight, tracking=tracking)
            fm = QFontMetricsF(font)
            heights.append(fm.height())
            fonts.append(font)
        total_h = sum(heights) + gap * max(0, len(active) - 1)
        if total_h > area.height() and total_h > 0:
            shrink = area.height() / total_h
            heights = [h * shrink for h in heights]
            for idx, font in enumerate(fonts):
                font.setPixelSize(max(1, int(font.pixelSize() * shrink)))
            gap *= shrink
            total_h = area.height()

        y = area.top() + max(0.0, (area.height() - total_h) * 0.5)
        effective_duration = (
            item.now_playing_resolved_duration
            if item.now_playing_resolved_duration is not None
            else source.now_playing_duration
        )
        timing = min(0.55, effective_duration * 0.45)
        for index, ((text, _factor, _weight, color, _tracking), row_h, font) in enumerate(
            zip(active, heights, fonts),
        ):
            line = QRectF(area.left(), y, area.width(), row_h)
            y += row_h + gap
            painter.save()
            painter.setFont(font)
            painter.setPen(color)
            phase = min(1.0, max(0.0, (elapsed / max(0.01, timing) - index * 0.14) / 0.72))
            painter.setClipRect(
                line.adjusted(0, row_h * (1.0 - phase) ** 3, 0, 0),
                Qt.ClipOperation.IntersectClip,
            )
            fitted = QFontMetricsF(font).elidedText(
                text, Qt.TextElideMode.ElideRight, max(0.0, line.width()),
            )
            item._draw_text(painter, line, align | Qt.AlignmentFlag.AlignVCenter, fitted)
            painter.restore()
        return

    # --- Modern editorial / card / glass / outline / accent / gradient / broadcast / pill / minimal ---
    pad = max(0.0, min(float(source.now_playing_padding), min(rect.width(), rect.height()) * 0.35))
    pad_left = pad
    pad_right = pad
    if style == "accent":
        pad_left = max(pad, 24.0)
    elif style == "broadcast":
        pad_left = max(pad, 18.0)
    elif style == "pill":
        pill_inset = max(pad, rect.height() * 0.24)
        pad_left = pill_inset if not source.now_playing_show_cover else max(8.0, rect.height() * 0.12)
        pad_right = pill_inset
    elif style == "editorial":
        pad_left = max(4.0, pad * 0.45)
        pad_right = max(4.0, pad * 0.45)

    pad_top = min(pad, max(12.0, rect.height() * 0.085)) if label and style not in {"pill", "broadcast"} else pad * 0.65
    pad_bottom = min(pad, max(10.0, rect.height() * 0.085))
    content = rect.adjusted(pad_left, pad_top, -pad_right, -pad_bottom)
    if content.width() <= 4.0 or content.height() <= 4.0:
        return

    # Optional album cover thumbnail inside the card.
    if source.now_playing_show_cover:
        is_pill = style == "pill"
        thumb_size = (
            max(16.0, rect.height() - pad_left * 2.0)
            if is_pill
            else min(content.height(), content.width() * 0.32)
        )
        thumb_size = max(16.0, min(thumb_size, rect.height() - 8.0))
        thumb_gap = max(12.0, thumb_size * 0.18)
        thumb_y = rect.center().y() - thumb_size / 2.0
        if align == Qt.AlignmentFlag.AlignRight and not is_pill:
            thumb_rect = QRectF(content.right() - thumb_size, thumb_y, thumb_size, thumb_size)
            content = QRectF(
                content.left(), content.top(),
                max(0.0, content.width() - thumb_size - thumb_gap), content.height(),
            )
        else:
            thumb_x = (rect.left() + pad_left) if is_pill else content.left()
            thumb_rect = QRectF(thumb_x, thumb_y, thumb_size, thumb_size)
            shift = (thumb_rect.right() + thumb_gap) - content.left()
            content = QRectF(
                thumb_rect.right() + thumb_gap, content.top(),
                max(0.0, content.width() - max(0.0, shift)), content.height(),
            )
        _paint_cover_thumbnail(
            item, painter, thumb_rect, circular=is_pill, ink=text_color, accent=accent,
        )
        if content.width() <= 8.0:
            return

    gap = max(0.0, float(source.now_playing_line_gap))
    label_px = max(8.0, base_size * max(0.2, float(source.now_playing_label_scale)))
    title_px = max(10.0, base_size * 1.15)
    subtitle_px = max(8.0, base_size * max(0.2, float(source.now_playing_subtitle_scale)))

    label_font = _scaled_font(
        item, label_px, label_weight, tracking=float(source.now_playing_label_tracking),
    )
    title_font = _scaled_font(item, title_px, title_weight)
    subtitle_font = _scaled_font(item, subtitle_px, subtitle_weight)

    # Decide how to render detail lines (1 subtitle + optional secondary detail line if room allows).
    subtitle_blocks: list[tuple[str, QFont, QColor]] = []
    if len(detail_lines) == 1:
        subtitle_blocks.append((detail_lines[0], subtitle_font, subtitle_color))
    elif len(detail_lines) >= 2:
        if content.height() >= (label_px + title_px + subtitle_px * 2.8 + gap * 3.0):
            subtitle_blocks.append((detail_lines[0], subtitle_font, subtitle_color))
            tertiary_font = _scaled_font(item, max(8.0, subtitle_px * 0.86), max(300, subtitle_weight))
            tertiary_color = QColor(subtitle_color)
            tertiary_color.setAlpha(max(90, int(tertiary_color.alpha() * 0.78)))
            subtitle_blocks.append((" · ".join(detail_lines[1:]), tertiary_font, tertiary_color))
        else:
            subtitle_blocks.append((" · ".join(detail_lines), subtitle_font, subtitle_color))

    # Measure each block's height cleanly.
    label_h = QFontMetricsF(label_font).height() if label else 0.0
    title_fm = QFontMetricsF(title_font)
    wrap_title = bool(source.now_playing_title_wrap) and style != "pill"
    if wrap_title:
        max_title_h = max(title_fm.height(), content.height() * (0.56 if subtitle_blocks else 0.78))
        title_bounds = title_fm.boundingRect(
            QRectF(0.0, 0.0, content.width(), max_title_h),
            int(align | Qt.TextFlag.TextWordWrap),
            title,
        )
        title_h = min(max_title_h, max(title_fm.height(), title_bounds.height() + 2.0))
    else:
        title_h = title_fm.height()

    sub_heights = [QFontMetricsF(f).height() for _t, f, _c in subtitle_blocks]

    blocks_count = (1 if label else 0) + 1 + len(subtitle_blocks)
    total_h = label_h + title_h + sum(sub_heights) + gap * max(0, blocks_count - 1)
    if total_h > content.height() and total_h > 0:
        shrink = max(0.55, content.height() / total_h)
        gap *= shrink
        if label:
            label_h *= shrink
            label_font.setPixelSize(max(1, int(label_font.pixelSize() * shrink)))
        title_h *= shrink
        title_font.setPixelSize(max(1, int(title_font.pixelSize() * shrink)))
        for idx, (_t, f, _c) in enumerate(subtitle_blocks):
            sub_heights[idx] *= shrink
            f.setPixelSize(max(1, int(f.pixelSize() * shrink)))
        total_h = label_h + title_h + sum(sub_heights) + gap * max(0, blocks_count - 1)

    # Vertical placement:
    # - Without label (or in compact pill/broadcast bars): vertically centered cleanly.
    # - With label on standard cards: anchored cleanly near top-pad so the eyebrow leads naturally.
    if not label or style in {"pill", "broadcast"}:
        y = content.top() + max(0.0, (content.height() - total_h) * 0.5)
    else:
        extra = max(0.0, content.height() - total_h)
        y = content.top() + min(6.0, extra * 0.12)

    if label:
        label_rect = QRectF(content.left(), y, content.width(), label_h)
        painter.setFont(label_font)
        painter.setPen(label_color)
        fitted_label = QFontMetricsF(label_font).elidedText(
            label, Qt.TextElideMode.ElideRight, max(0.0, label_rect.width()),
        )
        item._draw_text(painter, label_rect, align | Qt.AlignmentFlag.AlignVCenter, fitted_label)
        y += label_h + gap

    title_rect = QRectF(content.left(), y, content.width(), title_h)
    painter.setFont(title_font)
    painter.setPen(text_color)
    if wrap_title:
        item._draw_text(
            painter, title_rect, align | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextWordWrap, title,
        )
    else:
        fitted_title = QFontMetricsF(title_font).elidedText(
            title, Qt.TextElideMode.ElideRight, max(0.0, title_rect.width()),
        )
        item._draw_text(painter, title_rect, align | Qt.AlignmentFlag.AlignVCenter, fitted_title)
    y += title_h + gap

    for (sub_text, sub_font, sub_color), sub_h in zip(subtitle_blocks, sub_heights):
        sub_rect = QRectF(content.left(), y, content.width(), sub_h)
        painter.setFont(sub_font)
        painter.setPen(sub_color)
        fitted_sub = QFontMetricsF(sub_font).elidedText(
            sub_text, Qt.TextElideMode.ElideRight, max(0.0, sub_rect.width()),
        )
        item._draw_text(painter, sub_rect, align | Qt.AlignmentFlag.AlignVCenter, fitted_sub)
        y += sub_h + max(2.0, gap * 0.65)


def _paint_karaoke(
    item: "SourceItem",
    p: QPainter,
    rect: QRectF,
    label: str,
    title: str,
    detail_lines: list[str],
    align: Qt.AlignmentFlag,
    accent: QColor | None,
) -> None:
    """Clean, broadcast/studio-grade karaoke title card with full text & color freedom."""
    source = item.source
    album = source.now_playing_style == "karaoke_album"
    width, height = rect.width(), rect.height()
    if min(width, height) <= 0:
        return
    number, shift = item.karaoke_info
    elapsed = item.now_playing_frame[0] if item.now_playing_frame else 2.0
    effective_duration = (
        item.now_playing_resolved_duration
        if item.now_playing_resolved_duration is not None
        else source.now_playing_duration
    )
    hold = effective_duration - source.now_playing_exit_duration
    duration = max(0.01, min(1.55, hold * 0.75, effective_duration * 0.55))
    intro = min(1.0, max(0.0, elapsed / duration))
    if intro <= 0.0:
        return

    def ease(start: float, end: float) -> float:
        t = min(1.0, max(0.0, (intro - start) / max(0.001, end - start)))
        inv = 1.0 - t
        return 1.0 - inv * inv * inv

    plate_p = ease(0.0, 0.36)
    art_p = ease(0.12, 0.52)
    title_p = ease(0.24, 0.72)
    meta_p = ease(0.44, 0.94)
    rule_p = ease(0.18, 1.0)

    # Resolve palette from the user's Source colors (no hardcoded neon cyan/purple).
    surface = QColor(source.fill_color)
    if not surface.isValid() or surface.alpha() < 25:
        surface = QColor("#10131A")
    is_light = surface.lightness() > 165
    plate_alpha = max(210, min(244, surface.alpha())) if surface.alpha() >= 200 else max(95, surface.alpha())
    surface.setAlpha(plate_alpha)

    text_color = QColor(source.outline_color)
    if not text_color.isValid():
        text_color = QColor("#141821" if is_light else "#F8FAFC")
    elif is_light and text_color.lightness() > 190:
        text_color = QColor("#141821")

    accent_color = (
        QColor(accent)
        if (accent is not None and accent.isValid())
        else QColor("#1E293B" if is_light else "#E2E8F0")
    )
    label_color = _resolve_ink(source.now_playing_label_color, text_color, 0.64)
    subtitle_color = _resolve_ink(source.now_playing_subtitle_color, text_color, 0.76)

    # Plate dimensions (clean broadcast lower-center proportions).
    w = width * (0.84 if album else 0.72)
    h = min(height * (0.25 if album else 0.30), w * (0.28 if album else 0.42))
    radius = max(0.0, min(float(source.border_radius), h * 0.14))
    scale_ref = max(0.45, h / 180.0)

    p.save()
    p.translate(rect.left() + (width - w) / 2.0, rect.top() + height * 0.44 - h / 2.0)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)

    # 1. Clean plate reveal (horizontal wipe from left for album, center-outward for center card).
    p.save()
    if plate_p < 1.0:
        clip = QPainterPath()
        if album:
            clip.addRect(QRectF(0.0, 0.0, w * plate_p, h))
        else:
            half = w * 0.5 * plate_p
            clip.addRect(QRectF(w * 0.5 - half, 0.0, half * 2.0, h))
        p.setClipPath(clip, Qt.ClipOperation.IntersectClip)
        p.setOpacity(p.opacity() * min(1.0, plate_p * 1.4))

    plate_rect = QRectF(0.0, 0.0, w, h)
    if source.gradient.enabled and not source.text_gradient:
        grad = QLinearGradient(plate_rect.topLeft(), plate_rect.bottomRight())
        grad.setColorAt(0.0, QColor(source.gradient.start_color))
        grad.setColorAt(1.0, QColor(source.gradient.end_color))
        p.setBrush(grad)
    else:
        grad = QLinearGradient(plate_rect.topLeft(), plate_rect.bottomLeft())
        top_c = QColor(surface.lighter(108))
        top_c.setAlpha(plate_alpha)
        bot_c = QColor(surface.darker(108))
        bot_c.setAlpha(plate_alpha)
        grad.setColorAt(0.0, top_c)
        grad.setColorAt(1.0, bot_c)
        p.setBrush(grad)
    p.setPen(Qt.PenStyle.NoPen)
    p.drawRoundedRect(plate_rect, radius, radius)

    # Crisp 1px architectural hairline border.
    border = QColor("#0F172A" if is_light else "#FFFFFF")
    border.setAlpha(36 if is_light else 42)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.setPen(QPen(border, 1.0))
    p.drawRoundedRect(plate_rect.adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)

    # Subtle leading accent bar (left edge on album card, sleek top accent on center card).
    accent_bar = QColor(accent_color)
    accent_bar.setAlpha(210)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(accent_bar)
    if album:
        bar_w = max(2.5, min(4.0, w * 0.004))
        bar_inset = max(10.0, h * 0.12)
        p.drawRoundedRect(QRectF(0.0, bar_inset, bar_w, max(0.0, h - bar_inset * 2.0)), bar_w / 2.0, bar_w / 2.0)
    else:
        bar_w = min(w * 0.22, 96.0 * scale_ref) * rule_p
        p.drawRoundedRect(QRectF((w - bar_w) / 2.0, 0.0, bar_w, max(2.0, h * 0.014)), 1.5, 1.5)
    p.restore()

    # 2. Inner padding & optional album sleeve.
    base_pad = max(10.0, float(source.now_playing_padding) * scale_ref)
    pad_x = min(base_pad, w * 0.08)
    pad_y = min(base_pad * 0.8, h * 0.14)
    text_left = pad_x
    text_right = w - pad_x

    if album:
        art_pad = max(8.0, pad_y * 0.9)
        art_side = max(16.0, h - art_pad * 2.0)
        art_rect = QRectF(art_pad + max(3.0, w * 0.006), art_pad, art_side, art_side)
        if art_p > 0.0:
            p.save()
            p.setOpacity(p.opacity() * art_p)
            center = art_rect.center()
            settle = 1.0 + 0.04 * (1.0 - art_p)
            p.translate(center)
            p.scale(settle, settle)
            p.translate(-center)
            _paint_cover_thumbnail(
                item, p, art_rect, circular=False, ink=text_color, accent=accent_color,
            )
            p.restore()
        text_left = art_rect.right() + max(16.0, pad_x * 1.05)

    text_w = max(0.0, text_right - text_left)
    if text_w <= 8.0:
        p.restore()
        return

    # 3. Typography sizes honoring user's font_size, scales, weight, and line gap.
    base_px = max(12.0, float(source.font_size) * scale_ref * 1.15)
    title_weight = max(100, min(900, int(source.font_weight or 700)))
    label_weight = max(400, min(700, title_weight))
    subtitle_weight = max(300, min(500, title_weight - 200))

    label_px = max(9.0, base_px * max(0.25, float(source.now_playing_label_scale)))
    title_px = max(14.0, base_px * 1.38)
    subtitle_px = max(10.0, base_px * max(0.25, float(source.now_playing_subtitle_scale)))

    label_font = _scaled_font(item, label_px, label_weight, tracking=float(source.now_playing_label_tracking))
    badge_font = _scaled_font(item, max(9.0, label_px * 0.95), QFont.Weight.DemiBold, tracking=0.8)
    title_font = _scaled_font(item, title_px, title_weight)
    subtitle_font = _scaled_font(item, subtitle_px, subtitle_weight)

    show_number = bool(source.now_playing_show_track_number)
    show_pitch = bool(source.now_playing_show_pitch)
    has_eyebrow = show_number or bool(label)
    details = " · ".join(detail_lines) if detail_lines else ""
    key_text = f"{shift:+d} 반음" if shift else "원키"
    has_footer = bool(details) or show_pitch

    # Measure row heights and fit cleanly inside the plate.
    gap = max(4.0, float(source.now_playing_line_gap) * scale_ref)
    eyebrow_h = max(QFontMetricsF(label_font).height(), QFontMetricsF(badge_font).height() + 4.0) if has_eyebrow else 0.0
    title_fm = QFontMetricsF(title_font)
    wrap_title = bool(source.now_playing_title_wrap)
    inner_h = max(10.0, h - pad_y * 2.0)
    if wrap_title:
        max_title_h = inner_h * (0.50 if (has_eyebrow and has_footer) else 0.64)
        bounds = title_fm.boundingRect(
            QRectF(0.0, 0.0, text_w, max_title_h),
            int(align | Qt.TextFlag.TextWordWrap),
            title,
        )
        title_h = min(max_title_h, max(title_fm.height(), bounds.height() + 2.0))
    else:
        title_h = title_fm.height()
    footer_h = (QFontMetricsF(subtitle_font).height() + 6.0) if has_footer else 0.0
    divider_space = (gap * 0.8 + 1.0) if has_footer else 0.0

    total_h = (
        (eyebrow_h + gap if has_eyebrow else 0.0)
        + title_h
        + (divider_space + footer_h if has_footer else 0.0)
    )
    if total_h > inner_h and total_h > 0:
        shrink = max(0.55, inner_h / total_h)
        gap *= shrink
        eyebrow_h *= shrink
        title_h *= shrink
        footer_h *= shrink
        divider_space *= shrink
        for f in (label_font, badge_font, title_font, subtitle_font):
            f.setPixelSize(max(1, int(f.pixelSize() * shrink)))
        total_h = (
            (eyebrow_h + gap if has_eyebrow else 0.0)
            + title_h
            + (divider_space + footer_h if has_footer else 0.0)
        )

    y = pad_y + max(0.0, (inner_h - total_h) * 0.5)

    def draw_pill_badge(
        badge_rect: QRectF, text_str: str, font_obj: QFont, fg: QColor,
    ) -> None:
        pill_bg = QColor(accent_color)
        pill_bg.setAlpha(32 if not is_light else 24)
        pill_rim = QColor(accent_color)
        pill_rim.setAlpha(72 if not is_light else 56)
        p.setBrush(pill_bg)
        p.setPen(QPen(pill_rim, 0.9))
        p.drawRoundedRect(badge_rect, badge_rect.height() * 0.35, badge_rect.height() * 0.35)
        p.setFont(font_obj)
        p.setPen(fg)
        item._draw_text(p, badge_rect, Qt.AlignmentFlag.AlignCenter, text_str)

    # 4. Eyebrow row: optional track number pill + optional custom label.
    if has_eyebrow and meta_p > 0.0:
        p.save()
        p.setOpacity(p.opacity() * meta_p)
        slide_y = h * 0.025 * (1.0 - meta_p)
        row_y = y + slide_y
        num_text = f"{number:03d}"
        badge_fm = QFontMetricsF(badge_font)
        badge_w = (badge_fm.horizontalAdvance(num_text) + eyebrow_h * 0.75) if show_number else 0.0
        label_fm = QFontMetricsF(label_font)
        label_gap = max(8.0, eyebrow_h * 0.45) if (show_number and label) else 0.0
        avail_label_w = max(0.0, text_w - badge_w - label_gap)
        fitted_label = label_fm.elidedText(label, Qt.TextElideMode.ElideRight, avail_label_w) if label else ""
        label_w = label_fm.horizontalAdvance(fitted_label) if fitted_label else 0.0
        group_w = badge_w + (label_gap if (show_number and fitted_label) else 0.0) + label_w

        if align == Qt.AlignmentFlag.AlignHCenter:
            gx = text_left + max(0.0, (text_w - group_w) * 0.5)
        elif align == Qt.AlignmentFlag.AlignRight:
            gx = text_right - group_w
        else:
            gx = text_left

        if show_number:
            badge_h = max(12.0, eyebrow_h * 0.86)
            badge_rect = QRectF(gx, row_y + (eyebrow_h - badge_h) * 0.5, badge_w, badge_h)
            draw_pill_badge(badge_rect, num_text, badge_font, accent_color)
            gx += badge_w + label_gap
        if fitted_label:
            p.setFont(label_font)
            p.setPen(label_color)
            item._draw_text(
                p, QRectF(gx, row_y, max(label_w + 4.0, avail_label_w), eyebrow_h),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                fitted_label,
            )
        p.restore()
        y += eyebrow_h + gap

    # 5. Main title with smooth masked baseline lift (no lens flares).
    if title_p > 0.0:
        p.save()
        title_rect = QRectF(text_left, y, text_w, title_h)
        p.setClipRect(title_rect.adjusted(-2.0, -2.0, 2.0, 2.0), Qt.ClipOperation.IntersectClip)
        p.setOpacity(p.opacity() * title_p)
        p.setFont(title_font)
        p.setPen(text_color)
        dy = h * 0.055 * (1.0 - title_p)
        if wrap_title:
            item._draw_text(
                p, title_rect.translated(0.0, dy),
                align | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextWordWrap,
                title,
            )
        else:
            fitted_title = QFontMetricsF(title_font).elidedText(
                title, Qt.TextElideMode.ElideRight, text_w,
            )
            item._draw_text(
                p, title_rect.translated(0.0, dy),
                align | Qt.AlignmentFlag.AlignVCenter,
                fitted_title,
            )
        p.restore()
    y += title_h

    # 6. Crisp sweeping hairline divider + footer (custom details + optional pitch badge).
    if has_footer:
        rule_y = y + divider_space * 0.45
        rule_w = text_w * rule_p
        rule_x = (
            text_left + (text_w - rule_w) * 0.5
            if align == Qt.AlignmentFlag.AlignHCenter
            else (text_right - rule_w if align == Qt.AlignmentFlag.AlignRight else text_left)
        )
        rule_color = QColor(text_color)
        rule_color.setAlpha(38)
        p.setPen(QPen(rule_color, 1.0))
        p.drawLine(QPointF(rule_x, rule_y), QPointF(rule_x + rule_w, rule_y))
        y += divider_space

        if meta_p > 0.0:
            p.save()
            p.setOpacity(p.opacity() * meta_p)
            row_y = y + h * 0.025 * (1.0 - meta_p)
            pitch_font = _scaled_font(item, max(9.0, subtitle_font.pixelSize() * 0.84), QFont.Weight.DemiBold)
            pitch_fm = QFontMetricsF(pitch_font)
            pitch_w = (pitch_fm.horizontalAdvance(key_text) + footer_h * 0.72) if show_pitch else 0.0
            pitch_gap = max(10.0, footer_h * 0.45) if (show_pitch and details) else 0.0
            pitch_h = max(14.0, footer_h * 0.80)

            if align == Qt.AlignmentFlag.AlignHCenter:
                sub_fm = QFontMetricsF(subtitle_font)
                avail_sub = max(0.0, text_w - pitch_w - pitch_gap)
                fitted_details = sub_fm.elidedText(details, Qt.TextElideMode.ElideRight, avail_sub) if details else ""
                sub_w = sub_fm.horizontalAdvance(fitted_details) if fitted_details else 0.0
                group_w = sub_w + (pitch_gap if (fitted_details and show_pitch) else 0.0) + pitch_w
                gx = text_left + max(0.0, (text_w - group_w) * 0.5)
                if fitted_details:
                    p.setFont(subtitle_font)
                    p.setPen(subtitle_color)
                    item._draw_text(
                        p, QRectF(gx, row_y, sub_w + 4.0, footer_h),
                        Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                        fitted_details,
                    )
                    gx += sub_w + pitch_gap
                if show_pitch:
                    draw_pill_badge(
                        QRectF(gx, row_y + (footer_h - pitch_h) * 0.5, pitch_w, pitch_h),
                        key_text, pitch_font, accent_color,
                    )
            elif align == Qt.AlignmentFlag.AlignRight:
                if show_pitch:
                    draw_pill_badge(
                        QRectF(text_left, row_y + (footer_h - pitch_h) * 0.5, pitch_w, pitch_h),
                        key_text, pitch_font, accent_color,
                    )
                if details:
                    avail_sub = max(0.0, text_w - pitch_w - pitch_gap)
                    fitted_details = QFontMetricsF(subtitle_font).elidedText(
                        details, Qt.TextElideMode.ElideRight, avail_sub,
                    )
                    p.setFont(subtitle_font)
                    p.setPen(subtitle_color)
                    item._draw_text(
                        p, QRectF(text_left + pitch_w + pitch_gap, row_y, avail_sub, footer_h),
                        Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                        fitted_details,
                    )
            else:
                if details:
                    avail_sub = max(0.0, text_w - pitch_w - pitch_gap)
                    fitted_details = QFontMetricsF(subtitle_font).elidedText(
                        details, Qt.TextElideMode.ElideRight, avail_sub,
                    )
                    p.setFont(subtitle_font)
                    p.setPen(subtitle_color)
                    item._draw_text(
                        p, QRectF(text_left, row_y, avail_sub, footer_h),
                        Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                        fitted_details,
                    )
                if show_pitch:
                    draw_pill_badge(
                        QRectF(text_right - pitch_w, row_y + (footer_h - pitch_h) * 0.5, pitch_w, pitch_h),
                        key_text, pitch_font, accent_color,
                    )
            p.restore()

    p.restore()
