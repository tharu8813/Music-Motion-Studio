"""Shared now-playing card surfaces for the Canvas and the design gallery."""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPen, QRadialGradient


def _hairline_color(surface: QColor, foreground: QColor, alpha: int = 38) -> QColor:
    """Return a restrained 1px hairline border matching the card's luminance."""
    color = QColor(foreground) if surface.lightness() < 160 else QColor("#0F172A")
    color.setAlpha(alpha)
    return color


def paint_now_playing_surface(
    painter: QPainter,
    rect: QRectF,
    style: str,
    background: QColor,
    text: QColor,
    radius: float,
    accent: QColor | None = None,
) -> QColor:
    """Draw the card surface and return the readable text color for this surface.

    For the `card` design, preserve an explicit gradient/outline brush supplied
    by the Canvas while still giving plain fills a crisp, restrained finish.
    """
    card = QColor(background)
    foreground = QColor(text)
    accent_ink = QColor(accent) if (accent is not None and accent.isValid()) else QColor(foreground)
    has_custom_gradient = painter.brush().style() in {
        Qt.BrushStyle.LinearGradientPattern,
        Qt.BrushStyle.RadialGradientPattern,
        Qt.BrushStyle.ConicalGradientPattern,
    }
    effective_radius = radius
    if style == "pill":
        effective_radius = rect.height() / 2.0
    elif style == "broadcast":
        effective_radius = min(radius, 4.0)

    if style == "minimal":
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(Qt.PenStyle.NoPen)
        return foreground

    if style == "editorial":
        # Open typographic layout: no box fill, only a crisp top hairline rule.
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(Qt.PenStyle.NoPen)
        rule = QColor(accent_ink)
        rule.setAlpha(min(180, max(75, rule.alpha())))
        painter.setPen(QPen(rule, 1.25))
        painter.drawLine(
            QPointF(rect.left() + 4.0, rect.top() + 2.0),
            QPointF(rect.right() - 4.0, rect.top() + 2.0),
        )
        return foreground

    if style == "glass":
        if card.lightness() > 195:
            card = QColor("#12161F")
            foreground = QColor("#F5F7FA")
        base = QColor(card)
        base.setAlpha(min(135, max(88, card.alpha() if card.alpha() > 20 else 112)))
        painter.setBrush(base)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(rect, effective_radius, effective_radius)

        # Subtle frosted vertical sheen (replaces heavy opaque glassmorphism).
        sheen = QLinearGradient(rect.topLeft(), rect.bottomLeft())
        sheen.setColorAt(0.0, QColor(255, 255, 255, 24))
        sheen.setColorAt(0.45, QColor(255, 255, 255, 6))
        sheen.setColorAt(1.0, QColor(0, 0, 0, 18))
        painter.setBrush(sheen)
        painter.drawRoundedRect(rect, effective_radius, effective_radius)

        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(_hairline_color(base, foreground, alpha=58), 1.0))
        painter.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), effective_radius, effective_radius)
        return foreground

    if style == "outline":
        backing = QColor(card)
        backing.setAlpha(min(32, card.alpha()))
        painter.setBrush(backing if backing.alpha() > 0 else Qt.BrushStyle.NoBrush)
        border = QColor(foreground)
        border.setAlpha(170)
        painter.setPen(QPen(border, max(1.0, min(2.0, rect.height() * 0.012))))
        painter.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), effective_radius, effective_radius)
        return foreground

    if style == "accent":
        base = QColor(card)
        base.setAlpha(max(base.alpha(), 205))
        painter.setBrush(base)
        painter.setPen(QPen(_hairline_color(base, foreground, alpha=28), 1.0))
        painter.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), effective_radius, effective_radius)
        # Clean, razor-thin architectural vertical rule inside left margin.
        bar_w = max(2.0, min(3.5, rect.width() * 0.008))
        inset_x = max(10.0, min(14.0, rect.width() * 0.032))
        inset_y = max(10.0, min(18.0, rect.height() * 0.14))
        rule = QColor(accent_ink)
        rule.setAlpha(max(210, rule.alpha()))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(rule)
        painter.drawRoundedRect(
            QRectF(
                rect.left() + inset_x,
                rect.top() + inset_y,
                bar_w,
                max(0.0, rect.height() - inset_y * 2.0),
            ),
            bar_w / 2.0,
            bar_w / 2.0,
        )
        return foreground

    if style == "broadcast":
        base = QColor(card)
        if base.alpha() < 30:
            base = QColor("#0F1218")
        base.setAlpha(max(base.alpha(), 218))
        painter.setBrush(base)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(rect, effective_radius, effective_radius)
        # Sharp full-height leading accent bar + whisper bottom rule.
        bar_w = max(3.0, min(4.5, rect.width() * 0.01))
        rule = QColor(accent_ink)
        rule.setAlpha(240)
        painter.setBrush(rule)
        painter.drawRect(QRectF(rect.left(), rect.top(), bar_w, rect.height()))
        bottom_rule = _hairline_color(base, foreground, alpha=45)
        painter.setPen(QPen(bottom_rule, 1.0))
        painter.drawLine(
            QPointF(rect.left() + bar_w, rect.bottom() - 0.5),
            QPointF(rect.right(), rect.bottom() - 0.5),
        )
        return foreground

    if style == "pill":
        base = QColor(card)
        if base.alpha() < 30:
            base = QColor("#141821")
        base.setAlpha(min(220, max(165, base.alpha())))
        painter.setBrush(base)
        painter.setPen(QPen(_hairline_color(base, foreground, alpha=52), 1.0))
        painter.drawRoundedRect(
            rect.adjusted(0.5, 0.5, -0.5, -0.5), effective_radius, effective_radius,
        )
        return foreground

    if style == "gradient":
        if card.alpha() < 30:
            card = QColor("#1B2430")
        if not has_custom_gradient:
            gradient = QLinearGradient(rect.topLeft(), rect.bottomRight())
            gradient.setColorAt(0.0, card.lighter(118))
            gradient.setColorAt(0.55, card)
            gradient.setColorAt(1.0, card.darker(120))
            painter.setBrush(gradient)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(rect, effective_radius, effective_radius)
        # Soft corner ambient lift + hairline edge.
        ambient = QRadialGradient(rect.topLeft(), max(rect.width(), rect.height()) * 0.85)
        ambient.setColorAt(0.0, QColor(255, 255, 255, 24))
        ambient.setColorAt(1.0, QColor(255, 255, 255, 0))
        painter.setBrush(ambient)
        painter.drawRoundedRect(rect, effective_radius, effective_radius)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(_hairline_color(card, foreground, alpha=38), 1.0))
        painter.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), effective_radius, effective_radius)
        return foreground

    # Default `card`, `vinyl`, `pulse`: preserve custom Canvas brush/pen, add subtle hairline if solid.
    if card.lightness() > 220 and foreground.lightness() > 190:
        foreground = QColor("#172033")
    painter.drawRoundedRect(rect, effective_radius, effective_radius)
    if painter.pen().style() is Qt.PenStyle.NoPen and card.alpha() > 20:
        painter.save()
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(_hairline_color(card, foreground, alpha=30), 1.0))
        painter.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), effective_radius, effective_radius)
        painter.restore()
    return foreground
