"""The "CD player" album frame and the seamless "solid mirror" visualizer."""

from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPointF, QRectF  # noqa: E402
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from app.canvas.live_canvas import CanvasScene  # noqa: E402
from app.canvas.source_item import SourceItem  # noqa: E402
from app.models.playlist import PlaylistTrack  # noqa: E402
from app.models.source import Source, SourceType  # noqa: E402
from app.preview.canvas_snapshot import CanvasSnapshot  # noqa: E402
from app.preview.frame_state import album_disc_angle, album_disc_label  # noqa: E402
from app.renderer.export_timeline import ExportTimelinePlanner  # noqa: E402
from app.utils.cd_disc_paint import disc_geometry, paint_cd_cover, wedge_path  # noqa: E402
from app.utils.visualizer_paint import draw_visualizer_content  # noqa: E402


def _cd_cover(**overrides) -> Source:
    source = Source(SourceType.ALBUM_COVER, "Cover", width=200, height=200)
    source.album_frame_style = "cd"
    for name, value in overrides.items():
        setattr(source, name, value)
    return source


def _artwork() -> QImage:
    art = QImage(64, 64, QImage.Format.Format_ARGB32_Premultiplied)
    for y in range(64):
        for x in range(64):
            art.setPixelColor(x, y, QColor("#E0504A" if x < 32 else "#2E6FD8"))
    return art


