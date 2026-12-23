"""Embedded album-art extraction for track-aware Canvas previews."""

from __future__ import annotations

from base64 import b64decode
from collections import Counter
from collections.abc import Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from functools import lru_cache
from math import cos, pi, sin
import os
from pathlib import Path
from stat import S_ISREG
import sys
from threading import Event

from mutagen import File as MutagenFile
from mutagen import MutagenError
import numpy as np
from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QSize, Qt
from PySide6.QtGui import (
    QBrush, QColor, QImage, QImageReader, QPainter, QPixmap, QRadialGradient,
)

from app.video.frame_filter import apply_color_filters


def extract_embedded_cover(audio_path: str | Path) -> QPixmap:
    """Return the first readable embedded cover image for an audio file.

    The function deliberately returns a null pixmap when a file has no artwork;
    the Canvas source then keeps its normal placeholder.  Images are cached as
    ``QImage`` objects so changing tracks does not repeatedly parse tag data.
    """
    path = Path(audio_path)
    if not path.is_file():
        return QPixmap()
    image = _cached_cover(str(path.resolve()))
    return QPixmap.fromImage(image) if not image.isNull() else QPixmap()


def extract_track_cover(
    audio_path: str | Path, cover_path: str | Path = "",
) -> QPixmap:
    """Return a project override image, falling back to embedded audio art."""
    override = Path(cover_path) if cover_path else None
    if override is not None and override.is_file():
        try:
            stat = override.stat()
            image = _cached_image_cover(
                str(override.resolve()), stat.st_mtime_ns, stat.st_size,
            )
            if not image.isNull():
                return QPixmap.fromImage(image)
        except OSError:
            pass
    return extract_embedded_cover(audio_path)


# Lists show covers at up to 46 px; twice that stays sharp on a 2x display.
THUMBNAIL_EDGE = 96


def track_cover_thumbnail(
    audio_path: str | Path, cover_path: str | Path = "", edge: int = THUMBNAIL_EDGE,
) -> QPixmap:
    """A small cover for lists, decoded straight at ``edge`` px (never at full size).

    Covering ``edge`` x ``edge``; a null pixmap when there is no artwork.
    """
    image = prewarm_cover_thumbnail(audio_path, cover_path, edge)
    return QPixmap.fromImage(image) if not image.isNull() else QPixmap()


def prewarm_cover_thumbnail(
    audio_path: str | Path, cover_path: str | Path = "", edge: int = THUMBNAIL_EDGE,
) -> QImage:
    """The cached thumbnail as a QImage; safe off the GUI thread (no QPixmap)."""
    source = _cover_source(audio_path, cover_path)
    return QImage() if source is None else _cached_thumbnail(*source, max(1, int(edge)))


def prewarm_cover_thumbnails(
    covers: Iterable[tuple[str, str]], cancel_event: Event | None = None,
) -> None:
    """Decode the thumbnails of many ``(audio, cover)`` pairs on a few threads.

    Songs of one album usually share an image file; each file is read once.
    """
    sources = dict.fromkeys(
        source for audio, cover in covers if (source := _cover_source(audio, cover)) is not None
    )

    def load(source: tuple[str, bool, int, int]) -> None:
        if cancel_event is None or not cancel_event.is_set():
            _cached_thumbnail(*source, THUMBNAIL_EDGE)

    if sources:
        workers = min(4, len(sources), os.cpu_count() or 1)
        with ThreadPoolExecutor(workers, thread_name_prefix="cover-thumbnail") as pool:
            list(pool.map(load, sources))


def _cover_source(
    audio_path: str | Path, cover_path: str | Path = "",
) -> tuple[str, bool, int, int] | None:
    """``(path, is image file, mtime_ns, size)`` of the artwork a track shows.

    One stat per file (lists call this for every row): the path is only made
    absolute, not resolved -- the stat already tells a changed file apart.
    """
    for path, direct_image in ((cover_path, True), (audio_path, False)):
        if not path:
            continue
        try:
            stat = os.stat(path)
        except OSError:
            continue
        if S_ISREG(stat.st_mode):
            return os.path.abspath(path), direct_image, stat.st_mtime_ns, stat.st_size
    return None


def _read_scaled(reader: QImageReader, edge: int) -> QImage:
    size = reader.size()
    if size.isValid():
        # JPEG decodes at 1/2, 1/4, 1/8 scale: far faster than decoding and shrinking.
        reader.setScaledSize(size.scaled(
            QSize(edge, edge), Qt.AspectRatioMode.KeepAspectRatioByExpanding,
        ))
    image = reader.read()
    return image if not image.isNull() else QImage()


@lru_cache(maxsize=512)
def _cached_thumbnail(
    source_path: str, direct_image: bool, _modified_ns: int, _file_size: int, edge: int,
) -> QImage:
    if direct_image:
        return _read_scaled(QImageReader(source_path), edge)
    try:
        audio = MutagenFile(source_path)
    except (MutagenError, OSError):
        return QImage()
    for data in _cover_candidates(audio) if audio is not None else ():
        buffer = QBuffer()
        buffer.setData(QByteArray(data))
        buffer.open(QIODevice.OpenModeFlag.ReadOnly)
        image = _read_scaled(QImageReader(buffer), edge)
        if not image.isNull():
            return image
    return QImage()


