"""Pixel and behaviour contract for the Rust Direct3D 11 preview engine."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
from importlib import metadata
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFont, QImage, QPainter
from PySide6.QtWidgets import QApplication

from app.dialogs import export_preview_dialog as dialog_module
from app.dialogs.export_preview_dialog import ExportPreviewDialog, _scene_seconds
from app.preview.native_preview_surface import PreviewEngine, native_preview_available
from app.widgets.playlist_timeline import TIMELINE_SCALE
from scripts import rust_prerequisites as req

WIDTH, HEIGHT = 320, 180


def _pixels(image: QImage) -> np.ndarray:
    data = np.frombuffer(image.constBits(), np.uint8)
    return data.reshape(image.height(), image.bytesPerLine())[:, :image.width() * 4].reshape(
        image.height(), image.width(), 4)[:, :, :3].astype(int)


@unittest.skipIf(PreviewEngine is None, "The preview engine is Windows only")
class PreviewEnginePixelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def engine(self, width: int = WIDTH, height: int = HEIGHT):
        engine = PreviewEngine(0, width, height, 0, 64 * 1024 * 1024)
        self.addCleanup(engine.close)
        deadline = time.monotonic() + 10
        while engine.status()[0] == "starting" and time.monotonic() < deadline:
            time.sleep(0.01)
        state, detail = engine.status()
        if state == "failed":
            self.skipTest(f"No usable Direct3D 11 device: {detail}")
        self.assertEqual(state, "ready")
        return engine

    @staticmethod
    def put(engine, key: int, image: QImage, serial: int = 1) -> None:
        engine.put_image(key, serial, image.width(), image.height(), image.bytesPerLine(),
                         image.format() == QImage.Format.Format_RGB32, image.constBits())

    @staticmethod
    def grab(engine) -> np.ndarray:
        width, height, data = engine.capture()
        return np.frombuffer(data, np.uint8).reshape(height, width, 4)[:, :, :3].astype(int)

    @staticmethod
    def picture() -> tuple[QImage, QImage]:
        base = QImage(WIDTH, HEIGHT, QImage.Format.Format_RGB32)
        base.fill(QColor(30, 90, 160))
        text = QImage(200, 80, QImage.Format.Format_ARGB32_Premultiplied)
        text.fill(Qt.GlobalColor.transparent)
        painter = QPainter(text)
        painter.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.TextAntialiasing)
        painter.setPen(QColor(255, 240, 200, 210))
        painter.setFont(QFont("Arial", 26))
        painter.drawText(text.rect(), Qt.AlignmentFlag.AlignCenter, "Lyrics 09")
        painter.end()
        return base, text

    @staticmethod
    def layer(key, rect, opacity=1.0, rotation=0.0, color=None):
        return key, rect, opacity, rotation, color, False, 0

    def test_whole_pixel_layers_match_qpainter(self) -> None:
        base, text = self.picture()
        engine = self.engine()
        self.put(engine, 1, base)
        self.put(engine, 2, text)
        engine.submit(WIDTH, HEIGHT, [
            self.layer(1, (0, 0, WIDTH, HEIGHT)), self.layer(2, (37, 51, 200, 80), 0.65),
        ])
        expected = QImage(base)
        painter = QPainter(expected)
        painter.setOpacity(0.65)
        painter.drawImage(37, 51, text)
        painter.end()
        self.assertLessEqual(np.abs(self.grab(engine) - _pixels(expected)).max(), 2)

    def test_rotation_turns_the_same_way_as_qpainter(self) -> None:
        base, text = self.picture()
        text.fill(QColor(250, 220, 60))
        engine = self.engine()
        self.put(engine, 1, base)
        self.put(engine, 2, text)
        engine.submit(WIDTH, HEIGHT, [
            self.layer(1, (0, 0, WIDTH, HEIGHT)), self.layer(2, (60, 50, 200, 80), 1.0, 30.0),
        ])
        expected = QImage(base)
        painter = QPainter(expected)
        painter.translate(160, 90)
        painter.rotate(30)
        painter.drawImage(QRectF(-100, -40, 200, 80), text)
        painter.end()
        different = (np.abs(self.grab(engine) - _pixels(expected)).max(axis=2) > 40).mean()
        self.assertLess(different, 0.01)  # Edge pixels only.

    def test_colour_filter_and_transparency(self) -> None:
        image = QImage(WIDTH, HEIGHT, QImage.Format.Format_RGB32)
        image.fill(QColor(200, 60, 20))
        engine = self.engine()
        self.put(engine, 1, image)
        engine.submit(WIDTH, HEIGHT, [
            self.layer(1, (0, 0, WIDTH, HEIGHT), color=(0.0, 1.0, 0.0)),
        ])
        grey = 200 * 0.2126 + 60 * 0.7152 + 20 * 0.0722
        self.assertLessEqual(np.abs(self.grab(engine) - grey).max(), 1.5)

    def test_yuv_planes_ranges_matrices_and_chroma_order(self) -> None:
        y, u, v = 120, 90, 180
        luma = np.full((HEIGHT, WIDTH), y, np.uint8).tobytes()
        for swap in (False, True):
            pair = (v, u) if swap else (u, v)
            chroma = np.tile(np.array(pair, np.uint8), (HEIGHT // 2, WIDTH // 2)).tobytes()
            for full_range in (False, True):
                for matrix, (red, green_u, green_v, blue) in enumerate((
                    (1.5748, 0.187324, 0.468124, 1.8556),
                    (1.4020, 0.344136, 0.714136, 1.7720),
                    (1.4746, 0.164553, 0.571353, 1.8814),
                )):
                    with self.subTest(swap=swap, full_range=full_range, matrix=matrix):
                        engine = self.engine()
                        engine.put_yuv(1, 1, WIDTH, HEIGHT, swap, luma, WIDTH, chroma, WIDTH)
                        engine.submit(WIDTH, HEIGHT, [
                            (1, (0, 0, WIDTH, HEIGHT), 1.0, 0.0, None, full_range, matrix),
                        ])
                        level = y if full_range else (y - 16) * 255 / 219
                        gain = 1 if full_range else 255 / 224
                        cb, cr = (u - 128) * gain, (v - 128) * gain
                        expected = np.clip([
                            level + blue * cb, level - green_u * cb - green_v * cr, level + red * cr,
                        ], 0, 255)
                        self.assertLessEqual(np.abs(self.grab(engine) - expected).max(), 1.5)

    def test_shrinking_averages_instead_of_skipping_pixels(self) -> None:
        image = QImage(WIDTH * 4, HEIGHT * 4, QImage.Format.Format_RGB32)
        rows = np.indices((HEIGHT * 4, WIDTH * 4)).sum(axis=0) % 2 * 255
        data = np.repeat(rows[:, :, None], 4, axis=2).astype(np.uint8).tobytes()
        image = QImage(data, WIDTH * 4, HEIGHT * 4, WIDTH * 16, QImage.Format.Format_RGB32).copy()
        engine = self.engine()
        self.put(engine, 1, image)
        engine.submit(WIDTH * 4, HEIGHT * 4, [self.layer(1, (0, 0, WIDTH * 4, HEIGHT * 4))])
        self.assertLessEqual(np.abs(self.grab(engine) - 127.5).max(), 4)

    def test_changed_pixels_replace_a_cached_texture_and_are_validated(self) -> None:
        image = QImage(WIDTH, HEIGHT, QImage.Format.Format_RGB32)
        engine = self.engine()
        for serial, color in enumerate((QColor(255, 0, 0), QColor(0, 0, 255)), 1):
            image.fill(color)
            self.assertFalse(engine.touch(1, serial))
            self.put(engine, 1, image, serial)
            engine.submit(WIDTH, HEIGHT, [self.layer(1, (0, 0, WIDTH, HEIGHT))])
            self.assertEqual(tuple(self.grab(engine)[90, 160][::-1]), color.getRgb()[:3])
            self.assertTrue(engine.touch(1, serial))
        with self.assertRaises(ValueError):
            engine.put_image(2, 1, 100, 100, 400, True, b"too short")

    def test_close_is_repeatable_and_stops_captures(self) -> None:
        engine = self.engine()
        engine.close()
        engine.close()
        with self.assertRaises(RuntimeError):
            engine.capture()

    def test_offscreen_qt_platform_keeps_the_portable_surface(self) -> None:
        if QApplication.platformName() == "windows":
            self.skipTest("Requires the offscreen platform")
        self.assertFalse(native_preview_available())


_WINDOW_SCRIPT = """
import time
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication, QLabel, QStackedLayout, QWidget
from app.preview.native_preview_surface import NativePreviewSurface

