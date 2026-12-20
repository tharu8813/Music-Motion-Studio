"""Regression tests for automatic track analysis persistence, sync, and karaoke BPM."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from threading import Event
import unittest
from unittest.mock import MagicMock, patch

from PySide6.QtWidgets import QApplication, QMessageBox

from app import __version__
from app.automix.analysis.service import AnalysisService
from app.automix.models import TrackAnalysis
from app.automix.structure.models import TrackSection, TrackStructureAnalysis
from app.automix.structure.service import StructureAnalysisService
from app.inspector.editors.lyrics_editor import LyricsSection
from app.models.playlist import PlaylistTrack
from app.models.project import ProjectDocument
from app.models.source import Source, SourceType
from app.preview.canvas_snapshot import _karaoke_rows
from app.preview.frame_state import resolve_lyrics_cue_state
from app.services.karaoke_break import (
    DEFAULT_KARAOKE_BPM, break_events, resolve_karaoke_beats, resolve_karaoke_bpm,
)
from app.services.playlist_service import PlaylistService
from app.services.project_service import ProjectService
from app.services.track_tempo_service import analyze_track_tempos, prepare_track_tempos, track_tempo_from_track
from app.ui.main_window import MainWindow


def _sample_analysis(track_id: str, path: str = "song.mp3", bpm: float = 150.0) -> TrackAnalysis:
    step = 60.0 / bpm
    beats = tuple(round(i * step, 4) for i in range(1, 20))
    downbeats = beats[::4]
    return TrackAnalysis(
        track_id=track_id,
        source_path=path,
        duration_seconds=30.0,
        bpm=bpm,
        bpm_confidence=0.9,
        beats=beats,
        downbeats=downbeats,
        meter_numerator=4,
        meter_denominator=4,
        meter_confidence=0.85,
        key="C major",
        key_confidence=0.8,
        energy=0.72,
        analyzer_id="basic",
        analyzer_version="7",
    )


def _sample_structure(track_id: str, path: str = "song.mp3") -> TrackStructureAnalysis:
    return TrackStructureAnalysis(
        track_id=track_id,
        source_path=path,
        duration_seconds=30.0,
        intro_end_seconds=4.0,
        outro_start_seconds=26.0,
        sections=(TrackSection(0.0, 15.0, energy=0.5), TrackSection(15.0, 30.0, energy=0.8)),
        analyzer_id="sonara",
        analyzer_version="1",
    )


class TrackAnalysisPersistenceAndSyncTests(unittest.TestCase):
    def test_playlist_track_persists_analysis_and_structure_roundtrip(self) -> None:
        track = PlaylistTrack("song.mp3", "Song", duration_seconds=30.0)
        analysis = _sample_analysis(track.id, track.file_path, bpm=144.0)
        structure = _sample_structure(track.id, track.file_path)

        track.set_analysis(analysis)
        track.set_structure_analysis(structure)
        self.assertAlmostEqual(track.analyzed_bpm, 144.0)

        payload = track.to_dict()
        self.assertIn("analysis", payload)
        self.assertIn("structure_analysis", payload)

        restored = PlaylistTrack.from_dict(payload)
        self.assertAlmostEqual(restored.analyzed_bpm, 144.0)
        self.assertEqual(restored.track_analysis(), analysis)
        self.assertEqual(restored.track_structure(), structure)

    def test_duplicate_track_copies_saved_analysis_and_structure(self) -> None:
        service = PlaylistService()
        track = PlaylistTrack("song.mp3", "Song", duration_seconds=30.0)
        track.set_analysis(_sample_analysis(track.id, track.file_path, bpm=132.0))
        track.set_structure_analysis(_sample_structure(track.id, track.file_path))
        service.add_tracks([track])

        service.duplicate([track.id])
        self.assertEqual(len(service.tracks), 2)
        duplicated = service.tracks[1]
        self.assertNotEqual(duplicated.id, track.id)
        self.assertAlmostEqual(duplicated.analyzed_bpm, 132.0)
        self.assertIsNotNone(duplicated.track_structure())

    def test_analysis_and_structure_services_reuse_persisted_track_data(self) -> None:
        track = PlaylistTrack("song.mp3", "Song", duration_seconds=30.0)
        analysis = _sample_analysis(track.id, track.file_path, bpm=128.0)
        structure = _sample_structure(track.id, track.file_path)
        track.set_analysis(analysis)
        track.set_structure_analysis(structure)

        provider = MagicMock()
        provider.provider_id = "basic"
        provider.version = "7"
        result = AnalysisService(provider).analyze_tracks([track])
        provider.analyze.assert_not_called()
        self.assertEqual(result.analyses[track.id], analysis)

        struct_provider = MagicMock()
        struct_provider.provider_id = "sonara"
        struct_provider.version = "1"
        struct_result = StructureAnalysisService(struct_provider).analyze_tracks([track])
        struct_provider.analyze.assert_not_called()
        self.assertEqual(struct_result.analyses[track.id], structure)

    def test_track_tempo_service_reuses_persisted_analysis_and_supports_karaoke(self) -> None:
        track = PlaylistTrack("song.mp3", "Song", duration_seconds=30.0)
        track.set_analysis(_sample_analysis(track.id, track.file_path, bpm=150.0))

        tempo = track_tempo_from_track(track)
        self.assertIsNotNone(tempo)
        self.assertAlmostEqual(60.0 / tempo.period, 150.0, places=2)

        with patch("app.automix.analysis.registry.create_analysis_provider") as factory:
            tempos = analyze_track_tempos([track], None, Event())
            factory.assert_not_called()
        self.assertIn(track.id, tempos)

        karaoke_source = Source(SourceType.LYRICS, "Lyrics", subtitle_design="karaoke")
        prepared = prepare_track_tempos([track], [karaoke_source], Path("ffmpeg"), Event())
        self.assertIn(track.id, prepared)
        self.assertAlmostEqual(60.0 / prepared[track.id].period, 150.0, places=2)

    def test_karaoke_tempo_option_removed_and_uses_analyzed_bpm_automatically(self) -> None:
        app = QApplication.instance() or QApplication([])
        self.assertIsNotNone(app)
        from PySide6.QtWidgets import QDoubleSpinBox, QPushButton

        editor = LyricsSection(lambda *_args: QDoubleSpinBox(), lambda: QPushButton())
        self.assertNotIn("subtitle_break_bpm", editor.widgets)
        self.assertNotIn("subtitle_break_bpm", editor.LABELS)

        # Legacy projects saved with subtitle_break_bpm remain readable.
        legacy_source = Source(SourceType.LYRICS, "Lyrics", subtitle_design="karaoke").to_dict()
        legacy_source["subtitle_break_bpm"] = 140.0
        restored = Source.from_dict(legacy_source)
        self.assertFalse(hasattr(restored, "subtitle_break_bpm"))
        self.assertNotIn("subtitle_break_bpm", restored.to_dict())

        # Analyzed BPM drives karaoke break timing automatically (150 BPM -> 0.4s per beat).
        track = PlaylistTrack("song.mp3", "Song", duration_seconds=30.0)
        track.lyrics = [
            {"start": 0.0, "end": 2.0, "text": "First"},
            {"start": 16.0, "end": 18.0, "text": "Second"},
        ]
        self.assertEqual(resolve_karaoke_bpm(track=track), DEFAULT_KARAOKE_BPM)

        track.set_analysis(_sample_analysis(track.id, track.file_path, bpm=150.0))
        self.assertAlmostEqual(resolve_karaoke_bpm(track=track), 150.0)

        events_150 = break_events(restored, 2.0, 16.0, bpm=resolve_karaoke_bpm(track=track))
        # Count starts 4 beats before 16.0 at 150 BPM -> 16.0 - 4 * 0.4 = 14.4s.
        count_times = [t for t, label in events_150 if label == "3"]
        self.assertEqual(len(count_times), 1)
        self.assertAlmostEqual(count_times[0], 14.4, places=3)

        state = resolve_lyrics_cue_state(track, 14.45, 0.0, 0.0, "none", 0.0)
        rows = _karaoke_rows(track, restored, 14.45, state)
        self.assertIsNotNone(rows)
        self.assertEqual(rows[0][1], "3")

    def test_karaoke_break_locks_to_musical_beat_phase_even_when_lyric_starts_offbeat(self) -> None:
        source = Source(SourceType.LYRICS, "Lyrics", subtitle_design="karaoke")
        # 120 BPM (0.5 s/beat), beat phase offset by +0.2 s: 0.2, 0.7, ..., 16.2, 16.7
        beats = tuple(round(0.2 + i * 0.5, 4) for i in range(40))
        track = PlaylistTrack("song.mp3", "Song", duration_seconds=30.0)
        track.set_analysis(TrackAnalysis(
            track_id=track.id, source_path=track.file_path, duration_seconds=30.0,
            bpm=120.0, bpm_confidence=0.95, beats=beats, downbeats=beats[::4],
            meter_numerator=4, meter_denominator=4, meter_confidence=0.9,
            analyzer_id="basic", analyzer_version="7",
        ))
        # Lyric starts at 16.40 s (0.20 s AFTER the 16.20 s beat).
        # Countdown ticks must lock to 14.2, 14.7, 15.2, 15.7 — NOT 14.4, 14.9, 15.4, 15.9.
        resolved_beats = resolve_karaoke_beats(track=track)
        events = dict(
            (label, timestamp) for timestamp, label in break_events(
                source, 2.0, 16.40, bpm=resolve_karaoke_bpm(track=track), beats=resolved_beats,
            ) if label
        )
        self.assertAlmostEqual(events["3"], 14.2, places=3)
        self.assertAlmostEqual(events["2"], 14.7, places=3)
        self.assertAlmostEqual(events["1"], 15.2, places=3)
        self.assertAlmostEqual(events["시작!"], 15.7, places=3)

        # Quiet intro before beats[0]: still phase-locked to the fitted BeatGrid.
        late_beats = tuple(round(5.2 + i * 0.5, 4) for i in range(30))
        intro_events = dict(
            (label, timestamp) for timestamp, label in break_events(
                source, None, 3.85, bpm=120.0, beats=late_beats,
            ) if label
        )
        self.assertAlmostEqual(intro_events["3"], 1.7, places=3)
        self.assertAlmostEqual(intro_events["시작!"], 3.2, places=3)

    def test_track_tempo_aligns_bar_phase_to_downbeat_and_handles_missed_beats(self) -> None:
        from app.services.track_tempo_service import track_tempo

        # Beat 0 at 0.3s is beat 3 of the bar; first downbeat is beat index 2 (1.3s).
        beats = (0.3, 0.8, 1.3, 1.8, 2.3, 2.8, 3.8)  # missed beat at 3.3s
        analysis = TrackAnalysis(
            track_id="t1", source_path="song.mp3", duration_seconds=10.0,
            bpm=120.0, bpm_confidence=0.95, beats=beats, downbeats=(1.3,),
            meter_numerator=4, meter_denominator=4, meter_confidence=0.9,
        )
        tempo = track_tempo(analysis)
        self.assertIsNotNone(tempo)
        # Downbeat at 1.3s should land on a multiple of 4 beats (beat 4.0).
        self.assertAlmostEqual(tempo.beat_at(1.3) % 4.0, 0.0, places=5)
        # Across the missed beat between 2.8s and 3.8s, 3.3s advances a full beat (not half).
        self.assertAlmostEqual(tempo.beat_at(3.3) - tempo.beat_at(2.8), 1.0, places=5)

    def test_karaoke_countdown_renders_above_left_lyric_for_all_designs(self) -> None:
        from app.canvas.live_canvas import CanvasScene
        from app.canvas.source_item import SourceItem
        from app.preview.canvas_snapshot import CanvasSnapshot

        app = QApplication.instance() or QApplication([])
        self.assertIsNotNone(app)
        track = PlaylistTrack("song.mp3", "Song", duration_seconds=30.0)
        track.lyrics = [
            {"start": 0.0, "end": 2.0, "text": "First"},
            {"start": 16.0, "end": 18.0, "text": "Second line"},
            {"start": 18.0, "end": 20.0, "text": "Third line"},
        ]
        rendered_by_style: dict[str, bytes] = {}
        for style in ("circle", "dots", "pill", "ring", "text"):
            source = Source(
                SourceType.LYRICS, "Lyrics", x=0, y=0, width=640, height=240,
                subtitle_design="karaoke", subtitle_break_countdown_style=style,
            )
            restored = Source.from_dict(source.to_dict())
            self.assertEqual(restored.subtitle_break_countdown_style, style)
            scene = CanvasScene()
            scene.set_artboard_size(640, 240)
            scene.addItem(SourceItem(restored))
            # t = 14.0s at 120 BPM -> countdown "3" is active above the left lyric.
            img_count = CanvasSnapshot.capture_track(scene, track, 1, 1, 0, elapsed_seconds=14.0)
            img_preview = CanvasSnapshot.capture_track(scene, track, 1, 1, 0, elapsed_seconds=13.0)
            raw_count = bytes(img_count.constBits())
            raw_preview = bytes(img_preview.constBits())
            self.assertNotEqual(raw_count, raw_preview)
            rendered_by_style[style] = raw_count
            # Verify countdown pixels appear in the left half above the center.
            left_diff = any(
                img_count.pixelColor(x, y) != img_preview.pixelColor(x, y)
                for y in range(0, 120, 2) for x in range(0, 320, 4)
            )
            self.assertTrue(left_diff, f"Expected countdown above left lyric for style={style}")

        # Distinct designs produce visually distinct renderings.
        self.assertEqual(len(set(rendered_by_style.values())), 5)

    def test_karaoke_design_and_font_design_disable_inapplicable_options_and_use_visual_combos(self) -> None:
        from app.inspector.source_inspector import SourceInspector
        from app.services.source_store import SourceStore
        from app.utils.i18n import Translator
        from app.widgets.visual_preset_combo import VisualPresetComboBox, _preview_icon

        app = QApplication.instance() or QApplication([])
        self.assertIsNotNone(app)
        store = SourceStore()
        inspector = SourceInspector(store, Translator())
        self.addCleanup(inspector.deleteLater)

        # All three design selectors are VisualPresetComboBox with rendered icons.
        sample_source = Source(SourceType.LYRICS, "Lyrics", subtitle_design="karaoke")
        for key in ("subtitle_design", "subtitle_font_design", "subtitle_break_countdown_style"):
            combo = inspector.lyrics.widgets[key]
            self.assertIsInstance(combo, VisualPresetComboBox)
            self.assertGreaterEqual(combo.count(), 2)
            for idx in range(combo.count()):
                icon = _preview_icon(combo.preview_kind, combo.itemData(idx), 0.0, sample_source)
                self.assertFalse(icon.isNull(), f"Expected non-null preview icon for {key}[{idx}]")

        source = Source(SourceType.LYRICS, "Lyrics", subtitle_design="classic", subtitle_font_design="karaoke")
        store.add(source)
        store.select(source.id)

        # Classic design: layout, animation, and typography controls are enabled.
        self.assertTrue(inspector._field_widgets["subtitle_context_lines"].isEnabled())
        self.assertTrue(inspector._field_widgets["subtitle_animation"].isEnabled())
        self.assertTrue(inspector._field_widgets["font_weight"].isEnabled())
        self.assertTrue(inspector._field_widgets["text_color"].isEnabled())

        # Switch to Karaoke design + Karaoke font design: both groups disable inapplicable options.
        store.update(source.id, subtitle_design="karaoke", subtitle_font_design="karaoke")
        self.assertFalse(inspector._field_widgets["subtitle_context_lines"].isEnabled())
        self.assertFalse(inspector._field_widgets["subtitle_animation"].isEnabled())
        self.assertFalse(inspector._field_widgets["subtitle_auto_wrap"].isEnabled())
        self.assertFalse(inspector._field_widgets["text_alignment"].isEnabled())
        self.assertFalse(inspector._field_widgets["font_weight"].isEnabled())
        self.assertFalse(inspector._field_widgets["text_color"].isEnabled())
        self.assertFalse(inspector._field_widgets["text_stroke_width"].isEnabled())
        self.assertFalse(inspector._field_widgets["subtitle_current_scale"].isEnabled())
        self.assertTrue(inspector._field_widgets["subtitle_break_countdown_style"].isEnabled())

        # Switch font design to Classic while keeping Karaoke layout: font options re-enable.
        store.update(source.id, subtitle_font_design="classic")
        self.assertFalse(inspector._field_widgets["subtitle_context_lines"].isEnabled())
        self.assertFalse(inspector._field_widgets["subtitle_animation"].isEnabled())
        self.assertTrue(inspector._field_widgets["font_weight"].isEnabled())
        self.assertTrue(inspector._field_widgets["text_color"].isEnabled())
        self.assertTrue(inspector._field_widgets["text_stroke_width"].isEnabled())
        self.assertTrue(inspector._field_widgets["subtitle_current_scale"].isEnabled())

        # Countdown count == 0 disables countdown design selector.
        store.update(source.id, subtitle_break_count=0.0)
        self.assertFalse(inspector._field_widgets["subtitle_break_countdown_style"].isEnabled())


class MainWindowAutoAnalysisSyncTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.window = MainWindow()

    def tearDown(self) -> None:
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()

    def test_adding_track_triggers_background_analysis_even_when_not_automix(self) -> None:
        self.window.project_settings = replace(self.window.project_settings, transition_mode="none")
        track = PlaylistTrack("added.mp3", "Added", duration_seconds=30.0)
        self.window.playlist_service.add_tracks([track])

        with (
            patch("app.controllers.background_automix_controller.FFmpegRenderer") as renderer,
            patch.object(self.window.automix_analysis_controller, "start") as start,
        ):
            renderer.return_value.executable = Path("ffmpeg.exe")
            self.window.background_automix.start_if_useful()

        start.assert_called_once()
        analyzed_tracks = start.call_args.args[0]
        self.assertEqual([t.id for t in analyzed_tracks], [track.id])

        # Receiving results persists them onto the PlaylistTrack and skips re-analysis.
        analysis = _sample_analysis(track.id, track.file_path, bpm=136.0)
        structure = _sample_structure(track.id, track.file_path)
        self.window._automix_analyses_received({track.id: analysis})
        self.window._automix_structures_received({track.id: structure})

        stored = self.window.playlist_service.tracks[0]
        self.assertAlmostEqual(stored.analyzed_bpm, 136.0)
        self.assertEqual(stored.track_analysis(), analysis)
        self.assertEqual(stored.track_structure(), structure)

        with patch.object(self.window.automix_analysis_controller, "start") as start_again:
            self.window.background_automix.start_if_useful()
        start_again.assert_not_called()

    def test_loading_legacy_project_without_analysis_warns_and_analyzes_all_tracks(self) -> None:
        first = PlaylistTrack("one.mp3", "One", duration_seconds=30.0)
        second = PlaylistTrack("two.mp3", "Two", duration_seconds=30.0)
        incoming = ProjectDocument(playlist=[first, second], app_version=__version__)

        with (
            patch.object(ProjectService, "load", return_value=incoming),
            patch.object(self.window, "_resolve_project_media", return_value=True),
            patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Ok) as warning,
            patch.object(self.window.background_automix, "analyze_all_tracks") as analyze_all,
        ):
            loaded = self.window._load_project_path(Path("legacy.pvsproj"))

        self.assertTrue(loaded)
        warning.assert_called_once()
        analyze_all.assert_called_once_with(show_immediately=True)

    def test_loading_project_with_saved_analysis_hydrates_without_warning(self) -> None:
        track = PlaylistTrack("analyzed.mp3", "Analyzed", duration_seconds=30.0)
        analysis = _sample_analysis(track.id, track.file_path, bpm=124.0)
        track.set_analysis(analysis)
        incoming = ProjectDocument(playlist=[track], app_version=__version__)

        with (
            patch.object(ProjectService, "load", return_value=incoming),
            patch.object(self.window, "_resolve_project_media", return_value=True),
            patch.object(QMessageBox, "warning") as warning,
            patch.object(self.window.background_automix, "analyze_all_tracks") as analyze_all,
        ):
            loaded = self.window._load_project_path(Path("modern.pvsproj"))

        self.assertTrue(loaded)
        warning.assert_not_called()
        analyze_all.assert_not_called()
        self.assertEqual(self.window.automix_analyses[track.id], analysis)


if __name__ == "__main__":
    unittest.main()