def extract_track_personal_color(
    audio_path: str | Path, cover_path: str | Path = "",
) -> QColor:
    """Return the current track's dominant, display-friendly personal color."""
    audio = Path(audio_path)
    override = Path(cover_path) if cover_path else None
    source_path = ""
    direct_image = False
    stat = None
    try:
        if override is not None and override.is_file():
            stat = override.stat()
            source_path = str(override.resolve())
            direct_image = True
        elif audio.is_file():
            stat = audio.stat()
            source_path = str(audio.resolve())
    except OSError:
        pass
    if not source_path or stat is None:
        return QColor()
    rgba = _cached_personal_color(
        source_path, direct_image, stat.st_mtime_ns, stat.st_size,
    )
    return QColor.fromRgba(rgba) if rgba is not None else QColor()


def adjust_personal_color(
    personal_color: QColor,
    fallback: str,
    *,
    brightness: float = 0.0,
    saturation: float = 0.0,
    hue_shift: float = 0.0,
    strength: float = 1.0,
) -> str:
    """Adjust and blend a personal color while preserving channel alpha."""
    original = QColor(fallback)
    if not original.isValid():
        original = QColor("#FFFFFF")
    if not personal_color.isValid():
        return original.name(
            QColor.NameFormat.HexRgb
            if original.alpha() == 255 else QColor.NameFormat.HexArgb
        ).upper()
    adjusted = QColor(personal_color)
    hue = adjusted.hsvHue()
    if hue < 0:
        hue = 0
    adjusted.setHsv(
        round((hue + max(-180.0, min(180.0, hue_shift))) % 360),
        max(0, min(255, round(
            adjusted.hsvSaturation()
            + max(-100.0, min(100.0, saturation)) * 2.55
        ))),
        max(0, min(255, round(
            adjusted.value()
            + max(-100.0, min(100.0, brightness)) * 2.55
        ))),
    )
    amount = max(0.0, min(1.0, strength))
    result = QColor(
        round(original.red() + (adjusted.red() - original.red()) * amount),
        round(original.green() + (adjusted.green() - original.green()) * amount),
        round(original.blue() + (adjusted.blue() - original.blue()) * amount),
        original.alpha(),
    )
    return result.name(
        QColor.NameFormat.HexRgb
        if result.alpha() == 255 else QColor.NameFormat.HexArgb
    ).upper()


# How many distinct ambient-background frames are produced per second of the
# final video. The colour field drifts slowly, so this low rate looks smooth
# while keeping preview and export cheap. The export state key uses the same
# rate so it re-captures the background exactly this often.
AMBIENT_FLOW_HZ = 12

# The soft colour field is painted at this long-edge resolution and then scaled
# up. Every element is a blurred blob, so the upscale is visually lossless.
_AMBIENT_FIELD_LONG_EDGE = 360
# Radians per second of video for the drift. Small = a slow, river-like current.
_AMBIENT_FLOW_SPEED = 0.9

_PaletteEntry = tuple[tuple[int, int, int], float]
_Palette = tuple[_PaletteEntry, ...]


AMBIENT_STYLE_LABELS = {
    "flow": ("부드러운 흐름", "Soft flow"),
    "ink": ("수채 물감 번짐", "Ink diffusion"),
    "aurora": ("오로라 물결", "Aurora waves"),
    "prism": ("빛 번짐 · 프리즘", "Prism glow"),
    "lava": ("몽환적 라바", "Dreamy lava"),
}


@lru_cache(maxsize=32)
def _ambient_grid(width: int, height: int) -> tuple[np.ndarray, np.ndarray]:
    """Cached normalized coordinate grids (u in [-1, 1], v in [-1, 1], aspect-corrected)."""
    aspect = width / max(1.0, float(height))
    xs = np.linspace(-aspect, aspect, width, dtype=np.float32)
    ys = np.linspace(-1.0, 1.0, height, dtype=np.float32)
    return np.meshgrid(xs, ys)


@lru_cache(maxsize=32)
def _ambient_vignette(width: int, height: int) -> np.ndarray:
    """Cached legibility shade; it depends only on the field dimensions."""
    u, v = _ambient_grid(width, height)
    return 1.0 - 0.16 * np.clip((u * 0.55) ** 2 + (v * 0.70) ** 2, 0.0, 1.2)


