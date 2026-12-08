"""Subtitle exports follow audio placements and keep both lyrics during overlaps."""

from dataclasses import replace
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import subprocess
import unittest
from unittest.mock import PropertyMock, patch

from PySide6.QtWidgets import QDialog, QMessageBox

from app.dialogs.export_settings_dialog import ExportSettingsDialog
from app.models.playlist import PlaylistTrack
from app.renderer.ffmpeg_renderer import FFmpegRenderer, FFmpegNotFoundError, RenderCancelledError, RenderSettings
from app.services.lyrics_service import LyricsService, LyricsError
from app.services.subtitle_export_service import SubtitleCue, SubtitleExportService
from app.timeline.render_plan import AudioRenderClip, AudioRenderPlan, CompiledRenderPlan, TempoRamp, build_presentation_and_metadata
from tests.main_window_base import MainWindowTestCase
from app.utils.subprocess_utils import hidden_process_kwargs


def plan_for(clips):
    presentation, metadata, duration = build_presentation_and_metadata(clips)
    return CompiledRenderPlan(AudioRenderPlan(tuple(clips)), presentation, metadata, duration)


def overlapping_tracks():
    tracks = [PlaylistTrack("a.wav", "A", duration_seconds=10, id="a",
                            lyrics=[{"start": 0, "end": 10, "text": "a 가사"}]),
              PlaylistTrack("b.wav", "B", duration_seconds=10, id="b",
                            lyrics=[{"start": 0, "end": 10, "text": "b 가사"}])]
    plan = plan_for([AudioRenderClip("a", "a", 0, 0, 10), AudioRenderClip("b", "b", 8, 0, 10)])
    return tracks, plan


