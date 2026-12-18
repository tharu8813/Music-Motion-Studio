"""Shared visualizer drawing rules for the editor, preview and video export.

This function paints only the source-local content. Callers apply the same
source mirror via mirror_content exactly once, before drawing. They own
masking, opacity, frames and coordinate transforms.
"""
from __future__ import annotations

from math import sin
from typing import Sequence

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QBrush, QColor, QPainter, QPainterPath, QPen

from app.utils.radial_visualizer import paint_radial_bars

VISUALIZER_ROUNDNESS_STYLES = frozenset({
    "bars", "center", "mirror", "capsule", "spectrum", "led", "radial",
})


def solid_mirror_path(rect: QRectF, levels: Sequence[float], line_width: float,
                      *, one_sided: bool = False) -> QPainterPath:
    """One seamless filled shape (no gaps between bars).

    The bar levels become a smooth envelope (Catmull-Rom through the bar
    centres) above a thin spine that stays visible at silence. The default
    mirrors it about the centre line; ``one_sided`` grows it up from the
    bottom edge only (flip the element vertically to hang it from the top).
    """
    count = len(levels)
    base_y = rect.bottom() if one_sided else rect.center().y()
    reach = rect.height() * (0.96 if one_sided else 0.48)
    spine = min(reach, max(0.5, float(line_width) * 0.25, rect.height() * 0.015))
    step = rect.width() / count
    points = [(rect.left(), 0.0)]
    points.extend(
        (rect.left() + step * (index + 0.5),
         spine + max(0.0, min(1.0, float(level))) * (reach - spine))
        for index, level in enumerate(levels)
    )
    points.append((rect.right(), 0.0))
    points[0] = (rect.left(), points[1][1] * 0.5)
    points[-1] = (rect.right(), points[-2][1] * 0.5)

    def envelope(path: QPainterPath, sequence: list[tuple[float, float]], sign: float) -> None:
        for index in range(len(sequence) - 1):
            x0, h0 = sequence[max(0, index - 1)]
            x1, h1 = sequence[index]
            x2, h2 = sequence[index + 1]
            x3, h3 = sequence[min(len(sequence) - 1, index + 2)]
            # Clamp the tangents so the curve never overshoots below the spine.
            c1 = QPointF(x1 + (x2 - x0) / 6, base_y + sign * max(spine, h1 + (h2 - h0) / 6))
            c2 = QPointF(x2 - (x3 - x1) / 6, base_y + sign * max(spine, h2 - (h3 - h1) / 6))
            path.cubicTo(c1, c2, QPointF(x2, base_y + sign * h2))

    if one_sided:
        path = QPainterPath(QPointF(points[0][0], base_y))
        path.lineTo(points[0][0], base_y - points[0][1])
        envelope(path, points, -1.0)
        path.lineTo(points[-1][0], base_y)
        path.closeSubpath()
        return path
    path = QPainterPath(QPointF(points[0][0], base_y - points[0][1]))
    envelope(path, points, -1.0)
    path.lineTo(points[-1][0], base_y + points[-1][1])
    envelope(path, list(reversed(points)), 1.0)
    path.closeSubpath()
    return path


