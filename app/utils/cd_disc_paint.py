"""CD-player album cover: the artwork opens on a wedge that reveals a disc.

Only the disc turns; the cover, the sleeve behind the disc and the light
reflections stay put, so the motion reads like a CD spinning in a player.
The drawing is flat (no perspective). Canvas, preview, export and the design
picker all call paint_cd_cover so the frame looks identical everywhere.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import cos, degrees, pi, radians, sin

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QBrush, QColor, QConicalGradient, QFont, QFontMetricsF, QImage, QLinearGradient,
    QPainter, QPainterPath, QPen, QPixmap, QPolygonF, QRadialGradient,
)

# Disc centre and default radius as fractions of the (square) cover side.
DISC_CENTER = (0.57, 0.50)
DISC_RADIUS = 0.405
# The cut-out wedge opens around this direction, in degrees clockwise from
# +x (Qt's y points down); its default opening spans -70..54 degrees.
WEDGE_AXIS_DEGREES = -8.0
WEDGE_OPENING_DEGREES = 124.0


@dataclass(frozen=True)
class CdStyle:
    """User-adjustable look of the CD-player frame (Source.album_disc_*)."""

    disc_size: float = DISC_RADIUS
    opening: float = WEDGE_OPENING_DEGREES
    surface: str = "artwork"
    label_color: str = "#262B30"
    ring_color: str = "#F3F4F2"
    sleeve_color: str = "#DCC6A0"

    @classmethod
    def from_source(cls, source) -> "CdStyle":
        return cls(
            disc_size=source.album_disc_size, opening=source.album_disc_opening,
            surface=source.album_disc_surface, label_color=source.album_disc_label_color,
            ring_color=source.album_disc_ring_color, sleeve_color=source.album_disc_sleeve_color,
        )


def _wedge_edges(style: CdStyle) -> tuple[float, float]:
    half = max(20.0, min(90.0, style.opening / 2))
    return WEDGE_AXIS_DEGREES - half, WEDGE_AXIS_DEGREES + half

# Real CD proportions (120 mm disc): 15 mm hole, clear clamping hub up to
# about 40 mm, printed surface outside it. The label ring holds the text.
_RIM = 0.975
_ART_INNER = 0.56
_LABEL_INNER = 0.355
_MIRROR_INNER = 0.33
_STACKING_RING = 0.235
_HOLE = 0.125
_TEXT_RADIUS = (_ART_INNER + _LABEL_INNER) / 2


def disc_geometry(rect: QRectF, style: CdStyle = CdStyle()) -> tuple[QPointF, float]:
    """Disc centre and radius for a cover painted in ``rect``.

    A larger disc moves left so its right edge stays on the cover.
    """
    side = min(rect.width(), rect.height())
    left = rect.center().x() - side / 2
    top = rect.center().y() - side / 2
    size = max(0.25, min(0.5, style.disc_size))
    center_x = min(DISC_CENTER[0], 0.985 - size)
    return (QPointF(left + side * center_x, top + side * DISC_CENTER[1]), side * size)


def wedge_path(rect: QRectF, style: CdStyle = CdStyle()) -> QPainterPath:
    """The opening cut into the cover, clipped to the cover itself."""
    center, _radius = disc_geometry(rect, style)
    top_edge, bottom_edge = _wedge_edges(style)
    reach = (rect.width() + rect.height()) * 2.0
    polygon = QPolygonF([center])
    steps = 6
    for step in range(steps + 1):
        angle = radians(top_edge + (bottom_edge - top_edge) * step / steps)
        polygon.append(QPointF(center.x() + cos(angle) * reach,
                               center.y() + sin(angle) * reach))
    wedge = QPainterPath()
    wedge.addPolygon(polygon)
    wedge.closeSubpath()
    bounds = QPainterPath()
    bounds.addRect(rect)
    return wedge.intersected(bounds)


def _annulus(outer: float, inner: float, center: QPointF | None = None) -> QPainterPath:
    center = center or QPointF(0.0, 0.0)
    path = QPainterPath()
    path.setFillRule(Qt.FillRule.OddEvenFill)
    path.addEllipse(center, outer, outer)
    if inner > 0:
        path.addEllipse(center, inner, inner)
    return path


def _draw_artwork(painter: QPainter, target: QRectF, bitmap: QPixmap | QImage | None,
                  background: QBrush | None = None, fit_mode: str = "cover") -> None:
    """Fill ``target`` with the artwork using the element's image fit.

    ``background`` (the element fill) sits behind a "contain" fit and stands
    in for missing artwork; without one a neutral placeholder is used.
    """
    if background is not None:
        painter.fillRect(target, background)
    if bitmap is None or bitmap.isNull():
        if background is None:
            gradient = QLinearGradient(target.topLeft(), target.bottomRight())
            gradient.setColorAt(0.0, QColor("#2F4A55"))
            gradient.setColorAt(1.0, QColor("#7FA6A0"))
            painter.fillRect(target, QBrush(gradient))
        return
    width, height = bitmap.width(), bitmap.height()
    source = QRectF(0, 0, width, height)
    destination = QRectF(target)
    if fit_mode != "stretch" and width > 0 and height > 0:
        ratio = width / height
        target_ratio = target.width() / max(1e-6, target.height())
        if fit_mode == "contain":
            if ratio > target_ratio:
                h = target.width() / ratio
                destination = QRectF(target.left(), target.center().y() - h / 2, target.width(), h)
            else:
                w = target.height() * ratio
                destination = QRectF(target.center().x() - w / 2, target.top(), w, target.height())
        elif ratio > target_ratio:
            crop = height * target_ratio
            source = QRectF((width - crop) / 2, 0, crop, height)
        else:
            crop = width / target_ratio
            source = QRectF(0, (height - crop) / 2, width, crop)
    if isinstance(bitmap, QImage):
        painter.drawImage(destination, bitmap, source)
    else:
        painter.drawPixmap(destination, bitmap, source)


def _fit_label(label: str, family: str, radius: float) -> tuple[QFont, str]:
    """Pick a font size that keeps the label on one turn of the ring."""
    font = QFont(family) if family else QFont()
    font.setWeight(QFont.Weight.DemiBold)
    font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 104)
    limit = 2 * pi * radius * 0.86
    size = max(4.0, radius * 0.22)
    minimum = max(4.0, radius * 0.13)
    while True:
        font.setPixelSize(max(1, round(size)))
        width = QFontMetricsF(font).horizontalAdvance(label)
        if width <= limit or size <= minimum:
            break
        size = max(minimum, size * 0.92)
    metrics = QFontMetricsF(font)
    if metrics.horizontalAdvance(label) > limit:
        label = metrics.elidedText(label, Qt.TextElideMode.ElideRight, limit)
    return font, label


def _paint_ring_text(painter: QPainter, label: str, radius: float, family: str,
                     color: QColor) -> None:
    """Draw ``label`` clockwise along a circle around the origin.

    The text is centred on the right-hand side, inside the wedge opening, so
    the disc at rest (editing canvas, first frame) shows it.
    """
    if not label or radius <= 2:
        return
    font, label = _fit_label(label, family, radius)
    metrics = QFontMetricsF(font)
    advances = [metrics.horizontalAdvance(char) for char in label]
    spacing = font.pixelSize() * 0.04
    total = sum(advances) + spacing * max(0, len(label) - 1)
    baseline = (metrics.ascent() - metrics.descent()) / 2
    painter.setFont(font)
    painter.setPen(color)
    cursor = -total / 2
    for char, advance in zip(label, advances):
        middle = cursor + advance / 2
        cursor += advance + spacing
        if char.isspace():
            continue
        angle = middle / radius
        painter.save()
        painter.translate(cos(angle) * radius, sin(angle) * radius)
        painter.rotate(degrees(angle) + 90.0)
        painter.drawText(QPointF(-advance / 2, baseline), char)
        painter.restore()


def _paint_silver_surface(painter: QPainter, radius: float) -> None:
    """Bare data side: a silver mirror with a fixed rainbow diffraction sheen."""
    area = _annulus(radius * _RIM, radius * _ART_INNER)
    silver = QRadialGradient(QPointF(0, 0), radius * _RIM)
    silver.setColorAt(_ART_INNER / _RIM, QColor("#C9CFD3"))
    silver.setColorAt(0.8, QColor("#E9ECEE"))
    silver.setColorAt(1.0, QColor("#B9C0C5"))
    painter.fillPath(area, QBrush(silver))
    rainbow = QConicalGradient(QPointF(0, 0), 30.0)
    for stop, value in ((0.0, "#00FF6EC7"), (0.05, "#55FF6EC7"), (0.09, "#55FFE27A"),
                        (0.13, "#5576F0A0"), (0.17, "#5568B8FF"), (0.22, "#00A77BFF"),
                        (0.5, "#00FF6EC7"), (0.55, "#40FF6EC7"), (0.59, "#40FFE27A"),
                        (0.63, "#4076F0A0"), (0.67, "#4068B8FF"), (0.72, "#00A77BFF"),
                        (1.0, "#00FF6EC7")):
        rainbow.setColorAt(stop, QColor(value))
    painter.fillPath(area, QBrush(rainbow))


def _paint_disc(painter: QPainter, radius: float, angle: float,
                bitmap: QPixmap | QImage | None, label: str, family: str,
                background: QBrush | None = None, style: CdStyle = CdStyle()) -> None:
    """The disc around the painter origin; only the printed side rotates."""
    # Clear polycarbonate edge.
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(206, 212, 216, 175))
    painter.drawPath(_annulus(radius, radius * _RIM))

    if style.surface == "silver":
        _paint_silver_surface(painter, radius)
    painter.save()
    painter.rotate(angle)
    if style.surface != "silver":
        # Printed artwork.
        art = _annulus(radius * _RIM, radius * _ART_INNER)
        painter.save()
        painter.setClipPath(art, Qt.ClipOperation.IntersectClip)
        _draw_artwork(painter, QRectF(-radius, -radius, radius * 2, radius * 2), bitmap, background)
        painter.fillPath(art, QColor(8, 12, 16, 70))
        painter.restore()
    groove = QColor(255, 255, 255, 16)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(QPen(groove, max(0.5, radius * 0.006)))
    for factor in (0.9, 0.8, 0.7, 0.62):
        painter.drawEllipse(QPointF(0, 0), radius * factor, radius * factor)
    # Printed label ring with the circular title / artist.
    label_gradient = QRadialGradient(QPointF(0, 0), radius * _ART_INNER)
    ring = QColor(style.ring_color)
    label_gradient.setColorAt(_LABEL_INNER / _ART_INNER, ring.darker(112))
    label_gradient.setColorAt(1.0, ring)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QBrush(label_gradient))
    painter.drawPath(_annulus(radius * _ART_INNER, radius * _LABEL_INNER))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(QPen(QColor(20, 24, 28, 120), max(0.6, radius * 0.008)))
    painter.drawEllipse(QPointF(0, 0), radius * _ART_INNER, radius * _ART_INNER)
    _paint_ring_text(painter, label, radius * _TEXT_RADIUS, family, QColor(style.label_color))
    painter.restore()

    # Mirror band at the edge of the data area: its reflection does not turn.
    mirror = QConicalGradient(QPointF(0, 0), 35.0)
    for stop, value in ((0.0, "#8D979D"), (0.13, "#F6F8F9"), (0.27, "#9DA6AB"),
                        (0.5, "#7C868C"), (0.63, "#EEF1F3"), (0.78, "#A3ACB1"), (1.0, "#8D979D")):
        mirror.setColorAt(stop, QColor(value))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QBrush(mirror))
    painter.drawPath(_annulus(radius * _LABEL_INNER, radius * _MIRROR_INNER))
    # Clear hub: the sleeve shows through, and through the centre hole.
    painter.setBrush(QColor(236, 240, 242, 92))
    painter.drawPath(_annulus(radius * _MIRROR_INNER, radius * _HOLE))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(QPen(QColor(255, 255, 255, 120), max(0.6, radius * 0.022)))
    painter.drawEllipse(QPointF(0, 0), radius * _STACKING_RING, radius * _STACKING_RING)
    painter.setPen(QPen(QColor(30, 34, 38, 60), max(0.4, radius * 0.006)))
    painter.drawEllipse(QPointF(0, 0), radius * (_STACKING_RING + 0.014),
                        radius * (_STACKING_RING + 0.014))
    painter.setPen(QPen(QColor(255, 255, 255, 150), max(0.5, radius * 0.008)))
    painter.drawEllipse(QPointF(0, 0), radius * _HOLE, radius * _HOLE)
    painter.drawEllipse(QPointF(0, 0), radius * _MIRROR_INNER, radius * _MIRROR_INNER)

    # Fixed glossy reflections across the printed surface.
    sheen = QConicalGradient(QPointF(0, 0), 40.0)
    for stop, alpha in ((0.0, 0), (0.06, 46), (0.14, 0), (0.5, 0), (0.56, 34), (0.64, 0), (1.0, 0)):
        sheen.setColorAt(stop, QColor(255, 255, 255, alpha))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QBrush(sheen))
    painter.drawPath(_annulus(radius * _RIM, radius * _ART_INNER))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(QPen(QColor(255, 255, 255, 90), max(0.5, radius * 0.008)))
    painter.drawEllipse(QPointF(0, 0), radius, radius)


def paint_cd_cover(painter: QPainter, rect: QRectF, bitmap: QPixmap | QImage | None, *,
                   angle: float = 0.0, label: str = "", font_family: str = "",
                   corner_radius: float = 0.0, background: QBrush | None = None,
                   fit_mode: str = "cover", outline: QPen | None = None,
                   style: CdStyle = CdStyle()) -> None:
    """Paint the whole CD-player cover inside ``rect``.

    ``angle`` is the disc rotation in degrees; ``label`` is printed around the
    disc's label ring. ``background``, ``fit_mode`` and ``outline`` carry the
    element's fill, image fit and outline; ``style`` the CD-specific options. The caller owns any mask, opacity
    or transform.
    """
    painter.save()
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        cover_shape = QPainterPath()
        corner = max(0.0, min(corner_radius, min(rect.width(), rect.height()) / 2))
        cover_shape.addRoundedRect(rect, corner, corner)
        painter.setClipPath(cover_shape, Qt.ClipOperation.IntersectClip)
        _draw_artwork(painter, rect, bitmap, background, fit_mode)

        center, radius = disc_geometry(rect, style)
        wedge = wedge_path(rect, style)
        edges = _wedge_edges(style)
        painter.save()
        painter.setClipPath(wedge, Qt.ClipOperation.IntersectClip)
        # Paper sleeve behind the disc.
        paper = QLinearGradient(rect.topRight(), QPointF(center.x(), rect.bottom()))
        sleeve = QColor(style.sleeve_color)
        paper.setColorAt(0.0, sleeve.lighter(106))
        paper.setColorAt(1.0, sleeve.darker(110))
        painter.fillRect(rect, QBrush(paper))
        fibre = QColor(120, 92, 56, 18)
        painter.setPen(QPen(fibre, max(0.5, radius * 0.004)))
        step = max(2.0, radius * 0.035)
        offset = rect.left()
        while offset < rect.right() + rect.height():
            painter.drawLine(QPointF(offset, rect.top()),
                             QPointF(offset - rect.height(), rect.bottom()))
            offset += step
        # Soft shadow of the disc on the sleeve.
        shadow = QRadialGradient(center + QPointF(radius * 0.02, radius * 0.035), radius * 1.07)
        shadow.setColorAt(0.88, QColor(0, 0, 0, 110))
        shadow.setColorAt(1.0, QColor(0, 0, 0, 0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(shadow))
        painter.drawEllipse(center + QPointF(radius * 0.02, radius * 0.035),
                            radius * 1.07, radius * 1.07)
        painter.save()
        painter.translate(center)
        _paint_disc(painter, radius, angle, bitmap, label, font_family, background, style)
        painter.restore()
        # The cut edges of the cover cast a narrow shadow into the opening.
        for edge in edges:
            direction = radians(edge)
            far = QPointF(center.x() + cos(direction) * rect.width() * 2,
                          center.y() + sin(direction) * rect.width() * 2)
            for width, alpha in ((radius * 0.09, 30), (radius * 0.05, 45), (radius * 0.022, 70)):
                painter.setPen(QPen(QColor(0, 0, 0, alpha), max(0.6, width),
                                    Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                painter.drawLine(center, far)
        painter.restore()
        # A thin bright lip on the cover's cut edges.
        painter.setClipPath(cover_shape, Qt.ClipOperation.IntersectClip)
        painter.setPen(QPen(QColor(255, 255, 255, 70), max(0.5, radius * 0.008)))
        for edge in edges:
            direction = radians(edge)
            painter.drawLine(center, QPointF(center.x() + cos(direction) * rect.width() * 2,
                                             center.y() + sin(direction) * rect.width() * 2))
        if outline is not None and outline.style() != Qt.PenStyle.NoPen:
            # Back to the caller's clip (e.g. the element mask), like other frames.
            painter.restore()
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(outline)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(rect, corner, corner)
    finally:
        painter.restore()

