"""Inspector/catalog, Canvas and thumbnail coverage for the new design collection."""

from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QRectF  # noqa: E402
from PySide6.QtGui import QBrush, QColor, QImage, QPainter, QPixmap  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from app.canvas.source_item import SourceItem  # noqa: E402
from app.inspector.source_inspector import SourceInspector  # noqa: E402
from app.models.source import Source, SourceType  # noqa: E402
from app.services.source_store import SourceStore  # noqa: E402
from app.utils.i18n import Translator  # noqa: E402
from app.widgets.visual_preset_combo import _preview_icon  # noqa: E402
from app.utils.progress_style_paint import paint_progress_design  # noqa: E402


DESIGN_FAMILIES = {
    "progress_style": (SourceType.PROGRESS_BAR, "progress", "rounded",
                       ("segments", "rail", "neon")),
    "now_playing_style": (SourceType.NOW_PLAYING, "now_playing", "card",
                          ("editorial", "outline", "accent", "broadcast", "pill", "gradient", "karaoke", "karaoke_album")),
    "track_list_style": (SourceType.TRACK_LIST, "track_list", "compact",
                          ("spotlight", "outline", "stripes")),
    "album_frame_style": (SourceType.ALBUM_COVER, "album_frame", "rounded",
                           ("vinyl", "filmstrip", "cd")),
}


class ElementDesignCollectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    @staticmethod
    def render(source: Source, *, use_artwork: bool = False) -> QImage:
        item = SourceItem(source)
        if use_artwork:
            art = QImage(100, 100, QImage.Format.Format_ARGB32_Premultiplied)
            for y in range(100):
                for x in range(100):
                    art.setPixelColor(x, y, QColor("#43D6C5" if (x + y) % 11 < 6 else "#315E9C"))
            item._pixmap = QPixmap.fromImage(art)
        result = QImage(330, 190, QImage.Format.Format_ARGB32_Premultiplied)
        result.fill(0)
        painter = QPainter(result)
        item.paint(painter, None)
        painter.end()
        return result

    @staticmethod
    def source(kind: SourceType) -> Source:
        params = {
            "width": 300, "height": 110,
            "fill_color": "#286FB0", "outline_color": "#F1F4F5",
            "border_radius": 12,
        }
        if kind is SourceType.PROGRESS_BAR:
            params.update(height=30, progress_value=0.56, progress_track_color="#24313D")
        elif kind is SourceType.NOW_PLAYING:
            params.update(height=125, text="NOW PLAYING\nTrack title\nArtist name")
        elif kind is SourceType.TRACK_LIST:
            params.update(height=160, text="▶ 01. Song\n02. Another song\n03. More music",
                          track_list_current_row=1, track_list_current_background="#1676CA")
        elif kind is SourceType.ALBUM_COVER:
            params.update(width=160, height=160, image_fit_mode="cover")
        return Source(kind, "Design sample", **params)

    def test_karaoke_selection_fits_current_artboard(self) -> None:
        store = SourceStore()
        inspector = SourceInspector(store, Translator(), artboard_size=lambda: size)
        self.addCleanup(inspector.deleteLater)
        source = self.source(SourceType.NOW_PLAYING)
        store.add(source)
        combo = inspector.now_playing.widgets["now_playing_style"]
        for variant, size in (("karaoke", (1920, 1080)), ("karaoke_album", (720, 1280))):
            combo.setCurrentIndex(combo.findData(variant))
            self.assertEqual((source.x, source.y, source.width, source.height), (0, 0, *size))

    def test_all_new_designs_are_selectable_and_round_trip_without_schema_changes(self) -> None:
        store = SourceStore()
        inspector = SourceInspector(store, Translator())
        self.addCleanup(inspector.deleteLater)
        families = {
            "progress_style": inspector.progress_style_combo,
            "now_playing_style": inspector.now_playing.widgets["now_playing_style"],
            "track_list_style": inspector.track_list.widgets["track_list_style"],
            "album_frame_style": inspector.album_frame_combo,
        }
        for field, (kind, _gallery_kind, _legacy, variants) in DESIGN_FAMILIES.items():
            with self.subTest(field=field):
                source = self.source(kind)
                store.add(source)
                combo = families[field]
                for variant in variants:
                    index = combo.findData(variant)
                    self.assertGreaterEqual(index, 0, (field, variant))
                    combo.setCurrentIndex(index)
                    self.assertEqual(getattr(source, field), variant)
                    restored = Source.from_dict(source.to_dict())
                    self.assertEqual(getattr(restored, field), variant)
                self.assertTrue(inspector._field_visibility.get(
                    "album_frame" if field == "album_frame_style" else field
                ))

    def test_each_new_style_has_own_canvas_and_gallery_appearance(self) -> None:
        for field, (kind, gallery_kind, original, variants) in DESIGN_FAMILIES.items():
            source = self.source(kind)
            use_artwork = kind is SourceType.ALBUM_COVER
            images = {}
            cards = {}
            for style in (original, *variants):
                setattr(source, field, style)
                canvas = self.render(source, use_artwork=use_artwork)
                card = _preview_icon(gallery_kind, style, 0, source).pixmap(112, 72).toImage()
                self.assertFalse(canvas.isNull())
                self.assertFalse(card.isNull())
                images[style] = canvas
                cards[style] = card
            for style in variants:
                with self.subTest(field=field, style=style):
                    self.assertNotEqual(images[original], images[style])
                    self.assertNotEqual(cards[original], cards[style])
            for index, first in enumerate(variants):
                for second in variants[index + 1:]:
                    with self.subTest(field=field, first=first, second=second):
                        self.assertNotEqual(images[first], images[second])
                        self.assertNotEqual(cards[first], cards[second])

    def test_progress_designs_respect_zero_and_full_progress(self) -> None:
        source = self.source(SourceType.PROGRESS_BAR)
        for style in ("segments", "rail", "neon"):
            with self.subTest(style=style):
                source.progress_style = style
                source.progress_value = 0.0
                empty = self.render(source)
                source.progress_value = 1.0
                full = self.render(source)
                self.assertNotEqual(empty, full)

    def test_rail_only_shows_a_knob_when_the_knob_option_enables_it(self) -> None:
        # The shared Rail painter must not sneak in an extra solid marker.
        image = QImage(240, 45, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(0)
        painter = QPainter(image)
        transparent = QColor("#00000000")
        painted = paint_progress_design(
            painter, QRectF(5, 5, 220, 30), "rail", 0.5,
            transparent, QBrush(transparent), QColor("#F00000"),
        )
        painter.end()
        self.assertTrue(painted)
        self.assertEqual(image.pixelColor(115, 20).alpha(), 0)

        # The knob layer remains available when explicitly requested.
        source = self.source(SourceType.PROGRESS_BAR)
        source.progress_style = "rail"
        source.progress_knob = "none"
        without_knob = self.render(source)
        source.progress_knob = "circle"
        with_knob = self.render(source)
        self.assertNotEqual(without_knob, with_knob)

    def test_album_framing_preserves_square_source_and_cover_content(self) -> None:
        source = self.source(SourceType.ALBUM_COVER)
        for style in ("vinyl", "filmstrip", "cd"):
            with self.subTest(style=style):
                source.album_frame_style = style
                image = self.render(source, use_artwork=True)
                self.assertGreater(image.pixelColor(80, 80).alpha(), 0)
                self.assertEqual(image.pixelColor(0, 0).alpha(), 0)
                self.assertEqual(Source.from_dict(source.to_dict()).album_frame_style, style)

    def test_now_playing_custom_templates_cover_and_text_controls(self) -> None:
        from unittest.mock import patch
        from app.canvas.live_canvas import CanvasScene
        from app.models.playlist import PlaylistTrack
        from app.preview.canvas_snapshot import CanvasSnapshot

        source = Source(
            SourceType.NOW_PLAYING, "NP", width=460, height=140,
            fill_color="#12151C", outline_color="#F4F5F7",
            text="%track_padded%. %title%\n%artist% · %album%",
            now_playing_label="TRACK %track_padded% / %track_total%",
            now_playing_style="editorial",
            now_playing_show_cover=True,
            now_playing_padding=18.0,
            now_playing_line_gap=8.0,
            now_playing_label_scale=0.55,
            now_playing_subtitle_scale=0.72,
            now_playing_label_tracking=2.4,
            now_playing_label_color="#94A3B8",
            now_playing_subtitle_color="#CBD5E1",
            now_playing_accent_color="#E2E8F0",
            now_playing_title_wrap=False,
        )
        restored = Source.from_dict(source.to_dict())
        self.assertEqual(restored.now_playing_style, "editorial")
        self.assertTrue(restored.now_playing_show_cover)
        self.assertEqual(restored.now_playing_label_color, "#94A3B8")
        self.assertEqual(restored.now_playing_subtitle_color, "#CBD5E1")
        self.assertEqual(restored.now_playing_accent_color, "#E2E8F0")
        self.assertFalse(restored.now_playing_title_wrap)

        scene = CanvasScene()
        item = SourceItem(source)
        scene.addItem(item)
        track = PlaylistTrack("song.mp3", "Midnight Drive", "Luna", "Nightfall", duration_seconds=180.0)
        cover = QPixmap(64, 64)
        cover.fill(QColor("#336699"))
        captured: dict[str, object] = {}

        def observe():
            captured["text"] = source.text
            captured["label"] = source.now_playing_label
            captured["has_cover"] = item.karaoke_cover is not None and not item.karaoke_cover.isNull()
            return None

        with patch("app.preview.canvas_snapshot.extract_track_cover", return_value=cover):
            CanvasSnapshot.capture_track(
                scene, track, 2, 10, 0.5,
                playlist_duration_seconds=600.0,
                playlist_tracks=[track],
                render_prepared_band=observe,
            )

        self.assertEqual(captured["text"], "02. Midnight Drive\nLuna · Nightfall")
        self.assertEqual(captured["label"], "TRACK 02 / 10")
        self.assertTrue(captured["has_cover"])
        # Original templates and cover state are restored after capture.
        self.assertEqual(source.text, "%track_padded%. %title%\n%artist% · %album%")
        self.assertEqual(source.now_playing_label, "TRACK %track_padded% / %track_total%")
        self.assertIsNone(item.karaoke_cover)

        # Visual styling changes must visibly affect the rendered card.
        base_img = self.render(source)
        source.now_playing_show_cover = False
        no_cover_img = self.render(source)
        self.assertNotEqual(base_img, no_cover_img)
        source.now_playing_subtitle_color = "#F59E0B"
        colored_img = self.render(source)
        self.assertNotEqual(no_cover_img, colored_img)

    def test_karaoke_cards_honor_custom_colors_toggles_and_before_lyrics_mode(self) -> None:
        from app.canvas.live_canvas import CanvasScene
        from app.models.playlist import PlaylistTrack
        from app.preview.canvas_snapshot import CanvasSnapshot

        for style in ("karaoke", "karaoke_album"):
            with self.subTest(style=style):
                source = Source(
                    SourceType.NOW_PLAYING, "Karaoke", width=300, height=170,
                    fill_color="#141821", outline_color="#F8FAFC",
                    text="%title%\n%artist%",
                    now_playing_style=style,
                    now_playing_duration_mode="before_lyrics",
                    now_playing_duration=3.0,
                    now_playing_accent_color="#F5C451",
                )
                restored = Source.from_dict(source.to_dict())
                self.assertEqual(restored.now_playing_duration_mode, "before_lyrics")
                self.assertTrue(restored.now_playing_show_track_number)
                self.assertTrue(restored.now_playing_show_pitch)

                base_img = self.render(source)
                source.now_playing_show_pitch = False
                no_pitch_img = self.render(source)
                self.assertNotEqual(base_img, no_pitch_img)
                source.now_playing_show_track_number = False
                no_num_img = self.render(source)
                self.assertNotEqual(no_pitch_img, no_num_img)
                source.fill_color = "#3A1C2E"
                recolored_img = self.render(source)
                self.assertNotEqual(no_num_img, recolored_img)

        # Verify CanvasSnapshot applies custom min/max/lead in before_lyrics mode
        # (first lyric at 7.0s, lead=1.5s -> 5.5s, capped by max=4.0s -> visible at 3.5s, hidden at 4.5s).
        scene = CanvasScene()
        card = Source(
            SourceType.NOW_PLAYING, "Karaoke", width=640, height=360,
            now_playing_style="karaoke",
            now_playing_duration_mode="before_lyrics",
            now_playing_duration=2.0,
            now_playing_min_duration=1.0,
            now_playing_max_duration=4.0,
            now_playing_lyric_lead=1.5,
        )
        restored_card = Source.from_dict(card.to_dict())
        self.assertEqual(restored_card.now_playing_min_duration, 1.0)
        self.assertEqual(restored_card.now_playing_max_duration, 4.0)
        self.assertEqual(restored_card.now_playing_lyric_lead, 1.5)
        item = SourceItem(card)
        scene.addItem(item)
        track = PlaylistTrack(
            "song.mp3", "Title", "Artist", duration_seconds=180.0,
            lyrics=[{"start": 7.0, "end": 10.0, "text": "First line"}],
        )
        visibility: list[bool] = []
        for elapsed in (3.5, 4.5):
            CanvasSnapshot.capture_track(
                scene, track, 1, 1, elapsed,
                elapsed_seconds=elapsed,
                playlist_duration_seconds=180.0,
                playlist_tracks=[track],
                render_prepared_band=lambda: visibility.append(item.isVisible()) or None,
            )
        self.assertEqual(visibility, [True, False])


if __name__ == "__main__":
    unittest.main()
