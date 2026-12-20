"""Shared Canvas paint preamble/epilogue for per-type renderers.

Extracted verbatim from SourceItem._paint_legacy's shared setup (opacity,
fill/gradient/pen, shadow) and shared selection-guide overlay, so per-type
renderer modules do not each re-derive them. No pixels change: a type
using paint_background()/paint_selection_guide() around its own drawing
produces the same output as the equivalent branch used to inside
_paint_legacy.
"""

from __future__ import annotations

from math import cos, hypot, radians, sin
from typing import TYPE_CHECKING

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QBrush, QColor, QImage, QLinearGradient, QPainter, QPainterPath, QPen

from app.models.source import TEXT_SOURCE_TYPES, SourceType
from app.utils.mask_shapes import mask_path
from app.utils.album_frame_paint import album_art_rect, paint_album_frame_back, paint_album_frame_front
from app.utils.cd_disc_paint import CdStyle, paint_cd_cover
from app.preview.text_template import expand_placeholder_labels
from app.utils.source_decoration import mirror_content, paint_frame

if TYPE_CHECKING:
    from app.canvas.source_item import SourceItem


def linear_gradient(rect: QRectF, angle: float) -> QLinearGradient:
    """Gradient across ``rect``: top-left to bottom-right, rotated by ``angle``
    degrees clockwise (0 keeps the original diagonal of older projects)."""
    center = rect.center()
    half = QPointF(rect.width() / 2.0, rect.height() / 2.0)
    if angle:
        turn = radians(angle)
        half = QPointF(
            half.x() * cos(turn) - half.y() * sin(turn),
            half.x() * sin(turn) + half.y() * cos(turn),
        )
    return QLinearGradient(center - half, center + half)


def device_pixel_ratio(painter: QPainter) -> float:
    """Device pixels per logical pixel, so cached rasters stay sharp on export."""
    transform = painter.worldTransform()
    device = painter.device()
    device_ratio = device.devicePixelRatioF() if device is not None else 1.0
    scale = hypot(transform.m11(), transform.m12()) * device_ratio
    # Quantised so a slowly animating scale keeps reusing cached pixmaps.
    return max(1.0, min(4.0, round(scale * 2.0) / 2.0))


def paint_background(item: "SourceItem", painter: QPainter) -> tuple[QRectF, QBrush, QPen]:
    """Apply opacity, resolve fill/pen, paint the shadow. Returns (rect, fill, pen).

    Pairs with paint_selection_guide(), which closes the painter.save() this
    opens.
    """
    rect = item.content_rect()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.save()
    # Multiply, never replace: the scene sets the painter opacity to this
    # item's animated QGraphicsItem.opacity() before paint(), and the entrance
    # / exit fades rely on that being carried through.
    painter.setOpacity(painter.opacity() * getattr(item, "_editor_keyframe_opacity", item.source.opacity))
    mirror_content(painter, rect, item.source)
    # Colour / gradient backgrounds carry no bitmap, so brightness and
    # contrast are folded into the paint colour here instead.
    tint = (
        item._adjust_fill_color
        if item.source.source_type is SourceType.BACKGROUND and item._pixmap.isNull()
        else (lambda color: color)
    )
    fill = QBrush(tint(QColor(item.source.fill_color)))
    text_owns_gradient = (
        item.source.text_gradient and item.source.source_type in TEXT_SOURCE_TYPES
    )
    if item.source.gradient.enabled and not text_owns_gradient:
        gradient = linear_gradient(rect, item.source.gradient.angle)
        gradient.setColorAt(0, tint(QColor(item.source.gradient.start_color)))
        gradient.setColorAt(1, tint(QColor(item.source.gradient.end_color)))
        fill = QBrush(gradient)
    pen = (
        QPen(QColor(item.source.outline_color), item.source.outline_width)
        if item.source.outline_width > 0
        else QPen(Qt.PenStyle.NoPen)
    )
    painter.setPen(pen)
    painter.setBrush(fill)

    glyph_shadow = (
        item.source.text_shadow_glyph and item.source.source_type in TEXT_SOURCE_TYPES
    )
    if item.source.shadow.enabled and not glyph_shadow:
        shadow_color = QColor(item.source.shadow.color)
        shadow_color.setAlphaF(shadow_color.alphaF() * max(0.0, min(1.0, item.source.shadow.opacity)))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(shadow_color)
        shadow_rect = rect.translated(item.source.shadow.offset_x, item.source.shadow.offset_y)
        spread = max(0.0, item.source.shadow.blur_radius * 0.18)
        shadow_shape = item.source.mask_shape
        if (shadow_shape == "none" and item.source.source_type is SourceType.SHAPE
                and item.source.shape_kind not in {"rectangle", "line"}):
            shadow_shape = item.source.shape_kind
        if shadow_shape != "none":
            # A masked source casts the shadow of its mask.
            painter.drawPath(mask_path(
                shadow_rect.adjusted(-spread, -spread, spread, spread), shadow_shape,
            ))
        else:
            painter.drawRoundedRect(
                shadow_rect.adjusted(-spread, -spread, spread, spread),
                item.source.border_radius + spread,
                item.source.border_radius + spread,
            )
        painter.setPen(pen)
        painter.setBrush(fill)
    if item.source.mask_shape != "none":
        # Clip everything the type draws next; paint_selection_guide's
        # restore() lifts it again before the selection handles.
        painter.setClipPath(mask_path(rect, item.source.mask_shape), Qt.ClipOperation.IntersectClip)
    return rect, fill, pen


