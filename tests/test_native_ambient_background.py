"""GPU ambient backdrop: the small colour field plus an affine transform must
reproduce the Qt-painted full-frame background (upscale and bass zoom)."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
import subprocess

import numpy as np
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication

from app.canvas.live_canvas import CanvasScene
from app.canvas.source_item import SourceItem
from app.models.playlist import PlaylistTrack
from app.models.source import Source, SourceType
from app.preview.native_canvas_layer_packets import capture_native_canvas_track_frame, save_native_canvas_frame
from app.renderer.native_dynamic_layers import DynamicStack
from app.renderer.native_gpu_optimizations import NativeGpuOptimizations
from app.renderer.native_layer_cache import NativeRasterCache, split_gpu_background_bands


def _gpu_sample(layer, width, height):
    """Emulate the D3D11 affine shader: pixel-centred inverse map, bilinear,
    zero outside the texture (all ambient texels are opaque)."""
    m11, m12, m21, m22, dx, dy = layer.inverse_transform
    texture = np.frombuffer(layer.pixels, np.uint8).reshape(layer.height, layer.width, 4).astype(np.float64)
    if layer.qt_nearest:
        def axis(length, scale, offset):
            return (int((offset + 0.5 * scale) * 65536)
                    + np.arange(length) * int(scale * 65536)) >> 16
        return texture[axis(height, m22, dy)[:, None], axis(width, m11, dx)]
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
        painter.fillRect(7, 8, 5, 9, QColor("#ffff00"))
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
        return split_gpu_background_bands(self.scene, stack, reactive_image=True)

    def cache(self, stack):
        cache = NativeRasterCache(
            self.scene, stack.bands, 10,
            optimizations=NativeGpuOptimizations(gpu_ambient_background=True, gpu_reactive_image=True),
        )
        self.addCleanup(cache.clear)
        return cache

    def state(self, seconds, bass, track_number=1):
        sample = SimpleNamespace(track=self.track, track_number=track_number, junction=None,
                                 elapsed_seconds=seconds, timeline_seconds=seconds)
        return sample, bass, {}, {}

    def reactive_image(self, **options):
        return self.background(
            background_mode="image", background_ambient=False, background_bass_reactive=False,
            background_track_transition=False, content_path=self.track.cover_path,
            music_reactive_enabled=True, music_reactive_strength=0.01, z_index=-10, **options,
        )

    def test_reactive_image_reuses_texture_and_matches_qt(self):
        source = self.reactive_image()
        stack, owners, split = self.split()
        self.assertTrue(split)
        cache = self.cache(stack)
        pixels = None
        for level in (0.0, 0.5, 1.0):
            state = self.state(1.0, 0.9)
            state[2][source.id] = level
            sample = state[0]
            sample.track_start_seconds = 0.0
            sample.animation_phase = sample.animation_phase_duration = None
            sample.animation_progress = 1.0
            sample.keyframe_active = True
            frame = capture_native_canvas_track_frame(
                self.scene, self.track, stack.bands, elapsed_seconds=1.0, output_scale=1.5,
                raster_cache=cache, band_states=[state for _ in owners],
            )
            layer = frame.layers[1]
            if pixels is None:
                pixels = layer.pixels
            self.assertIs(layer.pixels, pixels)
            self.assertTrue(layer.qt_nearest)
            self.assertEqual((layer.width, layer.height), (48, 48))
            self.assertAlmostEqual(layer.inverse_transform[0], 48 / 960 / (1 + level * 0.01))
            qt = capture_native_canvas_track_frame(
                self.scene, self.track, ((None, None),), elapsed_seconds=1.0,
                output_scale=1.5, music_levels=state[2],
            ).layers[0]
            expected = np.frombuffer(qt.pixels, np.uint8).reshape(540, 960, 4)
            actual = _gpu_sample(layer, 960, 540)
            self.assertGreater(np.ptp(expected[:, :, 0]), 50)
            np.testing.assert_array_equal(actual, expected)
            if level == 0:
                original = actual
            else:
                self.assertGreater(np.abs(actual - original).max(), 0.1)
            self.assertEqual(actual[0, 0, 3], 255)
        self.assertEqual(cache.reactive_image_textures, 1)
        self.assertEqual(cache.reactive_image_frames, 3)

    @unittest.skipUnless(os.environ.get("PLAYLIST_CANVAS_AFFINE_PROBE"), "Requires D3D11 readback")
    def test_native_odd_sized_image_matches_qt_before_encoding(self):
        # A detailed source larger than the output exposes a second resampling pass.
        with TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "pattern.png"
            pixels = np.random.default_rng(17).integers(0, 256, (719, 1283, 4), dtype=np.uint8)
            pixels[:, :, 3] = 255
            self.assertTrue(QImage(pixels.data, 1283, 719, 1283 * 4, QImage.Format.Format_RGB32).save(str(path)))
            for fit in ("cover", "stretch"):
                self.scene.clear()
                source = self.background(
                    background_mode="image", background_ambient=False, background_bass_reactive=False,
                    background_track_transition=False, content_path=str(path), image_fit_mode=fit,
                    music_reactive_enabled=True, music_reactive_strength=0.01, z_index=-10,
                )
                stack, owners, split = self.split()
                self.assertTrue(split)
                cache = self.cache(stack)
                for n, level in enumerate((0.0, 0.51, 1.0)):
                    state = self.state(1.0, 0.0)
                    state[2][source.id] = level
                    sample = state[0]
                    sample.track_start_seconds = 0.0
                    sample.animation_phase = sample.animation_phase_duration = None
                    sample.animation_progress = 1.0
                    sample.keyframe_active = True
                    frame = capture_native_canvas_track_frame(
                        self.scene, self.track, stack.bands, elapsed_seconds=1.0, output_scale=1.5,
                        raster_cache=cache, band_states=[state for _ in owners],
                    )
                    qt = capture_native_canvas_track_frame(
                        self.scene, self.track, ((None, None),), elapsed_seconds=1.0,
                        output_scale=1.5, music_levels=state[2],
                    )
                    manifest = save_native_canvas_frame(frame, root, stem=f"{fit}-{n}")
                    output = root / f"{fit}-{n}.raw"
                    subprocess.run([os.environ["PLAYLIST_CANVAS_AFFINE_PROBE"], str(manifest), "1",
                                    str(output)], check=True, capture_output=True, timeout=30)
                    self.assertTrue(output.read_bytes() == qt.layers[0].pixels, (fit, level))

    def test_reactive_image_preserves_lyrics_order_and_layer_limits(self):
        source = self.reactive_image()
        lyrics = Source(SourceType.LYRICS, "Lyrics", z_index=1)
        self.scene.addItem(SourceItem(lyrics))
        stack, owners, split = self.split()
        self.assertTrue(split)
        self.assertEqual(owners, (0, 0, 0))
        self.assertEqual(stack.order, (("canvas", 0), ("canvas", 1), ("canvas", 2)))
        cache = self.cache(stack)
        self.assertEqual([[i.source.id for i in band] for band in cache.band_source_items],
                         [[], [source.id], [lyrics.id]])
        original = DynamicStack(bands=((None, None),), order=(("canvas", 0),), source_ids=())
        self.assertFalse(split_gpu_background_bands(self.scene, original, 2, reactive_image=True)[2])
        self.assertFalse(split_gpu_background_bands(self.scene, original)[2])
        lyrics.z_index = source.z_index
        self.assertFalse(self.split()[2])

    def test_other_reactions_keep_qt_capture(self):
        self.reactive_image(music_reactive_effect="bass_tilt")
        self.assertFalse(self.split()[2])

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
