"""Phase 8 Frame Evaluation Layer: resolve_lyrics_cue_state() and
resolve_now_playing_exit_state() are the shared resolvers used by both
CanvasSnapshot.capture_track (preview/export painting) and
ExportCanvasCapturer._source_state_key (export frame coalescing). These
tests check they resolve the same input to the same FrameState
deterministically, and match the specific timing math both call sites
relied on before the extraction."""

import unittest
from unittest.mock import patch

from app.services.lyrics_service import LyricsService
from app.models.playlist import PlaylistTrack
from app.models.source import Source, SourceType
from app.preview.frame_state import (
    LyricsCueState, lyrics_display_groups, resolve_lyrics_cue_state,
    resolve_now_playing_duration,
    resolve_now_playing_exit_state, resolve_timeline_window_phase,
)


def _track(lyrics: list[dict[str, object]], offset: float = 0.0) -> PlaylistTrack:
    return PlaylistTrack(
        file_path="song.mp3", title="Song", duration_seconds=180.0,
        lyrics=lyrics, lyrics_timing_offset_seconds=offset,
    )


class FrameStateTests(unittest.TestCase):
    def test_same_input_produces_same_state(self) -> None:
        track = _track([
            {"start": 0.0, "text": "first"},
            {"start": 2.0, "text": "second"},
        ])
        first = resolve_lyrics_cue_state(track, 2.5, 0.0, 0.0, "glow", 0.4)
        second = resolve_lyrics_cue_state(track, 2.5, 0.0, 0.0, "glow", 0.4)
        self.assertEqual(first, second)

    def test_no_lyrics_resolves_to_no_cue(self) -> None:
        state = resolve_lyrics_cue_state(_track([]), 5.0, 0.0, 0.0, "glow", 0.4)
        self.assertIsNone(state.cue_index)
        self.assertIsNone(state.active_cue_index)
        self.assertFalse(state.transitioning)

    def test_transition_progresses_over_the_animation_duration(self) -> None:
        track = _track([{"start": 10.0, "text": "line"}])
        just_started = resolve_lyrics_cue_state(track, 10.0, 0.0, 0.0, "glow", 0.5)
        self.assertTrue(just_started.transitioning)
        self.assertAlmostEqual(just_started.transition_progress, 0.0)

        halfway = resolve_lyrics_cue_state(track, 10.25, 0.0, 0.0, "glow", 0.5)
        self.assertAlmostEqual(halfway.transition_progress, 0.5)

        # A single cue has no successor to hand off to, so `transitioning`
        # (== "this is the active cue") stays true; progress just clamps at 1.0.
        finished = resolve_lyrics_cue_state(track, 11.0, 0.0, 0.0, "glow", 0.5)
        self.assertTrue(finished.transitioning)
        self.assertEqual(finished.transition_progress, 1.0)

    def test_short_cascade_tail_keeps_scroll_and_release_clocks_independent(self) -> None:
        track = _track([
            {"start": 148.11, "end": 149.79, "text": "Repeat", "format": "ttml"},
            {"start": 149.79, "end": 151.16, "text": "Repeat", "format": "ttml"},
            {"start": 151.16, "end": 151.26, "text": "Final", "format": "ttml"},
        ])
        for offset in (0.0, 1.25, -1.25):
            def state(clock):
                return resolve_lyrics_cue_state(track, clock - offset, offset, 0,
                                               "cascade", .81, whole_lines=True)
            before = state(151.259)
            after = state(151.26)
            middle = state(151.565)
            self.assertTrue(before.transitioning)
            self.assertTrue(after.transitioning)
            self.assertIsNone(after.active_cue_index)
            self.assertEqual(after.active_cue_indices, ())
            self.assertEqual(after.cue_index, 2)
            self.assertAlmostEqual(after.transition_progress, .1 / .81)
            self.assertAlmostEqual(after.release_progress, 0)
            self.assertAlmostEqual(middle.transition_progress, .5)
            self.assertGreater(middle.release_progress, 0)
            self.assertFalse(state(152).transitioning)
            self.assertEqual(state(152).transition_progress, 1)
            self.assertEqual(state(151.565), middle)

    def test_short_cascade_completes_before_next_cue(self) -> None:
        track = _track([
            {"start": 0, "end": 2, "text": "First", "format": "ttml"},
            {"start": 2, "end": 2.1, "text": "Short", "format": "ttml"},
            {"start": 2.3, "end": 4, "text": "Next", "format": "ttml"},
        ])
        def state(clock):
            return resolve_lyrics_cue_state(track, clock, 0, 0, "cascade", .81,
                                           whole_lines=True)
        self.assertTrue(state(2.15).transitioning)
        self.assertIsNone(state(2.15).active_cue_index)
        self.assertGreater(state(2.2994).transition_progress, .99)
        self.assertEqual(state(2.3).cue_index, 2)
        self.assertAlmostEqual(state(2.3).transition_progress, 0)

    def test_ttml_overlap_survivor_does_not_replay_entrance_motion(self) -> None:
        for intervals, survivor in (
            (((1.0, 1.5), (1.1, 1.2)), 0),
            (((1.0, 1.2), (1.1, 1.5)), 1),
            (((1.0, 1.2), (1.0, 1.5)), 1),
            (((1.0, 1.5), (1.0, 1.2)), 0),
        ):
            track = _track([
                {"start": start, "end": end, "text": str(index), "format": "ttml"}
                for index, (start, end) in enumerate(intervals)
            ])
            for animation in ("cascade", "glow", "rise", "crossfade", "slide", "zoom", "bounce"):
                for offset in (0.0, .25, -.25):
                    with self.subTest(intervals=intervals, animation=animation, offset=offset):
                        def state(clock):
                            return resolve_lyrics_cue_state(track, clock-offset, offset, 0,
                                                           animation, .81, whole_lines=True)

                        overlap = state(1.15)
                        self.assertEqual(overlap.active_cue_indices, (0, 1))
                        self.assertFalse(overlap.transitioning)
                        after = state(1.201)
                        self.assertEqual(after.active_cue_indices, (survivor,))
                        self.assertFalse(after.transitioning)
                        self.assertEqual(after.transition_progress, 1)
                        self.assertIsNone(after.release_progress)
                        state(1.6)
                        self.assertEqual(state(1.201), after)
                        self.assertEqual(state(1.15), overlap)

    def test_ttml_nonoverlapping_entrance_and_future_overlap_keep_normal_motion(self) -> None:
        track = _track([
            {"start": 0.0, "end": 1.0, "text": "Previous", "format": "ttml"},
            {"start": 1.0, "end": 2.0, "text": "First", "format": "ttml"},
            {"start": 1.3, "end": 1.4, "text": "Overlap", "format": "ttml"},
            {"start": 2.0, "end": 3.0, "text": "Next", "format": "ttml"},
        ])
        def state(clock):
            return resolve_lyrics_cue_state(track, clock, 0, 0, "glow", .81, whole_lines=True)

        self.assertTrue(state(1.1).transitioning)
        self.assertAlmostEqual(state(1.1).transition_progress, .1 / (.3 - .0005))
        self.assertFalse(state(1.35).transitioning)
        self.assertFalse(state(1.45).transitioning)
        self.assertTrue(state(2.1).transitioning)
        self.assertAlmostEqual(state(2.1).transition_progress, .1/.81)
        # A zero-duration row never contributes a real overlap.
        track.lyrics[2]["end"] = track.lyrics[2]["start"]
        self.assertTrue(state(1.45).transitioning)

    def test_animation_none_never_transitions(self) -> None:
        track = _track([{"start": 0.0, "text": "line"}])
        state = resolve_lyrics_cue_state(track, 0.0, 0.0, 0.0, "none", 0.5)
        self.assertFalse(state.transitioning)
        self.assertEqual(state.transition_progress, 1.0)

    def test_held_cue_releases_its_highlight_across_a_gap(self) -> None:
        track = _track([
            {"start": 1.0, "end": 4.0, "text": "first"},
            {"start": 10.0, "end": 12.0, "text": "second"},
            {"start": 12.0, "end": 14.0, "text": "third"},
        ])
        active = resolve_lyrics_cue_state(track, 3.0, 0.0, 0.0, "glow", 0.5)
        self.assertIsNone(active.release_progress)
        halfway = resolve_lyrics_cue_state(track, 4.25, 0.0, 0.0, "glow", 0.5)
        self.assertEqual(halfway.cue_index, 0)
        self.assertAlmostEqual(halfway.release_progress, 0.5)
        released = resolve_lyrics_cue_state(track, 8.0, 0.0, 0.0, "glow", 0.5)
        self.assertEqual(released.release_progress, 1.0)
        self.assertIsNone(
            resolve_lyrics_cue_state(track, 4.25, 0.0, 0.0, "none", 0.5).release_progress,
        )
        # Before the first cue nothing was highlighted, so nothing releases.
        self.assertIsNone(
            resolve_lyrics_cue_state(track, 0.5, 0.0, 0.0, "glow", 0.5).release_progress,
        )
        # After the gap the previous cue hands over no highlight; back-to-back
        # cues hand over all of it.
        after_gap = resolve_lyrics_cue_state(track, 10.1, 0.0, 0.0, "glow", 0.5)
        self.assertAlmostEqual(after_gap.previous_emphasis, 0.0)
        contiguous = resolve_lyrics_cue_state(track, 12.1, 0.0, 0.0, "glow", 0.5)
        self.assertAlmostEqual(contiguous.previous_emphasis, 1.0)

    def test_timing_offsets_shift_the_effective_elapsed_time(self) -> None:
        track = _track([{"start": 5.0, "text": "line"}], offset=2.0)
        # A +2s track offset plus a +1s per-source offset means elapsed=2.0
        # lines up with the cue at start=5.0 (2.0 + 2.0 + 1.0 = 5.0).
        state = resolve_lyrics_cue_state(track, 2.0, 2.0, 1.0, "glow", 0.5)
        self.assertEqual(state.cue_index, 0)
        self.assertTrue(state.transitioning)
        self.assertAlmostEqual(state.transition_progress, 0.0)