def _ambient_flow_channels(width: int, height: int, base: np.ndarray,
                           accents: list[np.ndarray], t: float,
                           softness: float) -> list[np.ndarray]:
    """Return the ``flow`` style as one float32 plane per colour channel.

    Terms that vary along a single axis are evaluated once per column or row,
    and the colour mix runs per plane in shared buffers. Every pixel still
    goes through the same float32 operations in the same order as the plain
    ``(h, w, 3)`` expression, so the field is bit-identical to it.
    """
    grid_u, grid_v = _ambient_grid(width, height)
    u, v = grid_u[:1], grid_v[:, :1]
    wx = u + 0.58 * np.sin(v * 2.1 + t * 0.38) + 0.28 * np.cos(u * 2.6 - t * 0.28)
    wy = v + 0.58 * np.cos(u * 1.9 - t * 0.34) + 0.28 * np.sin(v * 2.4 + t * 0.26)
    contrast_pow = 3.4 - 2.5 * softness
    weights = []
    for wave, angle in (
        (np.sin, wx * 2.1 + wy * 1.4 + t * 0.22),
        (np.cos, wx * 1.6 - wy * 2.2 - t * 0.19 + 1.4),
        (np.sin, (wx - wy) * 1.9 + t * 0.25 + 2.8),
    ):
        wave(angle, out=angle)
        angle *= 0.5
        angle += 0.5
        weights.append(np.power(angle, contrast_pow, out=angle))
    w1, w2, w3 = weights
    w_sum = 0.32 + w1
    w_sum += w2
    w_sum += w3
    shade = base * 0.32
    term = np.empty_like(w_sum)
    channels = []
    for channel in range(3):
        plane = accents[0][channel] * w1
        plane += shade[channel]
        for accent, weight in ((accents[1], w2), (accents[2], w3)):
            np.multiply(weight, accent[channel], out=term)
            plane += term
        plane /= w_sum
        channels.append(plane)
    return channels


def _palette_rgb_float(palette: _Palette) -> tuple[np.ndarray, list[np.ndarray]]:
    """Return (deep_base_rgb, [refined_accent_rgb...]) in 0..1 float32."""
    base_q = QColor(*palette[0][0])
    hue = base_q.hue() if base_q.hue() >= 0 else 215
    base_q.setHsv(hue, min(255, int(base_q.saturation() * 0.90 + 10)), max(18, int(base_q.value() * 0.34)))
    base = np.array([base_q.redF(), base_q.greenF(), base_q.blueF()], dtype=np.float32)
    accents: list[np.ndarray] = []
    for rgb, _w in palette[1:]:
        c = QColor(*rgb)
        h = c.hue() if c.hue() >= 0 else hue
        # Keep colors rich yet understated so foreground lyrics stay comfortable to read.
        c.setHsv(h, min(235, int(c.saturation() * 0.86 + 6)), min(230, max(80, int(c.value() * 0.88))))
        accents.append(np.array([c.redF(), c.greenF(), c.blueF()], dtype=np.float32))
    while len(accents) < 3:
        accents.append(accents[-1] if accents else np.array([0.42, 0.58, 0.84], dtype=np.float32))
    return base, accents