app = QApplication([])
window = QWidget()
window.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
window.setGeometry(-4000, 100, 320, 180)
stack = QStackedLayout(window)
surface = NativePreviewSurface()
failures = []
surface.backend_failed.connect(failures.append)
stack.addWidget(surface)
overlay = QLabel(window)
overlay.setStyleSheet("background: rgba(0, 0, 0, 128)")
overlay.setGeometry(20, 20, 60, 40)
surface.set_overlay_widgets([overlay])
window.show()
overlay.raise_()
image = QImage(320, 180, QImage.Format.Format_RGB32)
image.fill(QColor(200, 100, 40))
surface.set_image(image)

def spin(done, limit=8.0):
    end = time.monotonic() + limit
    while not done() and not failures and time.monotonic() < end:
        app.processEvents()
        time.sleep(0.002)

def pixel(x, y):
    return surface.grab_image().pixelColor(x, y).getRgb()[:3]

spin(lambda: surface.ready and surface.upload_stats.presented_scene_frames > 0)
if failures:
    print("SKIP", failures)
    raise SystemExit
ratio = surface.devicePixelRatioF()
inside, outside = (round(50 * ratio), round(40 * ratio)), (round(200 * ratio), round(100 * ratio))
spin(lambda: pixel(*inside) != (200, 100, 40), 3)
# Qt siblings of a native window become native as well: they smear and take
# the mouse away from the editor window.
assert not overlay.internalWinId() and not surface.internalWinId()
assert pixel(*outside) == (200, 100, 40), pixel(*outside)
assert all(abs(a - b) <= 3 for a, b in zip(pixel(*inside), (100, 50, 20))), pixel(*inside)
# Windows itself chooses the window for real mouse input. QTest skips that step.
import ctypes
from ctypes import wintypes
user32 = ctypes.WinDLL("user32")
user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.SendMessageW.restype = ctypes.c_ssize_t
assert user32.SendMessageW(int(surface._view.winId()), 0x0084, 0, 0) == -1, "mouse is not passed through"
overlay.hide()
spin(lambda: pixel(*inside) == (200, 100, 40), 3)
assert pixel(*inside) == (200, 100, 40)
surface.close()
surface.close()
print("DONE")
"""


@unittest.skipIf(PreviewEngine is None, "The preview engine is Windows only")
class PreviewEngineWindowTests(unittest.TestCase):
    def test_translucent_editor_widgets_blend_without_becoming_native(self) -> None:
        # The suite runs on the offscreen platform, which has no real windows.
        result = subprocess.run(
            [sys.executable, "-c", _WINDOW_SCRIPT], capture_output=True, text=True, timeout=60,
            env={**os.environ, "QT_QPA_PLATFORM": "windows"},
            cwd=Path(__file__).resolve().parents[1],
        )
        if result.stdout.startswith("SKIP"):
            self.skipTest(result.stdout)
        self.assertIn("DONE", result.stdout, result.stderr)


class PreviewPlaybackTests(unittest.TestCase):
    @staticmethod
    def preview(value: int, playhead: float, **state):
        timeline = SimpleNamespace(value=lambda: value, maximum=lambda: 1000)
        values = {"_playing": True, "_scrubbing": False, **state}
        return SimpleNamespace(timeline=timeline, _playhead_seconds=playhead, **values)

    def test_playback_draws_the_exact_playhead(self) -> None:
        self.assertEqual(_scene_seconds(self.preview(123, 1.2333)), 1.2333)
        # A 60 FPS run advances evenly instead of by 10 and 20 ms in turn.
        times = [_scene_seconds(self.preview(round(n / 60 * TIMELINE_SCALE), n / 60)) for n in range(30)]
        np.testing.assert_allclose(np.diff(times), 1 / 60, atol=1e-9)

    def test_paused_scrubbed_and_sought_frames_use_the_timeline(self) -> None:
        self.assertEqual(_scene_seconds(self.preview(123, 1.2333, _playing=False)), 1.23)
        self.assertEqual(_scene_seconds(self.preview(123, 1.2333, _scrubbing=True)), 1.23)
        self.assertEqual(_scene_seconds(self.preview(700, 1.2333)), 7.0)
        self.assertEqual(_scene_seconds(self.preview(1000, 10.004)), 10.0)

    def test_capped_playback_ticks_stay_on_an_even_grid(self) -> None:
        clock = [100.0]
        intervals = []
        preview = SimpleNamespace(
            _surface_paces_playback=lambda: True, _display_drives_playback=lambda: False,
            presentation_fps=60, _next_playback_tick_at=0.0, _playback_tick_paced=False,
            play_timer=SimpleNamespace(setInterval=intervals.append),
        )
        with patch.object(dialog_module, "perf_counter", side_effect=lambda: clock[0]):
            for tick in range(600):
                ExportPreviewDialog._pace_next_tick(preview)
                clock[0] += intervals[-1] / 1000 + (0.006 if tick % 5 == 0 else 0.0)
        self.assertAlmostEqual(600 / (clock[0] - 100.0), 60, delta=0.1)
        preview._display_drives_playback = lambda: True
        ExportPreviewDialog._pace_next_tick(preview)
        self.assertEqual(intervals[-1], 17)
        self.assertFalse(preview._playback_tick_paced)

    def test_worker_results_do_not_draw_a_playing_scene_twice(self) -> None:
        for playing, scrubbing, expected in ((True, False, 0), (True, True, 1), (False, False, 1)):
            refreshes = []
            preview = SimpleNamespace(
                sender=lambda: None, _closing=False, _playing=playing, _scrubbing=scrubbing,
                _schedule_refresh=lambda: refreshes.append(1),
            )
            ExportPreviewDialog._overlay_worker_finished(preview)
            self.assertEqual(len(refreshes), expected)

    def test_canvas_is_not_drawn_larger_than_the_preview_area(self) -> None:
        def limit(width: int, height: int, ratio: float = 1.0) -> float:
            host = SimpleNamespace(width=lambda: width, height=lambda: height,
                                   isVisible=lambda: True, devicePixelRatioF=lambda: ratio)
            changes = []
            preview = SimpleNamespace(
                preview_stack_host=host, scene=SimpleNamespace(artboard_rect=QRectF(0, 0, 1920, 1080)),
                _closing=False, _viewport_scale_key=None, _viewport_scale_limit=1.0, _active_render_scale=1.0,
                _invalidate_preview_render_cache=lambda: changes.append(1),
                _update_frame_rate_label=lambda: None, _schedule_refresh=lambda: None,
            )
            ExportPreviewDialog._update_viewport_scale(preview)
            return preview._viewport_scale_limit
        self.assertAlmostEqual(limit(960, 900), 0.5)
        self.assertAlmostEqual(limit(960, 540, 1.5), 0.75)
        self.assertEqual(limit(3840, 2160), 1.0)
        self.assertEqual(limit(20, 20), 1.0)  # Not laid out yet.

    def test_native_surface_failure_falls_back_to_opengl(self) -> None:
        fallback = object()
        for available, failed, error in ((True, False, OSError("no device")), (True, True, None), (False, False, None)):
            preview = SimpleNamespace(_native_preview_failed=failed)
            with patch.object(dialog_module, "native_preview_available", return_value=available), \
                    patch.object(dialog_module, "NativePreviewSurface", side_effect=error) as native, \
                    patch.object(dialog_module, "GpuTexturePreviewSurface", return_value=fallback), \
                    patch.object(dialog_module, "LOGGER"):
                self.assertIs(ExportPreviewDialog._create_gpu_surface(preview), fallback)
                self.assertEqual(native.called, error is not None)
                self.assertEqual(preview._native_preview_failed, failed or error is not None)


class PreviewEnginePrerequisiteTests(unittest.TestCase):
    def test_missing_engine_blocks_windows_development_only(self) -> None:
        with patch.object(req.metadata, "version", side_effect=metadata.PackageNotFoundError()):
            with patch.object(req.sys, "platform", "win32"), \
                    self.assertRaisesRegex(req.RustPrerequisiteError, "setup_rust_native.py"):
                req.require_preview_engine()
            with patch.object(req.sys, "platform", "linux"):
                req.require_preview_engine()


if __name__ == "__main__":
    unittest.main()