class LyricSearchTests(unittest.TestCase):
    def test_shared_lookup_matches_reference_at_boundaries_and_reverse_seeks(self):
        cues = [
            {"start": 1.0, "end": 5.0, "format": "ttml", "text": "Long"},
            {"start": 2.0, "end": 2.1, "format": "ttml", "text": "Short"},
            {"start": 2.0, "end": 5.0, "format": "ttml", "text": "Overlap"},
            {"start": 7.0, "end": 8.0, "format": "ttml", "text": "Next"},
        ]
        times = [-1.0, 0.9994, 0.9995, 1.0, 1.9994, 1.9995, 2.0995, 4.9994,
                 4.9995, 5.0, 6.0, 6.9995, 7.9995, 8.0, 99.0]
        for clock in times + list(reversed(times)):
            started = [i for i, cue in enumerate(cues)
                       if float(cue["start"]) <= clock + 0.0005]
            index = started[-1] if started else None
            display = 0 if index is None else index
            active = index if index is not None and (
                float(cues[index]["start"]) - 0.0005 <= clock
                < float(cues[index]["end"]) - 0.0005
            ) else None
            all_active = tuple(i for i in started if clock < float(cues[i]["end"]) - 0.0005)
            held_end = max(float(cue["end"]) for cue in cues[:display + 1])
            held = tuple(i for i in range(display + 1) if float(cues[i]["end"]) == held_end)
            self.assertEqual(LyricsService.cue_indices(cues, clock), (active, display))
            self.assertEqual(LyricsService.current_cue_index(cues, clock), active)
            self.assertEqual(LyricsService.display_cue_index(cues, clock), display)
            self.assertEqual(LyricsService.active_cue_indices(cues, clock), all_active)
            self.assertEqual(LyricsService.active_cue_indices(cues, clock, latest_started=display), all_active)
            self.assertEqual(LyricsService.last_ending_cue_indices(cues, clock), held)
            self.assertEqual(LyricsService.last_ending_cue_indices(cues, clock, latest_started=display), held)
        self.assertEqual(LyricsService.cue_indices([], 0), (None, None))
        self.assertEqual(LyricsService.active_cue_indices([{"start": 1.0}], 2), (0,))
        self.assertEqual(LyricsService.active_cue_indices([{"start": 1.0}], 9), ())

    def test_frame_resolver_searches_once_and_sees_timing_edits(self):
        track = _track([
            {"start": 0.0, "end": 5.0, "format": "ttml", "text": "Long"},
            {"start": 1.0, "end": 2.0, "format": "ttml", "text": "Short"},
            {"start": 7.0, "end": 8.0, "format": "ttml", "text": "Next"},
        ])
        for clock in (1.5, 3.0, 6.0, 7.1, 8.2, 3.0):
            with patch.object(LyricsService, "_latest_started_index",
                              wraps=LyricsService._latest_started_index) as search:
                state = resolve_lyrics_cue_state(track, clock, 0, 0, "cascade", .81, whole_lines=True)
                self.assertEqual(search.call_count, 1)
            if clock == 3.0:
                self.assertEqual(state.active_cue_indices, (0,))
            if clock == 6.0:
                self.assertEqual(state.held_cue_indices, (0,))
            if clock == 7.1:
                self.assertEqual(state.blur_restore_cue_indices, (0,))
        track.lyrics[0]["end"] = 2.0
        state = resolve_lyrics_cue_state(track, 3.0, 0, 0, "cascade", .81, whole_lines=True)
        self.assertEqual(state.active_cue_indices, ())
        self.assertEqual(state.held_cue_indices, (0, 1))

    def test_last_ending_group_reads_each_end_once(self):
        class CountedCue(dict):
            reads = 0
            def __getitem__(self, key):
                if key == "end":
                    self.reads += 1
                return super().__getitem__(key)

        cues = [CountedCue(end=float(i // 2)) for i in range(10000)]
        self.assertEqual(LyricsService.last_ending_group_before(cues, 0), (None, ()))
        self.assertEqual(LyricsService.last_ending_group_before(cues, len(cues)), (4999.0, (9998, 9999)))
        self.assertTrue(all(cue.reads == 1 for cue in cues))


class LyricDisplayGroupTests(unittest.TestCase):
    def test_lazy_groups_match_previous_eager_mapping(self):
        from itertools import combinations

        cues = [{"start": float(i), "end": float(i + 1), "text": f"Line {i}",
                 "format": "ttml"} for i in range(8)]
        track = _track(cues)
        for last in range(len(cues)):
            for count in range(1, last + 2):
                for displayed in combinations(range(last + 1), count):
                    if displayed == (last,):
                        continue
                    previous = [(i,) for i in range(last + 1) if i not in displayed]
                    expected = previous + [displayed] + [(i,) for i in range(last + 1, len(cues))]
                    for held in (False, True):
                        state = LyricsCueState(
                            displayed[0], None if held else displayed[0], False, 1.0, None,
                            active_cue_indices=() if held else displayed,
                            held_cue_indices=displayed if held else (),
                            latest_started_cue_index=last,
                        )
                        groups, anchor = lyrics_display_groups(track, state)
                        self.assertEqual(anchor, len(previous))
                        self.assertEqual(len(groups), len(expected))
                        self.assertEqual([group["display_cue_indices"] for group in groups], expected)
                        self.assertEqual(groups[-1]["display_cue_indices"], expected[-1])
                        self.assertEqual([group["display_cue_indices"] for group in groups[::2]], expected[::2])
                        self.assertEqual(groups[anchor]["text"],
                                         "\n".join(f"Line {i}" for i in displayed))
                        for position, indices in enumerate(expected):
                            for index in indices:
                                self.assertEqual(groups.index_for_cue(index), position)
                        with self.assertRaises(IndexError):
                            _ = groups[len(groups)]

    def test_long_overlap_only_prepares_requested_rows(self):
        cues = [{"start": float(i), "end": float(i + 1), "text": str(i),
                 "format": "ttml"} for i in range(10000)]
        track = _track(cues)
        displayed = (2, 4999, 5000)
        state = LyricsCueState(
            2, 2, False, 1.0, None, active_cue_indices=displayed,
            latest_started_cue_index=5000,
        )
        groups, anchor = lyrics_display_groups(track, state)
        self.assertEqual(len(groups), 9998)
        self.assertEqual(len(groups.prepared), 0)
        self.assertEqual(len(groups._removed_ranks), len(displayed))
        visible = groups[anchor - 2:anchor + 3]
        self.assertEqual(len(visible), 5)
        self.assertEqual(visible[2]["display_cue_indices"], displayed)
        self.assertEqual(len(groups.prepared), 5)
        self.assertEqual(groups.index_for_cue(2), anchor)
        self.assertEqual(groups.index_for_cue(9999), len(groups) - 1)


class NowPlayingExitStateTests(unittest.TestCase):
    def test_same_input_produces_same_state(self) -> None:
        first = resolve_now_playing_exit_state(3.0, 5.0, 1.0)
        second = resolve_now_playing_exit_state(3.0, 5.0, 1.0)
        self.assertEqual(first, second)

    def test_hidden_after_duration_elapses(self) -> None:
        state = resolve_now_playing_exit_state(6.0, 5.0, 1.0)
        self.assertFalse(state.visible)
        self.assertIsNone(state.exit_progress)

    def test_visible_with_no_exit_progress_before_exit_window(self) -> None:
        state = resolve_now_playing_exit_state(2.0, 5.0, 1.0)
        self.assertTrue(state.visible)
        self.assertIsNone(state.exit_progress)

    def test_exit_progress_ramps_within_the_exit_window(self) -> None:
        # duration=5, exit_duration=1 -> exit window is [4.0, 5.0].
        just_started = resolve_now_playing_exit_state(4.0, 5.0, 1.0)
        self.assertEqual(just_started.exit_progress, 0.0)

        halfway = resolve_now_playing_exit_state(4.5, 5.0, 1.0)
        self.assertAlmostEqual(halfway.exit_progress, 0.5)

        finished = resolve_now_playing_exit_state(5.0, 5.0, 1.0)
        self.assertEqual(finished.exit_progress, 1.0)

    def test_exit_duration_clamped_to_total_duration(self) -> None:
        # exit_duration longer than the card's whole lifetime clamps to it,
        # so the card starts exiting immediately from elapsed=0.
        state = resolve_now_playing_exit_state(0.0, 3.0, 10.0)
        self.assertTrue(state.visible)
        self.assertEqual(state.exit_progress, 0.0)

    def test_zero_exit_duration_never_exits(self) -> None:
        state = resolve_now_playing_exit_state(5.0, 5.0, 0.0)
        self.assertTrue(state.visible)
        self.assertIsNone(state.exit_progress)

    def test_zero_total_duration_is_hidden(self) -> None:
        state = resolve_now_playing_exit_state(0.0, 0.0, 0.35)
        self.assertFalse(state.visible)
        self.assertIsNone(state.exit_progress)

    def test_before_lyrics_duration_stops_two_seconds_before_first_cue_up_to_eight(self) -> None:
        track_mid = PlaylistTrack(
            "a.mp3", "Song", duration_seconds=180.0,
            lyrics=[{"start": 6.5, "end": 9.0, "text": "Hello"}],
        )
        self.assertAlmostEqual(
            resolve_now_playing_duration(3.0, "before_lyrics", track_mid), 4.5,
        )
        # Fixed mode ignores lyrics and returns the configured seconds.
        self.assertAlmostEqual(
            resolve_now_playing_duration(3.0, "fixed", track_mid), 3.0,
        )
        # Capped at 8 seconds when the first lyric is far away.
        track_late = PlaylistTrack(
            "b.mp3", "Song", duration_seconds=180.0,
            lyrics=[{"start": 16.0, "end": 20.0, "text": "Late"}],
        )
        self.assertAlmostEqual(
            resolve_now_playing_duration(3.0, "before_lyrics", track_late), 8.0,
        )
        # Lyrics starting within 2s yield 0s (card does not collide with lyrics).
        track_immediate = PlaylistTrack(
            "c.mp3", "Song", duration_seconds=180.0,
            lyrics=[{"start": 1.2, "end": 3.0, "text": "Immediate"}],
        )
        self.assertAlmostEqual(
            resolve_now_playing_duration(3.0, "before_lyrics", track_immediate), 0.0,
        )
        # Track without lyrics falls back to configured duration (capped at 8s).
        track_instrumental = PlaylistTrack("d.mp3", "Inst", duration_seconds=180.0)
        self.assertAlmostEqual(
            resolve_now_playing_duration(4.0, "before_lyrics", track_instrumental), 4.0,
        )
        self.assertAlmostEqual(
            resolve_now_playing_duration(12.0, "before_lyrics", track_instrumental), 8.0,
        )
        # Respects track + lyric source timing offsets.
        track_offset = PlaylistTrack(
            "e.mp3", "Offset", duration_seconds=180.0,
            lyrics=[{"start": 8.0, "end": 10.0, "text": "Shifted"}],
            lyrics_timing_offset_seconds=1.0,
        )
        self.assertAlmostEqual(
            resolve_now_playing_duration(3.0, "before_lyrics", track_offset, lyric_timing_offset=0.5),
            4.5,
        )
        # Custom min_duration, max_duration, and lyric_lead bounds.
        self.assertAlmostEqual(
            resolve_now_playing_duration(
                3.0, "before_lyrics", track_immediate,
                min_duration=1.5, max_duration=10.0, lyric_lead=3.0,
            ),
            1.5,
        )
        self.assertAlmostEqual(
            resolve_now_playing_duration(
                3.0, "before_lyrics", track_late,
                min_duration=1.5, max_duration=10.0, lyric_lead=3.0,
            ),
            10.0,
        )
        self.assertAlmostEqual(
            resolve_now_playing_duration(
                3.0, "before_lyrics", track_mid,
                min_duration=1.0, max_duration=10.0, lyric_lead=1.5,
            ),
            5.0,
        )
        self.assertAlmostEqual(
            resolve_now_playing_duration(
                1.0, "before_lyrics", track_instrumental,
                min_duration=2.0, max_duration=10.0, lyric_lead=2.0,
            ),
            2.0,
        )


class TimelineWindowPhaseTests(unittest.TestCase):
    def test_no_window_never_phases(self) -> None:
        source = Source(SourceType.SHAPE, "Static", animation_in="slide_left")
        phase, progress = resolve_timeline_window_phase(source, 5.0)
        self.assertIsNone(phase)
        self.assertEqual(progress, 1.0)

    def test_window_with_no_animation_style_never_phases(self) -> None:
        source = Source(SourceType.SHAPE, "Windowed", timeline_start=1.0)
        phase, progress = resolve_timeline_window_phase(source, 1.0)
        self.assertIsNone(phase)
        self.assertEqual(progress, 1.0)

    def test_entrance_progresses_across_the_window_start(self) -> None:
        source = Source(
            SourceType.SHAPE, "Windowed", timeline_start=1.0,
            animation_in="slide_left", animation_in_duration=1.0,
        )
        just_started = resolve_timeline_window_phase(source, 1.0)
        self.assertEqual(just_started, ("in", 0.0))
        halfway = resolve_timeline_window_phase(source, 1.5)
        self.assertEqual(halfway, ("in", 0.5))
        after = resolve_timeline_window_phase(source, 2.0)
        self.assertEqual(after, (None, 1.0))

    def test_exit_progresses_across_the_window_end(self) -> None:
        source = Source(
            SourceType.SHAPE, "Windowed", timeline_start=1.0,
            timeline_duration=4.0,
            animation_out="slide_right", animation_out_duration=1.0,
        )
        # Window spans [1.0, 5.0); exit ramps across the final second.
        just_started = resolve_timeline_window_phase(source, 4.0)
        self.assertEqual(just_started, ("out", 0.0))
        halfway = resolve_timeline_window_phase(source, 4.5)
        self.assertEqual(halfway, ("out", 0.5))


if __name__ == "__main__":
    unittest.main()