class SubtitleTimingTests(unittest.TestCase):
    def test_single_track_ttml_preserves_word_timing_and_overlapping_lines(self):
        cues = LyricsService.parse(
            '<tt xmlns="http://www.w3.org/ns/ttml" xml:space="preserve"><body><div>'
            '<p begin="1s" end="4s"><span begin="0.25s" end="2s">Can &amp; </span>'
            '<span begin="1s" end="2.5s">go</span><br/>Outro</p>'
            '<p begin="3s" end="5s">Harmony</p></div></body></tt>', ".ttml",
        )
        with TemporaryDirectory() as raw:
            target = Path(raw) / "words.ttml"
            SubtitleExportService.export_track_lyrics(cues, target, timing_offset=1.5)
            saved = LyricsService.load(target)
        self.assertEqual(SubtitleExportService.track_formats(cues), ("ttml", "lrc", "srt"))
        self.assertEqual([(cue["start"], cue["end"], cue["text"]) for cue in saved],
                         [(0, 2.5, "Can & go\nOutro"), (1.5, 3.5, "Harmony")])
        self.assertEqual(saved[0]["words"], [
            {"start": 0, "end": 1.5, "offset": 0, "text": "Can & "},
            {"start": 0.5, "end": 2, "offset": 6, "text": "go"},
        ])
        self.assertEqual(cues[0]["start"], 1)

    def test_single_track_line_lyrics_offer_lrc_and_srt(self):
        cues = [{"start": 4.022, "end": 6.5, "text": "Line one\nLine two", "format": "ttml"}]
        self.assertEqual(SubtitleExportService.track_formats(cues), ("lrc", "srt"))
        with TemporaryDirectory() as raw:
            target = Path(raw) / "lines.srt"
            SubtitleExportService.export_track_lyrics(cues, target, timing_offset=-0.5)
            self.assertEqual(target.read_text(encoding="utf-8"),
                             "1\n00:00:04,522 --> 00:00:07,000\nLine one\nLine two\n")
            ttml = target.with_suffix(".ttml")
            with self.assertRaises(LyricsError):
                SubtitleExportService.export_track_lyrics(cues, ttml)
            self.assertFalse(ttml.exists())

    def test_plain_track_lrc_preserves_explicit_ends_and_overlaps(self):
        from copy import deepcopy

        # Deliberately unordered, including a clipped start, two coincident
        # endings, a gap, an explicit blank and an expired source cue.
        lyrics = [
            {"start": 4.011, "end": 4.014, "text": "Last"},
            {"start": 2, "end": 3, "text": "Harmony"},
            {"start": 0.5, "end": 4, "text": "Main"},
            {"start": 2, "end": 3, "text": "Echo"},
            {"start": 4.005, "end": 4.009, "text": ""},
            {"start": 0, "end": 0.5, "text": "Expired"},
        ]
        before = deepcopy(lyrics)
        with TemporaryDirectory() as folder:
            target = Path(folder) / "lines.lrc"
            SubtitleExportService.export_track_lyrics(lyrics, target, timing_offset=1.0,
                                                      title="Track", artist="Artist")
            parsed = LyricsService.load(target)
            self.assertIn("[ti:Track]", target.read_text(encoding="utf-8"))
            self.assertIn("[ar:Artist]", target.read_text(encoding="utf-8"))
            self.assertEqual([(c["start"], c["end"], c["text"]) for c in parsed if c["text"]], [
                (0, 1, "Main"),
                (1, 2, "- Main\n- Harmony\n- Echo"),
                (2, 3, "Main"),
                (3.011, 3.014, "Last"),
            ])
            for elapsed, expected in (
                (0, "Main"), (1, "- Main\n- Harmony\n- Echo"),
                (2, "Main"), (3, ""), (3.010, ""), (3.012, "Last"),
                (3.014, ""), (5, ""), (1.5, "- Main\n- Harmony\n- Echo"),
            ):
                with self.subTest(elapsed=elapsed):
                    self.assertEqual(LyricsService.current_text(parsed, elapsed), expected)
        self.assertEqual(lyrics, before)

    def test_plain_track_lrc_preserves_escaped_multiline_text(self):
        lyrics = [{"start": 1, "end": 2, "text": "First\n\n[Translation]\n  Second"}]
        with TemporaryDirectory() as folder:
            target = Path(folder) / "multiline.lrc"
            SubtitleExportService.export_track_lyrics(lyrics, target)
            self.assertIn(r"First\n\n[Translation]\n  Second", target.read_text(encoding="utf-8"))
            parsed = LyricsService.load(target)
            self.assertEqual(LyricsService.current_text(parsed, 1.5), lyrics[0]["text"])
            self.assertEqual(LyricsService.current_text(parsed, 2), "")

    def test_plain_track_lrc_rejects_only_expired_or_submillisecond_cues(self):
        with TemporaryDirectory() as folder:
            target = Path(folder) / "existing.lrc"
            target.write_text("original", encoding="utf-8")
            for lyrics, offset in (
                ([{"start": 0, "end": 1, "text": "Expired"}], 2),
                ([{"start": 1.0001, "end": 1.0002, "text": "Too short"}], 0),
            ):
                with self.subTest(offset=offset), self.assertRaises(LyricsError):
                    SubtitleExportService.export_track_lyrics(lyrics, target, timing_offset=offset)
                self.assertEqual(target.read_text(encoding="utf-8"), "original")

    def test_track_enhanced_lrc_retains_existing_word_marker_conversion(self):
        lyrics = LyricsService.parse(
            "[00:01.001]<00:01.001>A<00:01.005>B<00:01.009>\n[00:02.00]Next", ".lrc")
        with TemporaryDirectory() as folder:
            target = Path(folder) / "words.lrc"
            SubtitleExportService.export_track_lyrics(lyrics, target)
            saved = LyricsService.load(target)
            self.assertEqual([row for row in saved if row["text"]], lyrics)
            self.assertEqual(LyricsService.current_text(saved, 0), "")
            self.assertEqual(LyricsService.current_text(saved, 10), "")

    def test_enhanced_track_lrc_preserves_word_times_explicit_ends_and_gaps(self):
        from copy import deepcopy

        lyrics = [
            {"start": 1, "end": 1.020, "text": "AB", "words": [
                {"start": 1.001, "end": 1.005, "text": "A", "offset": 0},
                {"start": 1.009, "end": 1.015, "text": "B", "offset": 1},
            ]},
            {"start": 1.025, "end": 1.031, "text": "C", "words": [
                {"start": 1.025, "end": 1.029, "text": "C", "offset": 0},
            ]},
        ]
        original = deepcopy(lyrics)
        with TemporaryDirectory() as folder:
            target = Path(folder) / "words.lrc"
            SubtitleExportService.export_track_lyrics(lyrics, target, timing_offset=1.003)
            saved = LyricsService.load(target)
            visible = [row for row in saved if row["text"]]
            self.assertEqual([(row["start"], row["end"], row["text"]) for row in visible],
                             [(0, 0.017, "AB"), (0.022, 0.028, "C")])
            self.assertEqual(visible[0]["words"], [
                {"start": 0, "end": 0.002, "text": "A", "offset": 0},
                {"start": 0.006, "end": 0.012, "text": "B", "offset": 1},
            ])
            self.assertEqual(visible[1]["words"], [
                {"start": 0.022, "end": 0.026, "text": "C", "offset": 0},
            ])
            for time, text in ((0, "AB"), (0.016, "AB"), (0.017, ""), (0.021, ""),
                               (0.022, "C"), (0.028, ""), (9, ""), (0.010, "AB")):
                self.assertEqual(LyricsService.current_text(saved, time), text)
            self.assertEqual(LyricsService.word_reveal(visible[0], 0.001), (0.5,))
        self.assertEqual(lyrics, original)

    def test_enhanced_track_lrc_rejects_unrepresentable_intervals_without_overwriting(self):
        # Independent line overlaps, overlapping word intervals and untimed
        # suffixes cannot round-trip through the enhanced LRC parser.
        for lyrics in (
            [{"start": 1, "end": 4, "text": "A", "words": [
                {"start": 1, "end": 2, "text": "A", "offset": 0}]},
             {"start": 2, "end": 3, "text": "B"}],
            [{"start": 1, "end": 4, "text": "AB", "words": [
                {"start": 1, "end": 3, "text": "A", "offset": 0},
                {"start": 2, "end": 4, "text": "B", "offset": 1}]}],
            [{"start": 1, "end": 4, "text": "AB", "words": [
                {"start": 1, "end": 2, "text": "A", "offset": 0}]}],
        ):
            with self.subTest(lyrics=lyrics), TemporaryDirectory() as folder:
                target = Path(folder) / "existing.lrc"
                target.write_text("original", encoding="utf-8")
                with self.assertRaisesRegex(LyricsError, "TTML"):
                    SubtitleExportService.export_track_lyrics(lyrics, target)
                self.assertEqual(target.read_text(encoding="utf-8"), "original")
                ttml = target.with_suffix(".ttml")
                SubtitleExportService.export_track_lyrics(lyrics, ttml)
                self.assertTrue(ttml.is_file())

    def test_enhanced_track_lrc_drops_expired_cues_before_export(self):
        lyrics = [
            {"start": 0, "end": 1, "text": "Expired", "words": [
                {"start": 0, "end": 1, "text": "Expired", "offset": 0}]},
            {"start": 2, "end": 3, "text": "Later", "words": [
                {"start": 2, "end": 2.5, "text": "Later", "offset": 0}]},
        ]
        with TemporaryDirectory() as folder:
            target = Path(folder) / "words.lrc"
            SubtitleExportService.export_track_lyrics(lyrics, target, timing_offset=1)
            saved = LyricsService.load(target)
            self.assertEqual([row["text"] for row in saved if row["text"]], ["Later"])
            self.assertEqual(LyricsService.current_text(saved, 0), "")
            self.assertEqual(LyricsService.current_text(saved, 1.25), "Later")
            self.assertEqual(LyricsService.current_text(saved, 2), "")
            with self.assertRaises(LyricsError):
                SubtitleExportService.export_track_lyrics(lyrics, target, timing_offset=4)
            self.assertEqual(LyricsService.load(target), saved)

    def test_overlapping_lyrics_within_a_track_remain_visible_until_each_end(self):
        track = PlaylistTrack("song.wav", "Song", duration_seconds=10, lyrics=[
            {"start": 0, "end": 10, "text": "First"},
            {"start": 5, "end": 6, "text": "Later"},
        ])
        from app.timeline.compiler import compile_playlist

        cues = SubtitleExportService.cues([track], compile_playlist([track]))
        self.assertEqual(cues, [
            SubtitleCue(0, 5, "First"),
            SubtitleCue(5, 6, "- First\n- Later"),
            SubtitleCue(6, 10, "First"),
        ])

    def test_ttml_word_timed_track_exports_as_lrc_and_srt_with_overlapping_lines(self):
        from app.timeline.compiler import compile_playlist

        source = (
            '<tt xmlns="http://www.w3.org/ns/ttml"><body>'
            '<p begin="1s" end="4s"><span begin="0s" end="1s">First</span></p>'
            '<p begin="2s" end="3s"><span begin="0s" end="1s">Second</span></p>'
            '</body></tt>'
        )
        lyrics = LyricsService.parse(source, ".ttml")
        self.assertEqual(len(lyrics), 2)
        self.assertTrue(all(cue.get("words") for cue in lyrics))
        track = PlaylistTrack("song.wav", "TTML Track", duration_seconds=6, lyrics=lyrics)
        plan = compile_playlist([track])
        expected = [
            SubtitleCue(1, 2, "First"),
            SubtitleCue(2, 3, "- First\n- Second"),
            SubtitleCue(3, 4, "First"),
        ]
        self.assertEqual(SubtitleExportService.cues([track], plan), expected)
        with TemporaryDirectory() as directory:
            for extension in ("lrc", "srt"):
                with self.subTest(extension=extension):
                    output = SubtitleExportService().export(
                        [track], Path(directory) / f"TTML Track.{extension}",
                        plan, title="TTML Track",
                    )
                    exported = LyricsService.load(output)
                    self.assertEqual(LyricsService.current_text(exported, 1.5), "First")
                    self.assertEqual(LyricsService.current_text(exported, 2.5), "- First\n- Second")
                    self.assertEqual(LyricsService.current_text(exported, 3.5), "First")
                    self.assertEqual(LyricsService.current_text(exported, 4.5), "")

    def test_overlap_is_outgoing_above_incoming_then_returns_to_single_line(self):
        tracks, plan = overlapping_tracks()
        self.assertEqual(SubtitleExportService.cues(tracks, plan), [
            SubtitleCue(0, 8, "a 가사"), SubtitleCue(8, 10, "- a 가사\n- b 가사"), SubtitleCue(10, 18, "b 가사"),
        ])
        reversed_plan = replace(plan, audio=AudioRenderPlan(tuple(reversed(plan.audio.clips))))
        self.assertEqual(SubtitleExportService.cues(tracks, reversed_plan), SubtitleExportService.cues(tracks, plan))

    def test_lyrics_changing_during_overlap_split_both_rows_at_the_right_time(self):
        tracks, plan = overlapping_tracks()
        tracks[1].lyrics = [{"start": 0, "end": 1, "text": "b 첫 줄"}, {"start": 1, "end": 10, "text": "b 다음 줄"}]
        cues = SubtitleExportService.cues(tracks, plan)
        self.assertEqual(cues[1:3], [SubtitleCue(8, 9, "- a 가사\n- b 첫 줄"), SubtitleCue(9, 10, "- a 가사\n- b 다음 줄")])

    def test_trim_speed_and_positive_lyric_offset_use_source_time(self):
        track = PlaylistTrack("a.wav", "A", duration_seconds=15, id="a", lyrics_timing_offset_seconds=1,
                              lyrics=[{"start": 7, "end": 11, "text": "timed"}])
        plan = plan_for([AudioRenderClip("a", "a", 10, 5, 15, playback_rate=2)])
        self.assertEqual(SubtitleExportService.cues([track], plan), [SubtitleCue(10.5, 12.5, "timed")])

    def test_tempo_ramp_changes_subtitle_times_using_the_audio_rate_segments(self):
        track = PlaylistTrack("a.wav", "A", duration_seconds=10, id="a", lyrics=[{"start": 5, "end": 9, "text": "ramp"}])
        clip = AudioRenderClip("a", "a", 0, 0, 10, tempo_ramp=TempoRamp(4, 8, 2, steps=2))
        cues = SubtitleExportService.cues([track], plan_for([clip]))
        self.assertEqual(cues[0].start, 4.8)
        self.assertAlmostEqual(cues[0].end, 7.243, places=3)

    def test_disabled_and_trimmed_out_lyrics_are_excluded(self):
        tracks, plan = overlapping_tracks()
        tracks[0].enabled = False
        tracks[1].lyrics = [{"start": 30, "end": 40, "text": "outside"}]
        self.assertEqual(SubtitleExportService.cues(tracks, plan), [])

    def test_srt_and_lrc_store_real_line_breaks_and_clear_gaps(self):
        tracks, plan = overlapping_tracks()
        with TemporaryDirectory() as directory:
            service = SubtitleExportService()
            for extension in ("srt", "lrc"):
                target = service.export(tracks, Path(directory) / f"mix.{extension}", plan)
                text = target.read_text(encoding="utf-8")
                self.assertIn("- a 가사\n- b 가사", text)
                self.assertNotIn(r"\n", text)
                parsed = LyricsService.load(target)
                self.assertEqual(LyricsService.current_text(parsed, 9), "- a 가사\n- b 가사")
                self.assertEqual(LyricsService.current_text(parsed, 10), "b 가사")
                self.assertEqual(LyricsService.current_text(parsed, 18), "")
            lrc = service.format_lrc([SubtitleCue(0, 1, "first"), SubtitleCue(3, 4, "later")])
            parsed = LyricsService._parse_lrc(lrc)
            self.assertEqual(LyricsService.current_text(parsed, 2), "")
            leading_gap = service.format_lrc([SubtitleCue(3, 4, "later")])
            parsed = LyricsService._parse_lrc(leading_gap)
            self.assertEqual(parsed[LyricsService.display_cue_index(parsed, 0)]["text"], "")

    def test_lrc_export_preserves_millisecond_cues_and_silence(self):
        cues = [
            SubtitleCue(1.001, 1.004, "first"),
            SubtitleCue(1.004, 1.008, "second"),
            SubtitleCue(1.011, 1.014, "third"),
            SubtitleCue(59.999, 60.001, "minute boundary"),
        ]
        serialized = SubtitleExportService.format_lrc(cues)
        parsed = LyricsService.parse(serialized, ".lrc")
        for elapsed, text in (
            (1.0, ""), (1.002, "first"), (1.004, "second"), (1.007, "second"),
            (1.009, ""), (1.012, "third"), (1.015, ""),
            (59.998, ""), (59.999, "minute boundary"), (60.0, "minute boundary"),
            (60.001, ""), (1.002, "first"),
        ):
            with self.subTest(elapsed=elapsed):
                self.assertEqual(LyricsService.current_text(parsed, elapsed), text)
        for cue in cues:
            restored = next(row for row in parsed if row["text"] == cue.text)
            self.assertAlmostEqual(restored["start"], cue.start, places=9)
            self.assertAlmostEqual(restored["end"], cue.end, places=9)
        self.assertIn("[00:01.004]second", serialized)
        self.assertIn("[01:00.001]", serialized)

    def test_save_failure_preserves_existing_subtitle(self):
        tracks, plan = overlapping_tracks()
        with TemporaryDirectory() as directory:
            target = Path(directory) / "mix.srt"
            target.write_text("original", encoding="utf-8")
            with patch.object(Path, "replace", side_effect=OSError("locked")):
                with self.assertRaises(LyricsError):
                    SubtitleExportService().export(tracks, target, plan)
            self.assertEqual(target.read_text(), "original")
            self.assertEqual(list(Path(directory).glob("*.tmp")), [])

    def test_multiline_source_does_not_create_invalid_srt_block_separators(self):
        tracks, plan = overlapping_tracks()
        tracks[0].lyrics[0]["text"] = "a 첫 줄\n\n다음 줄"
        cues = SubtitleExportService.cues(tracks, plan)
        self.assertEqual(cues[0].text, "a 첫 줄\n다음 줄")
        content = SubtitleExportService.format_srt([SubtitleCue(3601, 3602, cues[0].text)])
        self.assertIn("01:00:01,000 --> 01:00:02,000", content)
        self.assertEqual(len(LyricsService._parse_srt(content)), 1)


