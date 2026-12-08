"""Export-local text tile reuse, including hardware-only raster comparison."""
from dataclasses import replace
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np
from PySide6.QtCore import QRectF
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QApplication

from app.canvas.source_item import SourceItem
from app.models.playlist import PlaylistTrack
from app.models.source import Source, SourceType
from app.preview.native_canvas_layer_packets import (
    NativeCanvasBgraLayer, NativeCanvasFrame, NativeCanvasTextLayer, save_native_canvas_frame,
)
from app.renderer.native_frame_transport import FrameReuseState, frame_chunks, HEADER
from app.renderer.native_text_layers import NativeTextCache, _TextQuads
from app.renderer.native_gpu_optimizations import NativeGpuOptimizations
from app.renderer.native_project_frames import produce_complete_project_frames
from tests.test_native_canvas_dynamic_overlays import sample_wav
from tests.test_native_canvas_project_probe import project_fixture


PROBE = os.environ.get("PLAYLIST_CANVAS_AFFINE_PROBE")


class NativeTextLayerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_text_cache_atlas_lru_budget_preserves_packet_pixels(self):
        cache = NativeTextCache([], enabled=True)
        image = QImage(4, 4, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(0xFF123456)
        draw = [(1, image, (0, 0, 4, 4), (0, 0, 4, 4), 1.0)]
        with patch("app.renderer.native_text_layers._ATLAS_CACHE_BYTES", 128):
            first = cache._layer("layer:0", draw)
            cache._layer("layer:1", draw)
            self.assertEqual(cache.atlas_bytes, 128)
            self.assertEqual(cache._layer("layer:0", draw), first)
            cache._layer("layer:2", draw)
            self.assertEqual(list(cache.atlases), ["layer:0", "layer:2"])
            self.assertEqual(cache.atlas_hits, 1)
            self.assertEqual(cache.atlas_evictions, 1)
            rebuilt = cache._layer("layer:1", draw)
            self.assertEqual(rebuilt.pixels, first.pixels)
            self.assertEqual(rebuilt.quads, first.quads)
            self.assertLessEqual(cache.peak_atlas_bytes, 128)
        cache.clear()
        self.assertEqual(cache.atlas_bytes, 0)
        self.assertFalse(cache.atlases)
        self.assertGreater(cache.atlas_evictions, 0)

    def test_oversized_tile_is_not_retained_and_hits_are_counted(self):
        cache = NativeTextCache([], enabled=True)
        small = QImage(2, 2, QImage.Format.Format_ARGB32_Premultiplied)
        large = QImage(4, 4, QImage.Format.Format_ARGB32_Premultiplied)
        with patch("app.renderer.native_text_layers._CACHE_BYTES", 32):
            original = cache.tile("small", lambda: (small, 1, 1, 0, 0))
            self.assertEqual(cache.tile("small", lambda: self.fail("cache miss")), original)
            transient = cache.tile("large", lambda: (large, 1, 1, 0, 0))
            self.assertIs(transient[1], large)
            self.assertNotIn("large", cache.tiles)
            self.assertEqual(cache.tile_hits, 1)
            self.assertEqual(cache.tile_bytes, 16)
            self.assertEqual(cache.peak_tile_bytes, 16)
        cache.clear()
        self.assertEqual(cache.tile_bytes, 0)
        self.assertFalse(cache.tiles)

    def test_transparent_tile_reuses_successful_empty_raster_only(self):
        cache = NativeTextCache([], enabled=True)
        canvas = QImage(1, 1, QImage.Format.Format_ARGB32_Premultiplied)
        painter = QPainter(canvas)
        try:
            recorder = _TextQuads(cache, painter, 1, 1, 64, 64)
            self.assertIsNone(cache.tile("blank", lambda: recorder._raster(8, 8, 0, lambda p: None)))
            self.assertIsNone(cache.tile("blank", lambda: self.fail("empty raster was repeated")))
            self.assertEqual(cache.empty_tile_renders, 1)
            self.assertEqual(cache.empty_tile_hits, 1)
            self.assertEqual(cache.tile_bytes, 0)

            for _ in range(2):
                recorder.unsupported = False
                self.assertIsNone(cache.tile("unsupported", lambda: recorder._raster(4000, 8, 0, lambda p: None)))
                self.assertTrue(recorder.unsupported)
                self.assertNotIn("unsupported", cache.tiles)
            self.assertEqual(cache.tile_renders, 3)
        finally:
            painter.end()
        cache.clear()
        self.assertFalse(cache.tiles)

    def test_empty_tiles_share_existing_lru_entry_limit(self):
        cache = NativeTextCache([], enabled=True)
        transparent = QImage(2, 2, QImage.Format.Format_ARGB32_Premultiplied)
        transparent.fill(0)
        for index in range(513):
            self.assertIsNone(cache.tile(index, lambda: _TextQuads._trim(transparent, 1, 1, 0, 0)))
        self.assertEqual(len(cache.tiles), 512)
        self.assertNotIn(0, cache.tiles)
        self.assertEqual(cache.tile_evictions, 1)
        self.assertEqual(cache.tile_bytes, 0)
        # Blank packets retain exact wire data while sharing immutable bytes.
        first = cache._layer("layer:0", ())
        second = cache._layer("layer:0", ())
        self.assertEqual(first, second)
        self.assertIs(first.pixels, second.pixels)

    def test_wrapped_glyph_shadow_is_clipped_in_qt_and_native_text_quads(self):
        source = Source(
            SourceType.TEXT, "Title",
            text="A title too long to fit in one line of its box",
            width=210, height=62, font_size=36,
            text_overflow="wrap", text_alignment="left",
            fill_color="#00000000", outline_color="#FFFFFF",
            text_stroke_width=3, text_stroke_color="#3366FF",
            text_shadow_glyph=True,
        )
        source.shadow.enabled = True
        source.shadow.color = "#FF8844"
        source.shadow.blur_radius = 18
        source.shadow.offset_y = 12
        item = SourceItem(source)

        image = QImage(300, 180, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(0)
        painter = QPainter(image)
        try:
            item.paint(painter, None)
        finally:
            painter.end()

        self.assertTrue(any(
            image.pixelColor(x, y).alpha() > 0
            for y in range(10, 50) for x in range(12, 195)
        ))
        # The source text rectangle ends at y=56. No blurred glyph pixels
        # should reach the artist or progress bar underneath it.
        self.assertTrue(all(
            image.pixelColor(x, y).alpha() == 0
            for y in range(59, 180) for x in range(300)
        ))

        # Rust GPU text export carries the active QPainter clip in each quad,
        # rather than clipping the atlas tile itself.
        cache = NativeTextCache([(), (item,)], enabled=True)
        layer = cache.capture("layer:0", QRectF(0, 0, 300, 180), 300, 180)
        self.assertIsInstance(layer, NativeCanvasTextLayer)
        self.assertTrue(layer.quads)
        self.assertTrue(all(
            clip[1] >= 6 and clip[3] <= 56
            for _, _, clip, _ in layer.quads
        ))

    def frames(self, audio, enabled, counters, *, scale=1, layer_limit=8):
        project = project_fixture()
        project.canvas.width, project.canvas.height = 512, 256
        project.playlist = [
            PlaylistTrack(str(audio), "처음 First", duration_seconds=1.0),
            PlaylistTrack(str(audio), "다음 Second", duration_seconds=1.0),
        ]
        for index, track in enumerate(project.playlist):
            track.lyrics = [
                {"start": 0.0, "end": 0.85, "format": "ttml",
                 "text": "한글 Hello" if index == 0 else "다음 Again",
                 "words": [{"start": 0.0, "end": 0.40, "text": "한글" if index == 0 else "다음", "offset": 0},
                           {"start": 0.4, "end": 0.82, "text": "Hello" if index == 0 else "Again", "offset": 3}]},
                {"start": 0.48, "end": 0.95, "format": "ttml", "text": "겹침 overlap"},
            ]
        title = Source(SourceType.TEXT, "Title", x=40, y=24, width=380, height=50, z_index=1,
                       fill_color="#00000000", outline_color="#e9f3ff", text="%title%",
                       font_size=28, text_stroke_width=2, text_stroke_color="#10003a",
                       animation_in="rise", animation_in_duration=0.35)
        title.shadow.enabled = title.text_shadow_glyph = True
        title.shadow.color = "#6399ff"
        lyrics = Source(SourceType.LYRICS, "Lyrics", x=40, y=82, width=430, height=160, z_index=2,
                        fill_color="#00000000", outline_color="#fff9fa", font_size=29,
                        subtitle_karaoke_enabled=True, subtitle_accent_color="#e47035",
                        subtitle_animation="cascade", subtitle_animation_duration=0.28,
                        subtitle_intro_enabled=False, subtitle_intro_midtrack=False,
                        subtitle_context_lines=1, subtitle_next_lines=1)
        project.sources = [title, lyrics]
        # The paint recorder would take over bands gpu_text leaves to Qt.
        options = replace(NativeGpuOptimizations.for_profile("automatic"),
                          gpu_text=enabled, gpu_paint_recorder=False, canvas_layer_limit=layer_limit)
        iterator = produce_complete_project_frames(
            project, fps=12, scale=scale, prepared_audio=audio, ffmpeg=None,
            raster_counters=counters, optimizations=options,
        )
        return [p.resolve() if hasattr(p, "resolve") else p for p in iterator]

    def test_text_atlas_reused_and_highlight_advances_across_tracks(self):
        with TemporaryDirectory() as directory:
            audio = Path(directory) / "tone.wav"
            sample_wav(audio)
            counters = {}
            frames = self.frames(audio, True, counters)
            one_stream = self.frames(audio, True, {}, layer_limit=1)
            baseline = self.frames(audio, False, {})
        self.assertEqual(len(frames), 24)
        self.assertGreater(counters["gpu_text_frames"], 20)
        self.assertLess(counters["gpu_text_atlases_built"], counters["gpu_text_frames"])
        self.assertTrue(all(isinstance(frames[i].layers[1], NativeCanvasTextLayer) for i in (2, 6, 14, 18)))
        # Animation changes either the placement or, for exact device-grid
        # tiles, the rastered glyph pixels themselves.
        self.assertGreater(len({(frames[i].layers[1].quads, bytes(frames[i].layers[1].pixels))
                                for i in (2, 3, 4, 5)}), 1)
        self.assertNotEqual(frames[3].layers[1].pixels, frames[15].layers[1].pixels)
        transport = FrameReuseState()
        for i, frame in enumerate(frames):
            chunks = list(frame_chunks(frame, i, reuse_state=transport))
            self.assertLessEqual(HEADER.unpack(chunks[0])[3], 65536)
        self.assertGreater(transport.reused_planes, len(frames))
        self.assertEqual(one_stream, baseline)

    @unittest.skipUnless(PROBE, "Set PLAYLIST_CANVAS_AFFINE_PROBE for real D3D11 readback")
    def test_real_gpu_text_atlas_matches_qt_around_karaoke_overlap_and_track_handoff(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            audio = root / "tone.wav"
            sample_wav(audio)
            reference = self.frames(audio, False, {}, scale=3)
            candidate = self.frames(audio, True, {}, scale=3)
            for i in (2, 4, 6, 11, 12, 14, 18):
                with self.subTest(frame=i):
                    a, b = reference[i], candidate[i]
                    self.assertEqual((a.width, a.height), (b.width, b.height))
                    for mode, frame in (("qt", a), ("gpu", b)):
                        stem = f"{mode}-{i}"
                        manifest = save_native_canvas_frame(frame, root, stem=stem)
                        result = subprocess.run(
                            [PROBE, str(manifest), "0", str(root / f"{stem}.nv12"), "--nv12"],
                            capture_output=True, text=True, timeout=30,
                        )
                        self.assertEqual(result.returncode, 0, result.stderr)
                    width, height = a.width, a.height
                    left, right = [
                        np.frombuffer((root / f"{mode}-{i}.nv12").read_bytes(), dtype=np.uint8)
                        [:width * height].reshape(height, width).astype(np.float32)
                        for mode in ("qt", "gpu")
                    ]
                    for section in (slice(30, 246), slice(246, 726)):
                        expected, actual = left[section, 108:1420], right[section, 108:1420]
                        self.assertLess(np.abs(actual - expected).mean(), 2.8)
                        if expected.max() > 50:
                            self.assertGreater(actual.max(), 50)
                        expected_energy = np.abs(expected - expected[0, 0]).sum()
                        actual_energy = np.abs(actual - actual[0, 0]).sum()
                        if expected_energy > 10000:
                            self.assertGreater(actual_energy / expected_energy, 0.90)
                            self.assertLess(actual_energy / expected_energy, 1.10)
