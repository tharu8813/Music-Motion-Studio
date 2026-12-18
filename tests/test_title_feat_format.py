"""Tests for featuring credit simplification in track titles."""

from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from app.canvas.live_canvas import CanvasScene
from app.canvas.source_item import SourceItem
from app.inspector.source_inspector import SourceInspector
from app.models.playlist import PlaylistTrack
from app.models.source import Source, SourceType
from app.preview.canvas_snapshot import CanvasSnapshot
from app.preview.text_template import expand_track_template
from app.services.source_store import SourceStore
from app.utils.i18n import Translator
from app.utils.title_format import format_display_title


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


class FormatDisplayTitleTests(unittest.TestCase):
    SAMPLE = "노래 이름 (feat. 누구1, 누구2, 누구3, 누구4)"

    def test_user_requested_examples(self) -> None:
        self.assertEqual(
            format_display_title(self.SAMPLE, mode="none"),
            self.SAMPLE,
        )
        self.assertEqual(
            format_display_title(self.SAMPLE, mode="ellipsis", max_artists=2),
            "노래 이름 (feat. 누구1, 누구2...)",
        )
        self.assertEqual(
            format_display_title(self.SAMPLE, mode="count"),
            "노래 이름 (feat. 누구1 외 3명)",
        )
        self.assertEqual(
            format_display_title(self.SAMPLE, mode="remove"),
            "노래 이름",
        )
        self.assertEqual(
            format_display_title(self.SAMPLE, mode="first_last"),
            "노래 이름 (feat. 누구1...누구4)",
        )

    def test_ellipsis_respects_max_artists(self) -> None:
        self.assertEqual(
            format_display_title(self.SAMPLE, mode="ellipsis", max_artists=1),
            "노래 이름 (feat. 누구1...)",
        )
        self.assertEqual(
            format_display_title(self.SAMPLE, mode="ellipsis", max_artists=3),
            "노래 이름 (feat. 누구1, 누구2, 누구3...)",
        )
        # 4 artists with max_artists=4 requires no truncation.
        self.assertEqual(
            format_display_title(self.SAMPLE, mode="ellipsis", max_artists=4),
            self.SAMPLE,
        )

    def test_short_lists_are_not_over_shortened(self) -> None:
        single = "노래 이름 (feat. 누구1)"
        pair = "노래 이름 (feat. 누구1, 누구2)"
        self.assertEqual(format_display_title(single, mode="ellipsis", max_artists=2), single)
        self.assertEqual(format_display_title(single, mode="count"), single)
        self.assertEqual(format_display_title(single, mode="first_last"), single)
        self.assertEqual(format_display_title(single, mode="remove"), "노래 이름")

        self.assertEqual(format_display_title(pair, mode="ellipsis", max_artists=2), pair)
        self.assertEqual(format_display_title(pair, mode="count"), "노래 이름 (feat. 누구1 외 1명)")
        self.assertEqual(format_display_title(pair, mode="first_last"), pair)
        self.assertEqual(format_display_title(pair, mode="remove"), "노래 이름")

    def test_bracket_prefix_and_separator_variants(self) -> None:
        self.assertEqual(
            format_display_title("Song [Feat. A, B & C]", mode="count"),
            "Song [Feat. A 외 2명]",
        )
        self.assertEqual(
            format_display_title("Song (ft. A, B, and C)", mode="first_last"),
            "Song (ft. A...C)",
        )
        self.assertEqual(
            format_display_title("Song (featuring A, B, C)", mode="ellipsis", max_artists=1),
            "Song (featuring A...)",
        )
        self.assertEqual(
            format_display_title("Song （feat. A, B, C）", mode="ellipsis", max_artists=2),
            "Song （feat. A, B...）",
        )
        self.assertEqual(
            format_display_title("Song (feat.A, B, C)", mode="first_last"),
            "Song (feat.A...C)",
        )

    def test_preserves_trailing_text_and_handles_unbracketed_feat(self) -> None:
        self.assertEqual(
            format_display_title("Song (feat. A, B, C) (Remix)", mode="remove"),
            "Song (Remix)",
        )
        self.assertEqual(
            format_display_title("Song (feat. A, B, C) (Remix)", mode="count"),
            "Song (feat. A 외 2명) (Remix)",
        )
        self.assertEqual(
            format_display_title("Song feat. A, B, C, D", mode="ellipsis", max_artists=2),
            "Song feat. A, B...",
        )
        self.assertEqual(
            format_display_title("Song feat. A, B, C, D", mode="remove"),
            "Song",
        )

    def test_non_featuring_text_is_untouched(self) -> None:
        for title in (
            "Normal Song Title",
            "Song (feature film)",
            "Song (ftw)",
            "Left. A, B, C",
        ):
            for mode in ("ellipsis", "count", "remove", "first_last"):
                self.assertEqual(format_display_title(title, mode=mode), title)

        # Removing a title that is only a featuring block must not produce an empty string.
        self.assertEqual(format_display_title("(feat. A, B)", mode="remove"), "(feat. A, B)")


