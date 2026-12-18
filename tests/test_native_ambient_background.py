"""GPU ambient backdrop: the small colour field plus an affine transform must
reproduce the Qt-painted full-frame background (upscale and bass zoom)."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import numpy as np
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication

from app.canvas.live_canvas import CanvasScene
from app.canvas.source_item import SourceItem
from app.models.playlist import PlaylistTrack
from app.models.source import Source, SourceType
from app.preview.native_canvas_layer_packets import capture_native_canvas_track_frame
from app.renderer.native_dynamic_layers import DynamicStack
from app.renderer.native_gpu_optimizations import NativeGpuOptimizations
from app.renderer.native_layer_cache import NativeRasterCache, split_gpu_background_bands


def _gpu_sample(layer, width, height):
    """Emulate the D3D11 affine shader: pixel-centred inverse map, bilinear,
    zero outside the texture (all ambient texels are opaque)."""
    m11, m12, m21, m22, dx, dy = layer.inverse_transform
    texture = np.frombuffer(layer.pixels, np.uint8).reshape(layer.height, layer.width, 4).astype(np.float64)
    ys, xs = np.mgrid[0:height, 0:width] + 0.5
    px = m11 * xs + m21 * ys + dx - 0.5
    py = m12 * xs + m22 * ys + dy - 0.5
    x0, y0 = np.floor(px).astype(int), np.floor(py).astype(int)
    fx, fy = (px - x0)[..., None], (py - y0)[..., None]

    def fetch(x, y):
        inside = (x >= 0) & (y >= 0) & (x < layer.width) & (y < layer.height)
        values = texture[np.clip(y, 0, layer.height - 1), np.clip(x, 0, layer.width - 1)]
        return values * inside[..., None]

    top = fetch(x0, y0) * (1 - fx) + fetch(x0 + 1, y0) * fx
    bottom = fetch(x0, y0 + 1) * (1 - fx) + fetch(x0 + 1, y0 + 1) * fx
    return top * (1 - fy) + bottom * fy


class GpuAmbientBackgroundTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        cover = QImage(48, 48, QImage.Format.Format_RGB32)
        painter = QPainter(cover)
        for index, color in enumerate(("#d0402a", "#2a6fd0", "#e8c440", "#3aa860")):
            painter.fillRect((index % 2) * 24, (index // 2) * 24, 24, 24, QColor(color))
        painter.end()
        path = Path(directory.name) / "cover.png"
        self.assertTrue(cover.save(str(path)))
        self.track = PlaylistTrack("", "Song", cover_path=str(path), duration_seconds=10)
        self.scene = CanvasScene()
        self.scene.set_artboard_size(640, 360)
        self.scene.show_grid = False
        self.addCleanup(self.scene.clear)

    def background(self, **overrides):
        options = dict(width=640, height=360, background_mode="album_art", background_ambient=True,
                       background_ambient_motion=1.5, background_bass_reactive=True,
                       background_bass_strength=0.2, background_track_transition=True)
        options.update(overrides)
        source = Source(SourceType.BACKGROUND, "Background", **options)
        self.scene.addItem(SourceItem(source))
        return source

    def split(self):
        stack = DynamicStack(bands=((None, None),), order=(("canvas", 0),), source_ids=())
        return split_gpu_background_bands(self.scene, stack)

    def cache(self, stack):
        cache = NativeRasterCache(
            self.scene, stack.bands, 10,
            optimizations=NativeGpuOptimizations(gpu_ambient_background=True),
        )
        self.addCleanup(cache.clear)
        return cache

    def state(self, seconds, bass, track_number=1):
        sample = SimpleNamespace(track=self.track, track_number=track_number, junction=None,
                                 elapsed_seconds=seconds, timeline_seconds=seconds)
        return sample, bass, {}, {}

    def test_field_and_affine_reproduce_qt_upscale_and_bass_zoom(self):
        self.background()
        stack, owners, split = self.split()
        self.assertTrue(split)
        self.assertEqual(owners, (0, 0))
        self.assertEqual(len(stack.bands), 2)
        cache = self.cache(stack)
        self.assertEqual(set(cache.background_items), {"layer:0"})
        # 640x360 output from a 360x202 colour field: a real upscale.
        width, height = 640, 360
        for seconds, bass in ((1.0, 0.0), (2.4, 0.6), (3.7, 1.0)):
            with self.subTest(seconds=seconds, bass=bass):
                layer = cache.ambient_background_layer(
                    self.scene, "layer:0", self.state(seconds, bass), width, height,
                )
                self.assertIsNotNone(layer)
                self.assertEqual(layer.clip, (0, 0, width, height))
                self.assertEqual((layer.width, layer.height), (362, 204))
                qt = capture_native_canvas_track_frame(
                    self.scene, self.track, ((None, None),), elapsed_seconds=seconds,
                    timeline_seconds=seconds, output_scale=1.0, playlist_duration_seconds=10,
                    bass_level=bass,
                ).layers[0]
                expected = np.frombuffer(qt.pixels, np.uint8).reshape(height, width, 4).astype(np.float64)
                actual = _gpu_sample(layer, width, height)
                difference = np.abs(actual[..., :3] - expected[..., :3])
                # Qt resamples twice (field -> source size -> output); the GPU
                # once. The blurred colour field makes both visually identical.
                self.assertLess(difference.mean(), 1.5)
                self.assertLess(np.percentile(difference, 99.9), 8)
                self.assertTrue(np.all(actual[..., 3] > 254.5), "GPU backdrop must cover every pixel")
        # The same quantised phase step reuses the uploaded field.
        uploads = cache.background_texture_uploads
        first = cache.ambient_background_layer(self.scene, "layer:0", self.state(5.0, 0.1), width, height)
        second = cache.ambient_background_layer(self.scene, "layer:0", self.state(5.001, 0.9), width, height)
        self.assertEqual(cache.background_texture_uploads, uploads + 1)
        self.assertEqual(first.pixels, second.pixels)
        self.assertNotEqual(first.inverse_transform, second.inverse_transform)

    def test_track_crossfade_falls_back_to_qt_painting(self):
        self.background()
        stack, _owners, _split = self.split()
        cache = self.cache(stack)
        self.assertIsNone(cache.ambient_background_layer(
            self.scene, "layer:0", self.state(0.2, 0.0, track_number=2), 320, 180,
        ))
        self.assertEqual(cache.background_fallback_frames, 1)
        self.assertIsNotNone(cache.ambient_background_layer(
            self.scene, "layer:0", self.state(0.2, 0.0, track_number=1), 320, 180,
        ))

    def test_unsupported_backdrops_stay_in_the_qt_base(self):
        for overrides in ({"rotation": 5.0}, {"opacity": 0.5}, {"background_ambient": False},
                          {"border_radius": 8.0}, {"x": 10.0}, {"loop_motion": "float"},
                          {"music_reactive_enabled": True}):
            with self.subTest(**overrides):
                self.scene.clear()
                self.background(**overrides)
                stack, owners, split = self.split()
                self.assertFalse(split)
                self.assertEqual((len(stack.bands), owners), (1, (0,)))

    def test_automatic_profile_enables_the_gpu_backdrop_only(self):
        self.assertTrue(NativeGpuOptimizations.for_profile("automatic").gpu_ambient_background)
        for profile in ("standard", "accelerated", "cpu_parallel"):
            self.assertFalse(NativeGpuOptimizations.for_profile(profile).gpu_ambient_background)


if __name__ == "__main__":
    unittest.main()