def draw_visualizer_content(
    painter: QPainter,
    rect: QRectF,
    levels: Sequence[float],
    *,
    style: str,
    color: QColor,
    line_width: float,
    inner_radius: float = 0.55,
    roundness: float = 1.0,
    fill_brush: QBrush | None = None,
) -> None:
    """Draw source-local coordinates without implicitly flipping the content.

    Canvas and the FFmpeg layer previously maintained two similar drawing
    routines. Their pen defaults differed and could produce different edges.
    Keep orientation in mirror_content only.
    """
    count = len(levels)
    if count == 0:
        return
    bar_roundness = max(0.0, min(1.0, float(roundness)))
    gap = max(1.0, rect.width() * 0.012 / count)
    bar_width = max(1.0, (rect.width() - gap * (count - 1)) / count)
    painter.save()
    try:
        painter.setPen(Qt.PenStyle.NoPen)
        if style in {"line", "wave"}:
            # Canvas paint_background leaves an opaque fill brush selected.
            # An open QPainterPath may otherwise be implicitly closed and
            # filled, unlike the transparent export QImage path.
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(color, max(float(line_width), rect.height() * 0.025)))
            path = QPainterPath(QPointF(rect.left(), rect.center().y()))
            for index, level in enumerate(levels):
                x = rect.left() + index * rect.width() / max(1, count - 1)
                y = rect.center().y() - (float(level) - 0.5) * rect.height() * 0.82
                if style == "wave":
                    y = rect.center().y() - sin(index * 0.42) * float(level) * rect.height() * 0.36
                path.lineTo(x, y)
            painter.drawPath(path)
        elif style in {"mirror_fill", "solid_fill"}:
            painter.setBrush(fill_brush if fill_brush is not None else color)
            painter.drawPath(solid_mirror_path(
                rect, levels, line_width, one_sided=style == "solid_fill",
            ))
        elif style == "radial":
            paint_radial_bars(painter, rect, [float(level) for level in levels],
                              color, line_width, inner_radius, roundness=bar_roundness)
        elif style == "arc":
            painter.setBrush(Qt.BrushStyle.NoBrush)
            for index, level in enumerate(levels):
                inset = index * min(rect.width(), rect.height()) / max(1, count * 3.2)
                arc_rect = rect.adjusted(inset, inset, -inset, -inset)
                arc_color = QColor(color)
                arc_color.setAlpha(max(0, min(color.alpha(), round(color.alpha() * float(level)))))
                painter.setPen(QPen(arc_color, max(1.0, line_width * 0.75)))
                painter.drawArc(arc_rect, 210 * 16, int(120 * 16 * float(level)))
        else:
            painter.setPen(Qt.PenStyle.NoPen)
            for index, level in enumerate(levels):
                value = float(level)
                x = rect.left() + index * (bar_width + gap)
                if style == "spectrum":
                    painter.setBrush(QColor.fromHsv(int(300 * index / max(1, count - 1)), 210, 245))
                else:
                    painter.setBrush(fill_brush if fill_brush is not None else color)
                if style == "led":
                    segments = 8
                    segment_gap = max(1.0, rect.height() * 0.025)
                    segment_height = (rect.height() - segment_gap * (segments - 1)) / segments
                    active = max(1, round(value * segments))
                    led_radius = 2.0 * bar_roundness
                    for segment in range(active):
                        y = rect.bottom() - (segment + 1) * segment_height - segment * segment_gap
                        led_color = QColor(color)
                        led_color.setAlpha(max(80, color.alpha() - segment * 9))
                        painter.setBrush(led_color)
                        painter.drawRoundedRect(
                            QRectF(x, y, bar_width, segment_height), led_radius, led_radius,
                        )
                elif style == "center":
                    bar_height = rect.height() * value
                    radius = (bar_width / 2) * bar_roundness
                    painter.drawRoundedRect(
                        QRectF(x, rect.bottom() - bar_height, bar_width, bar_height),
                        radius, radius,
                    )
                elif style == "mirror":
                    bar_height = rect.height() * value * 0.48
                    radius = (bar_width / 2) * bar_roundness
                    painter.drawRoundedRect(
                        QRectF(x, rect.center().y() - bar_height, bar_width, bar_height),
                        radius, radius,
                    )
                    painter.drawRoundedRect(
                        QRectF(x, rect.center().y(), bar_width, bar_height),
                        radius, radius,
                    )
                elif style == "dots":
                    dot_size = max(3.0, min(bar_width * 1.35, rect.height() * 0.16))
                    for dot_index in range(max(1, int(value * 7))):
                        y = rect.bottom() - dot_size - dot_index * (dot_size + 3)
                        painter.drawEllipse(QRectF(x, y, dot_size, dot_size))
                else:
                    bar_height = rect.height() * value
                    draw_width = bar_width * 0.62 if style == "capsule" else bar_width
                    radius = (draw_width / 2) * bar_roundness
                    painter.drawRoundedRect(
                        QRectF(x + (bar_width - draw_width) / 2,
                               rect.center().y() - bar_height / 2,
                               draw_width, bar_height),
                        radius, radius,
                    )
    finally:
        painter.restore()
