"""Faster export paths must reproduce their direct reference byte for byte."""
import random
import sys
import unittest
from unittest.mock import patch

import numpy as np
from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QApplication

from app.canvas.renderers import lyrics_renderer
from app.preview import album_art
from app.renderer.native_text_layers import _TextQuads
from app.video.frame_filter import _box_blur

_PREMULTIPLIED = QImage.Format.Format_ARGB32_Premultiplied
_PALETTE = (((32, 64, 96), 0.4), ((192, 64, 32), 0.3), ((64, 160, 224), 0.2), ((224, 224, 96), 0.1))


def _pixels(image):
    return bytes(image.constBits())


def _reference_box_blur(values, radius, axis):
    moved = np.ascontiguousarray(np.moveaxis(values, axis, 0))
    padded = np.pad(moved, [(radius, radius), (0, 0), (0, 0)], mode="edge")
    total = np.zeros((padded.shape[0] + 1, *padded.shape[1:]), dtype=np.float32)
    np.cumsum(padded, axis=0, dtype=np.float32, out=total[1:])
    kernel = radius * 2 + 1
    blurred = total[kernel:kernel + moved.shape[0]] - total[:moved.shape[0]]
    blurred /= kernel
    return np.moveaxis(blurred, 0, axis)


def _reference_flow(palette, width, height, phase, blur_radius):
    """The unblurred "flow" field written as whole-image expressions."""
    u, v = album_art._ambient_grid(width, height)
    base, (c1, c2, c3) = album_art._palette_rgb_float(palette)
    t = float(phase) * album_art._AMBIENT_FLOW_SPEED
    wx = u + 0.58 * np.sin(v * 2.1 + t * 0.38) + 0.28 * np.cos(u * 2.6 - t * 0.28)
    wy = v + 0.58 * np.cos(u * 1.9 - t * 0.34) + 0.28 * np.sin(v * 2.4 + t * 0.26)
    power = 3.4 - 2.5 * min(1.0, blur_radius / 80.0)
    w1 = (0.5 + 0.5 * np.sin(wx * 2.1 + wy * 1.4 + t * 0.22)) ** power
    w2 = (0.5 + 0.5 * np.cos(wx * 1.6 - wy * 2.2 - t * 0.19 + 1.4)) ** power
    w3 = (0.5 + 0.5 * np.sin((wx - wy) * 1.9 + t * 0.25 + 2.8)) ** power
    rgb = (base * 0.32 + c1 * w1[:, :, None] + c2 * w2[:, :, None] + c3 * w3[:, :, None]
           ) / (0.32 + w1 + w2 + w3)[:, :, None]
    vignette = 1.0 - 0.16 * np.clip((u * 0.55) ** 2 + (v * 0.70) ** 2, 0.0, 1.2)
    rgb = np.clip(rgb * vignette[:, :, None] * 0.86, 0.0, 1.0)
    return (rgb * 255.0 + 0.5).astype(np.uint8)


class ExportIdenticalOptimizationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_box_blur_matches_padded_cumulative_sum(self):
        values = np.random.default_rng(3)
        for height, width, radius in ((40, 70, 6), (70, 40, 17), (5, 9, 12), (1, 1, 2)):
            image = values.integers(0, 256, (height, width, 3)).astype(np.float32)
            for axis in (0, 1):
                with self.subTest(size=(height, width), radius=radius, axis=axis):
                    np.testing.assert_array_equal(
                        _box_blur(image, radius, axis), _reference_box_blur(image, radius, axis))

    def test_flow_field_matches_whole_image_formula(self):
        for width, height, phase in ((90, 50, 0.0), (51, 90, 7.25), (360, 202, 431.5)):
            with self.subTest(size=(width, height), phase=phase), patch.object(
                    album_art, "apply_color_filters", side_effect=lambda image, **_kwargs: image):
                field = album_art._render_ambient_field(_PALETTE, width, height, 24.0, phase)
                actual = np.frombuffer(field.constBits(), np.uint8).reshape(height, width, 4)
                np.testing.assert_array_equal(
                    actual[..., :3], _reference_flow(_PALETTE, width, height, phase, 24.0))

    def test_trim_matches_alpha_plane_scan(self):
        source = random.Random(4)
        for _ in range(30):
            image = QImage(61, 47, _PREMULTIPLIED)
            image.fill(0)
            for _ in range(source.randint(1, 3)):
                alpha = source.randint(1, 255)
                image.setPixelColor(source.randrange(61), source.randrange(47), QColor(0, 0, 0, alpha))
            alpha = np.frombuffer(image.constBits(), np.uint8).reshape(47, 61, 4)[..., 3]
            rows, columns = np.flatnonzero(alpha.any(axis=1)), np.flatnonzero(alpha.any(axis=0))
            left, top = max(0, columns[0] - 1), max(0, rows[0] - 1)
            tile, _sx, _sy, x, y = _TextQuads._trim(image, 1.0, 1.0, 0, 0)
            self.assertEqual((x, y, x + tile.width(), y + tile.height()), (
                left, top, min(61, columns[-1] + 2), min(47, rows[-1] + 2)))

    def test_ambient_lookahead_only_changes_when_a_field_is_computed(self):
        self.addCleanup(sys.setswitchinterval, sys.getswitchinterval())

        def run(ahead):
            album_art._cached_ambient_field.cache_clear()
            album_art._cached_ambient_scaled.cache_clear()
            frames = []
            with patch.object(album_art, "_ambient_lookahead", album_art._AmbientLookahead()):
                album_art.enable_ambient_lookahead(ahead)
                for frame in range(2, 60, 4):
                    phase = frame / 60
                    request = (_PALETTE, 90, 50, 240, album_art._ambient_phase_step(phase, 1.0),
                               "flow", 0, 160, 90)
                    frames.append(_pixels(album_art._ambient_result(
                        album_art._cached_ambient_scaled, request, (0.0, 0.0, 0.0, 0.0), phase, 1.0, 0.0)))
                pending = album_art._ambient_lookahead._pending
            return frames, pending

        direct, none_pending = run(0.0)
        prepared, pending = run(4 / 60)
        self.assertEqual(prepared, direct)
        self.assertGreater(len(set(direct)), 5)
        self.assertIsNone(none_pending)
        self.assertIsNotNone(pending)

    def test_karaoke_glyph_tile_matches_direct_painting(self):
        class Item:
            def __init__(self):
                self._karaoke_tile_cache = {}

        font = QFont("Malgun Gothic")
        font.setPixelSize(42)
        font.setWeight(QFont.Weight(800))
        path = QPainterPath()
        path.addText(6.3, 60.0, font, "노래방 가사 Karaoke")
        pen = QPen(QColor("#06359D"), 7.56)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        noise = np.random.default_rng(9).integers(0, 256, (120, 700, 4), np.uint8)
        noise[..., 3] = 255
        passes = (("stroke", lambda target: target.strokePath(path, pen)),
                  ("fill", lambda target: target.fillPath(path, QColor("#0064EC"))))
        for pixel_format in (_PREMULTIPLIED, QImage.Format.Format_RGB32):
            item = Item()
            for clip in (None, 90.4, 201.7, 333.3):
                results = []
                for tiled in (False, True):
                    image = QImage(noise.tobytes(), 700, 120, 2800, pixel_format).copy()
                    painter = QPainter(image)
                    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                    painter.translate(11.37, 4.81)
                    painter.scale(1.13, 1.13)
                    if clip is not None:
                        painter.setClipRect(QRectF(0, 0, clip, 90), Qt.ClipOperation.IntersectClip)
                    for name, paint in passes:
                        if tiled:
                            lyrics_renderer._paint_solid_glyphs(item, painter, name, 47.0, paint)
                        else:
                            paint(painter)
                    painter.end()
                    results.append(_pixels(image))
                with self.subTest(format=pixel_format, clip=clip):
                    self.assertEqual(results[0], results[1])
            self.assertTrue(all(item._karaoke_tile_cache.values()))

    def test_karaoke_tiles_stay_direct_when_not_provably_identical(self):
        class Item:
            _karaoke_tile_cache = {}

        image = QImage(80, 40, _PREMULTIPLIED)
        painter = QPainter(image)
        calls = []
        try:
            for opacity, glyph in ((0.5, 40.0), (1.0, 5.0)):
                painter.setOpacity(opacity)
                for _ in range(3):
                    lyrics_renderer._paint_solid_glyphs(Item, painter, "key", glyph, calls.append)
        finally:
            painter.end()
        self.assertEqual(len(calls), 6)
        self.assertFalse(Item._karaoke_tile_cache)


if __name__ == "__main__":
    unittest.main()
