"""Exact glyph-run path reuse must preserve geometry and raw-font boundaries."""
import unittest
from unittest.mock import Mock

from PySide6.QtCore import QPointF, QRectF
from PySide6.QtGui import QFont, QPainterPath
from PySide6.QtWidgets import QApplication

from app.canvas.source_item import _append_glyph_run_path
from tools.qt_glyph_run_benchmark import assemble, pixels, reference_append, shaped_runs


class GlyphRunReuseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_real_shaped_runs_match_reference_pixels(self):
        for text in ("Hello hello hello", "한글 한글 Hello مرحبا مرحبا",
                     "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "A A A", "office ffi office"):
            for family in ("Arial", "Segoe UI"):
                with self.subTest(text=text, family=family):
                    runs = shaped_runs(text, QFont(family, 24))
                    self.assertTrue(runs)
                    expected = assemble(runs, reference_append)
                    actual = assemble(runs, _append_glyph_run_path)
                    self.assertEqual(actual, expected)
                    self.assertEqual(pixels(actual), pixels(expected))

    def test_repeated_glyphs_are_positioned_independently_and_not_shared_between_runs(self):
        def fake_run(width):
            raw = Mock()
            def shape(_index):
                path = QPainterPath()
                path.addRect(QRectF(0, 0, width, 4))
                return path
            raw.pathForGlyph.side_effect = shape
            run = Mock()
            run.rawFont.return_value = raw
            run.glyphIndexes.return_value = [7, 7, 7]
            run.positions.return_value = [QPointF(0, 0), QPointF(10, 0), QPointF(20, 0)]
            return run, raw
        first, raw_a = fake_run(2)
        second, raw_b = fake_run(5)
        result = QPainterPath()
        _append_glyph_run_path(result, first, 0, 0)
        _append_glyph_run_path(result, second, 0, 10)
        raw_a.pathForGlyph.assert_called_once_with(7)
        raw_b.pathForGlyph.assert_called_once_with(7)
        self.assertEqual(result.boundingRect(), QRectF(0, 0, 25, 14))
        self.assertFalse(result.contains(QPointF(4, 2)))
        self.assertTrue(result.contains(QPointF(4, 12)))
        self.assertTrue(result.contains(QPointF(21, 2)))

    def test_unique_outline_cache_is_bounded(self):
        raw = Mock()
        raw.pathForGlyph.side_effect = lambda _: QPainterPath()
        run = Mock()
        run.rawFont.return_value = raw
        run.glyphIndexes.return_value = list(range(130)) + [0, 127, 128, 129]
        run.positions.return_value = [QPointF()] * 134
        _append_glyph_run_path(QPainterPath(), run, 0, 0)
        self.assertEqual(raw.pathForGlyph.call_count, 132)
