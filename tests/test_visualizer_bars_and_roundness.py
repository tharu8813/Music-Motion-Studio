"""Tests for size-dependent visualizer bar limits and adjustable bar end roundness."""

from __future__ import annotations

import unittest

import numpy as np
from PySide6.QtCore import QRectF
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication

from app.inspector.source_inspector import SourceInspector
from app.models.source import Source, SourceType
from app.renderer.ffmpeg_renderer import VisualizerOverlay
from app.renderer.native_bar_layers import _bar_rects, supports_native_bars
from app.renderer.native_radial_layers import supports_native_radial
from app.renderer.python_visualizer import PythonVisualizerRenderer
from app.services.source_store import SourceStore
from app.utils.i18n import Translator
from app.utils.visualizer_geometry import (
    VISUALIZER_BASE_MAX_BARS,
    VISUALIZER_MAX_BARS,
    visualizer_max_bars,
)
from app.utils.visualizer_paint import VISUALIZER_ROUNDNESS_STYLES, draw_visualizer_content


def _render_visualizer(
    style: str, *, width: int = 160, height: int = 120, levels: list[float],
    roundness: float = 1.0, line_width: float = 16.0, inner_radius: float = 0.4,
) -> QImage:
    image = QImage(width, height, QImage.Format.Format_ARGB32)
    image.fill(0)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    draw_visualizer_content(
        painter, QRectF(0, 0, width, height), levels,
        style=style, color=QColor("#FFFFFF"), line_width=line_width,
        inner_radius=inner_radius, roundness=roundness,
    )
    painter.end()
    return image


class VisualizerBarsAndRoundnessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def test_visualizer_max_bars_scales_with_element_size_and_style(self) -> None:
        # Small elements keep the legacy 96-bar ceiling for backward compatibility.
        self.assertEqual(visualizer_max_bars(120, 60, 1.0, "bars"), VISUALIZER_BASE_MAX_BARS)
        self.assertEqual(visualizer_max_bars(100, 100, 1.0, "radial"), VISUALIZER_BASE_MAX_BARS)

        # Larger elements unlock proportionally more bars.
        self.assertEqual(visualizer_max_bars(600, 120, 1.0, "bars"), 300)
        self.assertEqual(visualizer_max_bars(600, 120, 2.0, "bars"), 600)
        self.assertGreater(visualizer_max_bars(400, 400, 1.0, "radial"), VISUALIZER_BASE_MAX_BARS)

        # Very large elements are capped at VISUALIZER_MAX_BARS.
        self.assertEqual(visualizer_max_bars(3840, 200, 1.0, "bars"), VISUALIZER_MAX_BARS)
        self.assertEqual(visualizer_max_bars(3000, 3000, 1.0, "radial"), VISUALIZER_MAX_BARS)

    def test_source_round_trip_accepts_high_bar_counts_and_roundness(self) -> None:
        source = Source(
            SourceType.AUDIO_VISUALIZER, "Wide Viz",
            width=1600, height=160, visualizer_bars=320, visualizer_roundness=0.25,
        )
        restored = Source.from_dict(source.to_dict())
        self.assertEqual(restored.visualizer_bars, 320)
        self.assertAlmostEqual(restored.visualizer_roundness, 0.25)

        with self.assertRaises(ValueError):
            Source.from_dict(source.to_dict() | {"visualizer_bars": VISUALIZER_MAX_BARS + 1})
        with self.assertRaises(ValueError):
            Source.from_dict(source.to_dict() | {"visualizer_roundness": 1.2})
        with self.assertRaises(ValueError):
            Source.from_dict(source.to_dict() | {"visualizer_roundness": -0.1})

    def test_inspector_updates_bar_spin_maximum_with_size_and_preserves_existing_value(self) -> None:
        store = SourceStore()
        inspector = SourceInspector(store, Translator())
        self.addCleanup(inspector.deleteLater)
        self.addCleanup(inspector.close)

        viz = Source(SourceType.AUDIO_VISUALIZER, "Viz", width=160, height=100, visualizer_bars=32)
        store.replace([viz])
        store.select(viz.id)

        bars_spin = inspector.visualizer.widgets["visualizer_bars"]
        self.assertEqual(bars_spin.maximum(), VISUALIZER_BASE_MAX_BARS)

        # Growing width unlocks higher bar counts immediately.
        inspector.width_spin.setValue(1000)
        self.assertEqual(bars_spin.maximum(), 500)
        bars_spin.setValue(350)
        self.assertEqual(viz.visualizer_bars, 350)

        # Shrinking width does not silently destroy an existing higher bar count.
        inspector.width_spin.setValue(300)
        self.assertEqual(viz.visualizer_bars, 350)
        self.assertEqual(bars_spin.value(), 350)
        self.assertEqual(bars_spin.maximum(), 350)

    def test_inspector_roundness_visibility_matches_style(self) -> None:
        store = SourceStore()
        inspector = SourceInspector(store, Translator())
        self.addCleanup(inspector.deleteLater)
        self.addCleanup(inspector.close)

        viz = Source(SourceType.AUDIO_VISUALIZER, "Viz", visualizer_style="bars")
        store.replace([viz])
        store.select(viz.id)
        self.assertTrue(inspector._field_visibility["visualizer_roundness"])

        roundness_spin = inspector.visualizer.widgets["visualizer_roundness"]
        roundness_spin.setValue(0.35)
        self.assertAlmostEqual(viz.visualizer_roundness, 0.35)

        style_combo = inspector.visualizer.widgets["visualizer_style"]
        style_combo.setCurrentIndex(style_combo.findData("wave"))
        self.assertFalse(inspector._field_visibility["visualizer_roundness"])

        style_combo.setCurrentIndex(style_combo.findData("radial"))
        self.assertTrue(inspector._field_visibility["visualizer_roundness"])

    def test_bar_roundness_visibly_changes_corners_across_rounded_styles(self) -> None:
        levels = [0.95, 0.85, 0.9, 0.8]
        for style in sorted(VISUALIZER_ROUNDNESS_STYLES):
            with self.subTest(style=style):
                square = _render_visualizer(style, levels=levels, roundness=0.0)
                rounded = _render_visualizer(style, levels=levels, roundness=1.0)
                self.assertNotEqual(square.constBits().tobytes(), rounded.constBits().tobytes())

    def test_high_bar_count_renders_and_gates_native_gpu_paths_safely(self) -> None:
        overlay_bars = VisualizerOverlay(
            0, 0, 1200, 160, "bars", "#FFFFFF", bar_count=256, roundness=0.0,
        )
        self.assertTrue(supports_native_bars(overlay_bars, 1920, 1080))
        levels = np.full(256, 0.8, dtype=np.float32)
        rects = _bar_rects(
            1200.0, 160.0, levels,
            style="bars", base_color=QColor("#FFFFFF"), spectrum_colors=(),
            flip_horizontal=False, flip_vertical=False, left=0, top=0, roundness=0.0,
        )
        self.assertEqual(len(rects), 256)
        self.assertTrue(all(radius == 0.0 for *_coords, radius, _rgba in rects))

        # LED with 120 bars can exceed 768 GPU rects, so it falls back cleanly to Qt.
        overlay_led = VisualizerOverlay(0, 0, 1200, 160, "led", "#FFFFFF", bar_count=120)
        self.assertFalse(supports_native_bars(overlay_led, 1920, 1080))

        # Radial with >96 bars or roundness < 1.0 falls back cleanly to Qt.
        radial_round = VisualizerOverlay(0, 0, 400, 400, "radial", "#FFFFFF", bar_count=64, roundness=1.0)
        radial_square = VisualizerOverlay(0, 0, 400, 400, "radial", "#FFFFFF", bar_count=64, roundness=0.2)
        radial_dense = VisualizerOverlay(0, 0, 400, 400, "radial", "#FFFFFF", bar_count=160, roundness=1.0)
        self.assertTrue(supports_native_radial(radial_round, 1920, 1080))
        self.assertFalse(supports_native_radial(radial_square, 1920, 1080))
        self.assertFalse(supports_native_radial(radial_dense, 1920, 1080))

        # PythonVisualizerRenderer handles >96 bars without truncating to 96.
        processed = PythonVisualizerRenderer.process_level_sequence(
            np.full((2, 256), 0.5, dtype=np.float32), overlay_bars, 256, fps=60,
        )
        self.assertEqual(processed.shape, (2, 256))
        image = PythonVisualizerRenderer.preview_image(600, 80, overlay_bars, levels, 0, processed=True)
        self.assertEqual((image.width(), image.height()), (600, 80))


if __name__ == "__main__":
    unittest.main()
