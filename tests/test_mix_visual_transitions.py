"""Crossfade/AutoMix Canvas handover: mid-overlap owner change and mix animations."""
from __future__ import annotations

import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QColor, QImage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from app.preview.overlay_frame_cache import OverlayFrameCache
from app.dialogs.export_preview_dialog import ExportPreviewDialog  # noqa: E402
from app.inspector.source_inspector import SourceInspector  # noqa: E402
from app.models.source import Source, SourceType  # noqa: E402
from app.preview.frame_state import MixJunction, resolve_edge_animation, resolve_source_edge_animation  # noqa: E402
from app.renderer.export_timeline import ExportTimelinePlanner  # noqa: E402
from app.renderer.python_visualizer import PythonVisualizerRenderer  # noqa: E402
from app.services.source_store import SourceStore  # noqa: E402
from app.timeline.models import TransitionType  # noqa: E402
from app.timeline.render_plan import (  # noqa: E402
    AudioRenderClip, AudioRenderPlan, AudioRenderTransition, CompiledRenderPlan,
    build_presentation_and_metadata, visual_segments,
)
from app.utils.i18n import Translator  # noqa: E402
from tests.test_automix_planner import _track  # noqa: E402


def _crossfaded_plan() -> CompiledRenderPlan:
    """a: 0-60, b: 52-112, an 8 s crossfade from 52: the Canvas hands over at 56."""
    clips = (AudioRenderClip("a", "a", 0, 0, 60), AudioRenderClip("b", "b", 52, 0, 60))
    presentation, metadata, duration = build_presentation_and_metadata(clips)
    transitions = (AudioRenderTransition("a", "b", 52.0, 8.0, TransitionType.CROSSFADE),)
    return CompiledRenderPlan(AudioRenderPlan(clips, transitions), presentation, metadata, duration)


def _fading_text() -> Source:
    source = Source(SourceType.TEXT, "Title")
    source.animation_in = "fade"
    source.animation_out = "fade"
    source.animation_in_duration = 1.0
    source.animation_out_duration = 1.0
    return source


class MixVisualTransitionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.application = QApplication.instance() or QApplication([])

    def test_canvas_hands_over_in_the_middle_of_the_overlap(self) -> None:
        plan = _crossfaded_plan()
        first, second = visual_segments(plan)
        self.assertAlmostEqual(first.end, 56.0)
        self.assertAlmostEqual(second.start, 56.0)
        self.assertTrue(first.mixed_out and second.mixed_in)
        self.assertFalse(first.mixed_in or second.mixed_out)
        self.assertAlmostEqual(first.mix_out_seconds, 4.0)
        self.assertAlmostEqual(second.mix_in_seconds, 4.0)
        # Chapters keep the audible start.
        self.assertAlmostEqual(plan.metadata.chapters[1].start, 52.0)

    def test_track_animation_runs_from_the_handover_clock(self) -> None:
        source = _fading_text()
        source.animation_in = "slide_up"
        kwargs = dict(elapsed_seconds=4.0, track_duration=60.0, phase_duration=0.45)
        self.assertEqual(
            resolve_edge_animation(source, "in", junction=MixJunction(0.25, None), **kwargs),
            ("in", "slide_up", 0.25),
        )
        self.assertEqual(
            resolve_edge_animation(source, None, junction=MixJunction(None, 0.25), **kwargs),
            ("out", "fade", 0.75),
        )
        # After the entrance, the plain track-start phase never replays there.
        self.assertIsNone(resolve_edge_animation(source, "in", junction=MixJunction(2.0, None), **kwargs))

    def test_shared_source_edge_preserves_window_precedence_and_native_pose(self):
        from app.animation.curves import AnimationPose
        from app.animation.custom_motion import source_motion
        from app.renderer.native_project_video import video_edge_pose

        source = Source(SourceType.VIDEO, "Video", animation_in="fade",
                        animation_out="flip", animation_in_duration=1,
                        animation_out_duration=1)
        kwargs = dict(elapsed_seconds=4.25, track_duration=60, phase_duration=1,
                      junction=MixJunction(.25, None))
        state = dict(animation_phase="in", track_elapsed_seconds=4.25,
                     track=SimpleNamespace(duration_seconds=60),
                     animation_progress=1, animation_phase_duration=1,
                     junction=kwargs["junction"])
        for seconds, window, expected in (
            (56.25, (0, 0), ("in", "fade", .25)),
            (55, (55, 4), ("in", "fade", 0.0)),
            (55.5, (55, 4), ("in", "fade", .5)),
            (56.25, (55, 4), None),
            (58.5, (55, 4), ("out", "flip", .5)),
            (59, (55, 4), None),
            (58.5, (55, 0), None),
        ):
            with self.subTest(seconds=seconds, window=window):
                source.timeline_start, source.timeline_duration = window
                self.assertEqual(resolve_source_edge_animation(source, seconds, "in", **kwargs), expected)
                pose = (source_motion(source, expected[2], expected[0] == "in")
                        if expected else AnimationPose())
                self.assertEqual(video_edge_pose(source, seconds, state), pose)
        source.timeline_start = source.timeline_duration = 0
        source.animation_fit_mix = True
        kwargs["junction"] = MixJunction(2, None, mix_in_seconds=4)
        self.assertEqual(resolve_source_edge_animation(source, 58, "in", **kwargs),
                         ("in", "fade", .5))
        source.animation_in = source.animation_out = "none"
        self.assertIsNone(resolve_source_edge_animation(source, 58, "in", **kwargs))

    def test_fit_to_mix_stretches_over_each_half_of_the_overlap(self) -> None:
        source = _fading_text()
        junction = MixJunction(2.0, 1.0, mix_in_seconds=4.0, mix_out_seconds=8.0)
        kwargs = dict(elapsed_seconds=0.0, track_duration=60.0)
        self.assertIsNone(resolve_edge_animation(source, None, junction=junction, **kwargs))
        source.animation_fit_mix = True
        self.assertEqual(resolve_edge_animation(source, None, junction=junction, **kwargs),
                         ("in", "fade", 0.5))
        exit_only = MixJunction(None, 2.0, mix_out_seconds=8.0)
        self.assertEqual(resolve_edge_animation(source, None, junction=exit_only, **kwargs),
                         ("out", "fade", 0.75))

    def test_visualizer_layers_follow_the_handover_and_fit(self) -> None:
        overlay = SimpleNamespace(animation_in="fade", animation_out="fade",
                                  animation_in_duration=1.0, animation_out_duration=1.0,
                                  animation_fit_mix=True)
        windows = [(0.0, 56.0, 0.0, 4.0), (56.0, 56.0, 4.0, 0.0)]
        self.assertEqual(PythonVisualizerRenderer._animation_state(54.0, windows, overlay),
                         ("fade", 0.5, False))
        self.assertEqual(PythonVisualizerRenderer._animation_state(57.0, windows, overlay),
                         ("fade", 0.25, True))
        self.assertEqual(PythonVisualizerRenderer._track_index_at(55.9, windows), 0)
        self.assertEqual(PythonVisualizerRenderer._track_index_at(56.1, windows), 1)

    def test_preview_animates_reactive_layers_at_the_handover(self) -> None:
        overlay = SimpleNamespace(animation_in="fade", animation_out="fade",
                                  animation_in_duration=1.0, animation_out_duration=1.0)
        image = QImage(8, 8, QImage.Format.Format_RGBA8888)
        image.fill(QColor(255, 255, 255, 255))
        preview = SimpleNamespace(_compiled_plan=_crossfaded_plan())

        def alpha(seconds: float) -> int:
            (result,) = ExportPreviewDialog._animated_overlay_images(preview, [overlay], (image,), seconds)
            return result.pixelColor(4, 4).alpha()

        self.assertEqual(alpha(30.0), 255)          # mid-track: untouched
        self.assertLess(alpha(55.8), 128)           # outgoing exit, just before the handover
        self.assertLess(alpha(56.2), 128)           # incoming entrance, just after it
        self.assertEqual(alpha(58.0), 255)

    def test_legacy_mix_style_keys_still_load(self) -> None:
        data = _fading_text().to_dict()
        data.update(mix_animation_in="zoom", mix_animation_out="same", mix_animation_duration=0.8)
        self.assertFalse(Source.from_dict(data).animation_fit_mix)

    def test_preview_keeps_visualizer_frames_of_the_drawn_track(self) -> None:
        plan = _crossfaded_plan()
        tracks = [_track("a", 60), _track("b", 60)]
        fps = 30
        preview = SimpleNamespace(
            tracks=tracks, _compiled_plan=plan, preview_fps=fps, _overlay_prefetch_count=6,
            timeline=SimpleNamespace(value=lambda: round(54.0 * 1000)),
            _overlay_cache=OverlayFrameCache(),
        )
        preview._overlay_cache.store("a", (0,), [(54 * fps, ())])
        preview._overlay_cache.store("b", (0,), [(2 * fps, ())])
        preview._visual_track_at = lambda seconds: ExportPreviewDialog._visual_track_at(preview, seconds)
        with patch("app.dialogs.export_preview_dialog.TIMELINE_SCALE", 1000):
            ExportPreviewDialog._trim_overlay_frame_cache(preview, "a")
        self.assertIsNone(preview._overlay_cache.first_missing("a", (0,), 54 * fps, 1))
        self.assertEqual(preview._overlay_cache.first_missing("b", (0,), 2 * fps, 1), 2 * fps)

    def test_export_and_preview_share_the_handover(self) -> None:
        plan = _crossfaded_plan()
        tracks = [_track("a", 60), _track("b", 60)]
        samples = ExportTimelinePlanner.build(tracks, [_fading_text()], 30, plan)
        self.assertAlmostEqual(sum(sample.duration_seconds for sample in samples), plan.duration_seconds)
        position = 0.0
        for sample in samples:
            self.assertEqual(sample.track.id, "a" if position < 56.0 - 1e-6 else "b")
            position += sample.duration_seconds
        entrance = [s for s in samples if s.track.id == "b" and s.junction
                    and s.junction.visual_elapsed is not None and s.junction.visual_elapsed < 1.0]
        self.assertGreaterEqual(len(entrance), 25)  # dense, about 30 fps over 1 s
        self.assertAlmostEqual(entrance[0].elapsed_seconds, 4.0, places=3)
        exit_frames = [s for s in samples if s.track.id == "a" and s.junction
                       and s.junction.visual_remaining is not None and s.junction.visual_remaining < 1.0]
        self.assertAlmostEqual(min(s.junction.visual_remaining for s in exit_frames), 0.0)

        preview = SimpleNamespace(tracks=tracks, _compiled_plan=plan)
        selected, junction = ExportPreviewDialog._visual_track_at(preview, 55.5)
        self.assertEqual(selected[1].id, "a")
        self.assertAlmostEqual(junction.visual_remaining, 0.5)
        selected, junction = ExportPreviewDialog._visual_track_at(preview, 56.5)
        self.assertEqual(selected[1].id, "b")
        self.assertAlmostEqual(selected[2], 4.5)
        self.assertAlmostEqual(junction.visual_elapsed, 0.5)
        # Audio transport still switches when b starts playing.
        self.assertEqual(ExportPreviewDialog._track_at(preview, 53.0)[1].id, "b")

    def test_ramped_final_ttml_preview_pixels_match_scheduled_export_after_seeks(self):
        from copy import deepcopy
        from app.canvas.live_canvas import CanvasScene
        from app.canvas.source_item import SourceItem
        from app.preview.export_canvas_capture import ExportCanvasCapturer
        from app.renderer.cfr_sample_pruning import iter_cfr_emitting_samples
        from app.renderer.ffmpeg_renderer import RenderFrame
        from app.timeline.render_plan import TempoRamp
        from app.animation.keyframes import Keyframe, KeyframeAnimation

        tracks = [_track("a", 5.855), _track("b", 1.5)]
        tracks[0].lyrics = [
            {"start": start, "end": end, "text": title, "format": "ttml",
             "words": [{"start": start, "end": end, "text": title, "offset": 0}]}
            for start, end, title in ((.2, 1.4, "처음"), (1.4, 2, "다시"), (5.2, 5.3, "마지막"))
        ]
        tracks[1].lyrics = [
            {"start": 0, "end": .9, "text": "Incoming", "format": "ttml",
             "words": [{"start": 0, "end": .9, "text": "Incoming", "offset": 0}]}
        ]
        clips = (AudioRenderClip("a", "a", 0, 0, 5.855,
                                 tempo_ramp=TempoRamp(2, 4.415, 1.2, steps=2)),
                 AudioRenderClip("b", "b", 5.2, 0, 1.5))
        presentation, metadata, duration = build_presentation_and_metadata(clips)
        plan = CompiledRenderPlan(AudioRenderPlan(clips, (
            AudioRenderTransition("a", "b", 5.2, .2, TransitionType.EQUAL_POWER),
        )), presentation, metadata, duration)
        # Use different, asymmetric artwork files so disc rotation and
        # ambient background rendering exercise real image pixels.
        from pathlib import Path
        from tempfile import TemporaryDirectory
        artwork = TemporaryDirectory()
        self.addCleanup(artwork.cleanup)
        for index, track in enumerate(tracks):
            cover = QImage(48, 48, QImage.Format.Format_RGB32)
            cover.fill(QColor("#E05A47" if index == 0 else "#5187C2"))
            for y in range(8, 34):
                for x in range(3, 17):
                    cover.setPixelColor(x, y, QColor("#F8E397"))
            path = Path(artwork.name) / f"cover-{index}.png"
            self.assertTrue(cover.save(str(path)))
            track.cover_path = str(path)
        before_tracks = [deepcopy(track.to_dict()) for track in tracks]
        handoff = visual_segments(plan)[1].start
        self.assertAlmostEqual(handoff, 5.3, places=9)

        def independent_source_time(t):
            if t <= 2:
                return t
            if t <= 3.15:
                return 2 + (t-2)*1.05
            if t <= 4.2:
                return 3.2075 + (t-3.15)*1.15
            return 4.415 + (t-4.2)*1.2

        for direction, mixed in (("up", False), ("left", False), ("up", True), ("left", True),
                                 ("up", "motion"), ("left", "motion"),
                                 ("up", "global_keys"), ("left", "track_keys"),
                                 ("up", "reaction"), ("left", "reaction")):
            with self.subTest(direction=direction, mixed=mixed):
                source = Source(SourceType.LYRICS, "TTML", x=8, y=4, width=176, height=100,
                    font_size=18, subtitle_animation="cascade", subtitle_animation_duration=.6,
                    subtitle_flow_direction=direction, subtitle_context_lines=1,
                    subtitle_next_lines=1, subtitle_intro_enabled=False, subtitle_intro_midtrack=False,
                    subtitle_karaoke_enabled=True)
                companions = [
                    Source(SourceType.BACKGROUND, "Static background", width=192, height=108,
                           fill_color="#17243B", background_mode="color", z_index=-3),
                    Source(SourceType.ALBUM_COVER, "Static cover", x=4, y=4, width=32, height=32,
                           album_frame_style="rounded", z_index=-2),
                    Source(SourceType.SHAPE, "Static accent", x=4, y=96, width=184, height=6,
                           fill_color="#44AA88", z_index=-1),
                ] if mixed else []
                if mixed == "motion":
                    companions[0].background_mode = "album_art"
                    companions[0].background_ambient = True
                    companions[0].background_ambient_motion = 1.2
                    companions[1].album_frame_style = "cd"
                    companions[1].album_disc_rpm = 45
                if mixed in {"global_keys", "track_keys"}:
                    companions[1].loop_motion = "float"
                    # Keep the animated accent visible throughout the test.
                    companions[2].width = 80
                    companions[2].height = 8
                    if mixed == "global_keys":
                        companions[2].keyframes = KeyframeAnimation(global_curves={
                            "x": [Keyframe(0, 4, "linear"), Keyframe(duration, 100)],
                            "opacity": [Keyframe(0, .3, "linear"), Keyframe(duration, 1)],
                        })
                    else:
                        companions[2].keyframes = KeyframeAnimation(mode="per_track", per_track_curves={
                            "a": {"x": [Keyframe(0, 4, "linear"), Keyframe(5.855, 100)]},
                            "b": {"x": [Keyframe(0, 100, "linear"), Keyframe(1.5, 4)]},
                        })
                    self.assertTrue(companions[2].keyframes.animated)
                if mixed == "reaction":
                    companions[0].background_bass_reactive = True
                    companions[0].background_bass_strength = .2
                    companions.append(Source(SourceType.TEXT, "Reactive text",
                        text="Pulse", x=5, y=82, width=85, height=24, font_size=16,
                        z_index=2, music_reactive_enabled=True, music_reactive_strength=.3,
                        music_reactive_offset=.023))
                    source.music_reactive_enabled = True
                    source.music_reactive_strength = .35
                    source.music_reactive_offset = -.017
                    self.assertTrue(all(item.uses_bass_reaction for item in
                        (companions[0], companions[-1], source)))
                band_sources = [*companions, source]
                saved = {item.id: deepcopy(item.to_dict()) for item in band_sources}
                self.assertTrue(ExportTimelinePlanner._can_retime_lyric_band(band_sources))
                def make_scene():
                    scene = CanvasScene()
                    scene.set_artboard_size(192, 108)
                    scene.artboard_color = scene.artboard_border_color = QColor("#000000")
                    for data in saved.values():
                        scene.addItem(SourceItem(Source.from_dict(deepcopy(data))))
                    return scene

                preview_scene, export_scene = make_scene(), make_scene()
                preview = SimpleNamespace(
                    tracks=tracks, scene=preview_scene, _compiled_plan=plan,
                    _active_render_scale=1.0, _cached_source_items=tuple(preview_scene.items()),
                    _music_reaction_levels=lambda *_: None, _track_tempo=lambda *_: None,
                    _playlist_duration=lambda: duration,
                )
                preview._animation_state = lambda track, elapsed: ExportPreviewDialog._animation_state(preview, track, elapsed)
                preview._keyframes_active_at = lambda t: ExportPreviewDialog._keyframes_active_at(preview, t)
                bass_envelopes = {}
                if mixed == "reaction":
                    # Fixed analysis rate, deliberately independent of output
                    # FPS. Give each song/profile distinguishable envelopes.
                    analysis_fps = 50
                    preview.preview_fps = analysis_fps
                    preview._bass_reactive = True
                    preview._ensure_track_analysis = lambda *_: None
                    preview._cached_music_reaction_items = tuple(
                        item for item in preview_scene.items()
                        if isinstance(item, SourceItem) and item.source.uses_bass_reaction)
                    preview._track_levels = {}
                    for index, track in enumerate(tracks):
                        count = int(track.duration_seconds * analysis_fps) + 3
                        bass = [((i * 3 + index * 7) % 19) / 18 for i in range(count)]
                        profiles = {item.source.music_reaction_profile for item in
                            preview._cached_music_reaction_items
                            if item.source.source_type in {SourceType.TEXT, SourceType.LYRICS}}
                        music = {profile: [((i * 5 + index * 11) % 23) / 22
                                            for i in range(count)] for profile in profiles}
                        preview._track_levels[track.id] = {"bass": bass, "music_envelopes": music}
                        bass_envelopes[track.id] = bass
                        bass_envelopes.update({(track.id, profile): values
                                               for profile, values in music.items()})
                    preview._music_reaction_levels = lambda track, elapsed: (
                        ExportPreviewDialog._music_reaction_levels(preview, track, elapsed))

                def preview_image(t):
                    (index, track, local, start), junction = ExportPreviewDialog._visual_track_at(preview, t)
                    self.assertEqual(track.id, "a" if t < handoff else "b")
                    expected = independent_source_time(t) if t < handoff else t-5.2
                    self.assertAlmostEqual(local, expected, places=8)
                    phase, progress, length = ExportPreviewDialog._frame_animation_state(preview, track, local, junction)
                    return ExportPreviewDialog._capture_flat_preview(
                        preview, track, index, start, local, phase, progress, length,
                        junction, frozenset(), t,
                        ExportPreviewDialog._bass_level(preview, track, local)
                        if mixed == "reaction" else 0.0,
                    )

                for fps in (30, 60, 120):
                    with self.subTest(fps=fps):
                        samples = ExportTimelinePlanner.build(tracks, band_sources, fps, plan)
                        self.assertTrue(all(sample.duration_seconds > 0 for sample in samples))
                        self.assertAlmostEqual(sum(sample.duration_seconds for sample in samples), duration)
                        capturer = ExportCanvasCapturer(
                            export_scene, tracks, duration, set(), [(None, None)],
                            lambda image, seconds, key: RenderFrame(image, seconds),
                            lambda: None, lambda *_: None, compiled_plan=plan,
                            bass_envelopes=bass_envelopes, bass_fps=50,
                        )
                        owners, expected_frames, tail_images = [], {}, []
                        checked_pts = 0
                        for sample in iter_cfr_emitting_samples(samples, fps):
                            first_frame = len(owners)
                            target = sample.cfr_target_frame_count
                            owners.extend([sample.track.id] * (target - first_frame))
                            t = sample.timeline_seconds
                            pts = first_frame / fps
                            if (target == first_frame + 1 and sample.animation_phase is None
                                    and (0 <= pts < handoff if sample.track.id == "a"
                                         else handoff <= pts < duration)):
                                self.assertEqual(t, pts, (fps, direction, "output PTS"))
                                self.assertEqual(sample.elapsed_seconds,
                                    plan.presentation.windows[sample.track_number - 1].source_at(pts))
                                checked_pts += 1
                            if not (4.7 <= t < 5.3 or 5.3 <= t < 5.6 or 2.5 <= t < 3.2):
                                continue
                            # Compare the actual export evaluation timestamp,
                            # not the nominal CFR PTS of a held sparse sample.
                            self.assertEqual(sample.track.id, "a" if t < handoff else "b")
                            # A tolerance check hides the one-ULP discrepancy
                            # that can change actual Qt text pixels (60 FPS,
                            # 5.0625s). Use the exact preview-side source clock.
                            window = plan.presentation.windows[sample.track_number - 1]
                            self.assertEqual(sample.elapsed_seconds, window.source_at(t),
                                             (fps, direction, t, "source clock"))
                            if mixed == "reaction":
                                self.assertEqual(capturer._bass_level(sample),
                                    ExportPreviewDialog._bass_level(preview, sample.track, sample.elapsed_seconds))
                                self.assertEqual(capturer._music_reaction_levels(sample, "base"),
                                    preview._music_reaction_levels(sample.track, sample.elapsed_seconds))
                            image = capturer.capture(sample).image
                            self.assertEqual(preview_image(t), image, (fps, direction, t))
                            expected_frames[t] = image.copy()
                            if sample.track.id == "a" and 5.31 < sample.elapsed_seconds < 5.7:
                                tail_images.append(image.copy())
                        self.assertEqual(owners, ["a"]*round(5.3*fps) + ["b"]*round(1.4*fps))
                        self.assertGreater(len(expected_frames), 10)
                        self.assertGreater(checked_pts, 10)
                        self.assertGreater(len(tail_images), 2)
                        self.assertTrue(any(image != tail_images[0] for image in tail_images[1:]))
                        # Seek backwards and jump repeatedly across the handoff
                        # using the same preview scene, not a fresh render model.
                        for t in sorted(expected_frames, reverse=True):
                            self.assertEqual(preview_image(t), expected_frames[t], (fps, direction, t))
                        for t in (min(expected_frames), max(expected_frames), min(expected_frames)):
                            self.assertEqual(preview_image(t), expected_frames[t])
                self.assertEqual({item.id: item.to_dict() for item in band_sources}, saved)
                for scene in (preview_scene, export_scene):
                    self.assertEqual({item.source.id: item.source.to_dict()
                                      for item in scene.items() if isinstance(item, SourceItem)}, saved)
                    scene.clear()
        self.assertEqual([track.to_dict() for track in tracks], before_tracks)

    def test_compiled_lyric_band_retime_allows_clock_driven_companions(self):
        from app.animation.keyframes import Keyframe, KeyframeAnimation
        lyrics = Source(SourceType.LYRICS, "Lyrics", subtitle_animation="cascade")
        can_retime = ExportTimelinePlanner._can_retime_lyric_band
        self.assertTrue(can_retime([lyrics]))
        for companion in (
            Source(SourceType.SHAPE, "Static"),
            Source(SourceType.SHAPE, "Loop", loop_motion="float"),
            Source(SourceType.SHAPE, "Keys", keyframes=KeyframeAnimation(global_curves={
                "x": [Keyframe(0, 0), Keyframe(1, 20)]})),
            Source(SourceType.ALBUM_COVER, "Cover", album_frame_style="rounded"),
            Source(SourceType.BACKGROUND, "Color", background_mode="color"),
            Source(SourceType.BACKGROUND, "Artwork", background_mode="album_art",
                   background_ambient=False, background_track_transition=False),
            Source(SourceType.ALBUM_COVER, "Disc", album_frame_style="cd"),
            Source(SourceType.BACKGROUND, "Ambient", background_mode="album_art",
                   background_ambient=True),
            Source(SourceType.BACKGROUND, "Bass reaction", background_mode="album_art",
                   background_bass_reactive=True),
            Source(SourceType.TEXT, "Reactive text", text="Pulse", music_reactive_enabled=True,
                   music_reactive_strength=.3),
        ):
            with self.subTest(companion=companion.name):
                self.assertTrue(can_retime([lyrics, companion]))
                self.assertFalse(can_retime([companion]))
        for companion in (
            Source(SourceType.SHAPE, "Timed", timeline_start=.25),
            Source(SourceType.SHAPE, "Ends", timeline_duration=1),
            Source(SourceType.SHAPE, "Fade", animation_in="fade"),
            Source(SourceType.TEXT, "Reactive clock", text="%current_time%",
                   music_reactive_enabled=True, music_reactive_strength=.3),
            Source(SourceType.BACKGROUND, "Crossfade", background_mode="album_art",
                   background_track_transition=True),
            Source(SourceType.PROGRESS_BAR, "Progress"),
            Source(SourceType.TIME, "Clock"),
            Source(SourceType.AUDIO_VISUALIZER, "Visualizer"),
            Source(SourceType.VIDEO, "Video"),
        ):
            with self.subTest(companion=companion.name):
                self.assertFalse(can_retime([lyrics, companion]))

    def test_inspector_shows_mix_rows_only_while_the_project_mixes(self) -> None:
        store = SourceStore()
        source = _fading_text()
        store.add(source)
        inspector = SourceInspector(store, Translator())
        try:
            inspector.set_source(source)
            self.assertFalse(inspector._field_visibility.get("animation_fit_mix", False))
            inspector.set_mix_transitions_active(True)
            self.assertTrue(inspector._field_visibility["animation_fit_mix"])
            inspector.animation_fit_mix_check.setChecked(True)
            self.assertTrue(source.animation_fit_mix)
            inspector.set_mix_transitions_active(False)
            self.assertFalse(inspector._field_visibility["animation_fit_mix"])
        finally:
            inspector.close()
            inspector.deleteLater()


if __name__ == "__main__":
    unittest.main()
