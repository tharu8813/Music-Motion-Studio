"""Real Qt raster comparisons; no GPU/codec required."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import unittest
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from threading import Event, Lock, current_thread, enumerate as active_threads
from unittest.mock import patch

from PySide6.QtWidgets import QApplication
from PySide6.QtGui import QImage, QColor, QPainter
from app.canvas.live_canvas import CanvasScene
from app.canvas.source_item import SourceItem
from app.models.source import Source, SourceType
from app.models.playlist import PlaylistTrack
from app.preview.canvas_snapshot import CanvasSnapshot
from app.preview.native_canvas_layer_packets import (
    DeferredNativeCanvasFrame, NativeCanvasBgraLayer, NativeCanvasFrame,
    capture_native_canvas_track_frame, straight_bgra_bytes,
)
from app.renderer.native_dynamic_layers import DynamicStack, build_dynamic_stack, interleave_dynamic_layers
from app.renderer.native_frame_transport import frame_chunks
from app.renderer.native_layer_cache import NativeRasterCache, split_resident_bands
from app.renderer.native_project_frames import _ProfiledNativeSourceItem
from app.renderer.native_gpu_optimizations import NativeGpuOptimizations
from app.models.project import ProjectDocument, CanvasSettings


class RasterCacheTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.scene = CanvasScene()
        self.scene.set_artboard_size(128, 128)
        self.scene.show_grid = False
        self.addCleanup(self.scene.clear)
        self.track = PlaylistTrack("", "First", duration_seconds=2)

    def add(self, source):
        self.scene.addItem(SourceItem(source))

    def capture(self, bands, t, cache=None):
        return capture_native_canvas_track_frame(self.scene, self.track, bands,
            elapsed_seconds=t, playlist_duration_seconds=2, raster_cache=cache)

    def assert_compact_layer_pixels(self, compact, original):
        self.assertLess(len(compact.pixels), len(original.pixels))
        x, y, right, bottom = compact.clip
        self.assertEqual((right - x, bottom - y), (compact.width, compact.height))
        self.assertEqual(compact.inverse_transform, (1, 0, 0, 1, -x, -y))
        restored = bytearray(len(original.pixels))
        stride = compact.width * 4
        for row in range(compact.height):
            dest = ((y + row) * original.width + x) * 4
            start = row * stride
            restored[dest:dest + stride] = compact.pixels[start:start + stride]
        self.assertEqual(bytes(restored), original.pixels)

    def test_personal_color_is_shared_by_bands_and_keyed_by_track_artwork(self):
        for z_index in (0, 1):
            self.add(Source(SourceType.SHAPE, f"Color {z_index}",
                width=100, height=100, z_index=z_index, personal_color_enabled=True))
        bands = ((None, 0), (1, None))
        cache = NativeRasterCache(self.scene, bands, 2)
        self.addCleanup(cache.clear)
        tracks = (
            PlaylistTrack("song.wav", "First", cover_path="red.png", duration_seconds=2),
            PlaylistTrack("song.wav", "Second", cover_path="missing.png", duration_seconds=2),
        )

        def extract(_audio, cover):
            return QColor("#c13125") if cover == "red.png" else QColor()

        with patch("app.preview.canvas_snapshot.extract_track_personal_color", side_effect=extract) as color:
            references = []
            for self.track in tracks:
                references.append(self.capture(bands, 0))
            self.assertNotEqual(*references)
            color.reset_mock()
            for self.track, reference in zip(tracks, references, strict=True):
                for timestamp in (0.0, 0.5, 1.0):
                    self.assertEqual(self.capture(bands, timestamp, cache), reference)
            self.assertEqual(color.call_count, 2)
            cache.clear()
            self.assertEqual(cache.personal_colors, {})

    def test_wide_glyph_outline_is_not_clipped_by_native_band_crop(self):
        self.scene.set_artboard_size(320, 180)
        self.add(Source(SourceType.SHAPE, "Base", width=320, height=180, z_index=0))
        self.add(Source(
            SourceType.TEXT, "Stroke", text="W", x=90, y=60, width=65, height=52,
            font_size=45, text_alignment="left", text_overflow="wrap", z_index=1,
            text_stroke_width=30, text_stroke_color="#F01010",
        ))
        bands = ((None, 0), (1, None))
        cache = NativeRasterCache(self.scene, bands, 2, optimizations=NativeGpuOptimizations(
            partial_bands=True, compact_bands=True, trim_transparent_bands=True,
        ))
        self.addCleanup(cache.clear)
        reference = self.capture(bands, 0)
        actual = self.capture(bands, 0, cache)
        self.assertEqual(actual.layers[0], reference.layers[0])
        self.assert_compact_layer_pixels(actual.layers[1], reference.layers[1])
        self.assertEqual(cache.partial_band_captures, 0)
        self.assertEqual(cache.compact_band_captures, 1)
        self.assertIsNone(CanvasSnapshot.band_capture_envelope(self.scene, 1, None))

    def test_identical_static_pixels_repaint_once_including_alpha_rotation_effects_clip(self):
        # Full-frame snapshots preserve artboard clipping and existing painter
        # effects. Cached bytes must match those same snapshots exactly.
        for source in [
            Source(SourceType.SHAPE, "Background", width=128, height=128, z_index=0),
            Source(SourceType.TEXT, "Text", text="Cache", x=-12, y=12,
                   width=96, height=80, z_index=2, rotation=23, opacity=.43,
                   scale=1.2, blur=1.5, frame_width=2, mask_shape="circle", font_size=20),
        ]:
            source.shadow.enabled = True
            source.shadow.blur_radius = 5
            self.add(source)
        bands = ((None, 0), (2, None))
        cache = NativeRasterCache(self.scene, bands, 2)
        reference = self.capture(bands, 0)
        with patch.object(CanvasSnapshot, "capture_track", wraps=CanvasSnapshot.capture_track) as paint:
            for i in range(60):
                frame = self.capture(bands, i / 60, cache)
                self.assertEqual(frame, reference)
            self.assertEqual(paint.call_count, 2)
        self.assertEqual(cache.rasterizations, 2)
        self.assertEqual(cache.hits, 118)
        self.assertEqual(cache.retained_bytes, 128 * 128 * 4 * 2)
        cache.clear()
        self.assertEqual(cache.retained_bytes, 0)

    def test_opt_in_source_type_paint_profiler_preserves_actual_qt_pixels(self):
        # The profiling subclass has identical scene rendering semantics.
        # This checks that real QGraphicsScene.render calls the Python
        # override and that costs are grouped by generic source type.
        scene_profiled = CanvasScene()
        scene_profiled.set_artboard_size(128, 128)
        scene_profiled.show_grid = False
        self.addCleanup(scene_profiled.clear)
        costs = {}
        text_stages = {}
        sources = (
            Source(
                SourceType.SHAPE, "Opaque", x=0, y=0, width=128, height=128,
                fill_color="#213547", z_index=0,
            ),
            Source(
                SourceType.TEXT, "Dynamic Clock", x=15, y=20,
                width=94, height=64, text="%current_time%",
                font_size=20, fill_color="#ffcc88", z_index=2,
                text_stroke_width=1.25,
            ),
        )
        for source in sources:
            self.add(deepcopy(source))
            scene_profiled.addItem(_ProfiledNativeSourceItem(
                deepcopy(source), costs, text_stages,
            ))

        for seconds in (0.0, 0.25, 0.9):
            with self.subTest(seconds=seconds):
                arguments = dict(
                    elapsed_seconds=seconds,
                    playlist_duration_seconds=2,
                    output_scale=1.5,
                )
                original = CanvasSnapshot.capture_track(
                    self.scene, self.track, 1, 1, 0.0, **arguments,
                )
                instrumented = CanvasSnapshot.capture_track(
                    scene_profiled, self.track, 1, 1, 0.0, **arguments,
                )
                self.assertEqual(straight_bgra_bytes(instrumented),
                                 straight_bgra_bytes(original))

        self.assertEqual(set(costs), {"shape", "text"})
        for key in ("shape", "text"):
            self.assertEqual(costs[key]["calls"], 3)
            self.assertGreater(costs[key]["seconds"], 0.0)
        self.assertEqual(set(text_stages), {"text"})
        for stage in ("font", "template", "draw_text", "layout_path"):
            with self.subTest(stage=stage):
                self.assertGreaterEqual(text_stages["text"][stage]["calls"], 3)
                self.assertGreater(text_stages["text"][stage]["seconds"], 0.0)
        # draw_text includes layout_path. These overlapping timers must not
        # be added or misread as independent cost on a real export.
        self.assertLessEqual(
            text_stages["text"]["layout_path"]["seconds"],
            text_stages["text"]["draw_text"]["seconds"] + 0.05,
        )
        self.assertLessEqual(
            text_stages["text"]["draw_text"]["seconds"],
            costs["text"]["seconds"] + 0.05,
        )

    def test_raster_metrics_split_state_setup_paint_and_restore_without_pixel_changes(self):
        self.add(Source(
            SourceType.SHAPE, "Opaque", width=128, height=128, z_index=0,
            fill_color="#123456",
        ))
        bands = ((None, None),)
        cache = NativeRasterCache(self.scene, bands, 2)
        try:
            actual = self.capture(bands, 0, cache)
            expected = self.capture(bands, 0)
            self.assertEqual(actual, expected)
            self.assertGreater(cache.qt_canvas_capture_seconds, 0)
            self.assertGreater(cache.qt_canvas_paint_stage_seconds, 0)
            self.assertGreaterEqual(cache.qt_canvas_state_setup_seconds, 0)
            self.assertGreaterEqual(cache.qt_canvas_state_restore_seconds, 0)
            measured = (
                cache.qt_canvas_state_setup_seconds
                + cache.qt_canvas_paint_stage_seconds
                + cache.qt_canvas_state_restore_seconds
            )
            # Capture timing surrounds the call; split stages must not double
            # count state preparation, painting, or state restoration.
            self.assertLessEqual(measured, cache.qt_canvas_capture_seconds + 0.001)
            report_before = (cache.qt_canvas_capture_seconds, measured)
            self.assertEqual(self.capture(bands, 0.5, cache), expected)
            self.assertEqual(
                (cache.qt_canvas_capture_seconds,
                 cache.qt_canvas_state_setup_seconds
                 + cache.qt_canvas_paint_stage_seconds
                 + cache.qt_canvas_state_restore_seconds),
                report_before,
            )
        finally:
            cache.clear()

    def test_band_capture_costs_match_global_qt_totals_and_cached_frames(self):
        self.add(Source(
            SourceType.SHAPE, "Opaque", width=128, height=128,
            z_index=0, fill_color="#123456",
        ))
        self.add(Source(
            SourceType.TEXT, "Clock", text="%current_time%",
            x=10, y=11, width=90, height=48, z_index=2,
        ))
        bands = ((None, 0), (2, None))
        cache = NativeRasterCache(self.scene, bands, 2)
        try:
            for t in (0, 0.2, 0.4):
                original = self.capture(bands, t)
                measured = self.capture(bands, t, cache)
                self.assertEqual(measured, original)
            per_band = cache.qt_canvas_band_timing
            self.assertEqual(set(per_band), {"base", "layer:0"})
            self.assertEqual(per_band["base"]["captures"], 1)
            self.assertEqual(per_band["base"]["reuse_hits"], 2)
            self.assertEqual(per_band["layer:0"]["captures"], 3)
            self.assertEqual(per_band["layer:0"]["reuse_hits"], 0)
            self.assertEqual(sum(item["captures"] for item in per_band.values()), 4)
            self.assertAlmostEqual(
                sum(item["capture_seconds"] for item in per_band.values()),
                cache.qt_canvas_capture_seconds,
            )
            self.assertAlmostEqual(
                sum(item["state_setup_seconds"] for item in per_band.values()),
                cache.qt_canvas_state_setup_seconds,
            )
            self.assertAlmostEqual(
                sum(item["paint_stage_seconds"] for item in per_band.values()),
                cache.qt_canvas_paint_stage_seconds,
            )
            self.assertAlmostEqual(
                sum(item["state_restore_seconds"] for item in per_band.values()),
                cache.qt_canvas_state_restore_seconds,
            )
            for bucket in per_band.values():
                self.assertGreater(bucket["capture_seconds"], 0)
                self.assertGreater(bucket["paint_stage_seconds"], 0)
                self.assertLessEqual(
                    bucket["state_setup_seconds"]
                    + bucket["paint_stage_seconds"]
                    + bucket["state_restore_seconds"],
                    bucket["capture_seconds"] + 0.001,
                )
            self.assertEqual(cache.rasterizations, 4)
            self.assertEqual(cache.hits, 2)
        finally:
            cache.clear()

    def test_native_bgra_fast_path_matches_qt_straight_alpha_reference(self):
        # The opaque base Qt image already stores B,G,R,0xFF on Windows.
        # Premultiplied overlays MUST still be unpremultiplied by Qt.
        for width, height in ((2, 2), (17, 9), (128, 65), (320, 180)):
            for fmt in (
                QImage.Format.Format_RGB32,
                QImage.Format.Format_ARGB32,
                QImage.Format.Format_ARGB32_Premultiplied,
                QImage.Format.Format_Grayscale8,
            ):
                with self.subTest(size=(width, height), fmt=str(fmt)):
                    source = QImage(width, height, fmt)
                    source.fill(QColor(28, 60, 140, 175))
                    painter = QPainter(source)
                    try:
                        painter.fillRect(1, 1, max(1, width - 2), max(1, height - 2),
                                         QColor(228, 80, 20, 100))
                    finally:
                        painter.end()
                    canonical = source.convertToFormat(QImage.Format.Format_ARGB32)
                    expected = bytes(canonical.constBits())
                    self.assertEqual(canonical.bytesPerLine(), width * 4)
                    self.assertEqual(straight_bgra_bytes(source), expected)
                    self.assertEqual(len(straight_bgra_bytes(source)), width * height * 4)
                    if fmt == QImage.Format.Format_RGB32:
                        self.assertEqual(set(expected[3::4]), {255})

    def test_native_bgra_fast_path_matches_real_qt_opaque_base_and_alpha_band(self):
        self.add(Source(
            SourceType.SHAPE, "Opaque", width=128, height=128, z_index=0,
            fill_color="#14293F",
        ))
        self.add(Source(
            SourceType.TEXT, "Alpha lyrics", text="Test",
            x=12, y=18, width=100, height=54, z_index=2,
            font_size=21, opacity=0.67, fill_color="#FFDD88",
        ))
        for transparent, z_min, z_max in ((False, None, 0), (True, 2, None)):
            image = CanvasSnapshot.capture(
                self.scene, output_scale=1, z_min=z_min, z_max=z_max,
                transparent=transparent,
            )
            self.assertEqual(
                image.format(),
                (QImage.Format.Format_ARGB32_Premultiplied if transparent
                 else QImage.Format.Format_RGB32),
            )
            canonical = image.convertToFormat(QImage.Format.Format_ARGB32)
            self.assertEqual(straight_bgra_bytes(image), bytes(canonical.constBits()))

    def test_automatic_gpu_small_images_do_not_create_conversion_futures(self):
        self.add(Source(
            SourceType.TEXT, "Small lyrics", text="%current_time%",
            width=128, height=128, z_index=0,
        ))
        cache = NativeRasterCache(
            self.scene, ((None, None),), 2,
            optimizations=NativeGpuOptimizations.for_profile("automatic"),
        )
        reference = self.capture(((None, None),), .5)
        try:
            frame = self.capture(((None, None),), .5, cache)
            self.assertIsInstance(frame, NativeCanvasFrame)
            self.assertEqual(frame, reference)
            self.assertEqual(cache.parallel_bgra_submissions, 0)
            self.assertEqual(cache.parallel_bgra_inline_small, 1)
            self.assertEqual(cache.parallel_bgra_inline_busy, 0)
            self.assertGreater(cache.qt_canvas_capture_seconds, 0)
            self.assertGreater(cache.qt_canvas_inline_bgra_seconds, 0)
        finally:
            cache.clear()

    def test_automatic_gpu_big_conversion_uses_nonblocking_bounded_workers(self):
        cache = NativeRasterCache(
            self.scene, ((None, None),), 2,
            optimizations=NativeGpuOptimizations.for_profile("automatic"),
        )
        image = QImage(512, 512, QImage.Format.Format_ARGB32)
        image.fill(QColor(12, 21, 44, 172))
        entered = Event()
        both_started = Event()
        release = Event()
        expected = straight_bgra_bytes(image)
        active = 0
        counter_lock = Lock()

        def blocked(image):
            nonlocal active
            with counter_lock:
                active += 1
                if active == 2:
                    both_started.set()
            entered.set()
            if not release.wait(4.0):
                raise RuntimeError("Conversion worker was not released")
            return straight_bgra_bytes(image)

        try:
            first = cache.maybe_submit_bgra(image, blocked)
            self.assertIsNotNone(first)
            self.assertTrue(entered.wait(2.0))
            second = cache.maybe_submit_bgra(image, blocked)
            self.assertIsNotNone(second)
            self.assertTrue(both_started.wait(2.0))
            # Both slots are already reserved. Never wait here on GUI thread.
            third = cache.maybe_submit_bgra(image, blocked)
            self.assertIsNone(third)
            self.assertEqual(cache.parallel_bgra_inline_busy, 1)
            self.assertEqual(cache.parallel_bgra_submissions, 2)
            self.assertLessEqual(cache.parallel_bgra_peak_workers, 2)
        finally:
            release.set()
            cache.clear()
        self.assertEqual(first.result(), expected)
        self.assertEqual(second.result(), expected)
        self.assertEqual(cache.parallel_bgra_peak_workers, 2)
        self.assertFalse(any(t.name.startswith("mms-bgra_") for t in active_threads()))

    def test_automatic_gpu_skips_tiny_dynamic_texture_conversion_futures(self):
        base = NativeCanvasFrame(
            128, 128, (NativeCanvasBgraLayer(
                "base", 128, 128, bytes((5, 8, 11, 255)) * (128 * 128),
            ),),
        )
        image = QImage(20, 30, QImage.Format.Format_ARGB32)
        image.fill(QColor(220, 90, 40, 128))
        stack = DynamicStack(
            ((None, None),), (("canvas", 0), ("dynamic", 0)), ("reactive",),
        )
        rendered = [(SimpleNamespace(x=17.5, y=21.25, rotation=23.0), image)]
        expected = interleave_dynamic_layers(
            base, stack, rendered, seconds=.5, gpu_affine=True,
        )
        cache = NativeRasterCache(
            self.scene, stack.bands, 2,
            optimizations=NativeGpuOptimizations.for_profile("automatic"),
        )
        try:
            result = interleave_dynamic_layers(
                base, stack, rendered, seconds=.5, gpu_affine=True,
                raster_cache=cache,
            )
            self.assertIsInstance(result, NativeCanvasFrame)
            self.assertEqual(result, expected)
            self.assertEqual(cache.parallel_bgra_inline_small, 1)
            self.assertEqual(cache.parallel_bgra_submissions, 0)
        finally:
            cache.clear()

    def test_parallel_cpu_converts_only_qimage_off_main_thread_and_preserves_pixels(self):
        # The Canvas scene is NOT thread-safe. The independent, fully drawn
        # QImage is the only object passed to the BGRA conversion executor.
        self.add(Source(SourceType.SHAPE, "Background", width=128, height=128, z_index=0))
        moving = Source(
            SourceType.TEXT, "Moving text", text="%current_time%",
            x=30, y=26, width=76, height=54, font_size=20, z_index=2,
        )
        moving.shadow.enabled = True
        moving.shadow.offset_x = 3
        moving.shadow.blur_radius = 6
        self.add(moving)
        bands = ((None, 0), (2, None))
        original_converter = straight_bgra_bytes
        seen_threads = []
        gui_thread = current_thread().name

        def traced_converter(image):
            seen_threads.append(current_thread().name)
            return original_converter(image)

        for scale in (0.5, 1.0, 1.5):
            with self.subTest(scale=scale):
                baseline = NativeRasterCache(
                    self.scene, bands, 2,
                    optimizations=NativeGpuOptimizations.for_profile("accelerated"),
                )
                parallel = NativeRasterCache(
                    self.scene, bands, 2,
                    optimizations=NativeGpuOptimizations.for_profile("cpu_parallel"),
                )
                try:
                    expected = []
                    generated = []
                    with patch(
                        "app.preview.native_canvas_layer_packets.straight_bgra_bytes",
                        side_effect=traced_converter,
                    ), patch.object(
                        CanvasSnapshot, "capture_track",
                        wraps=CanvasSnapshot.capture_track,
                    ) as captured:
                        for seconds in (0.0, 0.3, 0.8):
                            kw = dict(
                                elapsed_seconds=seconds,
                                output_scale=scale,
                                playlist_duration_seconds=2,
                            )
                            expected.append(capture_native_canvas_track_frame(
                                self.scene, self.track, bands,
                                raster_cache=baseline, **kw,
                            ))
                            generated.append(capture_native_canvas_track_frame(
                                self.scene, self.track, bands,
                                raster_cache=parallel, **kw,
                            ))
                        self.assertTrue(all(
                            isinstance(frame, DeferredNativeCanvasFrame)
                            for frame in generated
                        ))
                        actual = [frame.resolve() for frame in generated]
                    self.assertEqual(actual, expected)
                    self.assertEqual(parallel.rasterizations, baseline.rasterizations)
                    self.assertEqual(parallel.hits, baseline.hits)
                    self.assertEqual(parallel.compact_band_captures,
                                     baseline.compact_band_captures)
                    self.assertEqual(parallel.compact_canvas_bytes_saved,
                                     baseline.compact_canvas_bytes_saved)
                    self.assertEqual(parallel.parallel_bgra_submissions, 3)
                    self.assertGreaterEqual(parallel.parallel_bgra_peak_workers, 1)
                    self.assertLessEqual(parallel.parallel_bgra_peak_workers, 2)
                    self.assertGreater(parallel.parallel_bgra_work_seconds, 0)
                    self.assertTrue(all(
                        call.kwargs.get("band_source_items") is not None
                        for call in captured.call_args_list
                    ))
                finally:
                    parallel.clear()
                    baseline.clear()
        self.assertTrue(any(n.startswith("mms-bgra_") for n in seen_threads))
        self.assertIn(gui_thread, seen_threads)
        self.assertFalse(any(
            t.name.startswith("mms-bgra_") for t in active_threads()
        ))

    def test_cpu_parallel_converts_audio_reactive_overlay_without_moving_gpu_transforms(self):
        # Audio-reactive GPU images should use the same CPU conversion pool;
        # pixel data and subpixel transform remain unchanged.
        base = NativeCanvasFrame(
            128, 128, (NativeCanvasBgraLayer(
                "base", 128, 128, bytes((5, 8, 11, 255)) * (128 * 128),
            ),),
        )
        image = QImage(20, 30, QImage.Format.Format_ARGB32)
        image.fill(QColor(220, 90, 40, 128))
        stack = DynamicStack(
            ((None, None),), (("canvas", 0), ("dynamic", 0)), ("reactive",),
        )
        rendered = [(SimpleNamespace(x=17.5, y=21.25, rotation=23.0), image)]
        expected = interleave_dynamic_layers(
            base, stack, rendered, seconds=0.5, gpu_affine=True,
        )
        cache = NativeRasterCache(
            self.scene, stack.bands, 2,
            optimizations=NativeGpuOptimizations.for_profile("cpu_parallel"),
        )
        try:
            generated = interleave_dynamic_layers(
                base, stack, rendered, seconds=0.5, gpu_affine=True,
                raster_cache=cache,
            )
            self.assertIsInstance(generated, DeferredNativeCanvasFrame)
            self.assertEqual(generated.resolve(), expected)
            self.assertEqual(cache.parallel_bgra_submissions, 1)
        finally:
            cache.clear()

    def test_parallel_cpu_conversion_failure_propagates_without_silent_fallback(self):
        self.add(Source(SourceType.TEXT, "Clock", text="%current_time%",
                        width=128, height=128, z_index=0))
        bands = ((None, None),)
        cache = NativeRasterCache(
            self.scene, bands, 2,
            optimizations=NativeGpuOptimizations.for_profile("cpu_parallel"),
        )
        try:
            with patch(
                "app.preview.native_canvas_layer_packets.straight_bgra_bytes",
                side_effect=ValueError("broken pixel conversion"),
            ):
                deferred = self.capture(bands, 0.3, cache)
                self.assertIsInstance(deferred, DeferredNativeCanvasFrame)
                with self.assertRaisesRegex(ValueError, "broken pixel conversion"):
                    deferred.resolve()
        finally:
            cache.clear()
        self.assertFalse(any(t.name.startswith("mms-bgra_") for t in active_threads()))

    def test_cpu_parallel_opt_in_does_not_override_existing_accelerated_profile(self):
        self.add(Source(SourceType.TEXT, "Clock", text="%current_time%",
                        width=128, height=128, z_index=0))
        bands = ((None, None),)
        with patch.dict(os.environ, {"PLAYLIST_CANVAS_NATIVE_PARALLEL_BGRA": "1"}):
            previous = NativeRasterCache(
                self.scene, bands, 2,
                optimizations=NativeGpuOptimizations.for_profile("accelerated"),
            )
        with patch.dict(os.environ, {"PLAYLIST_CANVAS_NATIVE_PARALLEL_BGRA": "0"}):
            experiment = NativeRasterCache(
                self.scene, bands, 2,
                optimizations=NativeGpuOptimizations.for_profile("cpu_parallel"),
            )
        try:
            self.assertFalse(previous.parallel_bgra_enabled)
            self.assertTrue(experiment.parallel_bgra_enabled)
            self.assertEqual(self.capture(bands, .5, previous),
                             self.capture(bands, .5, experiment).resolve())
        finally:
            previous.clear()
            experiment.clear()

    def test_native_frozen_lyric_settings_match_uncached_pixels(self):
        # Production-native export owns a detached project and may reuse the
        # resolved advanced-lyrics configuration across frames, not pixels.
        source = Source(
            SourceType.LYRICS, "Karaoke", x=15, y=16,
            width=105, height=85, font_size=21,
            subtitle_advanced_categories=["layout", "styles"],
            subtitle_advanced_settings={
                "subtitle_context_lines": 2,
                "subtitle_next_lines": 2,
                "subtitle_line_spacing": 18.0,
            },
        )
        self.add(source)
        item = next(item for item in self.scene.items() if isinstance(item, SourceItem))
        bands = ((None, None),)
        original = [self.capture(bands, i / 60) for i in range(3)]
        cache = NativeRasterCache(self.scene, bands, 2)
        original_method = Source.resolved_lyrics
        resolutions = []

        def counted(obj):
            if obj is source:
                resolutions.append(True)
            return original_method(obj)

        with patch.object(Source, "resolved_lyrics", counted):
            native = [self.capture(bands, i / 60, cache) for i in range(3)]
        self.assertEqual(native, original)
        self.assertEqual(cache.rasterizations, 3)
        self.assertEqual(len(resolutions), 1)
        self.assertIs(item.source, source)
        self.assertEqual(source.subtitle_context_lines, 1)
        self.assertEqual(len(cache.frozen_lyric_settings_cache), 1)
        cache.clear()
        self.assertEqual(cache.frozen_lyric_settings_cache, {})

    def test_indexed_overlapping_lyrics_match_uncached_frames(self):
        self.add(Source(SourceType.LYRICS, "Lyrics", width=128, height=128, font_size=16,
                        subtitle_overlap_mode="stack", subtitle_animation="none",
                        subtitle_fade_in=0.2, subtitle_fade_out=0.1))
        self.track.lyrics = [
            {"start": 0.1, "end": 1.5, "text": "First"},
            {"start": 0.4, "end": 0.8, "text": "Second"},
            {"start": 1.6, "end": 1.9, "text": "Last"},
        ]
        bands = ((None, None),)
        cache = NativeRasterCache(self.scene, bands, 2)
        self.addCleanup(cache.clear)
        frames = set()
        for t in (0, 0.15, 0.5, 0.7995, 1.1, 1.55, 1.7, 0.6):
            expected = self.capture(bands, t).layers[0].pixels
            actual = self.capture(bands, t, cache)
            self.assertEqual(bytes(actual.layers[0].pixels), expected)
            frames.add(bytes(expected))
        self.assertGreater(len(frames), 2)

    def test_band_source_items_precomputed_in_z_order_without_leaking_sources(self):
        bottom = Source(SourceType.SHAPE, "Bottom", width=128, height=128, z_index=0)
        top = Source(SourceType.TEXT, "Top", width=80, height=60, z_index=3)
        self.add(bottom)
        self.add(top)
        bands = ((None, 1), (2, None))
        cache = NativeRasterCache(self.scene, bands, 2)
        self.assertEqual(
            tuple(tuple(item.source.name for item in items) for items in cache.band_source_items),
            (("Bottom",), ("Top",)),
        )
        with patch.object(CanvasSnapshot, "capture_track", wraps=CanvasSnapshot.capture_track) as capture:
            result = self.capture(bands, 0.25, cache)
        self.assertEqual(len(result.layers), 2)
        self.assertEqual(capture.call_count, 2)
        self.assertEqual(
            tuple(tuple(item.source.name for item in call.kwargs["band_source_items"])
                  for call in capture.call_args_list),
            (("Bottom",), ("Top",)),
        )

    def test_explicit_gui_profile_overrides_legacy_experiment_environment(self):
        self.add(Source(SourceType.SHAPE, "Base", width=128, height=128))
        with patch.dict(os.environ, {
            "PLAYLIST_CANVAS_NATIVE_PARTIAL_BANDS": "1",
            "PLAYLIST_CANVAS_NATIVE_COMPACT_BANDS": "1",
        }):
            safe = NativeRasterCache(
                self.scene, ((None, None),), 2,
                optimizations=NativeGpuOptimizations.for_profile("standard"),
            )
            fast = NativeRasterCache(
                self.scene, ((None, None),), 2,
                optimizations=NativeGpuOptimizations.for_profile("accelerated"),
            )
        self.assertFalse(safe.partial_band_enabled)
        self.assertFalse(safe.compact_band_enabled)
        self.assertTrue(fast.partial_band_enabled)
        self.assertTrue(fast.compact_band_enabled)

    def test_opt_in_partial_transparent_band_preserves_unchanged_native_packets(self):
        # 0.5 output scale exercises otherwise misaligned original bounds.
        self.add(Source(
            SourceType.SHAPE, "Opaque base", width=128, height=128, z_index=0,
        ))
        clock = Source(
            SourceType.TEXT, "Moving clock", text="%current_time%",
            x=32, y=31, width=68, height=35, font_size=20, z_index=2,
        )
        clock.shadow.enabled = True
        clock.shadow.offset_x = 3.0
        clock.shadow.offset_y = 2.0
        clock.shadow.blur_radius = 8.0
        self.add(clock)
        bands = ((None, 0), (2, None))

        def run(active, scale):
            with patch.dict(os.environ, {
                "PLAYLIST_CANVAS_NATIVE_PARTIAL_BANDS": "1" if active else "0",
            }):
                cache = NativeRasterCache(self.scene, bands, 2)
            frames = [
                capture_native_canvas_track_frame(
                    self.scene, self.track, bands, elapsed_seconds=seconds,
                    playlist_duration_seconds=2, output_scale=scale, raster_cache=cache,
                )
                for seconds in (0, 0.5, 1.0)
            ]
            return frames, cache

        for scale in (0.5, 1.0, 1.5):
            with self.subTest(scale=scale):
                original, baseline = run(False, scale)
                optimized, roi = run(True, scale)
                self.assertEqual(original, optimized)
                self.assertTrue(all(frame.schema == 1 for frame in optimized))
                self.assertTrue(all(frame.layers[0].width == round(128 * scale)
                                    for frame in optimized))
                self.assertEqual(baseline.partial_band_captures, 0)
                self.assertGreater(roi.partial_band_captures, 0)
                self.assertLess(roi.scene_render_source_pixels,
                                roi.full_frame_source_pixels)
                self.assertEqual(roi.rasterizations, baseline.rasterizations)

    def test_compact_roi_v2_packets_are_exactly_the_same_pixels_as_expanded_roi(self):
        # Current implementation expands pixel-aligned transparent crop back
        # to the full-size BGRA plane. Compact mode sends those same pixels,
        # plus an exact integer translation and half-open output clip.
        self.add(Source(
            SourceType.SHAPE, "Opaque background",
            width=128, height=128, z_index=0,
        ))
        text = Source(
            SourceType.TEXT, "Clock", text="%current_time%",
            x=32, y=31, width=68, height=35, font_size=20, z_index=2,
        )
        text.shadow.enabled = True
        text.shadow.offset_x = 3.0
        text.shadow.offset_y = 2.0
        text.shadow.blur_radius = 8.0
        self.add(text)
        bands = ((None, 0), (2, None))

        for scale in (0.5, 1.0, 1.5):
            for elapsed in (0.0, 0.5, 1.0):
                with self.subTest(scale=scale, elapsed=elapsed):
                    with patch.dict(os.environ, {
                        "PLAYLIST_CANVAS_NATIVE_PARTIAL_BANDS": "1",
                        "PLAYLIST_CANVAS_NATIVE_COMPACT_BANDS": "0",
                    }):
                        expanded_cache = NativeRasterCache(self.scene, bands, 2)
                    with patch.dict(os.environ, {
                        "PLAYLIST_CANVAS_NATIVE_PARTIAL_BANDS": "1",
                        "PLAYLIST_CANVAS_NATIVE_COMPACT_BANDS": "1",
                    }):
                        compact_cache = NativeRasterCache(self.scene, bands, 2)
                    kw = dict(
                        elapsed_seconds=elapsed,
                        playlist_duration_seconds=2,
                        output_scale=scale,
                    )
                    expanded = capture_native_canvas_track_frame(
                        self.scene, self.track, bands,
                        raster_cache=expanded_cache, **kw,
                    )
                    compact = capture_native_canvas_track_frame(
                        self.scene, self.track, bands,
                        raster_cache=compact_cache, **kw,
                    )
                    self.assertEqual(compact.schema, 2)
                    self.assertEqual(compact.layers[0], expanded.layers[0])
                    self.assertEqual(len(compact.layers), len(expanded.layers))
                    full = expanded.layers[1]
                    small = compact.layers[1]
                    self.assertLess(len(small.pixels), len(full.pixels))
                    self.assertEqual(small.inverse_transform[:4], (1, 0, 0, 1))
                    x, y, right, bottom = small.clip
                    self.assertEqual(small.inverse_transform[4:], (-x, -y))
                    self.assertEqual((right - x, bottom - y), (small.width, small.height))

                    restored = bytearray(len(full.pixels))
                    for row in range(small.height):
                        dest = ((y + row) * full.width + x) * 4
                        src = row * small.width * 4
                        restored[dest:dest + small.width * 4] = small.pixels[
                            src:src + small.width * 4
                        ]
                    # Compare every BGRA byte including transparent pixels.
                    self.assertEqual(bytes(restored), full.pixels)
                    self.assertEqual(compact_cache.compact_band_captures, 1)
                    self.assertEqual(
                        compact_cache.compact_canvas_bytes_saved,
                        len(full.pixels) - len(small.pixels),
                    )
                    self.assertLess(
                        sum(len(chunk) for chunk in frame_chunks(compact, 0)),
                        sum(len(chunk) for chunk in frame_chunks(expanded, 0)),
                    )

    def test_compact_roi_requires_partial_mode_and_full_overlays_fall_back(self):
        self.add(Source(SourceType.SHAPE, "Base", width=128, height=128, z_index=0))
        self.add(Source(SourceType.SHAPE, "Full", width=128, height=128, z_index=2))
        bands = ((None, 0), (2, None))
        for partial in ("0", "1"):
            with patch.dict(os.environ, {
                "PLAYLIST_CANVAS_NATIVE_PARTIAL_BANDS": partial,
                "PLAYLIST_CANVAS_NATIVE_COMPACT_BANDS": "1",
            }):
                cache = NativeRasterCache(self.scene, bands, 2)
            frame = capture_native_canvas_track_frame(
                self.scene, self.track, bands, elapsed_seconds=0,
                raster_cache=cache,
            )
            self.assertEqual(frame.schema, 1)
            self.assertEqual(cache.compact_band_captures, 0)
            self.assertEqual(cache.compact_canvas_bytes_saved, 0)
            self.assertFalse(any(layer.inverse_transform for layer in frame.layers))

    def test_lyric_band_trims_only_transparent_pixels_after_paint(self):
        self.add(Source(SourceType.SHAPE, "Base", width=128, height=128, z_index=0))
        lyrics = Source(
            SourceType.LYRICS, "Lyrics", x=40, y=24, width=60, height=76,
            rotation=7, font_size=16, z_index=2, text_stroke_width=2,
            subtitle_karaoke_enabled=True, subtitle_previous_blur=3.5,
        )
        lyrics.shadow.enabled = True
        self.add(lyrics)
        self.track.lyrics = [
            {"start": 0.0, "end": 0.7, "text": "첫 줄"},
            {"start": 0.7, "end": 2.0, "text": "둘째 줄",
             "words": [{"start": 0.7, "end": 1.7, "text": "둘째 줄"}]},
        ]
        bands = ((None, 0), (2, None))
        automatic = NativeRasterCache(self.scene, bands, 2, optimizations=replace(
            NativeGpuOptimizations.for_profile("automatic"), gpu_paint_recorder=False))
        self.addCleanup(automatic.clear)
        optimizations = NativeGpuOptimizations(
            partial_bands=True, compact_bands=True, trim_transparent_bands=True,
        )
        cache = NativeRasterCache(self.scene, bands, 2, optimizations=optimizations)
        self.addCleanup(cache.clear)

        for elapsed in (0.4, 0.75, 1.4):
            with self.subTest(elapsed=elapsed):
                original = self.capture(bands, elapsed).layers[1]
                automatic_frame = self.capture(bands, elapsed, automatic)
                if isinstance(automatic_frame, DeferredNativeCanvasFrame):
                    automatic_frame = automatic_frame.resolve()
                auto_layer = automatic_frame.layers[1]
                self.assertTrue(auto_layer.premultiplied)
                self.assertEqual(
                    (auto_layer.width, auto_layer.height, auto_layer.clip, auto_layer.inverse_transform),
                    (original.width, original.height, original.clip, original.inverse_transform),
                )
                premul_img = QImage(
                    bytes(auto_layer.pixels), auto_layer.width, auto_layer.height,
                    auto_layer.width * 4, QImage.Format.Format_ARGB32_Premultiplied,
                )
                self.assertEqual(straight_bgra_bytes(premul_img), bytes(original.pixels))
                compact = self.capture(bands, elapsed, cache).layers[1]
                self.assert_compact_layer_pixels(compact, original)
        self.assertEqual(cache.partial_band_captures, 0)
        self.assertEqual(cache.compact_band_captures, 3)
        self.assertGreater(cache.compact_canvas_bytes_saved, 0)
        cost = cache.alpha_trim_band_timing["layer:0"]
        self.assertEqual(cost["attempts"], 3)
        self.assertEqual(cost["cropped"], 3)
        self.assertEqual(cost["source_bytes"], 3 * 128 * 128 * 4)
        self.assertLess(cost["candidate_bytes"], cost["source_bytes"])
        self.assertGreaterEqual(cost["scan_seconds"], 0)
        self.assertGreaterEqual(cost["copy_seconds"], 0)
        self.assertEqual(automatic.alpha_trim_band_timing, {})

    def test_opt_in_partial_band_does_not_crop_full_screen_or_opaque_base(self):
        self.add(Source(SourceType.SHAPE, "Base", width=128, height=128, z_index=0))
        self.add(Source(SourceType.SHAPE, "Full overlay", width=128, height=128, z_index=2))
        bands = ((None, 0), (2, None))
        with patch.dict(os.environ, {"PLAYLIST_CANVAS_NATIVE_PARTIAL_BANDS": "1"}):
            cache = NativeRasterCache(self.scene, bands, 2)
        native = capture_native_canvas_track_frame(
            self.scene, self.track, bands, elapsed_seconds=0,
            raster_cache=cache,
        )
        original = capture_native_canvas_track_frame(
            self.scene, self.track, bands, elapsed_seconds=0,
        )
        self.assertEqual(native, original)
        self.assertEqual(cache.partial_band_captures, 0)
        self.assertEqual(cache.scene_render_source_pixels,
                         cache.full_frame_source_pixels)

    def test_mixed_bands_split_and_dynamic_clock_never_freezes(self):
        sources = [Source(SourceType.SHAPE, "Static", width=128, height=128, z_index=0),
                   Source(SourceType.PROGRESS_BAR, "Clock", progress_mode="track", z_index=2,
                          width=128, height=90)]
        for source in sources:
            self.add(source)
        project = ProjectDocument(canvas=CanvasSettings(128, 128), sources=sources)
        stack = split_resident_bands(self.scene, build_dynamic_stack(project, 1), 2)
        self.assertEqual(len(stack.bands), 2)
        self.assertEqual(stack.order, (("canvas", 0), ("canvas", 1)))
        cache = NativeRasterCache(self.scene, stack.bands, 2)
        first = self.capture(stack.bands, 0, cache)
        second = self.capture(stack.bands, 1, cache)
        self.assertEqual(first.layers[0], second.layers[0])
        self.assertTrue(first.layers[1].pixels != second.layers[1].pixels, "clock pixels must advance")
        self.assertEqual(cache.rasterizations, 3)
        self.assertEqual(cache.hits, 1)

    def test_equal_z_and_stream_bound_keep_original_order(self):
        sources = [Source(SourceType.SHAPE if i % 2 == 0 else SourceType.TIME,
                          str(i), z_index=i, width=128, height=128) for i in range(20)]
        sources.append(Source(SourceType.TIME, "Same Z", z_index=0))
        for source in sources:
            self.add(source)
        project = ProjectDocument(sources=sources)
        stack = split_resident_bands(self.scene, build_dynamic_stack(project, 1), 2)
        self.assertLessEqual(len(stack.bands), 8)
        cache = NativeRasterCache(self.scene, stack.bands, 2)
        self.assertNotIn("base", cache.keys)
        for i, band in enumerate(stack.bands):
            if i:
                self.assertGreater(band[0], stack.bands[i - 1][1])

    def test_new_export_never_reuses_prior_project_pixels(self):
        source = Source(SourceType.TEXT, "Label", text="Old", width=128, height=128)
        self.add(source)
        old = self.capture(((None, None),), 0, NativeRasterCache(self.scene, ((None, None),), 2))
        source.text = "New longer label"
        new = self.capture(((None, None),), 0, NativeRasterCache(self.scene, ((None, None),), 2))
        self.assertTrue(old.layers[0].pixels != new.layers[0].pixels, "new export must repaint changed text")
