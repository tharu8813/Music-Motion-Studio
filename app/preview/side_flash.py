"""Side Flash preview. Match the time base and grading in side_flash.rs."""
from functools import lru_cache
from math import sin, tau

import numpy as np
from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QImage, QPainter

from app.models.source import Source


_PULSE = (
    .01, .288, .630, .644, .484, .414, .585, .794, .795, .782, .764, .590, .467, .682, .956,
    .875, .430, .218, .195, .158, .240, .431, .462, .309, .179, .141, .102, .182, .522, .652,
    .391, .093, .277, .684, .753, .500, .319, .555, .909, .872, .546, .408, .561, .716, .698,
    .621, .586, .460, .378, .560, .847, .803, .455, .279, .234, .191, .222, .291, .307, .170,
)


def flash_state(source: Source, seconds: float) -> tuple[float, float, float, int]:
    t = seconds * (.5 + source.flash_speed * .015)
    a = tau * t * .7 / 3
    wave = .837 * sin(2*a) + .087 * sin(4*a)
    dx = wave - .832 * sin(a) - .122 * sin(3*a)
    dy = -wave - .834 * sin(a)
    phase = t * 20 % len(_PULSE)
    i = int(phase)
    pulse = _PULSE[i] + (_PULSE[(i+1) % len(_PULSE)] - _PULSE[i]) * (phase-i)
    bloom = source.flash_glow / 50 * (source.flash_range / 76)**.5 * (.34 + .237*pulse)
    bloom *= 1 + .6 * (1 - source.flash_filter / 75)
    return dx * source.flash_strength / 8000, dy * source.flash_strength / 4500, bloom, int(t*12) % 1000


@lru_cache(maxsize=101)
def _grade(amount: int) -> np.ndarray:
    x = np.arange(256)[:, None] / 255
    y = ((.020, .017, .040) + x * (.310, .339, .404)
         + np.maximum(x-.18, 0) * (.398, .524, .471)
         + np.maximum(x-.45, 0) * (1.30, .780, .738)
         - np.maximum(x-.65, 0) * (1.163, .659, .756))
    return np.rint(np.clip(x + (np.clip(y, 0, 1)-x) * amount/75, 0, 1)*255).astype(np.uint8)


def _pixels(image: QImage) -> np.ndarray:
    return np.frombuffer(image.bits(), np.uint8).reshape(image.height(), image.width(), 4)


def _blur(values: np.ndarray, sigma: float) -> np.ndarray:
    # Three sliding box filters approximate the export Gaussian at low resolution.
    radius = max(1, round(sigma-.5))
    size = radius*2+1
    for axis in (0, 1):
        values = values.swapaxes(axis, 0)
        for _ in range(3):
            padded = np.pad(values, ((radius+1, radius), (0, 0), (0, 0)), mode="symmetric")
            sums = padded.cumsum(axis=0, dtype=np.float32)
            values = (sums[size:] - sums[:-size]) / size
        values = values.swapaxes(axis, 0)
    return values


def apply_flash(image: QImage, source: Source, seconds: float) -> QImage:
    """Process a detached opaque frame without modifying the static scene cache."""
    if image.isNull() or not source.visible:
        return image
    dx, dy, bloom, tick = flash_state(source, seconds)
    w, h = image.width(), image.height()
    frame = image.convertToFormat(QImage.Format.Format_RGBX8888)
    if source.flash_filter:
        pixels = _pixels(frame)
        lut = _grade(source.flash_filter)
        for channel in range(3):
            pixels[:, :, channel] = lut[pixels[:, :, channel], channel]
    if bloom:
        small = image.scaled(
            240, 135, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation,
        ).convertToFormat(QImage.Format.Format_RGBX8888)
        rgb = _pixels(small)[:, :, :3].astype(np.float32) / 255
        rgb *= np.sqrt(rgb)
        luma = rgb @ np.array([.299, .587, .114], np.float32)
        light = np.clip((luma - .175)*30, 0, 1) / np.maximum(luma, .1)
        sigma = 6 * source.flash_range/76 * (1.0 + source.flash_thickness/80)
        halo = _blur(rgb * light[:, :, None], sigma)
        _pixels(small)[:, :, :3] = np.clip(halo * (255*bloom) * (.95, 1.03, 1.06), 0, 255).round().astype(np.uint8)
        with QPainter(frame) as painter:
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Screen)
            painter.drawImage(frame.rect(), small)
    if source.flash_texture:
        # Match the shader's hash(float2(tick, 2)) for the moving scratch.
        q = np.array([tick, 2, tick], dtype=np.float32) * np.float32(.1031) % 1
        q += q @ (q[[1, 2, 0]] + np.float32(33.33))
        x = int(((q[0]+q[1])*q[2] % 1)*w)
        with QPainter(frame) as painter:
            painter.setOpacity(.025*source.flash_texture/70)
            painter.fillRect(x, 0, max(1, round(w/960)), h, Qt.GlobalColor.white)
    if not (dx or dy):
        return frame
    # Reflect the edges exposed by camera movement. A pure translation hits
    # QRasterPaintEngine's integer-snapping fast path even with SmoothPixmapTransform,
    # making slow camera drift visibly step 1 px at a time; a sub-0.01 px scale
    # bias forces bilinear filtering to match the export shader's linearMirror.
    subpixel = 1.0 + 1e-6
    out = QImage(w, h, frame.format())
    with QPainter(out) as painter:
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.translate(dx*w, dy*h)
        for sx in ((1, -1) if dx else (1,)):
            for sy in ((1, -1) if dy else (1,)):
                painter.save()
                painter.translate(2*w if sx < 0 and dx < 0 else 0, 2*h if sy < 0 and dy < 0 else 0)
                painter.scale(sx*subpixel, sy*subpixel)
                painter.drawImage(QRectF(0, 0, w, h), frame)
                painter.restore()
    return out