def paint_image_content(item: "SourceItem", painter: QPainter, rect: QRectF, frame_style: str,
                        *, image: QImage | None = None) -> None:
    """Draw an image or the item's pixmap using the same framing and fit."""
    bitmap = item._pixmap if image is None else image
    if frame_style == "cd":
        paint_cd_frame(item, painter, rect, bitmap)
        return
    display_rect = rect
    clip_path = QPainterPath()
    if frame_style == "circle":
        painter.drawEllipse(rect)
        clip_path.addEllipse(rect)
    elif frame_style in {"vinyl", "filmstrip"}:
        paint_album_frame_back(painter, rect, frame_style)
        display_rect = album_art_rect(rect, frame_style)
        if frame_style == "vinyl":
            clip_path.addEllipse(display_rect)
        else:
            clip_path.addRect(display_rect)
    elif frame_style == "polaroid":
        painter.setPen(QPen(QColor("#FFFFFF"), max(1.0, item.source.outline_width)))
        painter.setBrush(QColor("#F8FAFC"))
        painter.drawRoundedRect(rect, 5, 5)
        display_rect = rect.adjusted(14, 14, -14, -46)
        clip_path.addRect(display_rect)
    else:
        painter.drawRoundedRect(rect, item.source.border_radius, item.source.border_radius)
        clip_path.addRoundedRect(rect, item.source.border_radius, item.source.border_radius)
    # Intersect, then restore: a mask set by paint_background must survive.
    painter.save()
    painter.setClipPath(clip_path, Qt.ClipOperation.IntersectClip)
    if item.source.image_fit_mode == "stretch":
        target = display_rect
    else:
        ratio = bitmap.width() / max(1, bitmap.height())
        rect_ratio = display_rect.width() / max(1, display_rect.height())
        contain = item.source.image_fit_mode == "contain"
        width_limited = ratio > rect_ratio
        if contain == width_limited:
            target = QRectF(display_rect.left(), display_rect.center().y() - display_rect.width() / ratio / 2,
                            display_rect.width(), display_rect.width() / ratio)
        else:
            target = QRectF(display_rect.center().x() - display_rect.height() * ratio / 2, display_rect.top(),
                            display_rect.height() * ratio, display_rect.height())
    if image is None:
        painter.drawPixmap(target, item._pixmap, item._pixmap.rect())
    else:
        painter.drawImage(target, image)
    painter.restore()
    paint_album_frame_front(painter, rect, frame_style)
    if frame_style == "glass":
        painter.setBrush(QColor(255, 255, 255, 40))
        painter.setPen(QPen(QColor(255, 255, 255, 180), 1.5))
        painter.drawRoundedRect(rect, item.source.border_radius, item.source.border_radius)


def paint_cd_frame(item: "SourceItem", painter: QPainter, rect: QRectF,
                   bitmap: QPixmap | QImage | None) -> None:
    """The "cd" album frame: a disc spinning in a wedge cut into the cover.

    Preview and export set ``_disc_angle`` / ``_disc_label`` from the track
    clock before painting; the editing canvas shows the disc at rest with
    placeholder labels.
    """
    label = getattr(item, "_disc_label", None)
    if label is None:
        korean = bool(getattr(item.scene(), "placeholder_labels_korean", False))
        label = expand_placeholder_labels(item.source.album_disc_label, korean)
    paint_cd_cover(
        painter, rect, bitmap,
        angle=float(getattr(item, "_disc_angle", 0.0)), label=label,
        font_family=item.source.font_family, corner_radius=item.source.border_radius,
        background=painter.brush(), fit_mode=item.source.image_fit_mode, outline=painter.pen(),
        style=CdStyle.from_source(item.source),
    )