def _render_ambient_field(palette: _Palette, width: int, height: int,
                          blur_radius: float, phase: float, *,
                          style: str = "flow", bass_pulse: float = 0.0) -> QImage:
    """Paint a procedural, shader-style ambient background field for one instant.

    Five genuinely distinct looks (no generic radial circles):
    - ``flow``: silky domain-warped Apple Music-style color folds.
    - ``ink``: 2-pass fluid curl-warped watercolor marbling with wet pigment edges
      and an organic bass-driven pigment ripple wave.
    - ``aurora``: shimmering northern-lights curtains with vertical light rays.
    - ``prism``: diagonal chromatic light shafts & shimmering refraction caustics.
    - ``lava``: implicit metaball liquid blobs that stretch and fuse organically.
    """
    if not palette or width <= 0 or height <= 0:
        return QImage()
    u, v = _ambient_grid(width, height)
    base, accents = _palette_rgb_float(palette)
    channels = None
    c1, c2, c3 = accents[0], accents[1], accents[2]
    t = float(phase) * _AMBIENT_FLOW_SPEED
    softness = max(0.0, min(1.0, float(blur_radius) / 80.0))
    pulse = max(0.0, min(3.5, float(bass_pulse)))

    if style == "ink":
        # Two-pass fluid domain warping (ink swirling & feathering in water).
        wx = u + 0.42 * np.sin(v * 2.3 + t * 0.45) + 0.22 * np.cos((u - v) * 3.1 - t * 0.35)
        wy = v + 0.42 * np.cos(u * 2.1 - t * 0.40) + 0.22 * np.sin((u + v) * 2.9 + t * 0.30)
        # Second pass: fine swirling eddies and capillary ink filaments.
        fx = wx + 0.34 * np.sin(wy * 4.2 - t * 0.55) + 0.14 * np.cos(wx * 6.5 + wy * 4.8 + t * 0.65)
        fy = wy + 0.34 * np.cos(wx * 3.9 + t * 0.50) + 0.14 * np.sin(wy * 6.1 - wx * 4.4 - t * 0.60)
        sharpness = 2.6 - 1.5 * softness

        # Organic ink plumes (not circular: driven by warped stream functions).
        p1 = 0.5 + 0.5 * np.sin(fx * 1.9 + fy * 1.4 + t * 0.28)
        p2 = 0.5 + 0.5 * np.cos(fx * 1.6 - fy * 2.2 - t * 0.24 + 1.2)
        p3 = 0.5 + 0.5 * np.sin((fx + fy) * 2.4 - t * 0.32 + 2.4)
        # Watercolor pigment pooling: slightly darker/richer rim along wet boundaries.
        m1 = np.clip((p1 - 0.28) * sharpness, 0.0, 1.0)
        m2 = np.clip((p2 - 0.32) * sharpness, 0.0, 1.0)
        m3 = np.clip((p3 - 0.40) * sharpness, 0.0, 1.0)
        rim1 = np.exp(-((p1 - 0.52) / (0.09 + 0.08 * softness)) ** 2) * (0.45 - 0.20 * softness)
        rim2 = np.exp(-((p2 - 0.54) / (0.09 + 0.08 * softness)) ** 2) * (0.38 - 0.16 * softness)

        rgb = (
            base * 0.72
            + (c1 - base * 0.5) * (m1 * 0.78 + rim1)[:, :, None]
            + (c2 - base * 0.4) * (m2 * 0.66 + rim2)[:, :, None]
            + (c3 - base * 0.3) * (m3 * 0.54)[:, :, None]
        )

        # Bass reaction: featured pigment expands outward like an organic water-ink ripple wave!
        # Smoothly blend across accent colors on a continuous cycle so there is never a hard flash.
        if pulse > 0.01:
            color_cycle = (max(0.0, float(phase)) * 0.08) % 3.0
            idx_a = int(color_cycle) % 3
            idx_b = (idx_a + 1) % 3
            frac = color_cycle - int(color_cycle)
            blend = 0.5 - 0.5 * cos(pi * frac)
            wave_color = accents[idx_a] * (1.0 - blend) + accents[idx_b] * blend
            cx = 0.44 * sin(t * 0.21) + 0.14 * cos(t * 0.13 + 0.7)
            cy = 0.32 * cos(t * 0.18 + 0.4) + 0.12 * sin(t * 0.11)
            # Measure distance in warped fluid space so the ripple feathers organically!
            dist = np.sqrt((wx - cx) ** 2 + (wy - cy) ** 2)
            p_clamped = min(2.2, pulse)
            wave_r = 0.22 + 0.76 * min(1.4, p_clamped)
            ring_w = 0.15 + 0.14 * softness
            ripple = np.exp(-((dist - wave_r) / ring_w) ** 2) * min(0.85, p_clamped * 0.72)
            core_swell = np.exp(-((dist / (0.34 + 0.44 * p_clamped)) ** 2)) * min(0.62, p_clamped * 0.38)
            rgb = rgb * (1.0 - 0.18 * core_swell[:, :, None]) + wave_color * (ripple * 0.80 + core_swell * 0.58)[:, :, None]

    elif style == "aurora":
        # Shimmering northern-lights curtains with vertical light rays.
        sky = base * (0.38 + 0.32 * np.clip(0.5 - v * 0.5, 0.0, 1.0))[:, :, None]
        rgb = sky.copy()
        curtain_specs = (
            (c1, -0.18, 0.24, 1.8, 0.38, 1.0),
            (c2, 0.12, 0.20, 2.3, -0.31, 0.82),
            (c3, -0.36, 0.18, 1.4, 0.26, 0.65),
        )
        for idx, (col, y0, amp, freq, spd, weight) in enumerate(curtain_specs):
            boost = (1.0 + 0.55 * min(1.8, pulse)) if idx == 0 else (1.0 + 0.20 * min(1.8, pulse))
            crest = y0 + amp * np.sin(u * freq + t * spd + idx * 1.7) + 0.11 * np.cos(u * (freq * 2.1) - t * spd * 1.4)
            dy = v - crest
            # Asymmetric curtain: crisp glowing lower edge, feathery upward veil.
            thickness = (0.14 + 0.24 * softness) * boost
            below = np.exp(-((np.minimum(dy, 0.0) / (thickness * 1.9)) ** 2))
            above = np.exp(-((np.maximum(dy, 0.0) / (thickness * 0.45)) ** 2))
            curtain = np.where(dy < 0.0, below, above)
            # Fine shimmering vertical light rays along the curtain.
            ray_freq = 12.0 + idx * 4.5
            rays = 0.52 + 0.48 * np.sin(u * ray_freq + np.sin(v * 3.0 + t * 0.6) * 1.6 + t * (0.9 + idx * 0.3))
            rays = rays ** (1.6 - 0.8 * softness)
            intensity = curtain * rays * weight * (0.85 + 0.35 * min(1.5, pulse) if idx == 0 else 0.78)
            rgb = rgb + col * intensity[:, :, None]

    elif style == "prism":
        # Diagonal chromatic light beams & shimmering caustic interference bands.
        rgb = np.broadcast_to(base * 0.28, (height, width, 3)).copy()
        beam_specs = (
            (c1, 0.62, 0.78, 2.6, 0.42, 0.0),
            (c2, 0.78, -0.62, 3.1, -0.36, 1.3),
            (c3, 0.42, 0.91, 2.1, 0.30, 2.5),
        )
        for idx, (col, dx, dy, freq, spd, phase0) in enumerate(beam_specs):
            coord = u * dx + v * dy
            ortho = -u * dy + v * dx
            # Caustic refraction ripple perpendicular to the beam.
            caustic = np.sin(coord * freq + 0.55 * np.sin(ortho * 2.4 + t * spd) + t * spd + phase0)
            sharp = 5.5 - 3.6 * softness
            shaft = np.clip(0.5 + 0.5 * caustic, 0.0, 1.0) ** sharp
            # Secondary spectral dispersion edge.
            dispersion = np.clip(0.5 + 0.5 * np.sin(coord * (freq * 1.85) - t * spd * 1.3 + phase0), 0.0, 1.0) ** (sharp + 1.5)
            flare = (1.0 + 0.75 * min(1.8, pulse)) if idx == 0 else (1.0 + 0.22 * min(1.8, pulse))
            # Screen-like luminous addition for true optical prism feel.
            light = col * np.clip((shaft * 0.85 + dispersion * 0.45) * flare, 0.0, 1.4)[:, :, None]
            rgb = 1.0 - (1.0 - np.clip(rgb, 0.0, 1.0)) * (1.0 - np.clip(light, 0.0, 1.0))

    elif style == "lava":
        # True implicit metaball iso-surface: organic liquid blobs that stretch and fuse.
        rgb = np.broadcast_to(base * 0.32, (height, width, 3)).copy()
        # Subtle liquid distortion so blobs feel viscous.
        lu = u + 0.09 * np.sin(v * 3.0 + t * 0.5)
        lv = v + 0.09 * np.cos(u * 2.8 - t * 0.45)
        blob_defs = (
            (c1, 0.58 * sin(t * 0.32), 0.46 * sin(t * 0.41 + 0.4), 0.42 * (1.0 + 0.36 * min(1.8, pulse))),
            (c1, -0.52 * cos(t * 0.27 + 1.1), -0.44 * sin(t * 0.36 + 1.8), 0.34 * (1.0 + 0.22 * min(1.8, pulse))),
            (c2, 0.65 * cos(t * 0.24 + 2.3), 0.48 * cos(t * 0.31 + 0.9), 0.38 * (1.0 + 0.14 * min(1.8, pulse))),
            (c2, -0.44 * sin(t * 0.29 + 3.2), 0.42 * sin(t * 0.26 + 2.7), 0.31),
            (c3, 0.48 * sin(t * 0.21 + 4.1), -0.50 * cos(t * 0.33 + 1.5), 0.35),
        )
        total_field = np.zeros((height, width), dtype=np.float32)
        weighted_col = np.zeros((height, width, 3), dtype=np.float32)
        for col, bx, by, br in blob_defs:
            d2 = (lu - bx) ** 2 + (lv - by) ** 2 + 0.035
            f = (br * br) / d2
            total_field += f
            weighted_col += col * f[:, :, None]
        norm_col = weighted_col / np.maximum(total_field[:, :, None], 1e-4)
        # Smoothstep iso-surface threshold: crisp molten blobs at blur=0, soft glowing lava at blur=80.
        edge_lo = 0.72 - 0.42 * softness
        edge_hi = 1.18 + 0.45 * softness
        mask = np.clip((total_field - edge_lo) / max(0.05, edge_hi - edge_lo), 0.0, 1.0)
        mask = mask * mask * (3.0 - 2.0 * mask)
        # Hot inner core glow inside fused metaballs.
        core = np.clip((total_field - 1.55) / 1.4, 0.0, 1.0) * (0.28 + 0.22 * min(1.5, pulse))
        lava_rgb = norm_col * (0.95 + core[:, :, None]) + core[:, :, None] * 0.25
        rgb = rgb * (1.0 - mask[:, :, None]) + lava_rgb * mask[:, :, None]

    else:
        # "flow": Silky multi-octave domain-warped Apple Music-style color folds.
        channels = _ambient_flow_channels(width, height, base, accents, t, softness)

    # Subtle cinematic vignette & shade so foreground lyrics stay legible.
    vignette = _ambient_vignette(width, height)
    rgba = np.empty((height, width, 4), dtype=np.uint8)
    for channel in range(3):
        plane = channels[channel] if channels is not None else rgb[:, :, channel]
        plane = plane * vignette
        plane *= 0.86
        np.clip(plane, 0.0, 1.0, out=plane)
        plane *= 255.0
        plane += 0.5
        rgba[:, :, channel] = plane.astype(np.uint8)
    rgba[:, :, 3] = 255
    image = QImage(rgba.data, width, height, width * 4, QImage.Format.Format_RGBA8888).copy()
    if blur_radius > 0.0:
        image = apply_color_filters(image, blur=blur_radius * 0.42)
    return image


