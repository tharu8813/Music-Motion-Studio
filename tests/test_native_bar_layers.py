"""Tests for GPU bar-visualizer packet generation and schema 7 validation."""
from __future__ import annotations

import os
from struct import Struct
from threading import Event
import unittest

import numpy as np

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QColor

from app.preview.native_canvas_layer_packets import (
    NativeCanvasBgraLayer, NativeCanvasFrame, NativeCanvasRoundedRectLayer,
)
from app.renderer.ffmpeg_renderer import VisualizerOverlay
from app.renderer.native_bar_layers import GPU_BAR_STYLES, bar_layers, supports_native_bars
from app.renderer.native_parallel_frames import _LAYER_TYPES


_RECT = Struct("<fffffI")


def _make_overlay(**overrides) -> VisualizerOverlay:
    base = dict(
        kind="visualizer",
        style="center",
        x=10,
        y=20,
        width=200,
        height=100,
        bar_count=8,
        color="#336699",
        opacity=0.8,
        line_width=3.0,
        flip_horizontal=False,
        flip_vertical=False,
        rotation=0.0,
        mask_shape="none",
        frame_width=0.0,
        animation_in="none",
        animation_out="none",
        loop_motion="none",
        keyframe_binding=None,
        timeline_start=0.0,
        timeline_duration=0.0,
        personal_colors=(),
    )
    base.update(overrides)
    return VisualizerOverlay(**base)


class NativeBarLayerTests(unittest.TestCase):
    def test_supports_native_bars_gates_styles_and_transforms(self):
        for style in GPU_BAR_STYLES:
            self.assertTrue(supports_native_bars(_make_overlay(style=style), 1920, 1080), style)
        self.assertTrue(supports_native_bars(
            _make_overlay(flip_horizontal=True, flip_vertical=True, animation_in="fade", animation_out="fade"),
            1920, 1080,
        ))
        for bad in (
            dict(kind="waveform"),
            dict(style="radial"),
            dict(style="line"),
            dict(style="wave"),
            dict(style="arc"),
            dict(rotation=15.0),
            dict(mask_shape="circle"),
            dict(frame_width=2.0),
            dict(loop_motion="pulse"),
            dict(animation_in="slide_up"),
            dict(keyframe_binding=object()),
        ):
            self.assertFalse(supports_native_bars(_make_overlay(**bad), 1920, 1080), str(bad))

    def test_bar_layers_geometry_flip_fade_and_personal_colors(self):
        levels = np.full((4, 24), 0.5, dtype=np.float32)
        overlay = _make_overlay(
            style="center", flip_vertical=True, opacity=0.7,
            animation_in="fade", animation_in_duration=1.0,
            personal_colors=("#112233", "#445566"),
        )
        windows = ((0.0, 1.0),)
        cancel = Event()
        frames = list(bar_layers(
            overlay, levels, 0, 2, windows, cancel, output_size=(400, 300), step=1,
        ))
        self.assertEqual(len(frames), 4)
        self.assertIsInstance(frames[0], NativeCanvasRoundedRectLayer)
        self.assertEqual(frames[0].opacity, 0.0)  # frame 0 fade-in starts at 0
        self.assertEqual(frames[0].clip, (10, 20, 210, 120))

        # Frame 1 (t = 0.5s): fade-in is 0.5 -> eased 0.5, personal color 0
        f1 = frames[1]
        self.assertEqual(f1.height, 8)
        self.assertGreater(f1.opacity, 0.3)
        rects = [_RECT.unpack_from(f1.pixels, i * _RECT.size) for i in range(f1.height)]
        expected_rgba = QColor("#112233").rgba()
        for x0, y0, x1, y1, radius, rgba in rects:
            # With flip_vertical=True on center style, bars hang from top edge (y=20)
            self.assertAlmostEqual(y0, 20.0, places=4)
            self.assertGreater(y1, y0)
            self.assertGreater(x1, x0)
            self.assertGreater(radius, 0.0)
            self.assertEqual(rgba, expected_rgba)

    def test_bar_layers_all_styles_produce_valid_schema7_frames(self):
        levels = np.full((2, 16), 0.6, dtype=np.float32)
        base = NativeCanvasBgraLayer("base", 320, 180, b"\x00\x00\x00\xff" * (320 * 180))
        for style in GPU_BAR_STYLES:
            overlay = _make_overlay(style=style, width=160, height=80, bar_count=6)
            layer = next(bar_layers(overlay, levels, 0, 30, (), Event(), output_size=(320, 180)))
            layer = NativeCanvasRoundedRectLayer(
                "layer:0", layer.width, layer.height, layer.pixels, layer.opacity, clip=layer.clip,
            )
            frame = NativeCanvasFrame(320, 180, (base, layer), schema=7)
            self.assertEqual(frame.schema, 7)
            with self.assertRaises(ValueError):
                NativeCanvasFrame(320, 180, (base, layer), schema=6)

    def test_parallel_layer_types_includes_rounded_rects(self):
        self.assertIn("NativeCanvasRoundedRectLayer", _LAYER_TYPES)


if __name__ == "__main__":
    unittest.main()
