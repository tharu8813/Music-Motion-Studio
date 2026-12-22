from __future__ import annotations

import unittest

from app.models.playlist import PlaylistTrack
from app.models.source import Source, SourceType
from app.renderer.export_timeline import ExportTimelinePlanner


class ExportTimelinePlannerTests(unittest.TestCase):
    def test_fractional_lyric_transitions_follow_global_frame_times(self):
        from app.renderer.cfr_sample_pruning import iter_cfr_emitting_samples

        first = PlaylistTrack("first.wav", "First", duration_seconds=1.013)
        second = PlaylistTrack("next.wav", "Next", duration_seconds=4,
                               lyrics_timing_offset_seconds=.017, lyrics=[
                                   {"start": 1.01, "end": 3, "text": "First\nTranslation"},
                                   {"start": 2.75, "end": 4, "text": "Overlap"},
                               ])
        source = Source(SourceType.LYRICS, "Lyrics", subtitle_animation="none",
                        subtitle_intro_enabled=False, subtitle_timing_offset=.025,
                        subtitle_advanced_categories=["motion"],
                        subtitle_advanced_settings={"subtitle_animation": "cascade",
                                                    "subtitle_animation_duration": .71})
        before = second.to_dict()
        for fps in (24, 30, 60, 120):
            samples = ExportTimelinePlanner.build([first, second], [source], fps)
            emitted = {s.cfr_target_frame_count - 1: s for s in iter_cfr_emitting_samples(samples, fps)}
            for frame in range(2 * fps, int(2.69 * fps)):
                with self.subTest(fps=fps, frame=frame):
                    sample = emitted[frame]
                    self.assertAlmostEqual(sample.timeline_seconds, frame / fps)
                    self.assertAlmostEqual(sample.elapsed_seconds, frame / fps - first.duration_seconds)
        self.assertEqual(second.to_dict(), before)

    def test_fractional_continuous_lyric_ranges_use_global_frame_grid(self):
        from app.renderer.cfr_sample_pruning import iter_cfr_emitting_samples

        first = PlaylistTrack("first.wav", "First", duration_seconds=1.013)
        cases = (
            ("karaoke", {"subtitle_animation": "none", "subtitle_karaoke_enabled": True,
                          "subtitle_karaoke_offset": .011},
             [{"start": 1.137, "end": 2.814, "text": "Timed", "format": "ttml",
               "words": [{"start": 1.137, "end": 2.814, "text": "Timed", "offset": 0}]}],
             2.3, 3.6),
            ("opening", {"subtitle_animation": "cascade", "subtitle_intro_enabled": True},
             [{"start": 2.537, "end": 4, "text": "Incoming"}], 1.3, 3.1),
            ("prefetch", {"subtitle_animation": "cascade", "subtitle_flow_direction": "left",
                          "subtitle_next_lines": 1},
             [{"start": .137, "end": 2.537, "text": "First"},
              {"start": 2.537, "end": 4, "text": "Next"},
              {"start": 4, "end": 5, "text": "Staged"}], 3.02, 3.43),
            ("interlude", {"subtitle_animation": "cascade", "subtitle_intro_midtrack": True,
                           "subtitle_intro_gap": 1, "subtitle_karaoke_enabled": True},
             [{"start": .137, "end": .814, "text": "Held", "format": "ttml"},
              {"start": 3.537, "end": 5, "text": "Incoming", "format": "ttml"}],
             2.1, 4.3),
        )
        for name, options, lyrics, lo, hi in cases:
            track = PlaylistTrack("lyrics.wav", name, duration_seconds=5,
                                  lyrics_timing_offset_seconds=.017, lyrics=lyrics)
            settings = dict(subtitle_animation_duration=.71, subtitle_intro_enabled=False,
                            subtitle_intro_midtrack=False, subtitle_timing_offset=.025)
            settings.update(options)
            source = Source(SourceType.LYRICS, "Lyrics", **settings)
            before = track.to_dict()
            for fps in (30, 60, 120):
                with self.subTest(case=name, fps=fps):
                    samples = ExportTimelinePlanner.build([first, track], [source], fps)
                    self.assertTrue(all(sample.duration_seconds > 0 for sample in samples))
                    self.assertAlmostEqual(sum(sample.duration_seconds for sample in samples), 6.013)
                    emitted = {s.cfr_target_frame_count - 1: s
                               for s in iter_cfr_emitting_samples(samples, fps)}
                    # Interior frames only: exact event boundaries retain the
                    # existing half-frame rounding policy.
                    for frame in range(int(lo * fps) + 1, int(hi * fps)):
                        sample = emitted[frame]
                        self.assertAlmostEqual(sample.timeline_seconds, frame / fps)
                        self.assertAlmostEqual(sample.elapsed_seconds, frame / fps - first.duration_seconds)
            self.assertEqual(track.to_dict(), before)

    def test_progress_motion_uses_every_selected_output_frame(self) -> None:
        track = PlaylistTrack(
            file_path="progress.mp3", title="Progress", duration_seconds=1.0,
        )
        progress = Source(SourceType.PROGRESS_BAR, "Progress")

        samples_30 = ExportTimelinePlanner.build([track], [progress], 30)
        samples_60 = ExportTimelinePlanner.build([track], [progress], 60)

        self.assertEqual(len(samples_30), 30)
        self.assertEqual(len(samples_60), 60)
        self.assertTrue(all(
            abs(sample.duration_seconds - 1 / 30) < 1e-12
            for sample in samples_30
        ))
        self.assertTrue(all(
            abs(sample.duration_seconds - 1 / 60) < 1e-12
            for sample in samples_60
        ))

    def test_slow_progress_bar_is_capped_at_one_pixel_per_frame(self) -> None:
        from app.preview.album_art import AMBIENT_FLOW_HZ

        # A narrow bar on a long track advances well under one pixel per output
        # frame, so a 30 FPS schedule would only add sub-pixel-identical frames.
        track = PlaylistTrack(
            file_path="long.mp3", title="Long", duration_seconds=120.0,
        )
        progress = Source(SourceType.PROGRESS_BAR, "Progress", width=200)

        samples = ExportTimelinePlanner.build([track], [progress], 30)

        # Floored at the ambient flow rate, not the 3600 a full 30 FPS schedule
        # would have produced.
        self.assertLess(len(samples), 30 * 120 // 2)
        self.assertAlmostEqual(len(samples), round(120.0 * AMBIENT_FLOW_HZ), delta=2)
        self.assertAlmostEqual(
            sum(sample.duration_seconds for sample in samples), 120.0, places=9,
        )

    def test_fast_wide_progress_bar_keeps_the_full_output_rate(self) -> None:
        track = PlaylistTrack(
            file_path="short.mp3", title="Short", duration_seconds=4.0,
        )
        progress = Source(SourceType.PROGRESS_BAR, "Progress", width=1600)

        samples = ExportTimelinePlanner.build([track], [progress], 30)

        self.assertEqual(len(samples), 4 * 30)

    def test_ambient_album_background_gets_a_full_flow_rate_schedule(self) -> None:
        from app.preview.album_art import AMBIENT_FLOW_HZ

        track = PlaylistTrack(
            file_path="ambient.mp3", title="Ambient", duration_seconds=2.0,
        )
        ambient_bg = Source(
            SourceType.BACKGROUND, "Cover",
            background_mode="album_art", background_ambient=True,
        )
        static_bg = Source(
            SourceType.BACKGROUND, "Solid", background_mode="album_art",
        )

        flowing = ExportTimelinePlanner.build([track], [ambient_bg], 30)
        frozen = ExportTimelinePlanner.build([track], [static_bg], 30)

        self.assertEqual(len(frozen), 1)
        self.assertEqual(len(flowing), round(2.0 * AMBIENT_FLOW_HZ))
        self.assertAlmostEqual(
            sum(sample.duration_seconds for sample in flowing), 2.0, places=12,
        )
        elapsed = [round(sample.elapsed_seconds, 4) for sample in flowing]
        self.assertEqual(len(set(elapsed)), len(elapsed))

    def test_ambient_flow_speed_and_bass_reaction_control_sampling(self) -> None:
        from app.preview.album_art import AMBIENT_FLOW_HZ

        track = PlaylistTrack(
            file_path="reactive.mp3", title="Reactive", duration_seconds=2.0,
        )
        background = Source(
            SourceType.BACKGROUND, "Cover", background_mode="album_art",
            background_ambient=True, background_ambient_motion=2.0,
        )
        fast_flow = ExportTimelinePlanner.build([track], [background], 30)
        self.assertEqual(len(fast_flow), round(2.0 * AMBIENT_FLOW_HZ * 2.0))

        background.background_ambient_motion = 0.0
        background.background_bass_reactive = True
        bass_reactive = ExportTimelinePlanner.build([track], [background], 30)
        self.assertEqual(len(bass_reactive), round(2.0 * 30))

    def test_album_background_transition_densifies_later_track_openings(self) -> None:
        first = PlaylistTrack(
            file_path="first.mp3", title="First", duration_seconds=3.0,
        )
        second = PlaylistTrack(
            file_path="second.mp3", title="Second", duration_seconds=3.0,
        )
        bg = Source(
            SourceType.BACKGROUND, "Cover", background_mode="album_art",
            background_track_transition=True,
            background_track_transition_seconds=0.8,
        )

        with_transition = ExportTimelinePlanner.build([first, second], [bg], 30)
        bg.background_track_transition = False
        without = ExportTimelinePlanner.build([first, second], [bg], 30)

        self.assertGreater(len(with_transition), len(without))
        fade_frames = [
            sample for sample in with_transition
            if sample.track_number == 2 and sample.elapsed_seconds < 0.8 + 1e-6
        ]
        self.assertGreaterEqual(len(fade_frames), round(0.8 * 30) - 1)
        # The first track has no previous artwork, so it is never densified.
        self.assertEqual(
            len([s for s in with_transition if s.track_number == 1]),
            len([s for s in without if s.track_number == 1]),
        )

    def test_ambient_album_background_flows_through_track_gaps(self) -> None:
        from app.preview.album_art import AMBIENT_FLOW_HZ

        first = PlaylistTrack(
            file_path="first.mp3", title="First", duration_seconds=1.0,
        )
        second = PlaylistTrack(
            file_path="second.mp3", title="Second", duration_seconds=1.0,
            start_time_seconds=2.0,
        )
        ambient_bg = Source(
            SourceType.BACKGROUND, "Cover",
            background_mode="album_art", background_ambient=True,
        )

        samples = ExportTimelinePlanner.build([first, second], [ambient_bg], 30)
        gap_samples = [
            sample for sample in samples
            if 1.0 <= sample.timeline_seconds < 2.0
        ]

        self.assertEqual(len(gap_samples), round(1.0 * AMBIENT_FLOW_HZ))
        self.assertTrue(all(sample.track is first for sample in gap_samples))
        self.assertAlmostEqual(
            sum(sample.duration_seconds for sample in samples), 3.0, places=12,
        )

    def test_preview_edge_phase_uses_export_duration_bounds(self) -> None:
        from types import SimpleNamespace
        from app.dialogs.export_preview_dialog import ExportPreviewDialog

        track = PlaylistTrack("short.wav", "Short", duration_seconds=4.0)
        source = Source(SourceType.TEXT, "Animated", animation_in="fade",
                        animation_out="fade", animation_in_duration=10.0,
                        animation_out_duration=10.0)
        intro, outro = ExportTimelinePlanner._animation_durations(track, [source])
        self.assertEqual((intro, outro), (2.0, 1.0))
        preview = SimpleNamespace(_cached_animation_in_duration=10.0,
                                  _cached_animation_out_duration=10.0)
        self.assertEqual(ExportPreviewDialog._animation_state(preview, track, 1.0),
                         ("in", 0.5, intro))
        self.assertEqual(ExportPreviewDialog._animation_state(preview, track, 3.5),
                         ("out", 0.5, outro))

    def test_element_animations_scale_with_selected_output_frame_rate(self) -> None:
        track = PlaylistTrack(
            file_path="animation.mp3", title="Animation", duration_seconds=4.0,
        )
        animated = Source(
            SourceType.SHAPE,
            "Animated",
            animation_in="fade",
            animation_out="slide_up",
            animation_in_duration=1.0,
            animation_out_duration=1.0,
        )

        samples_30 = ExportTimelinePlanner.build([track], [animated], 30)
        samples_60 = ExportTimelinePlanner.build([track], [animated], 60)
        intro_30 = [sample for sample in samples_30 if sample.animation_phase == "in"]
        intro_60 = [sample for sample in samples_60 if sample.animation_phase == "in"]
        outro_30 = [sample for sample in samples_30 if sample.animation_phase == "out"]
        outro_60 = [sample for sample in samples_60 if sample.animation_phase == "out"]

        self.assertEqual(len(intro_30), 30)
        self.assertEqual(len(intro_60), 60)
        self.assertEqual(len(outro_30), 30)
        self.assertEqual(len(outro_60), 60)
        self.assertEqual(intro_30[0].animation_progress, 0.0)
        self.assertEqual(intro_60[0].animation_progress, 0.0)
        self.assertEqual(intro_30[-1].animation_progress, 1.0)
        self.assertEqual(intro_60[-1].animation_progress, 1.0)
        self.assertEqual(intro_30[-1].elapsed_seconds, 1.0)
        self.assertEqual(intro_60[-1].elapsed_seconds, 1.0)
        self.assertEqual(outro_30[-1].animation_progress, 1.0)
        self.assertEqual(outro_60[-1].animation_progress, 1.0)
        self.assertEqual(outro_30[-1].elapsed_seconds, track.duration_seconds)
        self.assertEqual(outro_60[-1].elapsed_seconds, track.duration_seconds)

    def test_lyrics_and_now_playing_transitions_follow_output_frame_rate(self) -> None:
        track = PlaylistTrack(
            file_path="transitions.mp3",
            title="Transitions",
            duration_seconds=2.0,
            # Runs to the track end, so no post-cue release fade is scheduled.
            lyrics=[{"start": 0.25, "end": 2.0, "text": "Line"}],
        )
        sources = [
            Source(
                SourceType.LYRICS,
                "Lyrics",
                subtitle_animation="glow",
                subtitle_animation_duration=0.5,
                subtitle_intro_enabled=False,  # Count cue transitions independently of the intro row.
            ),
            Source(
                SourceType.NOW_PLAYING,
                "Now playing",
                now_playing_duration=1.75,
                now_playing_exit_animation="fade",
                now_playing_exit_duration=0.5,
            ),
        ]

        samples_30 = ExportTimelinePlanner.build([track], sources, 30)
        samples_60 = ExportTimelinePlanner.build([track], sources, 60)
        transition_frames_30 = sum(
            abs(sample.duration_seconds - 1 / 30) < 1e-12
            for sample in samples_30
        )
        transition_frames_60 = sum(
            abs(sample.duration_seconds - 1 / 60) < 1e-12
            for sample in samples_60
        )

        self.assertEqual(transition_frames_30, 30)
        self.assertEqual(transition_frames_60, 60)

    def test_horizontal_staged_lyrics_are_sampled_before_the_next_cue(self) -> None:
        from app.preview.frame_state import (
            lyrics_display_groups, resolve_lyrics_cue_state, resolve_lyrics_prefetch_progress,
        )

        first = PlaylistTrack("first.wav", "First", duration_seconds=2.0)
        track = PlaylistTrack("lyrics.wav", "Lyrics", duration_seconds=6.0,
                              lyrics_timing_offset_seconds=.25, lyrics=[
                                  {"start": 1, "end": 3, "text": "First"},
                                  {"start": 3, "end": 5, "text": "Next"},
                                  {"start": 5, "end": 6, "text": "Last"},
                              ])
        for direction, upcoming, animation in (
            ("left", 1, "cascade"), ("right", -1, "glow"),
            ("up", 1, "cascade"), ("left", 0, "cascade"), ("left", 1, "none"),
        ):
            source = Source(
                SourceType.LYRICS, "Lyrics", subtitle_animation=animation,
                subtitle_animation_duration=.5, subtitle_timing_offset=.25,
                subtitle_flow_direction=direction, subtitle_next_lines=upcoming,
                subtitle_intro_enabled=False, subtitle_intro_midtrack=False,
                subtitle_karaoke_enabled=False,
            )
            for fps in (30, 60):
                with self.subTest(direction=direction, upcoming=upcoming, animation=animation, fps=fps):
                    samples = ExportTimelinePlanner.build([first, track], [source], fps)
                    self.assertAlmostEqual(sum(s.duration_seconds for s in samples), 8)
                    self.assertAlmostEqual(sum(s.duration_seconds for s in samples if s.track is first), 2)
                    prefetch = [s for s in samples if s.track is track and 2 <= s.elapsed_seconds < 2.5]
                    enabled = direction in {"left", "right"} and upcoming != 0 and animation != "none"
                    if enabled:
                        self.assertGreaterEqual(len(prefetch), fps // 2)
                        self.assertTrue(all(s.duration_seconds <= 1/fps + 1e-9 for s in prefetch))
                        progress = []
                        for sample in prefetch:
                            state = resolve_lyrics_cue_state(
                                track, sample.elapsed_seconds, .25, .25, animation, .5)
                            groups, anchor = lyrics_display_groups(track, state)
                            self.assertEqual(anchor, 0)
                            progress.append(resolve_lyrics_prefetch_progress(
                                track, source, groups, anchor, sample.elapsed_seconds))
                            self.assertAlmostEqual(sample.timeline_seconds, 2 + sample.elapsed_seconds)
                        self.assertTrue(all(a < b for a, b in zip(progress, progress[1:])))
                        self.assertGreater(progress[-1], .9)
                    else:
                        self.assertEqual(prefetch, [])
                    # The last lyric has no further staged cue: do not add
                    # another full prefetch window just before its start.
                    self.assertFalse(any(s.track is track and 4 <= s.elapsed_seconds < 4.5
                                         for s in samples))

    def test_loop_motion_is_sampled_at_the_output_frame_rate(self) -> None:
        track = PlaylistTrack(file_path="loop.mp3", title="Loop", duration_seconds=2.0)
        still = [Source(SourceType.SHAPE, "Still")]
        moving = [Source(SourceType.SHAPE, "Moving", loop_motion="float")]

        def frame_samples(sources: list[Source]) -> int:
            return sum(
                abs(sample.duration_seconds - 1 / 30) < 1e-9
                for sample in ExportTimelinePlanner.build([track], sources, 30)
            )

        self.assertEqual(frame_samples(still), 0)
        self.assertGreaterEqual(frame_samples(moving), 59)

    def test_leading_gap_animation_and_clock_keep_existing_sample_contract(self) -> None:
        track = PlaylistTrack(
            file_path="timing.mp3",
            title="Timing",
            duration_seconds=2.0,
            start_time_seconds=0.5,
        )
        sources = [
            Source(
                SourceType.TEXT,
                "Animated",
                animation_in="fade",
                animation_out="fade",
                animation_in_duration=0.2,
                animation_out_duration=0.2,
            ),
            Source(SourceType.TIME, "Clock", text="%current_time%"),
        ]

        samples = ExportTimelinePlanner.build([track], sources, 15)

        self.assertEqual(len(samples), 11)
        self.assertEqual(
            [sample.animation_phase for sample in samples],
            ["in", "in", "in", "in", None, None, None, None, "out", "out", "out"],
        )
        self.assertAlmostEqual(sum(sample.duration_seconds for sample in samples), 2.5)
        self.assertAlmostEqual(samples[0].duration_seconds, 0.5)
        self.assertAlmostEqual(samples[0].timeline_seconds, 0.0005)
        self.assertEqual(samples[0].animation_progress, 0.0)
        self.assertEqual(samples[1].elapsed_seconds, 0.0)
        self.assertAlmostEqual(samples[-3].elapsed_seconds, 1.8)
        self.assertEqual(samples[3].animation_progress, 1.0)
        self.assertEqual(samples[-1].animation_progress, 1.0)
        stable_elapsed = [
            sample.elapsed_seconds for sample in samples
            if sample.animation_phase is None
        ]
        self.assertEqual(stable_elapsed, [0.2005, 0.5005, 1.0005, 1.5005])

    def test_dynamic_source_boundaries_partition_stable_timeline_without_drift(self) -> None:
        track = PlaylistTrack(
            file_path="boundaries.mp3",
            title="Boundaries",
            duration_seconds=4.0,
            lyrics=[{"start": 0.5, "end": 0.9, "text": "Line"}],
        )
        sources = [
            Source(SourceType.PROGRESS_BAR, "Progress"),
            Source(
                SourceType.LYRICS,
                "Lyrics",
                subtitle_animation="none",
            ),
            Source(
                SourceType.NOW_PLAYING,
                "Now",
                now_playing_duration=3.0,
                now_playing_exit_duration=0.4,
            ),
        ]

        samples = ExportTimelinePlanner.build([track], sources, 10)

        boundaries = [0.0]
        for sample in samples:
            boundaries.append(boundaries[-1] + sample.duration_seconds)
        self.assertAlmostEqual(boundaries[-1], 4.0)
        for expected in (0.5, 0.9, 1.0, 2.0, 2.6, 2.7, 2.8, 2.9, 3.0):
            self.assertTrue(
                any(abs(boundary - expected) < 1e-9 for boundary in boundaries),
                msg=f"missing export boundary {expected}",
            )

    def test_gap_boundaries_keep_previous_track_state_until_next_track(self) -> None:
        first = PlaylistTrack(
            file_path="first.mp3", title="First", duration_seconds=1.0,
        )
        second = PlaylistTrack(
            file_path="second.mp3", title="Second", duration_seconds=1.0,
            start_time_seconds=2.0,
        )
        timed_source = Source(
            SourceType.TEXT,
            "Timed",
            timeline_start=1.4,
            timeline_duration=0.2,
        )

        samples = ExportTimelinePlanner.build([first, second], [timed_source], 30)
        gap_samples = [
            sample for sample in samples
            if 1.0 <= sample.timeline_seconds < 2.0
        ]

        self.assertEqual(len(gap_samples), 3)
        self.assertTrue(all(sample.track is first for sample in gap_samples))
        self.assertTrue(all(sample.track_number == 1 for sample in gap_samples))
        self.assertTrue(all(sample.elapsed_seconds == 1.0 for sample in gap_samples))
        for actual, expected in zip(
            [sample.duration_seconds for sample in gap_samples],
            [0.4, 0.2, 0.4],
            strict=True,
        ):
            self.assertAlmostEqual(actual, expected)
        self.assertAlmostEqual(sum(sample.duration_seconds for sample in samples), 3.0)

    def test_sub_millisecond_boundaries_do_not_inflate_timeline_duration(self) -> None:
        track = PlaylistTrack(
            file_path="dense.mp3", title="Dense", duration_seconds=1.0,
        )
        sources = [
            Source(
                SourceType.TEXT, "First", timeline_start=0.5,
                timeline_duration=0.0001,
            ),
            Source(
                SourceType.TEXT, "Second", timeline_start=0.5002,
                timeline_duration=0.0001,
            ),
        ]

        samples = ExportTimelinePlanner.build([track], sources, 30)

        self.assertTrue(all(sample.duration_seconds > 0.0 for sample in samples))
        self.assertAlmostEqual(
            sum(sample.duration_seconds for sample in samples), 1.0,
            places=12,
        )

    def test_sub_millisecond_track_gap_is_preserved(self) -> None:
        first = PlaylistTrack(
            file_path="first.mp3", title="First", duration_seconds=1.0,
        )
        second = PlaylistTrack(
            file_path="second.mp3", title="Second", duration_seconds=1.0,
            start_time_seconds=1.0005,
        )

        samples = ExportTimelinePlanner.build([first, second], [], 30)

        self.assertAlmostEqual(
            sum(sample.duration_seconds for sample in samples), 2.0005,
            places=12,
        )
        self.assertTrue(any(
            abs(sample.duration_seconds - 0.0005) < 1e-12
            for sample in samples
        ))


    def test_compiled_global_rounding_does_not_emit_zero_duration_samples(self):
        from dataclasses import replace
        from math import nextafter
        from unittest.mock import patch
        from app.renderer.cfr_sample_pruning import iter_cfr_emitting_samples
        from app.timeline.compiler import compile_playlist

        first = PlaylistTrack("first.wav", "First", duration_seconds=5.53)
        second = PlaylistTrack("second.wav", "Second", duration_seconds=1.53)
        tracks = [first, second]
        plan = compile_playlist([
            replace(first, duration_seconds=5.5),
            replace(second, duration_seconds=1.5),
        ])
        left, right = nextafter(.05, 0.0), .05
        self.assertLess(left, right)
        self.assertEqual(5.5 + left, 5.5 + right)
        # Include a genuinely representable short interval as well: the
        # repair must not drop positive spans just because they are tiny.
        after = .0501

        def sample_points(track, *_args, **_kwargs):
            if track.id == first.id:
                return iter((0.0, track.duration_seconds))
            return iter((0.0, left, right, after, track.duration_seconds))

        with patch.object(ExportTimelinePlanner, "_stable_sample_points",
                          side_effect=sample_points):
            samples = ExportTimelinePlanner.build(tracks, [], 60, plan)
        self.assertEqual(len(samples), 4)
        self.assertTrue(all(sample.duration_seconds > 0 for sample in samples))
        self.assertAlmostEqual(sum(sample.duration_seconds for sample in samples), 7.0, places=12)
        incoming = [sample for sample in samples if sample.track.id == second.id]
        self.assertEqual(len(incoming), 3)
        self.assertAlmostEqual(incoming[1].duration_seconds, .0001, places=12)
        owners = []
        for sample in iter_cfr_emitting_samples(samples, 60):
            owners.extend([sample.track.id] * (sample.cfr_target_frame_count-len(owners)))
        self.assertEqual(owners, [first.id]*330 + [second.id]*90)
        self.assertEqual([track.duration_seconds for track in tracks], [5.53, 1.53])

    def _changing_text_samples(self, text, *, crossfade=False, duration=70.5, **options):
        from app.timeline.crossfade import compile_crossfade

        tracks = [PlaylistTrack(f"{i}.wav", str(i), duration_seconds=duration) for i in range(2)]
        plan = None
        if crossfade:
            plan = compile_crossfade(tracks, 2.0)
        source = Source(SourceType.TEXT, "Text", text=text, **options)
        samples = ExportTimelinePlanner.build(tracks, [source], 30, plan)
        total = sum(sample.duration_seconds for sample in samples)
        self.assertAlmostEqual(total, plan.duration_seconds if plan else 2 * duration, places=6)
        return samples, total

    def _assert_sampled_at(self, samples, point):
        nearest = min(abs(sample.timeline_seconds - point) for sample in samples)
        self.assertLess(nearest, 1 / 30, f"nothing drawn at {point}")

    def test_clock_tokens_are_redrawn_when_their_text_changes(self):
        for crossfade in (False, True):
            for text in (
                "%remaining_time%", "%track_current_time:5%", "%current_time:5%",
                "%video_current_time:5%",
            ):
                with self.subTest(text=text, crossfade=crossfade):
                    samples, _total = self._changing_text_samples(text, crossfade=crossfade)
                    self.assertLessEqual(max(s.duration_seconds for s in samples), 1.0 + 1e-6)

    def test_remaining_time_ticks_follow_a_fractional_duration(self):
        samples, _total = self._changing_text_samples("%remaining_time%", duration=5.4)
        for point in (0.4, 1.4, 2.4, 3.4, 4.4, 5.8, 6.8):
            self._assert_sampled_at(samples, point)

    def test_remaining_minutes_change_on_the_whole_video_clock(self):
        for crossfade in (False, True):
            with self.subTest(crossfade=crossfade):
                samples, total = self._changing_text_samples(
                    "%remaining_minutes_padded%", crossfade=crossfade)
                self._assert_sampled_at(samples, total - 60)
                self._assert_sampled_at(samples, total - 120)

    def test_cycling_text_is_drawn_for_every_slide_and_transition(self):
        for crossfade in (False, True):
            for transition in ("none", "fade"):
                with self.subTest(crossfade=crossfade, transition=transition):
                    samples, _total = self._changing_text_samples(
                        "A\nB\nC", crossfade=crossfade, text_cycle_enabled=True,
                        text_cycle_interval=4.0, text_cycle_transition=transition,
                        text_cycle_transition_duration=0.5)
                    for point in (4.0, 8.0, 64.0):
                        self._assert_sampled_at(samples, point)
                        if transition != "none":
                            self._assert_sampled_at(samples, point + 0.25)

    def test_formatted_track_tokens_are_not_capture_invariant(self):
        from app.preview.canvas_snapshot import CanvasSnapshot

        for text, constant in (
            ("Hello", True), ("100% cotton", True), ("%unknown%", True),
            ("%title%", False), ("%title:10...%", False),
            ("%next_title(1)%", False), ("%next2_title%", False),
        ):
            with self.subTest(text=text):
                source = Source(SourceType.TEXT, "Text", text=text)
                self.assertEqual(
                    CanvasSnapshot.source_is_capture_invariant(source, 60.0), constant)


if __name__ == "__main__":
    unittest.main()