def _ambient_field_request(audio_path: str | Path, width: int, height: int,
                           blur_radius: float, cover_path: str | Path,
                           phase: float, motion: float,
                           style: str = "flow", bass_pulse: float = 0.0):
    """Resolve the cached-field arguments shared by preview and GPU export."""
    audio = Path(audio_path)
    override = Path(cover_path) if cover_path else None
    if width <= 0 or height <= 0:
        return None
    source_path = ""
    direct_image = False
    stat = None
    try:
        if override is not None and override.is_file():
            stat = override.stat()
            source_path = str(override.resolve())
            direct_image = True
        elif audio.is_file():
            stat = audio.stat()
            source_path = str(audio.resolve())
    except OSError:
        pass
    if not source_path or stat is None:
        return None
    palette = _cached_ambient_palette(
        source_path, direct_image, stat.st_mtime_ns, stat.st_size,
    )
    if not palette:
        return None
    width = max(1, int(width))
    height = max(1, int(height))
    field_scale = min(1.0, _AMBIENT_FIELD_LONG_EDGE / max(width, height))
    small_w = max(2, round(width * field_scale))
    small_h = max(2, round(height * field_scale))
    phase_step = _ambient_phase_step(phase, motion)
    style_key = style if style in AMBIENT_STYLE_LABELS else "flow"
    bass_step = round(max(0.0, min(3.5, float(bass_pulse))) * 32)
    return (
        palette, small_w, small_h, round(max(0.0, blur_radius) * 10),
        phase_step, style_key, bass_step, width, height,
    )


