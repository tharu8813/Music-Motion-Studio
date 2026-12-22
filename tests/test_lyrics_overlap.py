"""Independent current intervals, centered active groups, and readable gaps."""

from copy import deepcopy
import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QApplication

from app.canvas.live_canvas import CanvasScene
from app.canvas.source_item import SourceItem
from app.canvas.renderers import lyrics_renderer
from app.models.playlist import PlaylistTrack
from app.models.source import Source, SourceType, SUBTITLE_OVERLAP_MODES
from app.preview.canvas_snapshot import CanvasSnapshot
from app.preview.export_canvas_capture import ExportCanvasCapturer
from app.preview.frame_state import (
    ExportCueIndex,
    lyric_instrumental_windows, lyrics_display_groups, resolve_lyrics_cue_state,
    resolve_lyrics_word_reveal, resolve_lyrics_intro_state,
)
from app.dialogs.track_details_dialog import TrackDetailsDialog
from app.renderer.export_timeline import ExportFrameSample, ExportTimelinePlanner
from app.renderer.ffmpeg_renderer import RenderFrame
from app.services.lyrics_service import LyricsService
from app.services.ttml_parser import parse_ttml
from app.ui.design_system import apply_studio_style
from app.utils.i18n import Translator


def timed(text, start, end):
    return {"start": start, "end": end, "text": text, "format": "ttml", "words": [
        {"start": start, "end": end, "text": text, "offset": 0}]}


