"""Time-based now-playing artwork shared with preset thumbnails."""

from __future__ import annotations

from math import hypot, sin

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QConicalGradient, QPainter, QPainterPath, QPen, QPixmap

KARAOKE_STYLES = {"karaoke", "karaoke_album"}
MOTION_STYLES = {"vinyl", "pulse", *KARAOKE_STYLES}
MASK_EXITS = {"eq_shutters", "record_rings"}


def clip_exit(p: QPainter, rect: QRectF, effect: str, progress: float) -> None:
    if effect not in MASK_EXITS or progress <= 0:
        return
    mask = QPainterPath()
    if effect == "eq_shutters":
        pitch = rect.width() / 24
        for i in range(24):
            delay = .24 * (1 + sin(i * 2.4))
            amount = min(1., max(0., (progress - delay) / .52))
            height = rect.height() * (1 - amount)
            if height:
                mask.addRect(rect.left() + i * pitch, rect.center().y() - height / 2,
                             pitch, height)
    else:
        center = rect.center()
        pitch = hypot(rect.width(), rect.height()) / 20
        # Odd-even fill leaves a widening gap between successive grooves.
        for i in range(10):
            amount = min(1., max(0., (progress - (9 - i) * .05) / .55))
            if amount < 1:
                outer = (i + 1 - amount) * pitch
                mask.addEllipse(center, outer, outer)
                if i:
                    mask.addEllipse(center, i * pitch, i * pitch)
    p.setClipPath(mask, Qt.ClipOperation.IntersectClip)


def paint_art(
    p: QPainter,
    rect: QRectF,
    style: str,
    seconds: float,
    ink: QColor,
    *,
    accent: QColor | None = None,
    cover: QPixmap | None = None,
) -> QRectF:
    """Draw a miniature record or precision equalizer and return the text area."""
    size = min(rect.height() * 0.74, rect.width() * 0.25)
    pad = max(10.0, size * 0.20)
    accent_color = QColor(accent) if (accent is not None and accent.isValid()) else None
    p.save()
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.translate(rect.left() + pad + size / 2.0, rect.center().y())
    p.scale(size / 100.0, size / 100.0)
    p.setPen(Qt.PenStyle.NoPen)
    if style == "vinyl":
        p.rotate(seconds * 72.0)
        sheen = QConicalGradient(0, 0, 32)
        for i, color in enumerate((
            "#0A0C12", "#262A36", "#0D0F16", "#161923",
            "#0A0C12", "#262A36", "#0D0F16", "#161923", "#0A0C12",
        )):
            sheen.setColorAt(i / 8.0, QColor(color))
        p.setBrush(sheen)
        p.setPen(QPen(QColor(255, 255, 255, 34), 1.0))
        p.drawEllipse(QRectF(-49, -49, 98, 98))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(255, 255, 255, 22), 0.7))
        for r in range(25, 47, 4):
            p.drawEllipse(QRectF(-r, -r, 2 * r, 2 * r))
        # Center label: use album cover if supplied, otherwise restrained warm/accent paper label.
        label_rect = QRectF(-20, -20, 40, 40)
        if cover is not None and not cover.isNull():
            p.save()
            clip = QPainterPath()
            clip.addEllipse(label_rect)
            p.setClipPath(clip, Qt.ClipOperation.IntersectClip)
            side = min(cover.width(), cover.height())
            crop = QRectF((cover.width() - side) / 2.0, (cover.height() - side) / 2.0, side, side)
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            p.drawPixmap(label_rect, cover, crop)
            p.restore()
        else:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(accent_color if accent_color is not None else QColor("#D6CFC2"))
            p.drawEllipse(label_rect)
            p.setBrush(QColor(18, 20, 26, 48))
            p.drawEllipse(QRectF(-15, -15, 30, 30))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#0E1016"))
        p.drawEllipse(QRectF(-3.8, -3.8, 7.6, 7.6))
    else:
        # 7 slender, precision-spaced equalizer bars tinted with ink/accent (no neon mint).
        bar_count = 7
        bar_w = 5.2
        step = 13.0
        origin_x = -((bar_count - 1) * step + bar_w) / 2.0
        base_ink = QColor(ink)
        muted_ink = QColor(ink)
        muted_ink.setAlpha(max(95, int(base_ink.alpha() * 0.48)))
        hi_ink = accent_color if accent_color is not None else base_ink
        for i in range(bar_count):
            envelope = 1.0 - abs(i - 3) * 0.16
            wave = 0.5 + 0.5 * sin(seconds * 5.2 + i * 1.15)
            wave2 = 0.5 + 0.5 * sin(seconds * 3.1 - i * 0.8)
            h = 14.0 + 66.0 * envelope * (0.62 * wave + 0.38 * wave2)
            p.setBrush(hi_ink if i in {2, 3, 4} else muted_ink)
            p.drawRoundedRect(
                QRectF(origin_x + i * step, -h / 2.0, bar_w, h),
                bar_w / 2.0,
                bar_w / 2.0,
            )
    p.restore()
    return rect.adjusted(size + pad * 1.85, pad * 0.75, -pad, -pad * 0.75)