def paint_generic_fallback(item: "SourceItem", painter: QPainter, rect: QRectF) -> None:
    """Draw the name/text placeholder _paint_legacy's trailing `else` falls
    back to for any SourceType with no dedicated branch -- verbatim, including
    TEXT/TRACK_LIST's overflow handling and the text-bearing types' outline
    color. IMAGE/LOGO/WATERMARK use this when they have no pixmap to draw."""
    painter.drawRoundedRect(rect, item.source.border_radius, item.source.border_radius)
    text_color = (
        item.source.outline_color
        if item.source.source_type in {SourceType.TEXT, SourceType.TIME, SourceType.LYRICS, SourceType.TRACK_LIST}
        else "#FFFFFF"
    )
    painter.setPen(QColor(text_color))
    painter.setFont(item.text_font(
        max(8, min(120, int(item.source.font_size))), item.source.font_weight,
    ))
    alignment = {
        "left": Qt.AlignmentFlag.AlignLeft,
        "right": Qt.AlignmentFlag.AlignRight,
    }.get(item.source.text_alignment, Qt.AlignmentFlag.AlignHCenter)
    text_rect = rect.adjusted(12, 6, -12, -6)
    cycle_transition = (
        getattr(item, "_text_cycle_transition", None)
        if item.source.source_type is SourceType.TEXT else None
    )
    if cycle_transition is not None:
        prev_text, curr_text, progress, style = cycle_transition
        metrics = painter.fontMetrics()
        painter.save()
        painter.setClipRect(text_rect, Qt.ClipOperation.IntersectClip)
        base_opacity = painter.opacity()
        travel = text_rect.height() * 0.78
        if style == "slide_up":
            prev_dy = -travel * progress
            curr_dy = travel * (1.0 - progress)
        elif style == "slide_down":
            prev_dy = travel * progress
            curr_dy = -travel * (1.0 - progress)
        else:
            prev_dy = 0.0
            curr_dy = 0.0

        def _paint_cycle_slide(slide_text: str, dy: float, alpha_scale: float) -> None:
            if alpha_scale <= 0.001 or not slide_text:
                return
            display = " ".join(slide_text.splitlines())
            if item.source.text_overflow == "ellipsis":
                display = metrics.elidedText(
                    display, Qt.TextElideMode.ElideRight, max(1, int(text_rect.width())),
                )
            painter.save()
            painter.setOpacity(base_opacity * alpha_scale)
            slide_rect = QRectF(
                text_rect.left(), text_rect.top() + dy,
                text_rect.width(), text_rect.height(),
            )
            item._draw_text(
                painter, slide_rect,
                alignment | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextSingleLine,
                display,
            )
            painter.restore()

        _paint_cycle_slide(prev_text, prev_dy, 1.0 - progress)
        _paint_cycle_slide(curr_text, curr_dy, progress)
        painter.restore()
        return

    text = item._render_text() or item.source.name
    flags = alignment | Qt.AlignmentFlag.AlignVCenter
    overflow_types = {SourceType.TEXT, SourceType.TRACK_LIST}
    if item.source.source_type in overflow_types and item.source.text_overflow != "wrap":
        lines = (
            text.splitlines() or [""]
            if item.source.source_type is SourceType.TRACK_LIST else
            [" ".join(text.splitlines())]
        )
        metrics = painter.fontMetrics()
        line_height = max(1.0, metrics.height() + item.source.text_line_gap)
        block_height = line_height * len(lines)
        top = max(text_rect.top(), text_rect.center().y() - block_height / 2)
        painter.save()
        painter.setClipRect(text_rect, Qt.ClipOperation.IntersectClip)
        for index, line in enumerate(lines):
            if item.source.text_overflow == "ellipsis":
                line = metrics.elidedText(line, Qt.TextElideMode.ElideRight, max(1, int(text_rect.width())))
            line_rect = QRectF(text_rect.left(), top + index * line_height, text_rect.width(), line_height)
            item._draw_text(
                painter, line_rect,
                alignment | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextSingleLine,
                line,
            )
        painter.restore()
    else:
        # Qt's drawText may clip its own glyph fill, but the separate glyph
        # outline and blurred shadow are painted without that implicit clip.
        # Match the explicit clip used by single-line/ellipsis text so wrapped
        # lines cannot bleed beyond the source's text box.
        painter.save()
        painter.setClipRect(text_rect, Qt.ClipOperation.IntersectClip)
        item._draw_text(painter, text_rect, flags | Qt.TextFlag.TextWordWrap, text)
        painter.restore()


def paint_selection_guide(item: "SourceItem", painter: QPainter, rect: QRectF) -> None:
    """Close the painter.save() from paint_background() and draw the selection overlay."""
    paint_frame(painter, rect, item.source)
    painter.restore()
    if not item.isSelected():
        return
    guide_color = QColor("#55B8FF")
    if item.source.opacity <= 0.25:
        guide_color = QColor(255, 255, 255, 190)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(QPen(guide_color, 1.5, Qt.PenStyle.DashLine))
    painter.drawRect(rect)
    painter.setPen(QPen(QColor("#FFFFFF"), 1.0))
    painter.setBrush(guide_color)
    for handle_rect in item.resize_handle_rects().values():
        painter.drawRect(handle_rect)
    painter.setPen(QPen(guide_color, 1.5))
    painter.drawLine(QPointF(item.source.width / 2, 0), QPointF(item.source.width / 2, -23))
    painter.setBrush(guide_color)
    painter.drawEllipse(item.rotation_handle_rect())
