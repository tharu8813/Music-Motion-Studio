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
from PySide6.QtGui import QColor, QImage, QPainter, QTransform
from PySide6.QtWidgets import QApplication

from app.canvas.source_item import SourceItem
from app.models.playlist import PlaylistTrack
from app.models.project import CanvasSettings, ProjectDocument, ProjectSettings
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


def _bgra(image: QImage) -> np.ndarray:
    image = image.convertToFormat(QImage.Format.Format_ARGB32)
    raw = np.frombuffer(image.constBits(), np.uint8)
    row = image.bytesPerLine()
    return raw.reshape(image.height(), row)[:, : image.width() * 4].reshape(
        image.height(), image.width(), 4,
    ).copy()


def _paint_item(item: SourceItem, artboard: QRectF, width: int, height: int) -> np.ndarray:
    image = QImage(width, height, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(QColor("#102030"))
    painter = QPainter(image)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        sx, sy = width / artboard.width(), height / artboard.height()
        output = QTransform(sx, 0, 0, sy, -artboard.left() * sx, -artboard.top() * sy)
        painter.setWorldTransform(item.sceneTransform() * output)
        item.paint(painter, None)
    finally:
        painter.end()
    return _bgra(image)


def _composite_tile(item: SourceItem, artboard: QRectF, width: int, height: int) -> tuple[np.ndarray, object]:
    """Qt SourceOver of the GPU glyph atlas, the same premul pixels the shader samples."""
    cache = NativeTextCache([(), (item,)], enabled=True)
    layer = cache.capture("layer:0", artboard, width, height)
    image = QImage(width, height, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(QColor("#102030"))
    if not isinstance(layer, NativeCanvasTextLayer):
        raise AssertionError(type(layer))
    if len(layer.pixels) != layer.width * layer.height * 4:
        raise AssertionError("glyph atlas has row padding the GPU upload does not accept")
    atlas = QImage(
        layer.pixels, layer.width, layer.height, layer.width * 4,
        QImage.Format.Format_ARGB32_Premultiplied,
    )
    painter = QPainter(image)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
        for src, target, clip, opacity in layer.quads:
            painter.save()
            painter.setOpacity(opacity)
            painter.setClipRect(QRectF(clip[0], clip[1], clip[2] - clip[0], clip[3] - clip[1]))
            painter.drawImage(
                QRectF(target[0], target[1], target[2] - target[0], target[3] - target[1]),
                atlas,
                QRectF(src[0], src[1], src[2] - src[0], src[3] - src[1]),
            )
            painter.restore()
    finally:
        painter.end()
    return _bgra(image), layer


class PlainTextGpuParityTests(unittest.TestCase):
    """Plain text must match on the opaque canvas and the transparent GPU tile.

    DirectWrite ClearType on an opaque QImage is not reproducible from a
    single-alpha glyph tile. These checks fail if that split returns, and
    they also fail if both paths drop the glyph when the color changes.
    """

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _item(self, text, **kwargs):
        source = Source(
            SourceType.TEXT, "Title", text=text,
            x=kwargs.pop("x", 20), y=kwargs.pop("y", 18),
            width=kwargs.pop("width", 280), height=kwargs.pop("height", 140),
            fill_color="#00000000", outline_color=kwargs.pop("outline_color", "#FFFFFF"),
            font_size=kwargs.pop("font_size", 22), font_family="Segoe UI",
            text_alignment=kwargs.pop("text_alignment", "center"),
            text_overflow=kwargs.pop("text_overflow", "wrap"),
            font_weight=kwargs.pop("font_weight", 600),
            text_italic=kwargs.pop("text_italic", False),
            **kwargs,
        )
        return SourceItem(source)

    def test_opaque_canvas_matches_gpu_tile_for_mixed_scripts(self):
        artboard = QRectF(0, 0, 320, 180)
        samples = (
            ("latin", "Motion"),
            ("hangul", "한글 가사"),
            ("kana", "日本語テキスト"),
            ("symbols", "A & B — 100% ★"),
            ("wrap", "첫 줄 English\n第二行 カタカナ\nline 3 !?"),
            ("italic", "Slanted 기울임"),
        )
        extras = {
            "italic": {"text_italic": True, "font_weight": 700, "text_alignment": "left"},
            "wrap": {"text_alignment": "left", "font_size": 18, "height": 120},
        }
        for name, text in samples:
            with self.subTest(name=name):
                item = self._item(text, **extras.get(name, {}))
                direct = _paint_item(item, artboard, 320, 180)
                composited, layer = _composite_tile(item, artboard, 320, 180)
                diff = np.abs(direct.astype(np.int16) - composited.astype(np.int16))[..., :3]
                self.assertEqual(int(diff.max()), 0, f"{name} max {int(diff.max())} mean {diff.mean():.4f}")
                changed = np.abs(direct[..., :3].astype(np.int16) - np.array([48, 32, 16], dtype=np.int16)).max(axis=2) > 12
                self.assertGreater(int(changed.sum()), 40, name)
                self.assertTrue(layer.quads)

    def test_color_change_changes_both_paths_and_they_still_match(self):
        artboard = QRectF(0, 0, 320, 180)
        white_item = self._item("Motion 한글")
        red_item = self._item("Motion 한글", outline_color="#FF3366")
        white = _paint_item(white_item, artboard, 320, 180)
        red = _paint_item(red_item, artboard, 320, 180)
        white_gpu, white_layer = _composite_tile(white_item, artboard, 320, 180)
        red_gpu, _red_layer = _composite_tile(red_item, artboard, 320, 180)
        self.assertEqual(int(np.abs(white.astype(np.int16) - white_gpu.astype(np.int16))[..., :3].max()), 0)
        self.assertEqual(int(np.abs(red.astype(np.int16) - red_gpu.astype(np.int16))[..., :3].max()), 0)
        mask = np.abs(white[..., :3].astype(np.int16) - np.array([48, 32, 16], dtype=np.int16)).max(axis=2) > 12
        color_delta = np.abs(white.astype(np.int16) - red.astype(np.int16))[..., :3]
        self.assertGreater(float(color_delta[mask].mean()), 20.0)
        atlas = np.frombuffer(white_layer.pixels, np.uint8).reshape(white_layer.height, white_layer.width, 4)
        visible = atlas[..., 3] > 0
        self.assertGreater(int(visible.sum()), 0)
        # White coverage is stored premultiplied, including gray edge texels.
        self.assertEqual(int(np.abs(atlas[visible][:, :3].astype(np.int16) - atlas[visible][:, 3:4]).max()), 0)

    def test_fractional_position_and_output_scale_stay_on_the_same_grid(self):
        artboard = QRectF(0, 0, 160, 90)
        item = self._item("Scale 한글", x=10.5, y=8.25, width=140, height=70, font_size=16)
        for width, height in ((160, 90), (320, 180)):
            with self.subTest(width=width):
                direct = _paint_item(item, artboard, width, height)
                composited, _layer = _composite_tile(item, artboard, width, height)
                diff = np.abs(direct.astype(np.int16) - composited.astype(np.int16))[..., :3]
                self.assertEqual(int(diff.max()), 0)

    def _plain_text_frames(self, audio, gpu_text):
        project = ProjectDocument(
            canvas=CanvasSettings(width=320, height=180),
            settings=ProjectSettings(title="Text parity"),
            sources=[
                Source(SourceType.BACKGROUND, "Backdrop", x=0, y=0, width=320, height=180,
                       z_index=0, fill_color="#102030"),
                Source(SourceType.TEXT, "Title", text="Motion 한글", x=20, y=18, width=280, height=140,
                       z_index=1, fill_color="#00000000", outline_color="#FFFFFF",
                       font_size=22, font_family="Segoe UI"),
            ],
            playlist=[PlaylistTrack(str(audio), "Motion", duration_seconds=0.5)],
        )
        options = replace(
            NativeGpuOptimizations.for_profile("automatic"),
            gpu_text=gpu_text, gpu_paint_recorder=False,
        )
        frames = produce_complete_project_frames(
            project, fps=12, scale=1, prepared_audio=audio, ffmpeg=None, optimizations=options,
        )
        return [frame.resolve() if hasattr(frame, "resolve") else frame for frame in frames]

    @unittest.skipUnless(PROBE, "Set PLAYLIST_CANVAS_AFFINE_PROBE for real D3D11 readback")
    def test_plain_text_d3d11_readback_matches_qt_canvas(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            audio = root / "tone.wav"
            sample_wav(audio)
            qt_frames = self._plain_text_frames(audio, False)
            gpu_frames = self._plain_text_frames(audio, True)
            self.assertEqual(len(qt_frames), len(gpu_frames))
            self.assertTrue(any(isinstance(layer, NativeCanvasTextLayer) for layer in gpu_frames[0].layers))
            self.assertFalse(any(isinstance(layer, NativeCanvasTextLayer) for layer in qt_frames[0].layers))
            for index in (0, len(qt_frames) // 2):
                with self.subTest(frame=index):
                    ys = []
                    for mode, frame in (("qt", qt_frames[index]), ("gpu", gpu_frames[index])):
                        stem = f"{mode}-{index}"
                        manifest = save_native_canvas_frame(frame, root, stem=stem)
                        result = subprocess.run(
                            [PROBE, str(manifest), "0", str(root / f"{stem}.nv12"), "--nv12"],
                            capture_output=True, text=True, timeout=30,
                        )
                        self.assertEqual(result.returncode, 0, result.stderr)
                        width, height = frame.width, frame.height
                        ys.append(np.frombuffer(
                            (root / f"{stem}.nv12").read_bytes(), dtype=np.uint8,
                        )[:width * height].reshape(height, width).astype(np.float32))
                    qt_y, gpu_y = ys
                    diff = np.abs(qt_y - gpu_y)
                    # RTX 5060, d3d11_affine_validate, frame 0: text-box Y mean
                    # 0.0045 and max 1. The previous ClearType split was 5.7 Y
                    # in the glyph box before encode. Do not raise these bounds
                    # to hide a new raster split.
                    text_box = diff[18:158, 20:300]
                    self.assertLess(float(text_box.mean()), 0.05)
                    self.assertLessEqual(int(text_box.max()), 1)
                    self.assertLess(float(diff.mean()), 0.02)
                    self.assertGreater(float(np.abs(qt_y[18:158, 20:300] - qt_y[0, 0]).sum()), 1000)