class _AmbientLookahead:
    """Compute the next sampled colour field on a helper thread.

    Parallel export workers render every Nth frame, so almost each of their
    frames needs a new flow step. The field is a pure function of its cache
    arguments and NumPy/Qt release the GIL while computing it, so preparing it
    beside the current frame changes when it is computed, never its pixels.
    """

    def __init__(self) -> None:
        self.seconds = 0.0
        self._executor: ThreadPoolExecutor | None = None
        self._pending: tuple[tuple, Future] | None = None

    def get(self, function, arguments: tuple, upcoming: tuple | None) -> QImage:
        """Return ``function(*arguments)`` and start on ``upcoming``."""
        pending = self._pending
        if pending is not None and pending[0] == (function, arguments):
            # Filled the shared cache; on an error the call below reports it.
            pending[1].exception()
        result = function(*arguments)
        if upcoming is not None and upcoming != arguments and (
                pending is None or pending[1].done()):
            if self._executor is None:
                # The helper re-enters Python between short NumPy calls; the
                # default 5 ms switch interval would stall it behind the painter.
                sys.setswitchinterval(0.0005)
                self._executor = ThreadPoolExecutor(1, thread_name_prefix="mms-ambient")
            self._pending = ((function, upcoming), self._executor.submit(function, *upcoming))
        return result


_ambient_lookahead = _AmbientLookahead()


def enable_ambient_lookahead(frame_seconds: float) -> None:
    """Prepare fields ``frame_seconds`` ahead (a worker's time between two frames)."""
    _ambient_lookahead.seconds = max(0.0, float(frame_seconds))


def _ambient_result(function, request: tuple, tail: tuple,
                    phase: float, motion: float, bass_pulse: float) -> QImage:
    ahead = _ambient_lookahead.seconds
    if ahead <= 0.0:
        return function(*request, *tail)
    upcoming = None
    # A bass-driven style depends on the next frame's audio: nothing to predict.
    if bass_pulse <= 0.0:
        # A step can span two of this worker's frames: look for the next new one.
        for frames in range(1, 5):
            step = _ambient_phase_step(phase + ahead * frames, motion)
            if step != request[4]:
                upcoming = (*request[:4], step, *request[5:], *tail)
                break
    return _ambient_lookahead.get(function, (*request, *tail), upcoming)


def _ambient_phase_step(phase: float, motion: float) -> int:
    return round(
        max(0.0, float(phase)) * max(0.0, min(3.0, float(motion)))
        * AMBIENT_FLOW_HZ
    )


def create_cached_ambient_background(audio_path: str | Path, width: int, height: int,
                                     blur_radius: float = 24.0,
                                     cover_path: str | Path = "",
                                     phase: float = 0.0, *,
                                     motion: float = 1.0,
                                     brightness: float = 0.0,
                                     contrast: float = 0.0,
                                     saturation: float = 0.0,
                                     hue_shift: float = 0.0,
                                     style: str = "flow",
                                     bass_pulse: float = 0.0) -> QPixmap:
    """Return the ambient backdrop for one instant, reusing cached work.

    Palette extraction is cached per artwork; the drifting field is cached per
    quantised ``phase`` step so paused playback and repeated frames are free.
    ``brightness``/``contrast``/``saturation``/``hue_shift`` are applied to the
    small field before the upscale: the same look for a fraction of the pixels.
    """
    request = _ambient_field_request(
        audio_path, width, height, blur_radius, cover_path, phase, motion,
        style=style, bass_pulse=bass_pulse,
    )
    if request is None:
        return QPixmap()
    scaled = _ambient_result(
        _cached_ambient_scaled, request,
        (float(brightness), float(contrast), float(saturation), float(hue_shift)),
        phase, motion, bass_pulse,
    )
    return QPixmap.fromImage(scaled) if not scaled.isNull() else QPixmap()