class LyricsOverlapTests(unittest.TestCase):
    def test_export_index_matches_live_states_across_seeks_boundaries_and_tracks(self):
        index = ExportCueIndex()
        first = PlaylistTrack("", "One", duration_seconds=20, lyrics=[
            timed("Long", 1, 9), timed("Short", 2, 3), timed("Together", 2, 4),
            timed("Next", 6, 7), timed("End", 10, 12),
        ])
        second = PlaylistTrack("", "Two", duration_seconds=20, lyrics=[timed("Other", 0, 2)])
        for track in (first, second, first):
            for mode in SUBTITLE_OVERLAP_MODES:
                for t in (0, 0.9995, 1.9995, 2.99949, 2.9995, 4, 8, 9, 12, 6.5, 1):
                    args = (track, t, 0, 0, "none", 0.3)
                    options = dict(whole_lines=True, overlap_mode=mode)
                    self.assertEqual(
                        resolve_lyrics_cue_state(*args, **options, export_cue_index=index),
                        resolve_lyrics_cue_state(*args, **options),
                        (track.title, mode, t),
                    )
        cues = [{"start": 1}, {"start": 2, "end": 3}]
        for t in (2, 4, 8.9995):
            self.assertEqual(index.active(cues, t, 1), LyricsService.active_cue_indices(cues, t))

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        apply_studio_style(cls.app)

    def state(self, track, elapsed, offset=0):
        return resolve_lyrics_cue_state(track, elapsed, track.lyrics_timing_offset_seconds,
                                        offset, "glow", .5, whole_lines=True)

    def scene(self, direction="up"):
        source = Source(SourceType.LYRICS, "Lyrics", width=600, height=300,
                        subtitle_animation="none", subtitle_intro_enabled=False,
                        subtitle_karaoke_enabled=True, subtitle_context_lines=0,
                        subtitle_next_lines=0, subtitle_current_scale=1,
                        subtitle_flow_direction=direction, font_size=36,
                        fill_color="#00000000", subtitle_anchor=.5)
        scene = CanvasScene()
        scene.set_artboard_size(600, 300)
        item = SourceItem(source)
        scene.addItem(item)
        track = PlaylistTrack("", "Overlap", duration_seconds=18, lyrics=[
            timed("Sustained", 1, 10), timed("Short", 3, 6), timed("Next", 12, 15)])
        return scene, item, track

    def observe(self, scene, item, track, elapsed):
        observations = []
        paint = lyrics_renderer.paint_word_reveal
        def record(graphics, painter, rect, flags, text, revealed, **kwargs):
            observations.append((text, revealed, painter.opacity(), painter.worldTransform().mapRect(rect)))
            paint(graphics, painter, rect, flags, text, revealed, **kwargs)
        with patch.object(lyrics_renderer, "paint_word_reveal", side_effect=record):
            image = CanvasSnapshot.capture_track(scene, track, 1, 1, 0,
                elapsed_seconds=elapsed, transparent=True)
        return observations, image

    def test_both_intervals_stay_current_and_older_one_survives_shorter_one(self):
        _, _, track = self.scene()
        self.assertEqual(self.state(track, 4).active_cue_indices, (0, 1))
        after_short = self.state(track, 7)
        self.assertEqual(after_short.active_cue_indices, (0,))
        self.assertEqual(after_short.active_cue_index, 0)
        self.assertFalse(after_short.gap_unblurred)
        self.assertEqual(self.state(track, 12).active_cue_indices, (2,))

    def test_overlapping_ttml_snapshot_restores_text_and_item_state(self):
        # Regression: overlapping lyric setup once overwrote the list named
        # original_text with a previous-cue string. The finally block then
        # iterated individual characters as (SourceItem, text) tuples.
        scene, item, track = self.scene()
        original_source_text = item.source.text
        try:
            before = resolve_lyrics_cue_state(
                track, 4.0, 0.0, 0.0, "none", 0.36, whole_lines=True,
            )
            self.assertEqual(before.active_cue_indices, (0, 1))
            image = CanvasSnapshot.capture_track(
                scene, track, 1, 1, 0, elapsed_seconds=4.0,
                playlist_duration_seconds=track.duration_seconds,
                transparent=True,
            )
            self.assertFalse(image.isNull())
            self.assertEqual(item.source.text, original_source_text)
            self.assertEqual(item._subtitle_overlap_prior_rows, 0)
            self.assertEqual(item._subtitle_word_reveal, ())
            self.assertTrue(item.isVisible())
        finally:
            scene.clear()

    def test_overlap_collapse_does_not_reintroduce_entrance_in_preview_or_export(self):
        scene, item, track = self.scene()
        item.source.subtitle_animation = "cascade"
        item.source.subtitle_animation_duration = .81
        item.source.subtitle_next_lines = 2
        item.source.subtitle_context_lines = 1
        track.lyrics = [timed("First", 1, 1.5), timed("Short", 1.1, 1.2),
                        timed("Next", 2, 3)]
        capturer = ExportCanvasCapturer(scene, [track], 18, set(), [(None, None)],
                                       lambda *args: None, lambda: None, lambda *args: None)
        capturer.stage_frame = lambda image, duration, key: RenderFrame(image, duration)
        images = {}
        for time in (1.15, 1.201, 1.25, 1.6, 2.1, 1.201):
            sample = ExportFrameSample(track, 1, 0, .01, time, time)
            preview = CanvasSnapshot.capture_track(
                scene, track, 1, 1, 0, elapsed_seconds=time,
                playlist_duration_seconds=18, playlist_tracks=[track], timeline_seconds=time)
            self.assertFalse(preview.isNull())
            self.assertEqual(preview, capturer.capture(sample).image)
            if time in images:
                self.assertEqual(preview, images[time])
            images[time] = preview
            if 1.2 < time < 1.5:
                state = resolve_lyrics_cue_state(track, time, 0, 0, "cascade", .81, whole_lines=True)
                self.assertEqual(state.active_cue_indices, (0,))
                self.assertEqual(state.transition_progress, 1)
                self.assertFalse(state.transitioning)

    def test_short_isolated_ttml_cascade_keeps_previous_blur_restoring_after_cue_end(self):
        for next_start in (2.25, 3.0):
            with self.subTest(next_start=next_start):
                scene, item, track = self.scene()
                source = item.source
                source.subtitle_animation = "cascade"
                source.subtitle_animation_duration = .8
                source.subtitle_motion_easing = "linear"
                source.subtitle_stagger = .6
                source.subtitle_context_lines = 1
                source.subtitle_next_lines = 2
                source.subtitle_previous_blur = 8
                source.subtitle_previous_distance_fade = 0
                track.lyrics = [timed("Previous", .5, 1.0), timed("Short", 2.0, 2.1),
                                timed("Next", next_start, 4), timed("Tail", 5, 6)]
                # Offsets must affect both clocks in exactly the same way.
                track.lyrics_timing_offset_seconds = .125
                source.subtitle_timing_offset = -.025
                offset = track.lyrics_timing_offset_seconds + source.subtitle_timing_offset
                original = deepcopy(track.lyrics)
                duration = min(.8, next_start - 2.0 - .0005)
                ages = (0.0, .05, .099, .101, .15, duration * .9)
                ages = sorted(set(ages))
                capturer = ExportCanvasCapturer(scene, [track], 18, set(), [(None, None)],
                    lambda *_: None, lambda: None, lambda *_: None)
                capturer.stage_frame = lambda image, duration, key: RenderFrame(image, duration)
                frames = {}
                progress = []
                for age in (*ages, .05):
                    time = 2.0 + age - offset
                    state = resolve_lyrics_cue_state(track, time,
                        track.lyrics_timing_offset_seconds, source.subtitle_timing_offset,
                        "cascade", .8, whole_lines=True)
                    self.assertEqual(state.cue_index, 1)
                    self.assertTrue(state.transitioning)
                    self.assertEqual(state.blur_restore_cue_indices, (0,))
                    self.assertAlmostEqual(state.blur_restore_progress, age / duration)
                    self.assertAlmostEqual(state.transition_progress, age / duration)
                    if age >= .101:
                        self.assertEqual(state.active_cue_indices, ())
                        self.assertEqual(state.held_cue_indices, (1,))
                    preview = CanvasSnapshot.capture_track(scene, track, 1, 1, 0,
                        elapsed_seconds=time, playlist_duration_seconds=18,
                        playlist_tracks=[track], timeline_seconds=time)
                    sample = ExportFrameSample(track, 1, 0, .01, time, time)
                    self.assertEqual(preview, capturer.capture(sample).image)
                    if age in frames:
                        self.assertEqual(preview, frames[age])
                    frames[age] = preview
                    progress.append(state.blur_restore_progress)
                self.assertEqual(progress[:-1], sorted(progress[:-1]))
                self.assertEqual(track.lyrics, original)
                near_end = resolve_lyrics_cue_state(track, 2.0 + duration - .000001 - offset,
                    track.lyrics_timing_offset_seconds, source.subtitle_timing_offset,
                    "cascade", .8, whole_lines=True)
                self.assertEqual(near_end.cue_index, 1)
                self.assertGreater(near_end.blur_restore_progress, .9999)
                if next_start > 2.8:
                    settled = resolve_lyrics_cue_state(track, 2.800001 - offset,
                        track.lyrics_timing_offset_seconds, source.subtitle_timing_offset,
                        "cascade", .8, whole_lines=True)
                    self.assertEqual(settled.blur_restore_progress, 1.0)
                    self.assertEqual(settled.blur_restore_cue_indices, ())

    def test_horizontal_prefetch_keeps_moving_export_frames_but_coalesces_static_ones(self):
        for direction, next_lines in (("left", 1), ("right", -1), ("left", 0), ("up", 1)):
            with self.subTest(direction=direction, next_lines=next_lines):
                scene, item, track = self.scene(direction)
                source = item.source
                source.subtitle_animation = "cascade"
                source.subtitle_animation_duration = .5
                source.subtitle_next_lines = next_lines
                source.subtitle_karaoke_enabled = False
                track.lyrics = [
                    {"start": 1, "end": 3, "text": "First"},
                    {"start": 3, "end": 5, "text": "Next"},
                    {"start": 5, "end": 7, "text": "Staged"},
                ]
                capturer = ExportCanvasCapturer(scene, [track], 18, set(), [(None, None)],
                                               lambda *args: None, lambda: None, lambda *args: None)
                capturer.stage_frame = lambda image, duration, key: RenderFrame(image, duration)

                def samples(times):
                    return [ExportFrameSample(track, 1, 0, .05, time, time) for time in times]

                static = samples((2.0, 2.1, 2.2))
                moving = samples((2.6, 2.7, 2.8))
                self.assertEqual(len(capturer.coalesce_samples(static, "base")), 1)
                expected = 3 if direction in {"left", "right"} and next_lines != 0 else 1
                retained = capturer.coalesce_samples(moving, "base")
                self.assertEqual(len(retained), expected)
                self.assertAlmostEqual(sum(sample.duration_seconds for sample in retained), .15)
                for sample in moving + moving[:1]:
                    preview = CanvasSnapshot.capture_track(
                        scene, track, 1, 1, 0, elapsed_seconds=sample.elapsed_seconds,
                        playlist_duration_seconds=18, playlist_tracks=[track],
                        timeline_seconds=sample.timeline_seconds)
                    self.assertFalse(preview.isNull())
                    self.assertEqual(preview, capturer.capture(sample).image)

    def test_gap_keeps_the_actual_last_finished_line_without_blur(self):
        _, _, track = self.scene()
        state = self.state(track, 11)
        self.assertEqual(state.active_cue_indices, ())
        self.assertIsNone(state.active_cue_index)
        self.assertEqual(state.cue_index, 0)  # Sustained ended after Short.
        self.assertTrue(state.gap_unblurred)
        self.assertFalse(self.state(track, .5).gap_unblurred)

    def test_gap_blur_restoration_uses_the_actual_last_finished_group(self):
        _, _, track = self.scene()
        entering = self.state(track, 12)
        self.assertEqual(entering.blur_restore_cue_indices, (0,))
        self.assertEqual(entering.blur_restore_progress, 0)
        halfway = self.state(track, 12.25)
        self.assertEqual(halfway.blur_restore_cue_indices, (0,))
        self.assertAlmostEqual(halfway.blur_restore_progress, .5)
        self.assertEqual(self.state(track, 12.5).blur_restore_cue_indices, ())
        # Offset adjustments move both the gap and its restoration together.
        shifted = self.state(track, 11.25, offset=1)
        self.assertEqual(shifted.blur_restore_cue_indices, (0,))
        self.assertAlmostEqual(shifted.blur_restore_progress, .5)

    def test_final_lyric_is_not_treated_as_an_infinite_gap(self):
        _, _, track = self.scene()
        self.assertFalse(self.state(track, 16).gap_unblurred)
        # An earlier-starting sustained phrase can be the final one to finish.
        track.lyrics = [timed('Long', 1, 10), timed('Short', 3, 6)]
        state = self.state(track, 10.25)
        self.assertFalse(state.gap_unblurred)
        self.assertAlmostEqual(state.release_progress, .5)
        groups, anchor = lyrics_display_groups(track, state)
        self.assertEqual(groups[anchor]['text'], 'Long')

    def blur_scene(self, *, animation='crossfade'):
        scene, item, track = self.scene()
        item.source.subtitle_animation = animation
        item.source.subtitle_animation_duration = .5
        item.source.subtitle_glow_radius = 0
        item.source.subtitle_glow_strength = 0
        item.source.subtitle_context_lines = 1
        item.source.subtitle_previous_distance_fade = 0
        item.source.subtitle_role_styles = {'previous': {'blur': 8, 'opacity': .7}, 'next': {'blur': 0}}
        track.lyrics = [timed('First', 1, 2), timed('Last', 4, 6)]
        return scene, item, track

    def observed_blur(self, scene, item, track, elapsed, text):
        radii = []
        original = item._lyric_blur_pixmap
        def record(line, color, radius, *args):
            if line == text:
                radii.append(radius)
            return original(line, color, radius, *args)
        with patch.object(item, '_lyric_blur_pixmap', side_effect=record):
            CanvasSnapshot.capture_track(scene, track, 1, 1, 0, elapsed_seconds=elapsed, transparent=True)
        self.assertEqual(item._subtitle_blur_restore_lines, frozenset())
        self.assertEqual(item._subtitle_blur_restore_progress, 1)
        return max(radii, default=0)

    def test_previous_lyric_blur_ramps_after_gap_instead_of_switching_on(self):
        scene, item, track = self.blur_scene()
        values = [self.observed_blur(scene, item, track, time, 'First') for time in (3.9, 4, 4.1, 4.25, 4.5)]
        self.assertEqual(values[:2], [0, 0])
        self.assertGreater(values[2], 0)
        self.assertLess(values[2], values[3])
        self.assertLess(values[3], values[4])
        self.assertEqual(values[4], 8)
        # Seeking back must not depend on which frame was drawn previously.
        self.assertEqual(self.observed_blur(scene, item, track, 4.1, 'First'), values[2])

    def test_last_lyric_blur_returns_on_its_end_and_without_motion(self):
        scene, item, track = self.blur_scene()
        values = [self.observed_blur(scene, item, track, time, 'Last') for time in (5.9, 6, 6.1, 6.25, 6.5, 7)]
        self.assertEqual(values[:2], [0, 0])
        self.assertTrue(0 < values[2] < values[3] < values[4])
        self.assertEqual(values[-2:], [8, 8])
        scene, item, track = self.blur_scene(animation='none')
        self.assertEqual(self.observed_blur(scene, item, track, 3, 'First'), 0)
        self.assertEqual(self.observed_blur(scene, item, track, 7, 'Last'), 8)

    def test_submillisecond_cue_boundary_tolerance_does_not_flash_full_blur(self):
        scene, item, track = self.blur_scene()
        self.assertEqual(self.observed_blur(scene, item, track, 3.9998, 'First'), 0)
        self.assertEqual(self.observed_blur(scene, item, track, 5.9998, 'Last'), 0)
        self.assertEqual(self.observed_blur(scene, item, track, 6, 'Last'), 0)

    def test_short_gaps_and_multiple_final_lines_preserve_smooth_blur(self):
        scene, item, track = self.blur_scene()
        track.lyrics[0]['end'] = 3.9
        track.lyrics[0]['words'][0]['end'] = 3.9
        self.assertEqual(self.observed_blur(scene, item, track, 4, 'First'), 0)
        self.assertGreater(self.observed_blur(scene, item, track, 4.1, 'First'), 0)
        track.lyrics.append(timed('Also last', 4, 6))
        self.assertEqual(self.observed_blur(scene, item, track, 6.5, 'Last'), 8)
        self.assertEqual(self.observed_blur(scene, item, track, 6.5, 'Also last'), 8)

    def test_export_keeps_blur_only_frames_when_current_group_has_no_motion_or_word_changes(self):
        scene, item, track = self.blur_scene()
        track.lyrics.append(timed('Overlap', 4, 7))
        for cue in track.lyrics:
            cue.pop('words')
        capturer = ExportCanvasCapturer(scene, [track], 18, set(), [(None, None)],
                                      lambda *args: None, lambda: None, lambda *args: None)
        samples = [ExportFrameSample(track, 1, 0, .1, time, time) for time in (4.1, 4.2, 4.3)]
        self.assertTrue(all(not self.state(track, sample.elapsed_seconds).transitioning for sample in samples))
        self.assertEqual(len(capturer.coalesce_samples(samples, 'base')), 3)

    def test_blur_ramp_matches_export_and_frames_are_not_coalesced(self):
        scene, item, track = self.blur_scene()
        capturer = ExportCanvasCapturer(scene, [track], 18, set(), [(None, None)],
                                      lambda *args: None, lambda: None, lambda *args: None)
        capturer.stage_frame = lambda image, duration, key: RenderFrame(image, duration)
        samples = [ExportFrameSample(track, 1, 0, .1, time, time) for time in (4, 4.1, 4.25, 6, 6.1, 6.25, 7, 4.1)]
        for sample in samples:
            preview = CanvasSnapshot.capture_track(scene, track, 1, 1, 0, elapsed_seconds=sample.elapsed_seconds,
                playlist_duration_seconds=18, playlist_tracks=[track], timeline_seconds=sample.elapsed_seconds)
            self.assertEqual(preview, capturer.capture(sample).image)
        self.assertEqual(len(capturer.coalesce_samples(samples[:3], 'base')), 3)

    def test_two_phrases_finishing_together_are_both_retained_in_the_gap(self):
        _, _, track = self.scene()
        track.lyrics[1] = timed("Second", 3, 10)
        state = self.state(track, 11)
        self.assertEqual(state.held_cue_indices, (0, 1))
        cues, anchor = lyrics_display_groups(track, state)
        self.assertEqual(cues[anchor]["text"], "Sustained\nSecond")
        self.assertTrue(state.gap_unblurred)

    def test_expired_middle_cue_never_enters_the_current_group(self):
        _, item, track = self.scene()
        track.lyrics = [timed("A", 1, 10), timed("B", 2, 4), timed("C", 5, 8)]
        state = self.state(track, 6)
        self.assertEqual(state.active_cue_indices, (0, 2))
        cues, anchor = lyrics_display_groups(track, state)
        self.assertEqual(cues[anchor]["text"], "A\nC")
        self.assertEqual(cues[anchor]["display_line_positions"], (0, 0))
        self.assertEqual(cues[0]["text"], "B")
        self.assertEqual(len(resolve_lyrics_word_reveal(track, item.source, 6, state, None)), 2)

    def test_offsets_apply_to_the_interval_clock_and_word_clock(self):
        _, item, track = self.scene()
        track.lyrics_timing_offset_seconds = 1
        state = self.state(track, 2, offset=1)
        self.assertEqual(state.active_cue_indices, (0, 1))
        item.source.subtitle_timing_offset = 1
        values = resolve_lyrics_word_reveal(track, item.source, 2, state, None)
        self.assertAlmostEqual(values[0], 3)
        self.assertAlmostEqual(values[1], 5 / 3)

    def test_gap_detection_uses_union_of_overlapping_cues(self):
        _, source_item, track = self.scene()
        source_item.source.subtitle_intro_gap = 1
        self.assertEqual(lyric_instrumental_windows(track, source_item.source), ((10, 12),))

    def test_long_interlude_uses_last_finished_cue_as_its_held_anchor(self):
        _, item, track = self.scene()
        track.lyrics[-1] = timed("Next", 20, 23)
        track.duration_seconds = 25
        item.source.subtitle_intro_midtrack = True
        windows = lyric_instrumental_windows(track, item.source)
        intro = resolve_lyrics_intro_state(track, item.source, 15, windows)
        self.assertEqual(intro.held_cue_index, 0)

    def test_track_settings_preview_uses_same_overlapping_and_held_lines(self):
        _, _, track = self.scene()
        dialog = TrackDetailsDialog(track, Translator())
        self.addCleanup(dialog.deleteLater)
        self.addCleanup(dialog.close)
        dialog._update_live_lyrics(4000)
        self.assertEqual(dialog.current_lyric.text(), "Sustained\nShort")
        for position in (7000, 11000):
            dialog._update_live_lyrics(position)
            self.assertEqual(dialog.current_lyric.text(), "Sustained")
            self.assertEqual(dialog.next_lyric.text(), "Next")

    def test_same_start_with_different_end_times_are_not_merged(self):
        cues = parse_ttml('<tt xmlns="http://www.w3.org/ns/ttml"><body>'
            '<p begin="1s" end="3s">Short</p><p begin="1s" end="8s">Sustained</p>'
            '</body></tt>')
        self.assertEqual(len(cues), 2)
        self.assertEqual(LyricsService.active_cue_indices(cues, 4), (1,))
        self.assertEqual(PlaylistTrack.from_dict(PlaylistTrack("", "Song", lyrics=cues).to_dict()).lyrics, cues)

    def test_latest_overlapping_cue_takes_current_position_and_word_clocks_remain_independent(self):
        for direction in ("up", "down", "left", "right"):
            with self.subTest(direction=direction):
                scene, item, track = self.scene(direction)
                before = deepcopy(item.source.to_dict())
                observed, _ = self.observe(scene, item, track, 4)
                self.assertEqual([row[0] for row in observed], ["Sustained", "Short"])
                self.assertAlmostEqual(observed[0][1], 3)
                self.assertAlmostEqual(observed[1][1], 5 / 3)
                self.assertTrue(all(row[2] == 1 for row in observed))
                self.assertAlmostEqual(observed[1][3].center().y(), 150)
                self.assertLess(observed[0][3].center().y(), observed[1][3].center().y())
                after_short, _ = self.observe(scene, item, track, 7)
                self.assertEqual([row[0] for row in after_short], ["Sustained"])
                self.assertAlmostEqual(after_short[0][3].center().y(), 150)
                self.assertEqual(item.source.to_dict(), before)
                self.assertEqual(item._subtitle_word_reveal, ())
                self.assertFalse(item._subtitle_gap_unblurred)

    def test_concurrent_word_intervals_paint_separate_highlight_ranges(self):
        scene, item, track = self.scene()
        track.lyrics = [{
            "start": 1, "end": 4, "text": "Alpha Beta", "format": "ttml",
            "words": [
                {"start": 1, "end": 2.8, "text": "Alpha ", "offset": 0},
                {"start": 2.2, "end": 4, "text": "Beta", "offset": 6},
            ],
        }]
        observations = []
        original = lyrics_renderer.paint_word_reveal
        def recorded(*args, **kwargs):
            if kwargs.get("highlight_ranges") is not None:
                observations.append(kwargs["highlight_ranges"])
            return original(*args, **kwargs)
        with patch.object(lyrics_renderer, "paint_word_reveal", side_effect=recorded):
            CanvasSnapshot.capture_track(scene, track, 1, 1, 0,
                elapsed_seconds=2.5, transparent=True)
        self.assertTrue(observations)
        self.assertEqual(len(observations[0]), 2)
        self.assertLess(observations[0][0][1], observations[0][1][0])

    def test_current_phrase_does_not_reset_its_animation_when_second_phrase_starts(self):
        scene, item, track = self.scene()
        item.source.subtitle_animation = "glow"
        observed, _ = self.observe(scene, item, track, 3.1)
        self.assertEqual(len(observed), 2)
        self.assertTrue(all(row[2] == 1 for row in observed))
        self.assertIsNone(self.state(track, 3.1).release_progress)

    def test_single_line_gap_without_transition_shows_no_lyric_and_uses_no_blur_pixmap(self):
        scene, item, track = self.scene()
        item.source.subtitle_role_styles = {"next": {"blur": 5}, "previous": {"blur": 5}}
        captures = []
        render = lyrics_renderer.paint_lines
        def record(graphics, painter, rect):
            captures.append((graphics._render_text(), graphics._subtitle_gap_unblurred))
            return render(graphics, painter, rect)
        with patch.object(lyrics_renderer, "paint_lines", side_effect=record), \
             patch.object(item, "_lyric_blur_pixmap", side_effect=AssertionError("Held gap lyric was blurred")):
            image = CanvasSnapshot.capture_track(scene, track, 1, 1, 0, elapsed_seconds=11, transparent=True)
        # Transition "none" with at most one visible line: nothing is drawn in
        # the gap between cues, so the previous lyric is not held on screen.
        self.assertFalse(any(image.pixelColor(x, y).alpha() > 0
                             for y in range(image.height()) for x in range(image.width())))

    def test_gap_without_transition_keeps_context_lines_when_several_lines_are_visible(self):
        scene, item, track = self.scene()
        item.source.subtitle_context_lines = 1
        item.source.subtitle_next_lines = 1
        image = CanvasSnapshot.capture_track(scene, track, 1, 1, 0, elapsed_seconds=11, transparent=True)
        self.assertTrue(any(image.pixelColor(x, y).alpha() > 0
                            for y in range(image.height()) for x in range(image.width())))

    def test_export_matches_preview_and_seeking_restores_group_state(self):
        scene, item, track = self.scene()
        capturer = ExportCanvasCapturer(scene, [track], 18, set(), [(None, None)],
                                      lambda *args: None, lambda: None, lambda *args: None)
        capturer.stage_frame = lambda image, duration, key: RenderFrame(image, duration)
        images = []
        for elapsed in (4, 7, 11, 12.5, 4):
            preview = CanvasSnapshot.capture_track(scene, track, 1, 1, 0, elapsed_seconds=elapsed,
                playlist_duration_seconds=18, playlist_tracks=[track], timeline_seconds=elapsed)
            exported = capturer.capture(ExportFrameSample(track, 1, 0, .1, elapsed, elapsed)).image
            self.assertEqual(preview, exported)
            images.append(preview)
        self.assertEqual(images[0], images[-1])
        pair = [ExportFrameSample(track, 1, 0, .1, time, time) for time in (5.9, 6.1)]
        self.assertEqual(len(capturer.coalesce_samples(pair, "base")), 2)
        times = [sample.elapsed_seconds for sample in ExportTimelinePlanner.build([track], [item.source], 30)]
        self.assertTrue(any(abs(time - 6) < 1 / 30 for time in times))

    def test_overlap_mode_round_trip_and_validation(self):
        from app.models.source import SUBTITLE_OVERLAP_MODES
        for mode in SUBTITLE_OVERLAP_MODES:
            source = Source(SourceType.LYRICS, "Lyrics", subtitle_overlap_mode=mode)
            restored = Source.from_dict(source.to_dict())
            self.assertEqual(restored.subtitle_overlap_mode, mode)
        legacy = Source(SourceType.LYRICS, "Lyrics").to_dict()
        legacy.pop("subtitle_overlap_mode")
        self.assertEqual(Source.from_dict(legacy).subtitle_overlap_mode, "stack")
        invalid = Source(SourceType.LYRICS, "Lyrics").to_dict()
        invalid["subtitle_overlap_mode"] = "unknown_mode"
        with self.assertRaises(ValueError):
            Source.from_dict(invalid)

    def test_center_mode_highlights_both_and_centers_camera_between_cues(self):
        scene, item, track = self.scene()
        item.source.subtitle_overlap_mode = "center"
        item.source.subtitle_animation = "glow"
        item.source.subtitle_animation_duration = 0.5
        track.lyrics = [timed("First", 1, 8), timed("Second", 3, 10)]
        # Settled overlap at t=4.0: camera midpoint sits right on anchor center (y=150).
        observed, _ = self.observe(scene, item, track, 4.0)
        self.assertEqual([row[0] for row in observed], ["First", "Second"])
        midpoint_y = (observed[0][3].center().y() + observed[1][3].center().y()) / 2.0
        self.assertAlmostEqual(midpoint_y, 150.0, delta=2.0)
        # During enter transition (t=3.1), overlap_progress is strictly between 0 and 1.
        entering = resolve_lyrics_cue_state(
            track, 3.1, 0.0, 0.0, "glow", 0.5, whole_lines=True, overlap_mode="center",
        )
        self.assertEqual(entering.active_cue_indices, (0, 1))
        self.assertGreater(entering.overlap_progress, 0.0)
        self.assertLess(entering.overlap_progress, 1.0)
        # During exit transition (t=8.1 after First ended at 8), camera pans back smoothly.
        exiting = resolve_lyrics_cue_state(
            track, 8.1, 0.0, 0.0, "glow", 0.5, whole_lines=True, overlap_mode="center",
        )
        self.assertEqual(exiting.active_cue_indices, (1,))
        self.assertEqual(exiting.overlap_exit_cue_index, 0)
        self.assertGreater(exiting.overlap_exit_progress, 0.0)
        self.assertLess(exiting.overlap_exit_progress, 1.0)

    def test_skip_mode_immediately_switches_to_next_cue_and_animates(self):
        _, _, track = self.scene()
        track.lyrics = [timed("Sustained", 1, 10), timed("Short", 3, 6), timed("Next", 12, 15)]
        at_overlap = resolve_lyrics_cue_state(
            track, 3.1, 0.0, 0.0, "rise", 0.5, whole_lines=True, overlap_mode="skip",
        )
        self.assertEqual(at_overlap.active_cue_indices, (1,))
        self.assertEqual(at_overlap.active_cue_index, 1)
        self.assertTrue(at_overlap.transitioning)
        self.assertAlmostEqual(at_overlap.transition_progress, 0.2, places=3)
        # After Short ends at 6, Sustained was already skipped and is not resurrected.
        after_short = resolve_lyrics_cue_state(
            track, 7.0, 0.0, 0.0, "rise", 0.5, whole_lines=True, overlap_mode="skip",
        )
        self.assertEqual(after_short.active_cue_indices, ())
        self.assertEqual(after_short.held_cue_indices, (1,))

    def test_wait_mode_holds_current_until_end_then_transitions_next(self):
        _, _, track = self.scene()
        track.lyrics = [timed("First", 1, 5), timed("Second", 3, 8), timed("Third", 10, 12)]
        during_first = resolve_lyrics_cue_state(
            track, 4.0, 0.0, 0.0, "slide", 0.5, whole_lines=True, overlap_mode="wait",
        )
        self.assertEqual(during_first.active_cue_index, 0)
        self.assertEqual(during_first.active_cue_indices, (0,))
        self.assertEqual(during_first.latest_started_cue_index, 0)
        # Right after First ends at 5.0, Second becomes active and animates in.
        promoted = resolve_lyrics_cue_state(
            track, 5.1, 0.0, 0.0, "slide", 0.5, whole_lines=True, overlap_mode="wait",
        )
        self.assertEqual(promoted.active_cue_index, 1)
        self.assertEqual(promoted.active_cue_indices, (1,))
        self.assertTrue(promoted.transitioning)
        self.assertAlmostEqual(promoted.transition_progress, 0.2, places=3)

    def test_sub_line_mode_docks_smaller_below_then_promotes_with_animation(self):
        scene, item, track = self.scene()
        item.source.subtitle_overlap_mode = "sub_line"
        item.source.subtitle_animation = "rise"
        item.source.subtitle_animation_duration = 0.5
        item.source.subtitle_context_lines = 1
        item.source.subtitle_next_lines = 1
        track.lyrics = [timed("Main", 1, 6), timed("Sub", 3, 9), timed("After", 11, 14)]
        # Settled dock at t=4.0: Main stays at anchor (y=150), Sub is docked below & smaller.
        dock_state = resolve_lyrics_cue_state(
            track, 4.0, 0.0, 0.0, "rise", 0.5, whole_lines=True, overlap_mode="sub_line",
        )
        self.assertEqual(dock_state.active_cue_indices, (0, 1))
        self.assertEqual(dock_state.docked_cue_indices, (1,))
        observed, _ = self.observe(scene, item, track, 4.0)
        self.assertEqual([row[0] for row in observed], ["Main", "Sub"])
        self.assertAlmostEqual(observed[0][3].center().y(), 150.0, delta=2.0)
        self.assertGreater(observed[1][3].center().y(), observed[0][3].center().y())
        self.assertLess(observed[1][3].height(), observed[0][3].height())
        # At t=6.1 (just after Main ended at 6.0), Sub promotes with animation.
        promote_state = resolve_lyrics_cue_state(
            track, 6.1, 0.0, 0.0, "rise", 0.5, whole_lines=True, overlap_mode="sub_line",
        )
        self.assertEqual(promote_state.active_cue_indices, (1,))
        self.assertEqual(promote_state.docked_cue_indices, ())
        self.assertTrue(promote_state.transitioning)
        self.assertAlmostEqual(promote_state.promote_progress, 0.2, places=3)
        # Export matches preview and does not coalesce frames during docking/promotion.
        capturer = ExportCanvasCapturer(scene, [track], 18, set(), [(None, None)],
                                        lambda *args: None, lambda: None, lambda *args: None)
        capturer.stage_frame = lambda image, duration, key: RenderFrame(image, duration)
        for elapsed in (3.1, 4.0, 6.1, 6.6):
            preview = CanvasSnapshot.capture_track(
                scene, track, 1, 1, 0, elapsed_seconds=elapsed,
                playlist_duration_seconds=18, playlist_tracks=[track], timeline_seconds=elapsed,
            )
            exported = capturer.capture(ExportFrameSample(track, 1, 0, 0.05, elapsed, elapsed)).image
            self.assertEqual(preview, exported)
        moving = [ExportFrameSample(track, 1, 0, 0.05, t, t) for t in (6.1, 6.2, 6.3)]
        self.assertEqual(len(capturer.coalesce_samples(moving, "base")), 3)

    def test_duet_mode_splits_horizontally_and_restores_state(self):
        scene, item, track = self.scene()
        item.source.subtitle_overlap_mode = "duet"
        item.source.subtitle_animation = "glow"
        item.source.subtitle_animation_duration = 0.4
        track.lyrics = [timed("LeftVoice", 1, 8), timed("RightVoice", 3, 10)]
        observed, _ = self.observe(scene, item, track, 4.0)
        self.assertEqual([row[0] for row in observed], ["LeftVoice", "RightVoice"])
        self.assertLess(observed[0][3].center().x(), 300.0)
        self.assertGreater(observed[1][3].center().x(), 300.0)
        self.assertEqual(item._subtitle_overlap_row_poses, {})
        self.assertEqual(item._subtitle_overlap_row_blends, {})
        self.assertEqual(item._subtitle_overlap_cue_ids, ())
        self.assertEqual(item._subtitle_overlap_camera_shift, 0.0)

    def test_overlapping_cues_preserve_original_cue_spacing_and_smooth_camera_motion(self):
        scene, item, track = self.scene()
        item.source.subtitle_line_spacing = 0.0
        item.source.subtitle_cue_spacing = 24.0
        item.source.subtitle_animation = "glow"
        item.source.subtitle_animation_duration = 0.5
        item.source.subtitle_context_lines = 1
        item.source.subtitle_next_lines = 1
        track.lyrics = [timed("First", 1, 8), timed("Second", 3, 10), timed("Third", 12, 15)]
        line_h = item._lyric_line_height()
        expected_step = line_h + 24.0
        for mode in ("stack", "center", "hold_camera"):
            with self.subTest(mode=mode):
                item.source.subtitle_overlap_mode = mode
                observed, _ = self.observe(scene, item, track, 4.0)
                self.assertEqual([row[0] for row in observed], ["First", "Second"])
                actual_step = observed[1][3].center().y() - observed[0][3].center().y()
                self.assertAlmostEqual(actual_step, expected_step, delta=2.0)
        # In stack mode, camera glides smoothly from First (t=3.0) to Second (t=3.5) instead of snapping.
        item.source.subtitle_overlap_mode = "stack"
        early, _ = self.observe(scene, item, track, 3.05)
        mid, _ = self.observe(scene, item, track, 3.25)
        late, _ = self.observe(scene, item, track, 3.60)
        self.assertGreater(early[1][3].center().y(), mid[1][3].center().y())
        self.assertGreater(mid[1][3].center().y(), late[1][3].center().y())
        self.assertAlmostEqual(late[1][3].center().y(), 150.0, delta=2.0)

    def test_hold_camera_mode_highlights_in_place_then_scrolls_when_current_ends(self):
        scene, item, track = self.scene()
        item.source.subtitle_overlap_mode = "hold_camera"
        item.source.subtitle_animation = "rise"
        item.source.subtitle_animation_duration = 0.5
        item.source.subtitle_line_spacing = 0.0
        item.source.subtitle_cue_spacing = 20.0
        item.source.subtitle_context_lines = 1
        item.source.subtitle_next_lines = 1
        track.lyrics = [timed("Current", 1, 6), timed("NextOverlap", 3, 9), timed("After", 11, 14)]
        # During overlap (t=4.0): camera stays pinned on Current (y=150), NextOverlap is highlighted below at full scale.
        observed, _ = self.observe(scene, item, track, 4.0)
        self.assertEqual([row[0] for row in observed], ["Current", "NextOverlap"])
        self.assertAlmostEqual(observed[0][3].center().y(), 150.0, delta=2.0)
        self.assertAlmostEqual(observed[0][3].height(), observed[1][3].height(), delta=1.0)
        # When Current ends at 6.0, NextOverlap promotes smoothly to anchor with transitioning=True.
        promoting = resolve_lyrics_cue_state(
            track, 6.1, 0.0, 0.0, "rise", 0.5, whole_lines=True, overlap_mode="hold_camera",
        )
        self.assertEqual(promoting.active_cue_indices, (1,))
        self.assertTrue(promoting.transitioning)
        self.assertAlmostEqual(promoting.promote_progress, 0.2, places=3)
        settled, _ = self.observe(scene, item, track, 6.6)
        self.assertEqual([row[0] for row in settled], ["NextOverlap"])
        self.assertAlmostEqual(settled[0][3].center().y(), 150.0, delta=2.0)

    def test_sub_line_cascade_preserves_full_duration_when_next_cue_overlaps_early(self):
        scene, item, track = self.scene()
        item.source.subtitle_overlap_mode = "sub_line"
        item.source.subtitle_animation = "cascade"
        item.source.subtitle_animation_duration = 0.71
        item.source.subtitle_motion_easing = "ease_out"
        item.source.subtitle_line_spacing = 0.0
        item.source.subtitle_cue_spacing = 20.0
        item.source.subtitle_context_lines = 1
        item.source.subtitle_next_lines = 2
        track.lyrics = [
            timed("Before", 0.0, 1.0),
            timed("Primary", 1.0, 2.0),
            timed("Overlapping", 1.3, 2.8),
            timed("Later", 3.0, 4.0),
        ]
        # At t=1.20 (before Overlapping starts at 1.3), Primary's cascade duration must be
        # the full 0.71s (not clamped to 0.30s).
        before_dock = resolve_lyrics_cue_state(
            track, 1.20, 0.0, 0.0, "cascade", 0.71, whole_lines=True, overlap_mode="sub_line",
        )
        self.assertTrue(before_dock.transitioning)
        self.assertAlmostEqual(before_dock.transition_progress, 0.20 / 0.71, places=3)
        # At t=1.40 (after Overlapping starts docking at 1.3), Primary's cascade entrance
        # must continue smoothly on the same 0.71s clock instead of cutting off.
        during_dock = resolve_lyrics_cue_state(
            track, 1.40, 0.0, 0.0, "cascade", 0.71, whole_lines=True, overlap_mode="sub_line",
        )
        self.assertTrue(during_dock.transitioning)
        self.assertEqual(during_dock.docked_cue_indices, (2,))
        self.assertAlmostEqual(during_dock.transition_progress, 0.40 / 0.71, places=3)
        # Primary's y-position must move smoothly across the 1.30s dock boundary without snapping.
        obs_pre, _ = self.observe(scene, item, track, 1.29)
        obs_post, _ = self.observe(scene, item, track, 1.31)
        self.assertAlmostEqual(obs_pre[0][3].center().y(), obs_post[0][3].center().y(), delta=3.0)

    def test_stack_mode_exits_previous_cue_smoothly_even_without_karaoke(self):
        scene, item, track = self.scene()
        item.source.subtitle_karaoke_enabled = False
        item.source.subtitle_overlap_mode = "stack"
        item.source.subtitle_animation = "cascade"
        item.source.subtitle_animation_duration = 0.5
        item.source.subtitle_motion_easing = "linear"
        item.source.subtitle_context_lines = 1
        item.source.subtitle_next_lines = 1
        item.source.subtitle_previous_blur = 8.0
        item.source.subtitle_previous_distance_fade = 0.0
        track.lyrics = [
            {"start": 1.0, "end": 4.0, "text": "First"},
            {"start": 2.5, "end": 5.5, "text": "Second"},
        ]
        # Right after First ends at 4.0, First must smoothly ramp its blur (not snap to 8.0).
        early_state = resolve_lyrics_cue_state(
            track, 4.1, 0.0, 0.0, "cascade", 0.5, whole_lines=False, overlap_mode="stack",
        )
        self.assertEqual(early_state.overlap_exit_cue_index, 0)
        self.assertAlmostEqual(early_state.overlap_exit_progress, 0.2, places=3)
        early_blur = self.observed_blur(scene, item, track, 4.1, "First")
        mid_blur = self.observed_blur(scene, item, track, 4.25, "First")
        late_blur = self.observed_blur(scene, item, track, 4.6, "First")
        self.assertGreater(early_blur, 0.0)
        self.assertLess(early_blur, mid_blur)
        self.assertLess(mid_blur, late_blur)
        self.assertAlmostEqual(late_blur, 8.0, places=2)

    def test_ambient_background_blur_zero_differs_visibly_from_max_blur(self):
        from app.preview.album_art import _render_ambient_field
        import numpy as np

        palette = (((20, 24, 38), 0.4), ((220, 45, 70), 0.3), ((40, 180, 240), 0.2), ((245, 200, 60), 0.1))
        sharp = _render_ambient_field(palette, 320, 180, 0.0, 1.0).convertToFormat(
            _render_ambient_field(palette, 4, 4, 0.0, 0.0).Format.Format_RGBA8888
        )
        blurred = _render_ambient_field(palette, 320, 180, 80.0, 1.0).convertToFormat(sharp.format())
        arr_sharp = np.frombuffer(sharp.constBits(), dtype=np.uint8).reshape(180, 320, 4).astype(np.float32)
        arr_blur = np.frombuffer(blurred.constBits(), dtype=np.uint8).reshape(180, 320, 4).astype(np.float32)
        # Mean pixel difference must be substantial and high blur must visibly smooth spatial edges.
        self.assertGreater(float(np.mean(np.abs(arr_sharp[:, :, :3] - arr_blur[:, :, :3]))), 10.0)
        grad_sharp = float(np.mean(np.abs(np.diff(arr_sharp[:, :, :3], axis=1))))
        grad_blur = float(np.mean(np.abs(np.diff(arr_blur[:, :, :3], axis=1))))
        self.assertGreater(grad_sharp, grad_blur * 1.5)

    def test_overlap_mode_popup_preview_and_ui_controls(self):
        from app.animation.lyrics import LYRIC_OVERLAP_MODE_LABELS
        from app.dialogs.lyrics_animation_dialog import LyricsAnimationDialog
        from app.inspector.editors.lyrics_editor import LyricsSection
        from app.widgets.visual_preset_combo import VisualPresetComboBox, _preview_icon
        from PySide6.QtWidgets import QDoubleSpinBox, QPushButton

        source = Source(SourceType.LYRICS, "Lyrics", subtitle_animation="glow")
        images = {}
        for mode in LYRIC_OVERLAP_MODE_LABELS:
            icon = _preview_icon("lyric_overlap", mode, 0.0, source, demo_progress=0.52)
            image = icon.pixmap(112, 72).toImage()
            self.assertFalse(image.isNull())
            images[mode] = image
        # Every mode must produce a visually distinct preview thumbnail.
        self.assertEqual(len({img.constBits().tobytes() for img in images.values()}), len(LYRIC_OVERLAP_MODE_LABELS))

        section = LyricsSection(
            lambda lo, hi, step: QDoubleSpinBox(),
            lambda: QPushButton(),
        )
        combo = section.widgets["subtitle_overlap_mode"]
        self.assertIsInstance(combo, VisualPresetComboBox)
        self.assertEqual(combo.preview_kind, "lyric_overlap")
        self.assertEqual(combo.count(), len(LYRIC_OVERLAP_MODE_LABELS))

        dialog = LyricsAnimationDialog(source, Translator())
        try:
            dlg_combo = dialog.controls["subtitle_overlap_mode"]
            self.assertIsInstance(dlg_combo, VisualPresetComboBox)
            self.assertEqual(dlg_combo.preview_kind, "lyric_overlap")
            dlg_combo.setCurrentIndex(dlg_combo.findData("sub_line"))
            self.assertEqual(dialog.settings()["subtitle_overlap_mode"], "sub_line")
        finally:
            dialog.close()

    def test_overlap_audit_boundary_continuity_and_nested_short_cues(self):
        # 1. stack + nested short cue + whole_lines=False must keep still-active earlier cue
        #    and smoothly fade out the ended shorter cue.
        _, _, track = self.scene()
        track.lyrics = [
            {"start": 1.0, "end": 5.0, "text": "Long primary"},
            {"start": 2.0, "end": 3.0, "text": "Short nested"},
            {"start": 5.5, "end": 7.0, "text": "After"},
        ]
        after_short = resolve_lyrics_cue_state(
            track, 3.1, 0.0, 0.0, "crossfade", 0.5, whole_lines=False, overlap_mode="stack",
        )
        self.assertEqual(after_short.active_cue_indices, (0,))
        self.assertEqual(after_short.cue_index, 0)
        self.assertEqual(after_short.overlap_exit_cue_index, 1)
        self.assertAlmostEqual(after_short.overlap_exit_progress, 0.2, places=3)

        # 2. hold_camera & sub_line + nested short cue must emit overlap_exit for the ended docked cue.
        for mode in ("hold_camera", "sub_line"):
            dock_exit = resolve_lyrics_cue_state(
                track, 3.1, 0.0, 0.0, "cascade", 0.5, whole_lines=True, overlap_mode=mode,
            )
            self.assertEqual(dock_exit.cue_index, 0)
            self.assertEqual(dock_exit.overlap_exit_cue_index, 1)
            self.assertAlmostEqual(dock_exit.overlap_exit_progress, 0.2, places=3)

        # 3. duet mode: ended cue smoothly eases horizontally back toward 0 instead of teleporting.
        scene, item, duet_track = self.scene()
        item.source.subtitle_overlap_mode = "duet"
        item.source.subtitle_animation = "crossfade"
        item.source.subtitle_animation_duration = 0.5
        item.source.subtitle_motion_easing = "linear"
        item.source.subtitle_context_lines = 1
        item.source.subtitle_next_lines = 1
        item.source.subtitle_previous_blur = 0.0
        duet_track.lyrics = [
            timed("Left", 1.0, 4.0),
            timed("Right", 2.0, 5.0),
        ]
        duet_before = {}
        duet_after = {}
        original_draw = item._draw_text

        def _capture_duet(bucket):
            def _wrapped(painter, rect, flags, text, *args, **kwargs):
                bucket[text] = painter.worldTransform().mapRect(rect).center().x()
                return original_draw(painter, rect, flags, text, *args, **kwargs)
            return _wrapped

        with patch.object(item, "_draw_text", side_effect=_capture_duet(duet_before)):
            CanvasSnapshot.capture_track(scene, duet_track, 1, 1, 0, elapsed_seconds=3.99, transparent=True)
        with patch.object(item, "_draw_text", side_effect=_capture_duet(duet_after)):
            CanvasSnapshot.capture_track(scene, duet_track, 1, 1, 0, elapsed_seconds=4.01, transparent=True)
        self.assertIn("Left", duet_before)
        self.assertIn("Left", duet_after)
        self.assertAlmostEqual(duet_before["Left"], duet_after["Left"], delta=4.0)

        # 4. Non-cascade animation clamps motion_duration before rapid overlap so it doesn't cut off mid-flight.
        _, _, fast_track = self.scene()
        fast_track.lyrics = [
            timed("A", 1.0, 3.0),
            timed("B", 1.25, 3.5),
        ]
        pre_overlap = resolve_lyrics_cue_state(
            fast_track, 1.24, 0.0, 0.0, "rise", 0.6, whole_lines=True, overlap_mode="stack",
        )
        self.assertGreater(pre_overlap.transition_progress, 0.9)

        # 5. Entering overlapping cue with next_distance_fade must not drop opacity at the overlap start.
        scene2, item2, fade_track = self.scene()
        item2.source.subtitle_overlap_mode = "stack"
        item2.source.subtitle_animation = "crossfade"
        item2.source.subtitle_animation_duration = 0.5
        item2.source.subtitle_context_lines = 1
        item2.source.subtitle_next_lines = 1
        item2.source.subtitle_next_distance_fade = 0.35
        fade_track.lyrics = [
            timed("First", 1.0, 4.0),
            timed("Second", 2.0, 5.0),
        ]
        alphas = {}
        original_draw2 = item2._draw_text

        def _capture_alpha(label):
            def _wrapped(painter, rect, flags, text, *args, **kwargs):
                if text == "Second":
                    alphas[label] = painter.opacity()
                return original_draw2(painter, rect, flags, text, *args, **kwargs)
            return _wrapped

        with patch.object(item2, "_draw_text", side_effect=_capture_alpha("before")):
            CanvasSnapshot.capture_track(scene2, fade_track, 1, 1, 0, elapsed_seconds=1.99, transparent=True)
        with patch.object(item2, "_draw_text", side_effect=_capture_alpha("after")):
            CanvasSnapshot.capture_track(scene2, fade_track, 1, 1, 0, elapsed_seconds=2.01, transparent=True)
        self.assertIn("before", alphas)
        self.assertIn("after", alphas)
        self.assertAlmostEqual(alphas["before"], alphas["after"], delta=0.08)


if __name__ == "__main__":
    unittest.main()
