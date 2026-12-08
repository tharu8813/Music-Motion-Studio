"""Qt paint-command recorder: GPU-resident atlas patches match Qt's raster."""
import unittest

import numpy as np
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPen
from PySide6.QtWidgets import QApplication, QGraphicsItem

from app.preview.native_canvas_layer_packets import (
    NativeCanvasBgraLayer, NativeCanvasFrame, NativeCanvasTextLayer,
)
from app.renderer.native_gpu_optimizations import NativeGpuOptimizations
from app.renderer.native_paint_recorder import NativePaintRecorder, _BandAtlas

W, H = 160, 96


class _Painted(QGraphicsItem):
    def __init__(self, paint):
        super().__init__()
        self._paint = paint

    def boundingRect(self):
        return QRectF(0, 0, W, H)

    def paint(self, painter, option, widget=None):
        self._paint(painter)


def _pixels(image: QImage) -> np.ndarray:
    image = image.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    data = np.frombuffer(image.constBits(), np.uint8)
    return data.reshape(image.height(), image.bytesPerLine())[:, :image.width() * 4] \
        .reshape(image.height(), image.width(), 4).astype(np.float64)


class _GpuAtlases:
    """What the Rust worker does with schema 8 text layers, on the CPU."""

    def __init__(self):
        self.atlases: dict[str, tuple[int, np.ndarray]] = {}

    def apply(self, layer: NativeCanvasTextLayer) -> np.ndarray:
        atlas_id, width, height, base, generation, copies = layer.atlas
        if base is None:
            atlas = np.zeros((height, width, 4), np.uint8)
        else:
            current, old = self.atlases[atlas_id]
            assert current == base, f"{atlas_id} at {current}, patch expects {base}"
            atlas = np.zeros((height, width, 4), np.uint8)
            h, w = min(height, old.shape[0]), min(width, old.shape[1])
            atlas[:h, :w] = old[:h, :w]
        strip = np.frombuffer(bytes(layer.pixels), np.uint8).reshape(layer.height, layer.width, 4)
        for sx, sy, w, h, dx, dy in copies:
            atlas[dy:dy + h, dx:dx + w] = strip[sy:sy + h, sx:sx + w]
        self.atlases[atlas_id] = (generation, atlas)
        return atlas

    def draw(self, layer: NativeCanvasTextLayer) -> np.ndarray:
        """Premultiplied 'over' of every quad, as the glyph shader blends."""
        atlas = self.apply(layer).astype(np.float64)
        out = np.zeros((H, W, 4))
        for (sl, st, sr, sb), target, (cl, ct, cr, cb), opacity in layer.quads:
            tl, tt = int(target[0]), int(target[1])
            assert target == (tl, tt, tl + sr - sl, tt + sb - st), "recorder tiles are pixel aligned"
            tile = np.zeros((H, W, 4))
            x0, y0 = max(tl, cl, 0), max(tt, ct, 0)
            x1, y1 = min(tl + sr - sl, cr, W), min(tt + sb - st, cb, H)
            if x0 >= x1 or y0 >= y1:
                continue
            tile[y0:y1, x0:x1] = atlas[st + y0 - tt:st + y1 - tt, sl + x0 - tl:sl + x1 - tl] * opacity
            out = tile + out * (1 - tile[..., 3:4] / 255)
        return out


class NativePaintRecorderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def reference(self, items) -> np.ndarray:
        image = QImage(W, H, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(0)
        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        for item in items:
            painter.save()
            painter.setWorldTransform(item.sceneTransform())
            painter.setOpacity(item.opacity())
            item.paint(painter, None)
            painter.restore()
        painter.end()
        return _pixels(image)

    def test_patched_resident_atlas_matches_qt_across_changing_frames(self):
        state = {"frame": 0}

        def title(painter):
            painter.setPen(QColor("#F0E0D0"))
            font = QFont()
            font.setPixelSize(18)
            painter.setFont(font)
            painter.drawText(QPointF(8, 24), "Recorder")

        def karaoke(painter):
            frame = state["frame"]
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(255, 120, 40, 200))
            for dot in range(3):
                painter.drawEllipse(QRectF(10 + dot * 14 + frame % 3, 40, 9, 9))
            # A progress bar that grows by one pixel each frame.
            painter.setBrush(QColor(80, 200, 255))
            painter.drawRoundedRect(QRectF(6, 80, 20 + frame, 6), 3, 3)
            pen = QPen(QColor(255, 255, 255, 180), 2)
            painter.setPen(pen)
            painter.drawLine(QPointF(100, 30 + frame % 5), QPointF(150, 60))

        items = [_Painted(title), _Painted(karaoke)]
        recorder = NativePaintRecorder([(), tuple(items)], enabled=True)
        gpu = _GpuAtlases()
        generations = []
        for frame in range(24):
            state["frame"] = frame
            layer = recorder.capture("layer:0", QRectF(0, 0, W, H), W, H)
            self.assertIsInstance(layer, NativeCanvasTextLayer)
            NativeCanvasFrame(W, H, (NativeCanvasBgraLayer("base", W, H, bytes(W * H * 4)), layer), schema=8)
            generations.append(layer.atlas[3:5])
            difference = np.abs(gpu.draw(layer) - self.reference(items))
            self.assertLessEqual(difference.max(), 3, f"frame {frame}")
        self.assertEqual(recorder.fallbacks, 0)
        # One reset, then each frame continues the previous generation.
        self.assertIsNone(generations[0][0])
        for (_, previous), (base, _) in zip(generations, generations[1:]):
            self.assertEqual(base, previous)
        atlas = recorder.atlases["layer:0"]
        self.assertEqual(atlas.rebuilds, 1)
        self.assertGreater(atlas.slot_reuses, 0)
        # The static title is uploaded once; later strips hold only changes.
        self.assertLess(atlas.patch_bytes, 24 * atlas.width * atlas.height * 4 // 8)

    def test_unchanged_frames_send_a_single_transparent_pixel(self):
        def static(painter):
            painter.fillRect(QRectF(4, 4, 30, 12), QColor(20, 40, 60, 128))

        recorder = NativePaintRecorder([(), (_Painted(static),)], enabled=True)
        first = recorder.capture("layer:0", QRectF(0, 0, W, H), W, H)
        second = recorder.capture("layer:0", QRectF(0, 0, W, H), W, H)
        self.assertIsNone(first.atlas[3])
        self.assertEqual((second.width, second.height, bytes(second.pixels)), (1, 1, bytes(4)))
        self.assertEqual(second.atlas[3], second.atlas[4])
        self.assertEqual(second.atlas[5], ())
        self.assertEqual(second.quads, first.quads)

    def test_recorder_is_on_only_in_the_automatic_profile(self):
        self.assertTrue(NativeGpuOptimizations.for_profile("automatic").gpu_paint_recorder)
        for profile in ("standard", "accelerated", "cpu_parallel"):
            self.assertFalse(NativeGpuOptimizations.for_profile(profile).gpu_paint_recorder)

    def test_atlas_ids_are_per_band_and_worker_process(self):
        atlas = _BandAtlas("layer:2@4242")
        tile = QImage(5, 3, QImage.Format.Format_ARGB32_Premultiplied)
        tile.fill(0xFF102030)
        self.assertTrue(atlas.update({1: tile}))
        width, height, pixels, patch = atlas.patch()
        self.assertEqual(patch[0], "layer:2@4242")
        self.assertEqual((width, height, len(pixels)), (5, 3, 60))
        self.assertEqual(patch[5], ((0, 0, 5, 3, 0, 0),))

    def test_invalid_atlas_patches_are_rejected_before_transport(self):
        def layer(**atlas):
            values = dict(id="layer:0@1", width=8, height=8, base=0, generation=1,
                          copies=((0, 0, 2, 2, 0, 0),))
            values.update(atlas)
            return NativeCanvasTextLayer(
                "layer:0", 2, 2, bytes(16), quads=(((0, 0, 2, 2), (0.0, 0.0, 2.0, 2.0), (0, 0, W, H), 1.0),),
                atlas=tuple(values.values()),
            )

        valid = layer()
        base = NativeCanvasBgraLayer("base", W, H, bytes(W * H * 4))
        NativeCanvasFrame(W, H, (base, valid), schema=8)
        with self.assertRaises(ValueError):
            NativeCanvasFrame(W, H, (base, valid), schema=4)
        for invalid in (dict(id=""), dict(id="has space"), dict(width=0), dict(base=-1),
                        dict(copies=((0, 0, 3, 2, 0, 0),)), dict(copies=((0, 0, 2, 2, 7, 0),))):
            with self.subTest(invalid), self.assertRaises(ValueError):
                layer(**invalid)
        self.assertEqual(valid.atlas_manifest()["copies"], [[0, 0, 2, 2, 0, 0]])


if __name__ == "__main__":
    unittest.main()
