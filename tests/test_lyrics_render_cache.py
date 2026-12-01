"""Exact rendering and bounded resource reuse for lyric typography."""
from copy import deepcopy
import unittest
from unittest.mock import patch
from PySide6.QtWidgets import QApplication
from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFontMetricsF, QImage, QPainter, QPixmap
from app.canvas.renderers import lyrics_renderer
from app.canvas.live_canvas import CanvasScene
from app.canvas.source_item import SourceItem
from app.models.source import Source, SourceType
from app.models.playlist import PlaylistTrack
from app.preview.canvas_snapshot import CanvasSnapshot
from app.dialogs.lyrics_animation_dialog import LyricsAnimationDialog
from app.utils.i18n import Translator
from app.services.lyrics_translation_service import TranslationConfig, apply_translations


def uncached_font(item, size, weight, italic, family=""):
    font = item.text_font(size, weight)
    if family:
        font.setFamily(family)
    font.setItalic(italic)
    return font


def uncached_height(item):
    regular = QFontMetricsF(item._lyric_fonts['regular'])
    current = QFontMetricsF(item._lyric_fonts['current'])
    height = max(regular.height(), current.height())
    if item.source.subtitle_translation_enabled:
        style = item.source.subtitle_translation_style
        size = float(style.get('font_size', item.source.font_size + float(style.get('font_size_offset', 0))))
        font = uncached_font(item, round(max(8, min(120, size)) * item.source.subtitle_current_scale),
            int(style.get('font_weight', item.source.font_weight)), bool(style.get('italic', False)),
            str(style.get('font_family', '')))
        height = max(height, QFontMetricsF(font).height())
    return max(16.0, height + max(0.0, float(item.source.subtitle_line_spacing))
               + max(2.0, max(regular.descent(), current.descent()) * 0.35))


class LyricsRenderCacheTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_canvas_word_reveal_accepts_scalar_and_tuple_qtextline_coordinates(self):
        # Track details already supports both PySide6 cursorToX variants.
        # Canvas lyric preview/export used to index [0] unconditionally.
        text = "안녕 🎵 world"
        for cursor in (0, 1, 3, 4, 6):
            class FakeLine:
                def __init__(self, as_tuple):
                    self.as_tuple = as_tuple

                def cursorToX(self, pos):
                    x = float(pos) * 7.0
                    return (x, pos) if self.as_tuple else x

            self.assertEqual(
                lyrics_renderer._qtextline_cursor_x(FakeLine(False), cursor),
                lyrics_renderer._qtextline_cursor_x(FakeLine(True), cursor),
            )

        snapshots = []
        for as_tuple in (False, True):
            class FakeLine:
                def setLineWidth(self, width):
                    pass

                def cursorToX(self, pos):
                    x = float(pos) * 7.0
                    return (x, pos) if as_tuple else x

            class FakeLayout:
                def __init__(self, text, font):
                    pass

                def setTextOption(self, option):
                    pass

                def beginLayout(self):
                    pass

                def createLine(self):
                    return FakeLine()

                def endLayout(self):
                    pass

            item = SourceItem(Source(
                SourceType.LYRICS, "Karaoke", width=200, height=80,
                font_size=22,
            ))
            image = QImage(200, 80, QImage.Format.Format_ARGB32_Premultiplied)
            image.fill(Qt.GlobalColor.transparent)
            painter = QPainter(image)
            try:
                painter.setFont(item.text_font(22, 500))
                with patch.object(lyrics_renderer, "QTextLayout", FakeLayout):
                    lyrics_renderer.paint_word_reveal(
                        item, painter, QRectF(0, 0, 200, 80),
                        Qt.AlignmentFlag.AlignHCenter | Qt.TextFlag.TextSingleLine,
                        text, 0.0, highlight_ranges=((0.0, 4.5),),
                    )
            finally:
                painter.end()
            snapshots.append(bytes(image.constBits()))
            self.assertTrue(item._lyric_reveal_cache)
        self.assertEqual(snapshots[0], snapshots[1])

    def test_shared_ghost_cache_byte_limit_and_recency(self):
        item = SourceItem(Source(SourceType.LYRICS, "Lyrics"))
        item._LYRIC_GHOST_MAX_BYTES = 2 * 32 * 32 * 4
        item._LYRIC_GHOST_MAX_ENTRIES = 96
        def raster(width=32, height=32):
            pixmap = QPixmap(width, height)
            pixmap.fill(Qt.GlobalColor.transparent)
            return pixmap, 0.0
        first, second, third = raster(), raster(), raster()
        item._remember_lyric_ghost(("blur", 1), first)
        item._remember_lyric_ghost(("karaoke glow", 1), second)
        self.assertIs(item._get_lyric_ghost(("blur", 1)), first)
        item._remember_lyric_ghost(("blur", 2), third)
        self.assertIsNone(item._get_lyric_ghost(("karaoke glow", 1)))
        self.assertIs(item._get_lyric_ghost(("blur", 1)), first)
        item._remember_lyric_ghost(("large",), raster(128, 128))
        self.assertNotIn(("large",), item._lyric_ghost_cache)
        self.assertEqual(len(item._lyric_ghost_cache), 2)
        self.assertLessEqual(sum(item._lyric_ghost_bytes(value)
                                 for value in item._lyric_ghost_cache.values()),
                             item._LYRIC_GHOST_MAX_BYTES)
        item.source.font_size += 1
        item.apply_source()
        self.assertEqual(item._lyric_ghost_cache, {})

    def test_ghost_byte_accounting_handles_replacement_eviction_hit_and_clear(self):
        item = SourceItem(Source(SourceType.LYRICS, "Lyrics"))
        item._LYRIC_GHOST_MAX_BYTES = 4096
        item._LYRIC_GHOST_MAX_ENTRIES = 3

        def raster(width, height):
            pixmap = QPixmap(width, height)
            pixmap.fill(Qt.GlobalColor.transparent)
            return pixmap, 0.0

        def check_total():
            self.assertEqual(item._lyric_ghost_total_bytes,
                             sum(item._lyric_ghost_bytes(v) for v in item._lyric_ghost_cache.values()))
            self.assertLessEqual(item._lyric_ghost_total_bytes, item._LYRIC_GHOST_MAX_BYTES)
            self.assertLessEqual(len(item._lyric_ghost_cache), item._LYRIC_GHOST_MAX_ENTRIES)

        for i in range(3):
            item._remember_lyric_ghost((i,), raster(16, 16))
            check_total()
        with patch.object(item, "_lyric_ghost_bytes", wraps=item._lyric_ghost_bytes) as size:
            self.assertIsNotNone(item._get_lyric_ghost((0,)))
            size.assert_not_called()
            item._remember_lyric_ghost((3,), raster(16, 16))
            self.assertEqual(size.call_count, 2)  # New entry and one eviction.
        self.assertNotIn((1,), item._lyric_ghost_cache)
        check_total()
        item._remember_lyric_ghost((0,), raster(24, 24))
        self.assertNotIn((2,), item._lyric_ghost_cache)
        check_total()
        keys = list(item._lyric_ghost_cache)
        item._remember_lyric_ghost((0,), raster(64, 64))
        self.assertEqual(list(item._lyric_ghost_cache), keys)
        check_total()
        item._clear_lyric_ghost_cache()
        check_total()
        item._remember_lyric_ghost((4,), raster(16, 16))
        check_total()
        item.source.font_size += 1
        item.apply_source()
        check_total()
        self.assertEqual(item._lyric_ghost_total_bytes, 0)

    def test_fractional_blur_geometry_does_not_reuse_wrong_raster(self):
        item = SourceItem(Source(SourceType.LYRICS, "Lyrics", font_size=22))
        flags = int(Qt.AlignmentFlag.AlignHCenter | Qt.TextFlag.TextSingleLine)
        color = QColor("#ffffff")
        # Equal rounded widths/heights formerly aliased, despite different
        # device-pixel dimensions at 2x output scale.
        first, _ = item._lyric_blur_pixmap("Text", color, 3, 100.1, 40.1, 2.0, flags)
        second, _ = item._lyric_blur_pixmap("Text", color, 3, 99.9, 39.9, 2.0, flags)
        self.assertNotEqual(first.size(), second.size())
        self.assertEqual(len(item._lyric_ghost_cache), 2)
        again, _ = item._lyric_blur_pixmap("Text", color, 3, 100.1, 40.1, 2.0, flags)
        self.assertEqual(again.cacheKey(), first.cacheKey())

    def test_interpolated_color_cache_preserves_precision_and_capture_order(self):
        item = SourceItem(Source(SourceType.LYRICS, "Lyrics", font_size=28))
        flags = int(Qt.AlignmentFlag.AlignHCenter | Qt.TextFlag.TextSingleLine)
        colors = (
            QColor.fromRgbF(.5001, .25, .75, .7500),
            QColor.fromRgbF(.5018, .25, .75, .7500),
            QColor.fromRgbF(.5018, .25, .75, .7509),
        )
        self.assertEqual(len({color.rgba() for color in colors}), 1)
        self.assertEqual(len({color.getRgbF() for color in colors}), 3)

        def render(color):
            pixmap, margin = item._lyric_blur_pixmap("Color gyp", color, 1.3, 190, 46, 1.0, flags)
            return pixmap.toImage(), margin

        def clear():
            item._clear_lyric_ghost_cache()
            item._lyric_coverage_cache.clear()

        cold = []
        for color in colors:
            clear()
            cold.append(render(color))
        for order in ((0, 1, 2), (2, 1, 0), (1, 0, 2, 1)):
            clear()
            for index in order:
                self.assertEqual(render(colors[index]), cold[index])
            self.assertEqual(len(item._lyric_ghost_cache), 3)
            # Two colors share exact alpha, but the third differs despite
            # having the same 8-bit alpha representation.
            self.assertEqual(len(item._lyric_coverage_cache), 2)
            with patch.object(item, "_blurred_raster", side_effect=AssertionError("cache miss")):
                for index in reversed(order):
                    self.assertEqual(render(colors[index]), cold[index])

    def test_fractional_glyph_outline_cache_is_independent_of_request_order(self):
        item = SourceItem(Source(SourceType.LYRICS, "Lyrics", font_size=28))
        image = QImage(240, 100, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        flags = int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter |
                    Qt.TextFlag.TextSingleLine)
        rects = (QRectF(10.0001, 5.0001, 180, 60),
                 QRectF(10.0004, 5.0004, 180, 60))
        try:
            painter.setFont(item.text_font(28, 400))
            paths = []
            for rect in rects:
                item._text_outline_path_key = None
                paths.append(item._text_layout_path(painter, rect, flags, "Outline"))
            self.assertFalse(paths[0].isEmpty())
            self.assertNotEqual(paths[0].boundingRect(), paths[1].boundingRect())
            for order in ((0, 1, 0), (1, 0, 1)):
                item._text_outline_path_key = None
                for index in order:
                    actual = item._text_layout_path(painter, rects[index], flags, "Outline")
                    self.assertEqual(actual.boundingRect(), paths[index].boundingRect())
                    self.assertEqual(actual, paths[index])
        finally:
            painter.end()

    def test_lyric_glyph_fill_is_stable_across_fractional_transform_order(self):
        item = SourceItem(Source(SourceType.LYRICS, "Lyrics", font_size=28,
                                 text_stroke_width=0))
        rect = QRectF(10.125, 5.375, 180, 60)
        flags = int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter |
                    Qt.TextFlag.TextSingleLine)
        transforms = ((.001, .875), (.333, .891), (.667, .984), (.875, 1.01))

        def render(index, reference=False):
            image = QImage(240, 100, QImage.Format.Format_ARGB32_Premultiplied)
            image.fill(Qt.GlobalColor.transparent)
            painter = QPainter(image)
            try:
                shift, scale = transforms[index]
                painter.translate(shift, .125)
                painter.scale(scale, scale)
                painter.setFont(item.text_font(28, 400))
                painter.setPen(QColor("#ffe08a"))
                if reference:
                    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                    painter.fillPath(item._text_layout_path(painter, rect, flags, "가사 Final"),
                                     painter.pen().brush())
                else:
                    item._draw_text(painter, rect, flags, "가사 Final")
            finally:
                painter.end()
            return image

        expected = [render(i, reference=True) for i in range(len(transforms))]
        self.assertGreater(len({bytes(image.constBits()) for image in expected}), 1)
        self.assertTrue(any(expected[0].constBits()))
        for order in ((0, 1, 2, 3), (3, 2, 1, 0), (1, 3, 0, 2)):
            for index in order:
                self.assertEqual(render(index), expected[index])

    def test_oversized_blur_is_painted_without_retaining_it(self):
        item = SourceItem(Source(SourceType.LYRICS, "Lyrics", font_size=22))
        flags = int(Qt.AlignmentFlag.AlignHCenter | Qt.TextFlag.TextSingleLine)
        color = QColor("#ffffff")
        first, margin = item._lyric_blur_pixmap("Text", color, 3, 100, 40, 1.0, flags)
        item._clear_lyric_ghost_cache()
        item._LYRIC_GHOST_MAX_BYTES = 1
        second, second_margin = item._lyric_blur_pixmap("Text", color, 3, 100, 40, 1.0, flags)
        self.assertEqual(margin, second_margin)
        self.assertEqual(first.toImage(), second.toImage())
        self.assertEqual(item._lyric_ghost_cache, {})

    def test_metrics_are_reused_and_property_changes_invalidate_resources(self):
        item = SourceItem(Source(SourceType.LYRICS, 'Lyrics'))
        font = item._lyric_font(30, 600, False)
        with patch('app.canvas.source_item.QFontMetricsF', wraps=QFontMetricsF) as metrics:
            values = [item._lyric_text_advance(font, '안녕 world 🌙') for _ in range(30)]
            self.assertEqual(metrics.call_count, 1)
        self.assertEqual(len(set(values)), 1)
        changed = item._lyric_font(30, 600, False)
        changed.setItalic(True)
        self.assertFalse(item._lyric_font(30, 600, False).italic())
        for size in range(8, 121):
            item._lyric_font(size, 400, False)
        self.assertLessEqual(len(item._lyric_font_cache), 64)
        for index in range(1000):
            item._lyric_text_advance(font, f'Line {index}')
        self.assertLessEqual(len(item._lyric_advance_cache), 256)
        item.source.font_size += 5
        item.apply_source()
        self.assertEqual(item._lyric_advance_cache, {})
        self.assertEqual(item._lyric_font_cache, {})
        self.assertEqual(item._lyric_line_height(), uncached_height(item))
        for property_name, value in (('text_letter_spacing', 2.5), ('text_case', 'upper'),
                                     ('font_weight', 700), ('subtitle_line_spacing', 18)):
            item._lyric_font(30, 600, False)
            setattr(item.source, property_name, value)
            item.apply_source()
            self.assertEqual(item._lyric_font_cache, {}, property_name)
            self.assertEqual(item._lyric_line_height(), uncached_height(item))

    def test_cached_and_uncached_frames_are_exact_at_preview_and_export_scales(self):
        scene = CanvasScene()
        scene.set_artboard_size(640, 360)
        source = Source(SourceType.LYRICS, 'Lyrics', width=620, height=340, font_size=22,
                        subtitle_karaoke_enabled=True, subtitle_animation='glow',
                        subtitle_previous_blur=3, subtitle_line_spacing=8,
                        subtitle_translation_style={'font_family': 'Malgun Gothic', 'font_size': 26,
                                                    'font_weight': 400, 'color': '#B8C4D4'},
                        subtitle_line_styles=[{'font_size': 28, 'italic': True}])
        item = SourceItem(source)
        scene.addItem(item)
        track = PlaylistTrack('', 'Song', duration_seconds=8, lyrics=[
            {'start': i*2, 'end': i*2+1.8, 'text': '안녕 world 🌙\nSecond line', 'format': 'ttml',
             'words': [{'start': i*2, 'end': i*2+1.7, 'text': '안녕 world 🌙', 'offset': 0}]}
            for i in range(3)])
        track.lyrics = apply_translations(track.lyrics, ['번역 가사\n둘째 줄'] * 3, TranslationConfig('google'))
        try:
            for scale in (0.5, 1.5):
                for seconds in (0.4, 2.05, 2.4, 5.0):
                    kwargs = dict(elapsed_seconds=seconds, output_scale=scale, transparent=True)
                    cached = CanvasSnapshot.capture_track(scene, track, 1, 1, 0, **kwargs)
                    with patch.object(SourceItem, '_lyric_font', uncached_font), \
                         patch.object(SourceItem, '_lyric_text_advance', lambda _, f, t: QFontMetricsF(f).horizontalAdvance(t)), \
                         patch.object(SourceItem, '_lyric_line_height', uncached_height):
                        uncached = CanvasSnapshot.capture_track(scene, track, 1, 1, 0, **kwargs)
                    self.assertEqual(bytes(cached.constBits()), bytes(uncached.constBits()), (scale, seconds))
        finally:
            scene.clear()

    def test_effective_summary_and_preview_count_do_not_modify_video_settings(self):
        source = Source(SourceType.LYRICS, 'Lyrics', subtitle_animation='rise',
                        subtitle_advanced_categories=['motion'],
                        subtitle_advanced_settings={'subtitle_animation': 'glow'})
        original = deepcopy(source.to_dict())
        dialog = LyricsAnimationDialog(source, Translator())
        self.addCleanup(dialog.deleteLater)
        self.addCleanup(dialog.close)
        settings = deepcopy(dialog.settings())
        dialog.preview_count.setValue(13)
        self.assertEqual(dialog.settings(), settings)
        self.assertEqual(source.to_dict(), original)
        self.assertIn('글로우' if dialog._korean else 'Glow', dialog.effective_summary.text())
        dialog.category_toggles['motion'].setChecked(False)
        self.assertIn('라이즈' if dialog._korean else 'Rise', dialog.effective_summary.text())
        self.assertEqual(source.to_dict(), original)