@unittest.skipUnless(os.environ.get("PLAYLIST_CANVAS_TEST_FFMPEG"), "Set PLAYLIST_CANVAS_TEST_FFMPEG for real mixing")
class MixedSubtitleIntegrationTests(unittest.TestCase):
    def test_subtitle_overlap_matches_the_plan_of_a_real_crossfade_render(self):
        renderer = FFmpegRenderer(os.environ["PLAYLIST_CANVAS_TEST_FFMPEG"])
        with TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as directory:
            root = Path(directory)
            source = root / "source.wav"
            subprocess.run([str(renderer.executable), "-v", "error", "-f", "lavfi", "-i",
                            "sine=frequency=440:duration=2", "-y", str(source)], check=True,
                           **hidden_process_kwargs())
            tracks = [PlaylistTrack(str(source), title, duration_seconds=2,
                                    lyrics=[{"start": 0, "end": 2, "text": title}]) for title in ("a 가사", "b 가사")]
            plans = []
            renderer.prepare_playlist_audio(tracks, root, RenderSettings(), transition_mode="crossfade",
                                            crossfade_seconds=0.5, audio_codec="flac", plan_callback=plans.append)
            self.assertAlmostEqual(plans[0].duration_seconds, 3.5)
            for extension in ("srt", "lrc"):
                path = SubtitleExportService().export(tracks, root / f"mix.{extension}", plans[0])
                cues = LyricsService.load(path)
                self.assertEqual(LyricsService.current_text(cues, 1.4), "a 가사")
                self.assertEqual(LyricsService.current_text(cues, 1.6), "- a 가사\n- b 가사")
                self.assertEqual(LyricsService.current_text(cues, 2.1), "b 가사")
                self.assertEqual(LyricsService.current_text(cues, 3.5), "")