def create_cached_ambient_field(audio_path: str | Path, width: int, height: int,
                                blur_radius: float = 24.0,
                                cover_path: str | Path = "",
                                phase: float = 0.0, *,
                                motion: float = 1.0,
                                brightness: float = 0.0,
                                contrast: float = 0.0,
                                saturation: float = 0.0,
                                hue_shift: float = 0.0,
                                style: str = "flow",
                                bass_pulse: float = 0.0) -> tuple[QImage, tuple] | None:
    """Return the small filtered colour field before its full-size upscale.

    The native GPU exporter uploads only this field and lets the compositor
    perform the upscale and bass zoom. The second value identifies the field
    so unchanged phase steps keep their resident GPU texture.
    """
    request = _ambient_field_request(
        audio_path, width, height, blur_radius, cover_path, phase, motion,
        style=style, bass_pulse=bass_pulse,
    )
    if request is None:
        return None
    tone = (float(brightness), float(contrast), float(saturation), float(hue_shift))
    field = _ambient_result(
        _cached_ambient_filtered_field, request[:7], tone, phase, motion, bass_pulse,
    )
    return (field, (*request[:7], *tone)) if not field.isNull() else None


@lru_cache(maxsize=4)
def _cached_ambient_filtered_field(
    palette: _Palette, small_width: int, small_height: int,
    blur_radius_tenths: int, phase_step: int,
    style: str = "flow", bass_step: int = 0,
    brightness: float = 0.0, contrast: float = 0.0,
    saturation: float = 0.0, hue_shift: float = 0.0,
) -> QImage:
    field = _cached_ambient_field(
        palette, small_width, small_height, blur_radius_tenths, phase_step,
        style, bass_step,
    )
    if field.isNull() or not (brightness or contrast or saturation or hue_shift):
        return field
    return apply_color_filters(
        field, brightness=brightness, contrast=contrast,
        saturation=max(0.0, 1.0 + saturation / 100.0), hue_shift=hue_shift,
    )


@lru_cache(maxsize=4)
def _cached_ambient_scaled(
    palette: _Palette, small_width: int, small_height: int,
    blur_radius_tenths: int, phase_step: int,
    style: str, bass_step: int, width: int, height: int,
    brightness: float = 0.0, contrast: float = 0.0,
    saturation: float = 0.0, hue_shift: float = 0.0,
) -> QImage:
    """Cache the full-size ambient frame.

    Export renders many samples per quantised phase step (progress bar and
    lyric timing points force near-per-frame sampling); without this the smooth
    upscale from the small colour field to the output resolution was ~40% of
    the whole canvas-capture cost.
    """
    field = _cached_ambient_field(
        palette, small_width, small_height, blur_radius_tenths, phase_step,
        style, bass_step,
    )
    if field.isNull():
        return QImage()
    if brightness or contrast or saturation or hue_shift:
        field = apply_color_filters(
            field, brightness=brightness, contrast=contrast,
            saturation=max(0.0, 1.0 + saturation / 100.0), hue_shift=hue_shift,
        )
    # The field is opaque, so QPixmap.fromImage() would convert it to RGB32.
    # Doing that here lets the pixmap share this image instead of copying it.
    return field.scaled(
        width, height, Qt.AspectRatioMode.IgnoreAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    ).convertToFormat(QImage.Format.Format_RGB32)