def _paint(angle: float) -> QImage:
    image = QImage(200, 200, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(0)
    painter = QPainter(image)
    paint_cd_cover(painter, QRectF(0, 0, 200, 200), _artwork(), angle=angle, label="Title · Artist")
    painter.end()
    return image


class CdAlbumFrameTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def test_disc_angle_follows_the_track_clock(self) -> None:
        source = _cd_cover(album_disc_rpm=15.0)
        self.assertEqual(album_disc_angle(source, 0.0), 0.0)
        self.assertAlmostEqual(album_disc_angle(source, 1.0), 90.0)
        self.assertAlmostEqual(album_disc_angle(source, 5.0), 90.0)  # wraps every 4 s
        source.album_disc_rpm = 0.0
        self.assertEqual(album_disc_angle(source, 3.0), 0.0)
        self.assertEqual(album_disc_angle(_cd_cover(album_frame_style="vinyl"), 3.0), 0.0)

    def test_label_joins_title_and_artist(self) -> None:
        track = PlaylistTrack("song.mp3", "Summer", artist="Paul Blanco")
        self.assertEqual(album_disc_label(track), "Summer · Paul Blanco")
        self.assertEqual(album_disc_label(PlaylistTrack("x.mp3", "Solo", artist="")), "Solo")

    def test_spinning_cover_is_never_cached_as_static(self) -> None:
        source = _cd_cover(content_path="cover.png")
        self.assertTrue(source.spins_disc)
        self.assertFalse(CanvasSnapshot.source_is_capture_invariant(source, 60.0))
        self.assertFalse(CanvasSnapshot.source_is_preview_track_static(source))
        source.album_frame_style = "rounded"
        self.assertTrue(CanvasSnapshot.source_is_capture_invariant(source, 60.0))
        self.assertTrue(CanvasSnapshot.source_is_preview_track_static(source))

    def test_export_samples_a_spinning_disc_every_frame(self) -> None:
        track = PlaylistTrack("song.mp3", "Song", duration_seconds=10.0)
        still = list(ExportTimelinePlanner._stable_sample_points(
            track, 0.0, 0.0, 10.0, [_cd_cover(album_frame_style="rounded")], 30))
        spinning = list(ExportTimelinePlanner._stable_sample_points(
            track, 0.0, 0.0, 10.0, [_cd_cover()], 30))
        self.assertGreater(len(spinning), len(still) + 200)

    def test_only_the_disc_turns(self) -> None:
        rest, turned = _paint(0.0), _paint(90.0)
        rect = QRectF(0, 0, 200, 200)
        center, radius = disc_geometry(rect)
        wedge = wedge_path(rect)
        # Outside the opening the cover is untouched.
        for point in ((20, 20), (30, 170), (60, 100)):
            self.assertFalse(wedge.contains(QPointF(*point)))
            self.assertEqual(rest.pixelColor(*point), turned.pixelColor(*point))
        # The printed artwork on the disc moves with the rotation.
        probe = QPointF(center.x() + radius * 0.8, center.y())
        self.assertTrue(wedge.contains(probe))
        self.assertNotEqual(rest.pixelColor(probe.toPoint()), turned.pixelColor(probe.toPoint()))

    def test_preview_capture_turns_the_disc_and_restores_the_item(self) -> None:
        scene = CanvasScene()
        source = _cd_cover(x=0, y=0)
        item = SourceItem(source)
        scene.addItem(item)
        track = PlaylistTrack("track.wav", "Summer", artist="Paul Blanco", duration_seconds=10)

        def capture(elapsed: float) -> bytes:
            image = CanvasSnapshot.capture_track(
                scene, track, 1, 1, 0.0, elapsed_seconds=elapsed,
                output_scale=0.5, timeline_seconds=elapsed,
            )
            return bytes(image.constBits())

        self.assertNotEqual(capture(0.0), capture(1.0))
        self.assertEqual(capture(1.0), capture(1.0))
        self.assertEqual(item._disc_angle, 0.0)
        self.assertIsNone(item._disc_label)

    def test_canvas_applies_outline_fill_and_image_fit(self) -> None:
        def canvas(source: Source, artwork: QImage | None) -> QImage:
            scene = CanvasScene()
            item = SourceItem(source)
            scene.addItem(item)
            if artwork is not None:
                item._pixmap = QPixmap.fromImage(artwork)
            image = QImage(240, 240, QImage.Format.Format_ARGB32_Premultiplied)
            image.fill(0)
            painter = QPainter(image)
            painter.translate(20, 20)
            item.paint(painter, None)
            painter.end()
            return image

        base = _cd_cover(x=0, y=0, fill_color="#00FF00")
        # Outline: drawn on the cover edge.
        outlined = Source.from_dict(base.to_dict())
        outlined.outline_width = 8
        outlined.outline_color = "#FF0000"
        self.assertEqual(canvas(outlined, _artwork()).pixelColor(20, 120).name(), "#ff0000")
        # Fill colour stands in for missing artwork.
        self.assertEqual(canvas(base, None).pixelColor(40, 120).name(), "#00ff00")
        # Contain fit letterboxes wide artwork over the fill.
        wide = QImage(200, 100, QImage.Format.Format_ARGB32_Premultiplied)
        wide.fill(QColor("#0000FF"))
        contained = Source.from_dict(base.to_dict())
        contained.image_fit_mode = "contain"
        image = canvas(contained, wide)
        self.assertEqual(image.pixelColor(40, 30).name(), "#00ff00")
        self.assertEqual(image.pixelColor(40, 120).name(), "#0000ff")
        self.assertEqual(canvas(base, wide).pixelColor(40, 30).name(), "#0000ff")

    def test_direction_and_label_template(self) -> None:
        source = _cd_cover(album_disc_rpm=15.0, album_disc_clockwise=False)
        self.assertAlmostEqual(album_disc_angle(source, 1.0), 270.0)
        track = PlaylistTrack("dir/live.mp3", "Summer", artist="", album="Seasons")
        self.assertEqual(album_disc_label(track, "%album% / %filename%"), "Seasons / live")
        self.assertEqual(album_disc_label(track), "Summer")  # dangling separator trimmed
        self.assertEqual(album_disc_label(track, ""), "")

    def test_every_cd_option_changes_the_canvas(self) -> None:
        def canvas(source: Source) -> QImage:
            scene = CanvasScene()
            item = SourceItem(source)
            scene.addItem(item)
            item._pixmap = QPixmap.fromImage(_artwork())
            image = QImage(200, 200, QImage.Format.Format_ARGB32_Premultiplied)
            image.fill(0)
            painter = QPainter(image)
            item.paint(painter, None)
            painter.end()
            return image

        base = _cd_cover(x=0, y=0)
        reference = canvas(base)
        for name, value in (
            ("album_disc_label", "OTHER TEXT"), ("album_disc_label_color", "#FF0000"),
            ("album_disc_ring_color", "#FFD400"), ("album_disc_surface", "silver"),
            ("album_disc_size", 0.3), ("album_disc_opening", 60.0),
            ("album_disc_sleeve_color", "#202020"),
        ):
            with self.subTest(name=name):
                changed = Source.from_dict(base.to_dict())
                setattr(changed, name, value)
                restored = Source.from_dict(changed.to_dict())
                self.assertEqual(getattr(restored, name), value)
                self.assertNotEqual(canvas(restored), reference)

    def test_invalid_cd_options_are_rejected(self) -> None:
        for name, value in (("album_disc_surface", "gold"), ("album_disc_size", 0.9),
                            ("album_disc_opening", 10.0), ("album_disc_ring_color", "red")):
            with self.subTest(name=name):
                source = _cd_cover()
                setattr(source, name, value)
                with self.assertRaises(ValueError):
                    Source.from_dict(source.to_dict())

    def test_round_trip_keeps_disc_speed(self) -> None:
        source = _cd_cover(album_disc_rpm=33.0)
        restored = Source.from_dict(source.to_dict())
        self.assertEqual(restored.album_frame_style, "cd")
        self.assertEqual(restored.album_disc_rpm, 33.0)
        source.album_disc_rpm = 500.0
        with self.assertRaises(ValueError):
            Source.from_dict(source.to_dict())


class SolidMirrorVisualizerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def test_bars_merge_into_one_shape_without_gaps(self) -> None:
        image = QImage(400, 100, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(0)
        painter = QPainter(image)
        draw_visualizer_content(painter, QRectF(0, 0, 400, 100), [0.8] * 16,
                                style="mirror_fill", color=QColor("#FFFFFF"), line_width=4)
        painter.end()
        # Every column is covered above and below the centre line: no gaps.
        for x in range(4, 396):
            self.assertGreater(image.pixelColor(x, 35).alpha(), 200, x)
            self.assertGreater(image.pixelColor(x, 65).alpha(), 200, x)
        # Mirrored about the centre.
        self.assertEqual(image.pixelColor(200, 20).alpha(), image.pixelColor(200, 79).alpha())

    def test_one_sided_solid_grows_from_the_bottom_only(self) -> None:
        image = QImage(400, 100, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(0)
        painter = QPainter(image)
        draw_visualizer_content(painter, QRectF(0, 0, 400, 100), [0.5] * 16,
                                style="solid_fill", color=QColor("#FFFFFF"), line_width=4)
        painter.end()
        for x in range(4, 396):
            self.assertGreater(image.pixelColor(x, 98).alpha(), 200, x)  # no gaps at the base
            self.assertGreater(image.pixelColor(x, 70).alpha(), 200, x)
            self.assertEqual(image.pixelColor(x, 20).alpha(), 0, x)  # nothing above the peaks


if __name__ == "__main__":
    unittest.main()
