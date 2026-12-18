"""Regression tests for preview-vs-export visual parity and optimizations."""

from __future__ import annotations

import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PySide6.QtCore import QRectF, QSize
from PySide6.QtGui import QImage
from PySide6.QtMultimedia import QVideoFrame, QVideoFrameFormat
from PySide6.QtWidgets import QApplication

from app.canvas.live_canvas import CanvasScene
from app.canvas.source_item import SourceItem
from app.dialogs.export_preview_dialog import ExportPreviewDialog
from app.models.playlist import PlaylistTrack
from app.models.source import Source, SourceType
from app.preview.overlay_frame_cache import OverlayFrameCache
from app.preview.overlay_frame_worker import render_overlay_frame
from app.renderer.ffmpeg_renderer import VisualizerOverlay
from app.renderer.python_visualizer import PythonVisualizerRenderer
from app.utils.i18n import Translator


def _alpha_fraction(image: QImage) -> float:
    rgba = image.convertToFormat(QImage.Format.Format_RGBA8888)
    buf = np.frombuffer(rgba.constBits(), dtype=np.uint8).reshape(rgba.height(), rgba.width(), 4)
    return float((buf[:, :, 3].astype(np.float32) / 255.0).mean())


class PreviewExportParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def test_downscaled_preview_overlay_preserves_export_proportions(self) -> None:
        overlay = VisualizerOverlay(
            x=0, y=0, width=400, height=200,
            style="line", color="#38BDF8",
            kind="waveform", effect_style="line",
            line_width=6.0,
            frame_width=8.0, frame_color="#FFFFFF", frame_inset=4.0,
        )
        waveform = np.sin(np.linspace(0.0, 4.0 * np.pi, 64, dtype=np.float32)).reshape(1, 64) * 0.8
        analysis = {
            "levels": np.full((1, 32), 0.5, dtype=np.float32),
            "waveform": waveform,
            "processed": (waveform,),
        }

        export_img = render_overlay_frame(0, 60, (overlay,), (0,), analysis, render_scale=1.0)[0]
        balanced_img = render_overlay_frame(0, 60, (overlay,), (0,), analysis, render_scale=0.55)[0]
        adaptive_img = render_overlay_frame(0, 60, (overlay,), (0,), analysis, render_scale=0.35)[0]

        self.assertEqual((export_img.width(), export_img.height()), (400, 200))
        self.assertEqual((balanced_img.width(), balanced_img.height()), (220, 110))
        self.assertEqual((adaptive_img.width(), adaptive_img.height()), (140, 70))

        # Proportional coverage should remain close to export rather than
        # swelling 1.8x-3x thicker due to unscaled line_width / frame_width.
        export_cov = _alpha_fraction(export_img)
        balanced_cov = _alpha_fraction(balanced_img)
        adaptive_cov = _alpha_fraction(adaptive_img)
        self.assertGreater(export_cov, 0.05)
        self.assertLess(abs(balanced_cov - export_cov), 0.03)
        self.assertLess(abs(adaptive_cov - export_cov), 0.04)

    def test_level_meter_ballistics_match_across_preview_and_export_fps(self) -> None:
        overlay = VisualizerOverlay(
            x=0, y=0, width=80, height=200,
            style="led", color="#22C55E",
            kind="level_meter",
            level_meter_attack=0.45,
            level_meter_release=0.12,
            level_meter_peak_hold=0.25,
            level_meter_peak_decay=0.8,
        )
        # Step up for 0.5s then drop to 0 for 0.5s.
        def build_signal(fps: int) -> np.ndarray:
            n = fps
            sig = np.zeros((n, 2), dtype=np.float32)
            sig[: n // 2, :] = 0.6
            return sig

        levels_60, _ = PythonVisualizerRenderer.process_meter_sequence(build_signal(60), overlay, fps=60)
        levels_30, _ = PythonVisualizerRenderer.process_meter_sequence(build_signal(30), overlay, fps=30)
        levels_24, _ = PythonVisualizerRenderer.process_meter_sequence(build_signal(24), overlay, fps=24)

        # Compare at t = 0.1s (rising) and t = 0.7s (falling).
        for seconds in (0.1, 0.7):
            v60 = float(levels_60[round(seconds * 60), 0])
            v30 = float(levels_30[round(seconds * 30), 0])
            v24 = float(levels_24[round(seconds * 24), 0])
            self.assertAlmostEqual(v30, v60, delta=0.06)
            self.assertAlmostEqual(v24, v60, delta=0.08)

    def test_particle_time_offset_aligns_per_track_preview_with_global_export(self) -> None:
        overlay = VisualizerOverlay(
            x=0, y=0, width=200, height=200,
            style="neon", color="#FFFFFF",
            kind="particles", effect_style="neon",
            density=30, speed=1.2, particle_seed=42,
        )
        analysis = {
            "levels": np.zeros((1000, 16), dtype=np.float32),
            "waveform": np.zeros((1000, 32), dtype=np.float32),
        }
        # Global t = 11.0s at 60 FPS -> frame 660.
        export_img = render_overlay_frame(660, 60, (overlay,), (0,), analysis, render_scale=1.0)[0]
        # Track-local elapsed = 1.0s (frame 60) with track start offset 10.0s.
        preview_img = render_overlay_frame(
            60, 60, (overlay,), (0,), analysis,
            render_scale=1.0, particle_time_offset=10.0,
        )[0]
        self.assertEqual(preview_img, export_img)

    def test_silent_gap_reverts_personal_color_to_base(self) -> None:
        t1 = PlaylistTrack("a.wav", "A", duration_seconds=5.0)
        t2 = PlaylistTrack("b.wav", "B", duration_seconds=5.0)
        window1 = SimpleNamespace(timeline_start=0.0, timeline_end=5.0)
        window2 = SimpleNamespace(timeline_start=7.0, timeline_end=12.0)
        fake_preview = SimpleNamespace(
            tracks=[t1, t2],
            _compiled_plan=SimpleNamespace(
                presentation=SimpleNamespace(windows=(window1, window2)),
            ),
        )
        self.assertEqual(ExportPreviewDialog._overlay_personal_track_index(fake_preview, t1, 2.0), 0)
        self.assertEqual(ExportPreviewDialog._overlay_personal_track_index(fake_preview, t1, 6.0), -1)
        self.assertEqual(ExportPreviewDialog._overlay_personal_track_index(fake_preview, t2, 8.0), 1)

    def test_paused_preview_renders_exact_overlay_frame_without_missing_flash(self) -> None:
        overlay = VisualizerOverlay(
            x=0, y=0, width=100, height=60, style="bars", color="#22C55E", kind="visualizer",
        )
        analysis = {
            "levels": np.full((10, 16), 0.7, dtype=np.float32),
            "waveform": np.zeros((10, 32), dtype=np.float32),
        }
        cache = OverlayFrameCache()
        requested: list[tuple[int, float]] = []
        fake_preview = SimpleNamespace(
            _active_render_scale=0.55,
            _playing=False,
            _closing=False,
            preview_fps=60,
            _overlay_cache=cache,
            _request_overlay_frames=lambda _tid, fi, _ov, _sig, _an, *, render_scale=1.0, particle_time_offset=0.0: requested.append((fi, render_scale)),
            _overlay_layers_for_frame=lambda tid, fi, sig: cache.layers_for_frame(tid, fi, sig),
        )
        layers = ExportPreviewDialog._resolve_overlay_layers(
            fake_preview, "track-1", 4, (overlay,), (0,), analysis,
        )
        self.assertEqual(len(layers), 1)
        self.assertEqual((layers[0].width(), layers[0].height()), (55, 33))
        self.assertTrue(cache.has_exact_frame("track-1", 4, (0,)))
        self.assertEqual(requested, [(4, 0.55)])

    def test_dynamic_capture_regions_expand_for_blur_and_frame_width(self) -> None:
        scene = CanvasScene()
        scene.set_artboard_size(1280, 720)
        plain = Source(SourceType.TEXT, "Plain", x=300, y=200, width=200, height=100)
        blurred = Source(SourceType.TEXT, "Blurred", x=300, y=200, width=200, height=100, blur=24.0, frame_width=10.0)
        plain_item = SourceItem(plain)
        blurred_item = SourceItem(blurred)
        scene.addItem(plain_item)
        scene.addItem(blurred_item)

        fake_preview = SimpleNamespace(
            scene=scene,
            _dynamic_region_plans={},
            _cached_source_items=[plain_item, blurred_item],
        )
        plain_regions = ExportPreviewDialog._dynamic_capture_regions(fake_preview, {plain.id})
        blurred_regions = ExportPreviewDialog._dynamic_capture_regions(fake_preview, {blurred.id})
        self.assertGreater(blurred_regions[0][1].width(), plain_regions[0][1].width() + 80.0)
        self.assertGreater(blurred_regions[0][1].height(), plain_regions[0][1].height() + 80.0)

    def test_direct_gpu_video_uses_full_native_scale_for_hd_nv12(self) -> None:
        scene = CanvasScene()
        scene.set_artboard_size(1280, 720)
        source = Source(
            SourceType.VIDEO, "Clip", x=0, y=0, width=1280, height=720,
            image_fit_mode="stretch",
        )
        source.shadow.enabled = False
        hd_format = QVideoFrameFormat(QSize(1280, 720), QVideoFrameFormat.PixelFormat.Format_NV12)
        hd_frame = QVideoFrame(hd_format)
        uhd_format = QVideoFrameFormat(QSize(3840, 2160), QVideoFrameFormat.PixelFormat.Format_NV12)
        uhd_frame = QVideoFrame(uhd_format)

        def make_item(frame: QVideoFrame) -> Mock:
            item = Mock()
            item.source = source
            item.video_preview_active = True
            item.video_preview_scale = 0.55
            item.video_preview_frame.return_value = QImage()
            item.video_preview_gpu_frame.return_value = (frame, 7)
            return item

        for frame, expected_scale in ((hd_frame, 1.0), (uhd_frame, 0.55)):
            preview = SimpleNamespace(
                scene=scene,
                gpu_preview_enabled=True,
                gpu_surface=object(),
                _screen_effects=(),
                _active_render_scale=0.55,
                _source_partition_revision=1,
                _cached_canvas_z_counts={source.z_index: 1},
                _cached_video_items=[make_item(frame)],
            )
            ids, layers = ExportPreviewDialog._direct_gpu_video_layers(
                preview, {source.id}, False, 0.0, {},
            )
            self.assertEqual(ids, frozenset({source.id}))
            self.assertEqual(len(layers), 1)
            self.assertAlmostEqual(layers[0][1].native_scale, expected_scale)


if __name__ == "__main__":
    unittest.main()
