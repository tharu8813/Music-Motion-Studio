"""Full-screen post-processing preview effects matching side_flash.rs."""

from __future__ import annotations

from math import exp, floor, sin, tau

import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage, QPainter

from app.models.source import Source
from app.preview.side_flash import _blur, _pixels, apply_flash


def _smoothstep(edge0: float, edge1: float, x: np.ndarray) -> np.ndarray:
    span = max(edge1 - edge0, 1e-6)
    t = np.clip((x - edge0) / span, 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def _hash2d(px: np.ndarray, py: np.ndarray) -> np.ndarray:
    qx = (px * np.float32(0.1031)) % np.float32(1.0)
    qy = (py * np.float32(0.1031)) % np.float32(1.0)
    qz = qx
    dot = qx * (qy + np.float32(33.33)) + qy * (qz + np.float32(33.33)) + qz * (qx + np.float32(33.33))
    qx = qx + dot
    qy = qy + dot
    qz = qz + dot
    return ((qx + qy) * qz) % np.float32(1.0)


def _sample_bilinear(rgb: np.ndarray, ux: np.ndarray, uy: np.ndarray) -> np.ndarray:
    h, w = rgb.shape[:2]
    fx = np.clip(ux, 0.0, 1.0) * (w - 1)
    fy = np.clip(uy, 0.0, 1.0) * (h - 1)
    x0 = np.floor(fx).astype(np.int32)
    y0 = np.floor(fy).astype(np.int32)
    x1 = np.minimum(x0 + 1, w - 1)
    y1 = np.minimum(y0 + 1, h - 1)
    wx = (fx - x0)[..., None]
    wy = (fy - y0)[..., None]
    top = rgb[y0, x0] * (1.0 - wx) + rgb[y0, x1] * wx
    bot = rgb[y1, x0] * (1.0 - wx) + rgb[y1, x1] * wx
    return top * (1.0 - wy) + bot * wy


def _sample_channel_x(channel: np.ndarray, ux: np.ndarray) -> np.ndarray:
    h, w = channel.shape
    fx = np.clip(ux, 0.0, 1.0) * (w - 1)
    x0 = np.floor(fx).astype(np.int32)
    x1 = np.minimum(x0 + 1, w - 1)
    wx = fx - x0
    rows = np.arange(h, dtype=np.int32)[:, None]
    return channel[rows, x0] * (1.0 - wx) + channel[rows, x1] * wx


def _apply_vignette(image: QImage, source: Source, seconds: float) -> QImage:
    amt = source.screen_effect_intensity / 100.0
    if amt <= 0.0:
        return image
    frame = image.convertToFormat(QImage.Format.Format_RGBX8888)
    pixels = _pixels(frame)
    h, w = pixels.shape[:2]
    speed = source.screen_effect_speed
    pulse = 1.0 + 0.12 * sin(seconds * (0.5 + speed * 0.04) * tau) if speed > 0 else 1.0
    inner = 0.20 + (source.screen_effect_size / 100.0) * 0.55
    feather = 0.12 + (source.screen_effect_softness / 100.0) * 0.65
    ux = ((np.arange(w, dtype=np.float32) + 0.5) / w - 0.5) * 2.0
    uy = ((np.arange(h, dtype=np.float32) + 0.5) / h - 0.5) * 2.0
    dist = np.sqrt(ux[None, :] ** 2 + uy[:, None] ** 2)
    edge = _smoothstep(inner, inner + feather, dist)
    factor = np.clip(1.0 - edge * np.float32(amt * 0.92 * pulse), 0.0, 1.0)
    rgb = pixels[:, :, :3].astype(np.float32) * factor[:, :, None]
    pixels[:, :, :3] = np.clip(rgb, 0.0, 255.0).round().astype(np.uint8)
    return frame


def _apply_chromatic_aberration(image: QImage, source: Source, seconds: float) -> QImage:
    amt = source.screen_effect_intensity / 100.0
    if amt <= 0.0:
        return image
    frame = image.convertToFormat(QImage.Format.Format_RGBX8888)
    pixels = _pixels(frame)
    h, w = pixels.shape[:2]
    speed = source.screen_effect_speed
    drift = 1.0 + 0.35 * sin(seconds * (0.6 + speed * 0.05) * tau) if speed > 0 else 1.0
    edge_bias = np.float32(source.screen_effect_size / 100.0)
    max_shift = np.float32(amt * 0.018 * drift)
    ux = (np.arange(w, dtype=np.float32) + 0.5) / w
    uy = (np.arange(h, dtype=np.float32) + 0.5) / h
    gx, gy = np.meshgrid(ux, uy)
    ox = ((np.float32(0.5) * (np.float32(1.0) - edge_bias)) + (gx - np.float32(0.5)) * edge_bias) * max_shift
    oy = (gy - np.float32(0.5)) * edge_bias * max_shift
    rgb = pixels[:, :, :3].astype(np.float32)
    r_chan = _sample_bilinear(rgb[:, :, 0:1], gx + ox, gy + oy)[:, :, 0]
    b_chan = _sample_bilinear(rgb[:, :, 2:3], gx - ox, gy - oy)[:, :, 0]
    pixels[:, :, 0] = np.clip(r_chan, 0.0, 255.0).round().astype(np.uint8)
    pixels[:, :, 2] = np.clip(b_chan, 0.0, 255.0).round().astype(np.uint8)
    return frame


def _apply_film_grain(image: QImage, source: Source, seconds: float) -> QImage:
    amt = source.screen_effect_intensity / 100.0
    fade = source.screen_effect_softness / 100.0
    if amt <= 0.0 and fade <= 0.0:
        return image
    frame = image.convertToFormat(QImage.Format.Format_RGBX8888)
    pixels = _pixels(frame)
    h, w = pixels.shape[:2]
    rgb = pixels[:, :, :3].astype(np.float32) / np.float32(255.0)
    if fade > 0.0:
        lift = np.array([0.055, 0.048, 0.042], dtype=np.float32) * np.float32(fade)
        rgb = rgb * np.float32(1.0 - fade * 0.14) + lift
    if amt > 0.0:
        cell = np.float32(1.0 + (source.screen_effect_size / 100.0) * 3.0)
        tick = np.float32(floor(seconds * (6.0 + source.screen_effect_speed * 0.24)) % 1000.0)
        px = np.floor(np.arange(w, dtype=np.float32) / cell)[None, :] + tick * np.float32(17.31)
        py = np.floor(np.arange(h, dtype=np.float32) / cell)[:, None] + tick * np.float32(17.31)
        noise = (_hash2d(px, py) - np.float32(0.5)) * np.float32(amt * 0.26)
        rgb = rgb + noise[:, :, None]
    pixels[:, :, :3] = np.clip(rgb * np.float32(255.0), 0.0, 255.0).round().astype(np.uint8)
    return frame


def _apply_crt_scanlines(image: QImage, source: Source, seconds: float) -> QImage:
    amt = source.screen_effect_intensity / 100.0
    curve = source.screen_effect_softness / 100.0
    if amt <= 0.0 and curve <= 0.0:
        return image
    frame = image.convertToFormat(QImage.Format.Format_RGBX8888)
    pixels = _pixels(frame)
    h, w = pixels.shape[:2]
    spacing = 2.0 + (source.screen_effect_size / 100.0) * 6.0
    speed = source.screen_effect_speed
    roll = seconds * (speed * 0.35)
    flicker = 1.0 - 0.05 * (speed / 100.0) * (0.5 + 0.5 * sin(seconds * 47.0))
    py = np.arange(h, dtype=np.float32) + np.float32(0.5)
    wave = np.float32(0.5) + np.float32(0.5) * np.sin((py / np.float32(spacing) + np.float32(roll)) * np.float32(tau))
    scan_mul = np.float32(1.0) - np.float32(amt * 0.55) * (np.float32(1.0) - wave)
    if curve > 0.0:
        ux = ((np.arange(w, dtype=np.float32) + 0.5) / w - 0.5) * 2.0
        uy = ((np.arange(h, dtype=np.float32) + 0.5) / h - 0.5) * 2.0
        r2 = ux[None, :] ** 2 + uy[:, None] ** 2
        vig = np.clip(np.float32(1.0) - np.float32(curve * 0.48 * 0.5) * r2, 0.0, 1.0)
        factor = scan_mul[:, None] * vig * np.float32(flicker)
    else:
        factor = (scan_mul * np.float32(flicker))[:, None]
    rgb = pixels[:, :, :3].astype(np.float32) * factor[:, :, None]
    pixels[:, :, :3] = np.clip(rgb, 0.0, 255.0).round().astype(np.uint8)
    return frame


def _apply_dreamy_bloom(image: QImage, source: Source, seconds: float) -> QImage:
    amt = source.screen_effect_intensity / 100.0
    if amt <= 0.0:
        return image
    frame = image.convertToFormat(QImage.Format.Format_RGBX8888)
    speed = source.screen_effect_speed
    pulse = 1.0 + 0.14 * sin(seconds * (0.4 + speed * 0.03) * tau) if speed > 0 else 1.0
    threshold = 0.15 + (1.0 - source.screen_effect_softness / 100.0) * 0.55
    spread = 0.4 + (source.screen_effect_size / 100.0) * 1.6
    small = image.scaled(
        240, 135, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation,
    ).convertToFormat(QImage.Format.Format_RGBX8888)
    rgb = _pixels(small)[:, :, :3].astype(np.float32) / np.float32(255.0)
    luma = rgb @ np.array([0.299, 0.587, 0.114], dtype=np.float32)
    mask = np.clip((luma - np.float32(threshold)) / np.float32(max(1.0 - threshold, 0.05)), 0.0, 1.0)
    halo = _blur(rgb * mask[:, :, None], 6.0 * spread)
    tint = np.array([1.04, 1.00, 1.06], dtype=np.float32)
    gain = np.float32(amt * 1.15 * pulse * 255.0)
    _pixels(small)[:, :, :3] = np.clip(halo * gain * tint, 0.0, 255.0).round().astype(np.uint8)
    with QPainter(frame) as painter:
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Screen)
        painter.drawImage(frame.rect(), small)
    return frame