class SourceModelAndTemplateTests(unittest.TestCase):
    def test_source_roundtrip_and_validation(self) -> None:
        source = Source(
            name="Title",
            source_type=SourceType.TEXT,
            text="%title%",
            title_feat_mode="ellipsis",
            title_feat_max_artists=3,
        )
        restored = Source.from_dict(source.to_dict())
        self.assertEqual(restored.title_feat_mode, "ellipsis")
        self.assertEqual(restored.title_feat_max_artists, 3)

        bad_mode = source.to_dict()
        bad_mode["title_feat_mode"] = "invalid_mode"
        with self.assertRaises(ValueError):
            Source.from_dict(bad_mode)

        bad_max = source.to_dict()
        bad_max["title_feat_max_artists"] = 0
        with self.assertRaises(ValueError):
            Source.from_dict(bad_max)

    def test_expand_track_template_formats_title_token(self) -> None:
        track = PlaylistTrack(
            file_path="song.mp3",
            title="노래 이름 (feat. 누구1, 누구2, 누구3, 누구4)",
            artist="가수",
            duration_seconds=180.0,
        )
        self.assertEqual(
            expand_track_template(
                "%title% - %artist%",
                track, 1, 1, 0.0,
                title_feat_mode="count",
            ),
            "노래 이름 (feat. 누구1 외 3명) - 가수",
        )
        self.assertEqual(
            expand_track_template(
                "%title%",
                track, 1, 1, 0.0,
                title_feat_mode="first_last",
            ),
            "노래 이름 (feat. 누구1...누구4)",
        )


class SnapshotAndInspectorTests(unittest.TestCase):
    def test_canvas_snapshot_applies_title_feat_mode_to_text_now_playing_and_track_list(self) -> None:
        _app()
        scene = CanvasScene()
        text_source = Source(
            name="Title Text",
            source_type=SourceType.TEXT,
            text="%title%",
            title_feat_mode="ellipsis",
            title_feat_max_artists=2,
        )
        now_playing_source = Source(
            name="Now Playing",
            source_type=SourceType.NOW_PLAYING,
            title_feat_mode="count",
        )
        track_list_source = Source(
            name="Track List",
            source_type=SourceType.TRACK_LIST,
            track_list_show_number=False,
            track_list_show_artist=False,
            track_list_marker="none",
            title_feat_mode="remove",
        )
        scene.addItem(SourceItem(text_source))
        scene.addItem(SourceItem(now_playing_source))
        scene.addItem(SourceItem(track_list_source))

        track = PlaylistTrack(
            file_path="song.mp3",
            title="노래 이름 (feat. 누구1, 누구2, 누구3, 누구4)",
            artist="가수",
            album="앨범",
            duration_seconds=180.0,
        )
        captured: dict[str, str] = {}

        def observe_band():
            captured["text"] = text_source.text
            captured["now_playing"] = now_playing_source.text
            captured["track_list"] = track_list_source.text
            return None

        CanvasSnapshot.capture_track(
            scene,
            track,
            1,
            1,
            0.5,
            playlist_duration_seconds=180.0,
            playlist_tracks=[track],
            render_prepared_band=observe_band,
        )

        self.assertEqual(captured["text"], "노래 이름 (feat. 누구1, 누구2...)")
        self.assertIn("노래 이름 (feat. 누구1 외 3명)", captured["now_playing"])
        self.assertEqual(captured["track_list"], "노래 이름")
        # Original source text is restored after capture.
        self.assertEqual(text_source.text, "%title%")

    def test_inspector_shows_feat_controls_for_title_sources_and_toggles_max_artists(self) -> None:
        _app()
        store = SourceStore()
        translator = Translator()
        inspector = SourceInspector(store, translator)
        self.addCleanup(inspector.deleteLater)
        self.addCleanup(inspector.close)

        text_source = Source(name="Title", source_type=SourceType.TEXT, text="%title%")
        time_source = Source(name="Clock", source_type=SourceType.TIME)
        store.replace([text_source, time_source])

        store.select(text_source.id)
        self.assertTrue(inspector._field_visibility["title_feat_mode"])
        self.assertFalse(inspector._field_visibility["title_feat_max_artists"])

        ellipsis_index = inspector.title_feat_mode_combo.findData("ellipsis")
        inspector.title_feat_mode_combo.setCurrentIndex(ellipsis_index)
        self.assertEqual(text_source.title_feat_mode, "ellipsis")
        self.assertTrue(inspector._field_visibility["title_feat_max_artists"])

        inspector.title_feat_max_artists_spin.setValue(3)
        self.assertEqual(text_source.title_feat_max_artists, 3)

        count_index = inspector.title_feat_mode_combo.findData("count")
        inspector.title_feat_mode_combo.setCurrentIndex(count_index)
        self.assertEqual(text_source.title_feat_mode, "count")
        self.assertFalse(inspector._field_visibility["title_feat_max_artists"])

        store.select(time_source.id)
        self.assertFalse(inspector._field_visibility["title_feat_mode"])
        self.assertFalse(inspector._field_visibility["title_feat_max_artists"])


if __name__ == "__main__":
    unittest.main()