def _dominant_colors(cover: QPixmap) -> list[QColor]:
    """Extract a compact, saturated palette without retaining image detail."""
    sample = cover.toImage().scaled(
        48, 48, Qt.AspectRatioMode.IgnoreAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    ).convertToFormat(QImage.Format.Format_ARGB32)
    counts: Counter[tuple[int, int, int]] = Counter()
    for y in range(sample.height()):
        for x in range(sample.width()):
            color = sample.pixelColor(x, y)
            if color.alpha() < 40:
                continue
            # Quantization preserves the dominant palette while eliminating
            # individual photographic pixels and tiny high-contrast details.
            key = (color.red() // 32 * 32, color.green() // 32 * 32,
                   color.blue() // 32 * 32)
            counts[key] += 1
    if not counts:
        return [QColor("#202633"), QColor("#42536B"), QColor("#765B8E")]
    ordered = sorted(
        counts.items(),
        key=lambda item: item[1] * (1.25 if QColor(*item[0]).saturation() > 65 else 1.0),
        reverse=True,
    )
    colors = [QColor(*rgb) for rgb, _count in ordered[:4]]
    while len(colors) < 4:
        colors.append(QColor(colors[-1]))
    return colors


def _dominant_palette(cover: QPixmap) -> _Palette:
    """Return up to five ``(rgb, weight)`` pairs, weight = share of the artwork."""
    if cover.isNull():
        return ()
    sample = cover.toImage().scaled(
        48, 48, Qt.AspectRatioMode.IgnoreAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    ).convertToFormat(QImage.Format.Format_ARGB32)
    counts: Counter[tuple[int, int, int]] = Counter()
    for y in range(sample.height()):
        for x in range(sample.width()):
            color = sample.pixelColor(x, y)
            if color.alpha() < 40:
                continue
            counts[(color.red() // 32 * 32, color.green() // 32 * 32,
                    color.blue() // 32 * 32)] += 1
    if not counts:
        return (((32, 38, 51), 0.5), ((66, 83, 107), 0.3), ((118, 91, 142), 0.2))
    ordered = sorted(
        counts.items(),
        key=lambda item: item[1] * (1.25 if QColor(*item[0]).saturation() > 65 else 1.0),
        reverse=True,
    )[:5]
    total = sum(count for _rgb, count in ordered) or 1
    return tuple((rgb, count / total) for rgb, count in ordered)


@lru_cache(maxsize=128)
def _cached_cover(audio_path: str) -> QImage:
    """Read cover bytes from common Mutagen tag representations."""
    try:
        audio = MutagenFile(audio_path)
    except (MutagenError, OSError):
        return QImage()
    if audio is None:
        return QImage()
    for data in _cover_candidates(audio):
        image = QImage.fromData(data)
        if not image.isNull():
            return image
    return QImage()


@lru_cache(maxsize=128)
def _cached_image_cover(
    image_path: str, _modified_ns: int, _file_size: int,
) -> QImage:
    reader = QImageReader(image_path)
    size = reader.size()
    if size.isValid() and (size.width() > 4096 or size.height() > 4096):
        reader.setScaledSize(size.scaled(
            QSize(4096, 4096), Qt.AspectRatioMode.KeepAspectRatio,
        ))
    image = reader.read()
    return image if not image.isNull() else QImage()


@lru_cache(maxsize=64)
def _cached_ambient_palette(source_path: str, direct_image: bool,
                            modified_ns: int, file_size: int) -> _Palette:
    """Cache the dominant palette (with weights) once per physical artwork."""
    cover_image = (
        _cached_image_cover(source_path, modified_ns, file_size) if direct_image
        else _cached_cover(source_path)
    )
    if cover_image.isNull():
        return ()
    return _dominant_palette(QPixmap.fromImage(cover_image))


@lru_cache(maxsize=192)
def _cached_ambient_field(palette: _Palette, small_width: int, small_height: int,
                          blur_radius_tenths: int, phase_step: int,
                          style: str = "flow", bass_step: int = 0) -> QImage:
    """Cache the small drifting colour field per quantised phase step."""
    return _render_ambient_field(
        palette, small_width, small_height, blur_radius_tenths / 10.0,
        phase_step / AMBIENT_FLOW_HZ,
        style=style, bass_pulse=bass_step / 32.0,
    )


@lru_cache(maxsize=256)
def _cached_personal_color(
    source_path: str, direct_image: bool,
    modified_ns: int, file_size: int,
) -> int | None:
    """Cache dominant-color extraction once per physical artwork revision."""
    image = (
        _cached_image_cover(source_path, modified_ns, file_size)
        if direct_image else _cached_cover(source_path)
    )
    if image.isNull():
        return None
    palette = _dominant_colors(QPixmap.fromImage(image))
    # Album covers often devote most pixels to black, white, or a muted
    # photographic background. Prefer a visible accent from the dominant
    # palette while still choosing the brightest neutral for monochrome art.
    selected = max(
        palette,
        key=lambda color: (
            color.saturation() * 0.68 + color.value() * 0.32
            - (90.0 if color.value() < 36 else 0.0)
        ),
    )
    return selected.rgba()


def _cover_candidates(audio: object) -> list[bytes]:
    """Collect artwork byte payloads from ID3, FLAC, MP4, and generic tags."""
    candidates: list[bytes] = []
    pictures = getattr(audio, "pictures", None)
    if pictures:
        candidates.extend(
            bytes(picture.data) for picture in pictures if getattr(picture, "data", None)
        )
    tags = getattr(audio, "tags", None)
    if not tags:
        return candidates
    getall = getattr(tags, "getall", None)
    if callable(getall):
        candidates.extend(
            bytes(frame.data) for frame in getall("APIC") if getattr(frame, "data", None)
        )
    values = getattr(tags, "values", None)
    if callable(values):
        for value in values():
            if getattr(value, "data", None):
                candidates.append(bytes(value.data))
            elif isinstance(value, (bytes, bytearray)):
                candidates.append(bytes(value))
            elif isinstance(value, (list, tuple)):
                candidates.extend(bytes(entry) for entry in value if isinstance(entry, (bytes, bytearray)))
    get = getattr(tags, "get", None)
    if callable(get):
        encoded_picture = get("metadata_block_picture")
        if encoded_picture:
            try:
                payload = encoded_picture[0] if isinstance(encoded_picture, list) else encoded_picture
                decoded = b64decode(str(payload))
                # FLAC picture blocks contain a header before image bytes.  They
                # are uncommon here, so QImage is allowed to reject the block.
                candidates.append(decoded)
            except (ValueError, TypeError):
                pass
    return candidates