class SubtitleExportUiTests(MainWindowTestCase):
    def test_subtitle_formats_and_timeline_export_name_are_visible(self):
        dialog = ExportSettingsDialog(self.window.settings_service.current, 2, 20, self.window.translator, Path("mix.mp4"))
        try:
            dialog.export_type_combo.setCurrentIndex(2)
            self.assertTrue(dialog.subtitle_only)
            self.assertEqual([dialog.format_combo.itemData(i) for i in range(dialog.format_combo.count())], ["lrc", "srt"])
            self.assertTrue(dialog.render_group.isHidden())
            self.assertTrue(dialog.advanced_group.isHidden())
            self.assertEqual(self.window.playlist_files_action.text(), "타임라인 내보내기")
        finally:
            dialog.close()

    def test_unmixed_subtitles_export_without_ffmpeg(self):
        tracks, _plan = overlapping_tracks()
        self.window.playlist_service.replace(tracks)
        self.window.project_settings.transition_mode = "none"
        with TemporaryDirectory() as directory:
            output = Path(directory) / "mix.srt"
            with patch.object(ExportSettingsDialog, "exec", return_value=QDialog.DialogCode.Accepted), \
                 patch.object(ExportSettingsDialog, "output_path", new_callable=PropertyMock, return_value=output), \
                 patch("app.controllers.export_controller.FFmpegRenderer", side_effect=FFmpegNotFoundError()) as renderer, \
                 patch.object(self.window.export_orchestrator, "show_complete_dialog") as complete:
                self.window._export_video()
            renderer.assert_not_called()
            complete.assert_called_once()
            self.assertIn("a 가사", output.read_text(encoding="utf-8"))

    def test_sequential_subtitles_with_local_audio_fall_back_when_ffmpeg_is_missing(self):
        tracks, _ = overlapping_tracks()
        self.window.project_settings.transition_mode = "none"
        with TemporaryDirectory() as directory:
            for index, track in enumerate(tracks):
                source = Path(directory) / f"{index}.wav"
                source.touch()
                track.file_path = str(source)
            self.window.playlist_service.replace(tracks)
            output = Path(directory) / "mix.srt"
            with patch.object(ExportSettingsDialog, "exec", return_value=QDialog.DialogCode.Accepted), \
                 patch.object(ExportSettingsDialog, "output_path", new_callable=PropertyMock, return_value=output), \
                 patch("app.controllers.export_controller.FFmpegRenderer", side_effect=FFmpegNotFoundError()) as renderer, \
                 patch.object(self.window.export_orchestrator, "show_complete_dialog") as complete, \
                 patch.object(QMessageBox, "warning") as warning:
                self.window._export_video()
            renderer.assert_called_once()
            complete.assert_called_once()
            warning.assert_not_called()
            self.assertIn("a 가사", output.read_text(encoding="utf-8"))

    def test_sequential_subtitles_use_resolved_sample_timing_when_available(self):
        tracks, _ = overlapping_tracks()
        self.window.project_settings.transition_mode = "none"
        plan = plan_for([AudioRenderClip("a", "a", 0, 0, 9.98),
                         AudioRenderClip("b", "b", 9.98, 0, 10)])
        with TemporaryDirectory() as directory:
            for index, track in enumerate(tracks):
                source = Path(directory) / f"{index}.wav"
                source.touch()
                track.file_path = str(source)
            self.window.playlist_service.replace(tracks)
            output = Path(directory) / "mix.srt"
            with patch.object(ExportSettingsDialog, "exec", return_value=QDialog.DialogCode.Accepted), \
                 patch.object(ExportSettingsDialog, "output_path", new_callable=PropertyMock, return_value=output), \
                 patch("app.controllers.export_controller.FFmpegRenderer"), \
                 patch("app.controllers.export_controller.prepare_audio_for_ui", return_value=(Path("audio.flac"), plan)) as prepare, \
                 patch.object(self.window.export_orchestrator, "show_complete_dialog"):
                self.window._export_video()
            prepare.assert_called_once()
            self.assertIn("00:00:09,980 --> 00:00:19,980", output.read_text(encoding="utf-8"))
            self.assertIsNone(self.window._export_preparation_cancel)

    def test_mixed_subtitle_export_uses_the_prepared_plan_and_unlocks_the_editor(self):
        tracks, plan = overlapping_tracks()
        self.window.playlist_service.replace(tracks)
        self.window.project_settings.transition_mode = "crossfade"
        with TemporaryDirectory() as directory:
            output = Path(directory) / "mix.srt"
            with patch.object(ExportSettingsDialog, "exec", return_value=QDialog.DialogCode.Accepted), \
                 patch.object(ExportSettingsDialog, "output_path", new_callable=PropertyMock, return_value=output), \
                 patch("app.controllers.export_controller.FFmpegRenderer"), \
                 patch("app.controllers.export_controller.prepare_audio_for_ui", return_value=(Path("audio.flac"), plan)) as prepare, \
                 patch.object(self.window.export_orchestrator, "show_complete_dialog"):
                self.window._export_video()
            prepare.assert_called_once()
            self.assertIn("00:00:08,000 --> 00:00:10,000\n- a 가사\n- b 가사", output.read_text(encoding="utf-8"))
            self.assertIsNone(self.window._export_preparation_cancel)
            self.assertTrue(self.window.centralWidget().isEnabled())

    def test_cancel_mix_timing_does_not_replace_existing_subtitle(self):
        tracks, _plan = overlapping_tracks()
        self.window.project_settings.transition_mode = "crossfade"
        with TemporaryDirectory() as directory:
            output = Path(directory) / "mix.lrc"
            output.write_text("original", encoding="utf-8")
            with patch("app.controllers.export_controller.prepare_audio_for_ui", side_effect=RenderCancelledError()), \
                 patch.object(self.window.export_orchestrator, "show_complete_dialog") as complete:
                self.window.export_orchestrator.export_subtitles(tracks, str(output), object())
            self.assertEqual(output.read_text(), "original")
            complete.assert_not_called()
            self.assertIsNone(self.window._export_preparation_cancel)
            self.assertTrue(self.window.centralWidget().isEnabled())


if __name__ == "__main__":
    unittest.main()
