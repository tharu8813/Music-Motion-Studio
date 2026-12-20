"""Tests for playlist text tokens, cycling text sources, and grouped element templates."""

from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPointF
from PySide6.QtWidgets import QApplication

from app.canvas.live_canvas import LiveCanvas
from app.canvas.source_item import SourceItem
from app.models.playlist import PlaylistTrack
from app.models.source import Source, SourceType
from app.presets.element_templates import (
    ELEMENT_TEMPLATE_PARENT,
    ElementTemplateService,
)
from app.presets.preset_service import PresetService
from app.preview.canvas_snapshot import CanvasSnapshot
from app.inspector.source_inspector import SourceInspector
from app.utils.i18n import Translator
from app.preview.text_template import (
    expand_placeholder_labels,
    expand_track_template,
    resolve_cycled_text,
)
from app.services.source_store import SourceStore


class TextCycleAndTokensTests(unittest.TestCase):
    """Verify new playlist tokens, line cycling, and grouped element templates."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def _sample_tracks(self) -> list[PlaylistTrack]:
        return [
            PlaylistTrack("t1.mp3", "혼코노", "하은", "Single", duration_seconds=210.0, pitch_semitones=2),
            PlaylistTrack("t2.mp3", "가시", "버즈", "Effect", duration_seconds=240.0, pitch_semitones=0),
            PlaylistTrack("t3.mp3", "공허해", "위너", "2014 S/S", duration_seconds=220.0, pitch_semitones=-1),
        ]

    def test_expand_track_template_supports_upcoming_remaining_and_pitch_tokens(self) -> None:
        tracks = self._sample_tracks()
        total_duration = sum(t.duration_seconds for t in tracks)  # 670s = 11m 10s -> 12 min
        rendered = expand_track_template(
            "%track_padded% %title% (%pitch%) | %next_track_padded% %next_title% - %next_artist% | "
            "%next2_track_padded% %next2_title% | %remaining_tracks_padded%곡 %remaining_minutes_padded%분 | %remaining_time%",
            tracks[0],
            track_number=1,
            track_total=3,
            start_seconds=0.0,
            track_elapsed_seconds=10.0,
            playlist_duration_seconds=total_duration,
            playlist_tracks=tracks,
        )
        # Remaining video seconds = 660s = exact 11 min -> 011분; track remaining = 200s = 03:20
        self.assertEqual(
            rendered,
            "01 혼코노 (+2) | 02 가시 - 버즈 | 03 공허해 | 002곡 011분 | 03:20",
        )

        # On the last track, next/next2 tokens resolve empty and remaining tracks is 000.
        last_rendered = expand_track_template(
            "%remaining_tracks_padded%곡|%next_title%|%next2_track%|%pitch%",
            tracks[2],
            track_number=3,
            track_total=3,
            start_seconds=450.0,
            track_elapsed_seconds=100.0,
            playlist_duration_seconds=total_duration,
            playlist_tracks=tracks,
        )
        self.assertEqual(last_rendered, "000곡|||-1")

    def test_resolve_cycled_text_skips_empty_token_lines_and_transitions(self) -> None:
        tracks = self._sample_tracks()
        template = (
            "%track_padded% %title%\n"
            "%next_track_padded% %next_title%\n"
            "%next2_track_padded% %next2_title%"
        )

        def expand_for(track_idx: int):
            return lambda chunk: expand_track_template(
                chunk, tracks[track_idx], track_idx + 1, len(tracks),
                0.0, 0.0, 670.0, playlist_tracks=tracks,
            )

        # Track 1 has 3 active slides.
        s0 = resolve_cycled_text(template, 1.0, 4.0, "slide_up", 0.4, expand_for(0))
        self.assertEqual(s0.text, "01 혼코노")
        self.assertFalse(s0.transitioning)

        # At 4.1s, transitioning from slide 0 -> slide 1.
        s1_mid = resolve_cycled_text(template, 4.1, 4.0, "slide_up", 0.4, expand_for(0))
        self.assertEqual(s1_mid.text, "02 가시")
        self.assertEqual(s1_mid.previous_text, "01 혼코노")
        self.assertTrue(s1_mid.transitioning)
        self.assertGreater(s1_mid.transition_progress, 0.0)
        self.assertLess(s1_mid.transition_progress, 1.0)

        # At 8.5s, settled on slide 2.
        s2 = resolve_cycled_text(template, 8.5, 4.0, "slide_up", 0.4, expand_for(0))
        self.assertEqual(s2.text, "03 공허해")
        self.assertFalse(s2.transitioning)

        # On Track 3 (last track), slides 2 and 3 have only empty tokens -> skipped!
        last_state = resolve_cycled_text(template, 4.5, 4.0, "slide_up", 0.4, expand_for(2))
        self.assertEqual(last_state.text, "03 공허해")
        self.assertFalse(last_state.transitioning)

    def test_source_round_trip_and_validation_for_text_cycle_fields(self) -> None:
        source = Source(
            source_type=SourceType.TEXT,
            name="Top Bar",
            text="A\nB",
            text_cycle_enabled=True,
            text_cycle_interval=5.5,
            text_cycle_transition="fade",
            text_cycle_transition_duration=0.4,
        )
        restored = Source.from_dict(source.to_dict())
        self.assertTrue(restored.text_cycle_enabled)
        self.assertAlmostEqual(restored.text_cycle_interval, 5.5)
        self.assertEqual(restored.text_cycle_transition, "fade")
        self.assertAlmostEqual(restored.text_cycle_transition_duration, 0.4)

        bad = source.to_dict()
        bad["text_cycle_transition"] = "invalid_style"
        with self.assertRaises(ValueError):
            Source.from_dict(bad)

    def test_placeholder_labels_cover_new_tokens(self) -> None:
        rendered_ko = expand_placeholder_labels(
            "%remaining_tracks_padded%곡 %remaining_minutes_padded%분 %next_title%",
            korean=True,
        )
        self.assertEqual(rendered_ko, "(003)곡 (015)분 (다음 곡 제목)")

    def test_karaoke_top_bar_element_template_and_preset_render_cleanly(self) -> None:
        name, sources = ElementTemplateService.build(
            "karaoke_top_bar", 1280.0, 720.0, base_z=5, korean=True,
        )
        self.assertEqual(name, "노래방 상단 정보바")
        self.assertEqual(len(sources), 3)
        self.assertTrue(all(s.source_type is SourceType.TEXT for s in sources))
        self.assertTrue(all(s.text_cycle_enabled for s in sources))

        # Drop repositioning keeps all sources inside the artboard.
        _, dropped = ElementTemplateService.build(
            "karaoke_top_bar", 1280.0, 720.0, base_z=0, position=(640.0, 360.0),
        )
        for s in dropped:
            self.assertGreaterEqual(s.x, 0.0)
            self.assertGreaterEqual(s.y, 0.0)
            self.assertLessEqual(s.x + s.width, 1280.0 + 0.5)
            self.assertLessEqual(s.y + s.height, 720.0 + 0.5)

        # Full preset exists and builds cleanly.
        preset_ids = {p.identifier for p in PresetService.all()}
        self.assertIn("karaoke_bar", preset_ids)
        preset = next(p for p in PresetService.all() if p.identifier == "karaoke_bar")
        preset_sources = preset.builder()
        self.assertGreaterEqual(len(preset_sources), 5)

        # Capture a frame with cycling text in transition and verify state is restored cleanly.
        store = SourceStore()
        translator = Translator()
        canvas = LiveCanvas(store, translator)
        for s in sources:
            store.add(s)
        store.add_group(name, [s.id for s in sources])
        self.assertEqual(len(store.groups()), 1)

        tracks = self._sample_tracks()
        original_texts = [s.text for s in sources]
        image = CanvasSnapshot.capture_track(
            canvas.scene_model,
            tracks[0],
            track_number=1,
            track_total=3,
            elapsed_seconds=4.15,
            start_seconds=0.0,
            playlist_duration_seconds=670.0,
            playlist_tracks=tracks,
            output_scale=0.5,
        )
        self.assertFalse(image.isNull())
        self.assertEqual([s.text for s in sources], original_texts)
        for item in canvas.scene_model.items():
            if isinstance(item, SourceItem):
                self.assertIsNone(item._text_cycle_transition)

        # Verify SourceInspector binds and toggles text_cycle controls cleanly.
        inspector = SourceInspector(store, translator)
        store.select(sources[0].id)
        inspector.set_sources([sources[0]], sources[0])
        self.assertTrue(inspector.text_cycle_enabled_check.isChecked())
        self.assertAlmostEqual(inspector.text_cycle_interval_spin.value(), 4.0)
        self.assertEqual(inspector.text_cycle_transition_combo.currentData(), "slide_up")


if __name__ == "__main__":
    unittest.main()