def _apply_vhs_retro(image: QImage, source: Source, seconds: float) -> QImage:
    amt = source.screen_effect_intensity / 100.0
    tracking = source.screen_effect_size / 100.0
    bleed = source.screen_effect_softness / 100.0
    if amt <= 0.0 and tracking <= 0.0 and bleed <= 0.0:
        return image
    frame = image.convertToFormat(QImage.Format.Format_RGBX8888)
    pixels = _pixels(frame)
    h, w = pixels.shape[:2]
    t = seconds * (0.4 + source.screen_effect_speed * 0.03)
    ux = (np.arange(w, dtype=np.float32) + 0.5) / w
    uy = (np.arange(h, dtype=np.float32) + 0.5) / h
    wobble = np.sin(uy * np.float32(28.0) + np.float32(t * 5.0)) * np.float32(0.0025 * amt)
    band_y = (t * 0.18) % 1.0
    band = np.exp(-(((uy - np.float32(band_y)) / np.float32(0.045)) ** 2))
    row_noise = _hash2d(np.floor(uy * np.float32(240.0)), np.full_like(uy, floor(t * 24.0))) - np.float32(0.5)
    jitter = row_noise * np.float32(0.018 * tracking) * band
    base_ux = ux[None, :] + (wobble + jitter)[:, None]
    chroma_dx = np.float32((0.0015 + 0.009 * bleed) * (0.4 + 0.6 * amt))
    rgb = pixels[:, :, :3].astype(np.float32)
    out = np.empty_like(rgb)
    out[:, :, 0] = _sample_channel_x(rgb[:, :, 0], base_ux + chroma_dx)
    out[:, :, 1] = _sample_channel_x(rgb[:, :, 1], base_ux)
    out[:, :, 2] = _sample_channel_x(rgb[:, :, 2], base_ux - chroma_dx)
    tick = np.float32(floor(t * 24.0))
    px = np.arange(w, dtype=np.float32)[None, :] + tick
    py = np.arange(h, dtype=np.float32)[:, None] + tick
    snow = (_hash2d(px, py) - np.float32(0.5)) * (np.float32(0.08 * amt) + np.float32(0.22 * tracking) * band[:, None])
    out = out + snow[:, :, None] * np.float32(255.0)
    pixels[:, :, :3] = np.clip(out, 0.0, 255.0).round().astype(np.uint8)
    return frame


_HANDLERS = {
    "side_flash": apply_flash,
    "vignette": _apply_vignette,
    "chromatic_aberration": _apply_chromatic_aberration,
    "film_grain": _apply_film_grain,
    "crt_scanlines": _apply_crt_scanlines,
    "dreamy_bloom": _apply_dreamy_bloom,
    "vhs_retro": _apply_vhs_retro,
}


def apply_screen_effect(image: QImage, source: Source, seconds: float) -> QImage:
    """Apply a single screen effect to a detached frame."""
    if image.isNull() or not source.visible:
        return image
    handler = _HANDLERS.get(source.screen_effect_type, apply_flash)
    return handler(image, source, seconds)


def apply_screen_effects(image: QImage, effects: tuple[Source, ...] | list[Source], seconds: float) -> QImage:
    """Apply stacked screen effects sequentially in bottom-to-top order."""
    current = image
    for effect in effects:
        current = apply_screen_effect(current, effect, seconds)
    return current
