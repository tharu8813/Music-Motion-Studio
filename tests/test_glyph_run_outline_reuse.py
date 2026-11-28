"""Exact glyph-run path reuse must preserve geometry and raw-font boundaries."""
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QFont, QImage, QPainter, QPainterPath
from PySide6.QtWidgets import QApplication

from app.canvas.source_item import SourceItem, _append_glyph_run_path
from app.models.source import Source, SourceType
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

    def test_long_wrapped_fixture_includes_every_glyph(self):
        runs = shaped_runs("A" * 200, QFont("Arial", 24), width=150)
        self.assertGreater(len(runs), 1)
        self.assertEqual(sum(len(run.glyphIndexes()) for run in runs), 200)
        expected = assemble(runs, reference_append)
        self.assertGreater(expected.boundingRect().height(), 160)
        actual = assemble(runs, _append_glyph_run_path)
        self.assertEqual(actual, expected)
        self.assertEqual(pixels(actual), pixels(expected))

    def test_complete_source_layout_with_alignment_and_spacing(self):
        text = "한글 Hello Hello مرحبا\nRepeated text repeated text"
        for kind in (SourceType.TEXT, SourceType.LYRICS):
            for flags in (Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextWordWrap,
                          Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom | Qt.TextFlag.TextWordWrap,
                          Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextSingleLine):
                with self.subTest(kind=kind, flags=flags):
                    outputs = []
                    for append in (reference_append, _append_glyph_run_path):
                        source = Source(kind, "Fixture")
                        source.text_line_gap = 3.5
                        item = SourceItem(source)
                        image = QImage(640, 360, QImage.Format.Format_ARGB32_Premultiplied)
                        painter = QPainter(image)
                        try:
                            painter.setFont(QFont("Arial", 24))
                            with patch("app.canvas.source_item._append_glyph_run_path", append):
                                path = item._text_layout_path(
                                    painter, QRectF(7.25, 9.75, 240.5, 260.25), flags, text,
                                )
                            self.assertFalse(path.isEmpty())
                            outputs.append((path, pixels(path)))
                        finally:
                            painter.end()
                    self.assertEqual(outputs[0], outputs[1])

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
            run.glyphIndexes.return_value = [7] * 18
            run.positions.return_value = [QPointF(10 * i, 0) for i in range(18)]
            return run, raw
        first, raw_a = fake_run(2)
        second, raw_b = fake_run(5)
        result = QPainterPath()
        _append_glyph_run_path(result, first, 0, 0)
        _append_glyph_run_path(result, second, 0, 10)
        raw_a.pathForGlyph.assert_called_once_with(7)
        raw_b.pathForGlyph.assert_called_once_with(7)
        self.assertEqual(result.boundingRect(), QRectF(0, 0, 175, 14))
        self.assertFalse(result.contains(QPointF(4, 2)))
        self.assertTrue(result.contains(QPointF(4, 12)))
        self.assertTrue(result.contains(QPointF(21, 2)))

    def test_short_or_low_repetition_run_uses_direct_path(self):
        for indexes in ([7] * 15, list(range(62)), list(range(20)) + [0] * 3):
            with self.subTest(indexes=indexes):
                raw = Mock()
                raw.pathForGlyph.side_effect = lambda _: QPainterPath()
                run = Mock()
                run.rawFont.return_value = raw
                run.glyphIndexes.return_value = indexes
                run.positions.return_value = [QPointF()] * len(indexes)
                _append_glyph_run_path(QPainterPath(), run, 0, 0)
                self.assertEqual(raw.pathForGlyph.call_count, len(indexes))

    def test_unique_outline_cache_is_bounded(self):
        raw = Mock()
        raw.pathForGlyph.side_effect = lambda _: QPainterPath()
        run = Mock()
        run.rawFont.return_value = raw
        indexes = list(range(130)) + [0, 127, 128, 129] + [0] * 130
        run.glyphIndexes.return_value = indexes
        run.positions.return_value = [QPointF()] * len(indexes)
        _append_glyph_run_path(QPainterPath(), run, 0, 0)
        self.assertEqual(raw.pathForGlyph.call_count, 132)
