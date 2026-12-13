"""CFR video requests and optional end-to-end DXVA/NVENC verification."""
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
from PySide6.QtCore import QRectF
from PySide6.QtGui import QColor, QFontDatabase, QImage, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

from app.animation.keyframes import Keyframe, KeyframeAnimation, evaluate_curve
from app.models.playlist import PlaylistTrack
from app.models.project import CanvasSettings, ProjectDocument
from app.models.source import Source, SourceType
from app.preview.native_canvas_layer_packets import (
    NativeCanvasBgraLayer, NativeCanvasFrame, NativeCanvasVideoLayer,
)
from app.renderer.native_frame_transport import frame_chunks, FrameReuseState, HEADER
from app.renderer.ffmpeg_renderer import FFmpegRenderer, RenderSettings
from app.renderer.native_gpu_optimizations import NativeGpuOptimizations
from app.renderer.native_dynamic_layers import build_dynamic_stack
from app.renderer.native_project_export import export_project_document
from app.renderer.native_project_support import TimelineValidationError, validate_project_for_gpu_capture
from app.renderer.native_project_video import (
    prepare_native_video_sources, resolved_video_opacity, resolved_video_pose, video_placement,
)
from app.video.frame_filter import _brightness_contrast_lut
from app.timeline.compiler import compile_playlist
from app.timeline.crossfade import compile_crossfade
from app.video.timeline import resolve_video_position, visual_video_origin


WORKER = os.environ.get("PLAYLIST_NATIVE_VIDEO_WORKER")


def project_for_video(video, audio, *, loop=True):
    return ProjectDocument(
        canvas=CanvasSettings(320, 180),
        playlist=[PlaylistTrack(str(audio), "Soundtrack", duration_seconds=2.5)],
        sources=[
            Source(SourceType.BACKGROUND, "Canvas", width=320, height=180, fill_color="#14233f", z_index=0),
            Source(SourceType.VIDEO, "Video", x=40, y=20, width=240, height=120, z_index=1,
                   video_paths=[str(video)], image_fit_mode="stretch", video_speed=1.25,
                   video_repeat_mode="loop_one" if loop else "once", timeline_start=.25, timeline_duration=2),
            Source(SourceType.SHAPE, "Above video", x=70, y=40, width=40, height=24, z_index=2,
                   fill_color="#ffb400"),
        ],
    )


class NativeVideoLayerTests(unittest.TestCase):
    def test_mpeg4_video_containers_share_the_native_h264_preflight(self):
        from app.renderer.ffmpeg_renderer import RenderError
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for suffix in (".mp4", ".MOV", ".m4v", ".mkv"):
                with self.subTest(suffix=suffix):
                    path = root / ("clip" + suffix)
                    path.touch()
                    project = project_for_video(path, "unused.wav")
                    plan = compile_playlist(project.playlist)
                    with (
                        patch("app.renderer.native_project_video._find_ffprobe", return_value=Path("ffprobe")),
                        patch("app.renderer.native_project_video._probe_video", return_value=1.0) as probe,
                    ):
                        if suffix == ".mkv":
                            with self.assertRaisesRegex(RenderError, "MP4, MOV or M4V"):
                                prepare_native_video_sources(project, plan, 1.0, None, Event())
                            probe.assert_not_called()
                        else:
                            video, = prepare_native_video_sources(project, plan, 1.0, None, Event()).values()
                            probe.assert_called_once_with(Path("ffprobe"), path.resolve(), unittest.mock.ANY)
                            self.assertEqual(video.path, path.resolve())
                            self.assertEqual(video.layer_at(.25).media_time, 0)

    def test_single_clip_cycles_match_preview_after_seek_and_at_decimal_boundaries(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "clip.mp4"
            path.touch()
            project = project_for_video(path, "unused.wav")
            source = project.sources[1]
            plan = compile_playlist(project.playlist)
            with (
                patch("app.renderer.native_project_video._find_ffprobe", return_value=Path("ffprobe")),
                patch("app.renderer.native_project_video._probe_video", return_value=1.0),
            ):
                for mode in ("sequence", "random", "loop_one"):
                    for unlimited in (False, True):
                        source.video_repeat_mode = mode
                        source.video_cycle_unlimited = unlimited
                        source.video_cycle_count = 2
                        validate_project_for_gpu_capture(
                            project, scale=1, source_policy="dynamic-audio", gpu_video=True,
                        )
                        video, = prepare_native_video_sources(project, plan, 1.0, None, Event()).values()
                        for elapsed in (1.6, .799, .8, 0, 1.9, .8):
                            with self.subTest(mode=mode, unlimited=unlimited, elapsed=elapsed):
                                position = resolve_video_position(source, [str(path)], {str(path): 1.0}, elapsed)
                                layer = video.layer_at(.25 + elapsed)
                                if not unlimited and mode != "loop_one" and elapsed >= 1.6:
                                    self.assertIsNone(position)
                                    self.assertIsNone(layer.media_time)
                                else:
                                    self.assertEqual(layer.media_time, round(position.seconds * 10_000_000))
                        self.assertIsNone(video.layer_at(2.25).media_time)

    def test_several_files_and_sources_keep_independent_clocks(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            first, second = root / "a.mp4", root / "b.mp4"
            first.touch()
            second.touch()
            shared = str(first.resolve())
            other = str(second.resolve())
            project = ProjectDocument(
                canvas=CanvasSettings(320, 180),
                playlist=[PlaylistTrack(str(root / "song.wav"), "Song", duration_seconds=3)],
                sources=[
                    Source(SourceType.BACKGROUND, "Canvas", width=320, height=180, z_index=0),
                    Source(SourceType.VIDEO, "Left", x=0, y=0, width=160, height=80, z_index=1,
                           video_paths=[shared, other], image_fit_mode="stretch",
                           video_repeat_mode="sequence", video_cycle_count=2),
                    Source(SourceType.SHAPE, "Between", x=20, y=20, width=40, height=20, z_index=2,
                           fill_color="#ffb400"),
                    Source(SourceType.VIDEO, "Same file, faster", x=160, y=0, width=160, height=80, z_index=3,
                           video_paths=[shared], image_fit_mode="stretch", video_speed=2),
                    Source(SourceType.VIDEO, "Third", x=0, y=100, width=160, height=80, z_index=4,
                           video_paths=[other], image_fit_mode="stretch", timeline_start=1,
                           timeline_duration=1),
                ],
            )
            plan = compile_playlist(project.playlist)
            durations = {shared: 1.0, other: 1.0}
            with (
                patch("app.renderer.native_project_video._find_ffprobe", return_value=Path("ffprobe")),
                patch("app.renderer.native_project_video._probe_video", return_value=1.0),
            ):
                validate_project_for_gpu_capture(
                    project, scale=1, source_policy="dynamic-audio", gpu_video=True,
                )
                prepared = prepare_native_video_sources(project, plan, 1.0, None, Event())
            stack = build_dynamic_stack(project, 1, gpu_video=True)
            self.assertEqual(
                stack.source_ids,
                tuple(source.id for source in project.sources if source.source_type is SourceType.VIDEO),
            )
            self.assertEqual([kind for kind, _index in stack.order],
                             ["canvas", "dynamic", "canvas", "dynamic", "dynamic"])
            self.assertEqual(len(prepared), 3)
            videos = [source for source in project.sources if source.source_type is SourceType.VIDEO]
            left, fast, third = (prepared[source.id] for source in videos)
            self.assertEqual([asset.path for asset in left.assets], [Path(shared), Path(other)])
            self.assertEqual(fast.assets[0].index, 2)
            self.assertEqual(fast.assets[0].path, Path(shared))
            self.assertNotEqual(left.assets[0].index, fast.assets[0].index)
            for step in range(0, 60):
                seconds = step / 20
                with self.subTest(seconds=seconds):
                    sequence = resolve_video_position(
                        project.sources[1], [shared, other], durations, seconds,
                    )
                    faster = resolve_video_position(
                        project.sources[3], [shared], durations, seconds,
                    )
                    self.assertEqual(
                        left.layer_at(seconds).media_time,
                        None if sequence is None else round(sequence.seconds * 10_000_000),
                    )
                    if sequence is not None:
                        expected_asset = 0 if sequence.path == shared else 1
                        self.assertEqual(left.layer_at(seconds).asset, expected_asset)
                    self.assertEqual(
                        fast.layer_at(seconds).media_time,
                        None if faster is None else round(faster.seconds * 10_000_000),
                    )
                    if 1 <= seconds < 2:
                        self.assertEqual(third.layer_at(seconds).media_time, round((seconds - 1) * 10_000_000))
                    else:
                        self.assertIsNone(third.layer_at(seconds).media_time)
            self.assertEqual(fast.layer_at(0.4).media_time, 8_000_000)
            self.assertEqual(left.layer_at(0.4).media_time, round(0.4 * 10_000_000))

    def test_track_video_follows_the_visual_handover_and_restarts(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            red, blue, silent = root / "red.mp4", root / "blue.mp4", root / "gap.mp4"
            for path in (red, blue, silent):
                path.touch()
            red_path, blue_path = str(red.resolve()), str(blue.resolve())
            tracks = [
                PlaylistTrack(str(root / "a.wav"), "A", duration_seconds=4, video_paths=[red_path]),
                PlaylistTrack(str(root / "b.wav"), "B", duration_seconds=4, video_paths=[blue_path]),
            ]
            for track in tracks:
                Path(track.file_path).touch()
            source = Source(
                SourceType.VIDEO, "Per track", x=0, y=0, width=160, height=80, z_index=1,
                video_timing_mode="track", image_fit_mode="stretch", video_repeat_mode="once",
            )
            project = ProjectDocument(
                canvas=CanvasSettings(320, 180),
                playlist=tracks,
                sources=[
                    Source(SourceType.BACKGROUND, "Canvas", width=320, height=180, z_index=0),
                    source,
                ],
            )
            project.settings.transition_mode = "crossfade"
            project.settings.crossfade_seconds = 2
            plan = compile_crossfade(tracks, 2)
            self.assertEqual(visual_video_origin(plan, 2.9), 0)
            self.assertEqual(visual_video_origin(plan, 3), 3)
            with (
                patch("app.renderer.native_project_video._find_ffprobe", return_value=Path("ffprobe")),
                patch("app.renderer.native_project_video._probe_video", return_value=5.0),
            ):
                validate_project_for_gpu_capture(
                    project, scale=1, source_policy="dynamic-audio", gpu_video=True,
                )
                video, = prepare_native_video_sources(project, plan, 1.0, None, Event()).values()
            self.assertEqual(video.layer_at(2.999).asset, 0)
            self.assertAlmostEqual(video.layer_at(2.999).media_time / 10_000_000, 2.999, places=4)
            self.assertEqual((video.layer_at(3).asset, video.layer_at(3).media_time), (1, 0))
            self.assertIsNone(video.layer_at(plan.duration_seconds).media_time)

            sequential = [
                PlaylistTrack(str(root / "a.wav"), "A", duration_seconds=2,
                              start_time_seconds=0, video_paths=[red_path, blue_path]),
                PlaylistTrack(str(root / "gap.wav"), "Gap", duration_seconds=1,
                              start_time_seconds=2, video_paths=[]),
                PlaylistTrack(str(root / "b.wav"), "B", duration_seconds=1,
                              start_time_seconds=3, video_paths=[red_path]),
            ]
            Path(sequential[1].file_path).touch()
            project.playlist = sequential
            project.settings.transition_mode = "none"
            source.video_repeat_mode = "sequence"
            source.video_cycle_count = 1
            plan = compile_playlist(project.playlist, enabled_only=True)
            with (
                patch("app.renderer.native_project_video._find_ffprobe", return_value=Path("ffprobe")),
                patch("app.renderer.native_project_video._probe_video", return_value=1.0),
            ):
                video, = prepare_native_video_sources(project, plan, 1.0, None, Event()).values()
            self.assertEqual((video.layer_at(0).asset, video.layer_at(0).media_time), (video.assets[0].index, 0))
            self.assertEqual(str(video.assets[0].path), red_path)
            self.assertEqual((video.layer_at(1).asset, video.layer_at(1).media_time), (video.assets[1].index, 0))
            self.assertLess(video.layer_at(0.9).media_time, 10_000_000)
            self.assertIsNone(video.layer_at(2.5).media_time)
            self.assertEqual((video.layer_at(3).asset, video.layer_at(3).media_time), (video.assets[0].index, 0))
            self.assertGreater(video.layer_at(0.9).media_time, video.layer_at(3).media_time)

    def test_gpu_video_timestamps_follow_offset_speed_end_and_repeat(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "clip.mp4"
            path.touch()
            for loop in (False, True):
                project = project_for_video(path, Path("unused.wav"), loop=loop)
                plan = compile_playlist(project.playlist)
                with (
                    patch("app.renderer.native_project_video._find_ffprobe", return_value=Path("ffprobe")),
                    patch("app.renderer.native_project_video._probe_video", return_value=1.0),
                ):
                    video, = prepare_native_video_sources(project, plan, 1.0, None, Event()).values()
                self.assertIsNone(video.layer_at(.24).media_time)
                self.assertEqual(video.layer_at(.25).media_time, 0)
                self.assertEqual(video.layer_at(.65).media_time, 5_000_000)
                self.assertEqual(video.layer_at(1.05).media_time, 0 if loop else None)
                self.assertIsNone(video.layer_at(2.25).media_time)
        validate_project_for_gpu_capture(project, scale=1, source_policy="dynamic-audio", gpu_video=True)
        project.sources[1].mask_shape = "ellipse"
        with self.assertRaisesRegex(TimelineValidationError, "native_video_frame_provider_unavailable"):
            validate_project_for_gpu_capture(project, scale=1, source_policy="dynamic-audio", gpu_video=True)

    def test_brightness_contrast_and_rotation_reach_the_packet_and_other_effects_stay_closed(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "clip.mp4"
            path.touch()
            project = project_for_video(path, Path("unused.wav"))
            source = project.sources[1]
            source.x, source.y, source.width, source.height = 40, 20, 80, 40
            source.brightness = 40
            source.contrast = -25
            source.rotation = 90
            plan = compile_playlist(project.playlist)
            with (
                patch("app.renderer.native_project_video._find_ffprobe", return_value=Path("ffprobe")),
                patch("app.renderer.native_project_video._probe_video", return_value=1.0),
            ):
                validate_project_for_gpu_capture(
                    project, scale=1, source_policy="dynamic-audio", gpu_video=True,
                )
                video, = prepare_native_video_sources(project, plan, 1.0, None, Event()).values()
            self.assertEqual(video_placement(source, 1, (320, 180))[1], (60, 0, 100, 80))
            layer = video.layer_at(0.5)
            self.assertEqual(layer.clip, (60, 0, 100, 80))
            self.assertEqual((layer.origin_x, layer.origin_y, layer.content_width, layer.content_height), (40, 20, 80, 40))
            self.assertEqual((layer.brightness, layer.contrast, layer.rotation), (40, -25, 90))
            blocked = (
                ("blur", 41), ("animation_in", "unsupported"),
                ("animation_out", "unsupported"), ("loop_motion", "unknown"), ("mask_shape", "unknown"),
                ("music_reactive_enabled", True),
            )
            from app.renderer.native_project_video import native_video_setting_issues
            for name, value in blocked:
                with self.subTest(effect=name):
                    setattr(source, name, value)
                    self.assertTrue(native_video_setting_issues(source))
                    with self.assertRaises(TimelineValidationError):
                        validate_project_for_gpu_capture(
                            project, scale=1, source_policy="dynamic-audio", gpu_video=True,
                        )
                    setattr(source, name, 0 if name in {"blur", "frame_width"} else "none" if name != "music_reactive_enabled" else False)
            source.keyframes = KeyframeAnimation(global_curves={"opacity": [
                Keyframe(0.0, 1.0, "linear"), Keyframe(0.3, 0.0, "linear"),
            ]})
            validate_project_for_gpu_capture(project, scale=1, source_policy="dynamic-audio", gpu_video=True)
            self.assertEqual(resolved_video_opacity(source, 0.0), 1.0)
            self.assertAlmostEqual(resolved_video_opacity(source, 0.15), 0.5)
            self.assertEqual(resolved_video_opacity(source, 0.3), 0.0)
            source.shadow.enabled = True
            source.keyframes = KeyframeAnimation()
            source.opacity = .5
            source.gradient.enabled = True
            with self.assertRaises(TimelineValidationError):
                validate_project_for_gpu_capture(project, scale=1, source_policy="dynamic-audio", gpu_video=True)

    def test_grade_formula_matches_cpu_preview_and_export_shader(self):
        """Independent of either renderer: contrast about 128, then brightness."""
        for brightness in (-100, -40, 0, 40, 100):
            for contrast in (-100, -50, 0, 50, 100):
                table = _brightness_contrast_lut(brightness, contrast)
                factor = 1.0 + contrast / 100.0
                for level in (0, 16, 128, 180, 235, 255):
                    independent = (level - 128.0) * factor + 128.0 + brightness * 2.55
                    cpu_expected = int(np.clip(independent, 0, 255))
                    # float32 LUT rounding and the 0..1 shader form stay within one level.
                    self.assertLessEqual(abs(int(table[level]) - cpu_expected), 1)
                    shader = float(np.clip(
                        (level / 255.0 - 128.0 / 255.0) * factor + (128.0 / 255.0 + brightness / 100.0),
                        0.0, 1.0,
                    ) * 255.0)
                    self.assertLessEqual(abs(int(table[level]) - shader), 1.0)

    def test_transform_keyframes_share_preview_clock_and_clip_to_the_canvas(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "clip.mp4"
            path.touch()
            project = project_for_video(path, Path("unused.wav"))
            source = project.sources[1]
            source.x, source.y, source.width, source.height = 40, 20, 80, 40
            source.rotation = 0
            source.keyframes = KeyframeAnimation(global_curves={
                "x": [Keyframe(0.0, 40, "linear"), Keyframe(1.0, 120, "linear")],
                "y": [Keyframe(0.0, 20, "linear"), Keyframe(1.0, 60, "linear")],
                "rotation": [Keyframe(0.0, 0, "linear"), Keyframe(1.0, 90, "linear")],
                "opacity": [Keyframe(0.0, 1.0, "linear"), Keyframe(1.0, 0.0, "linear")],
            })
            plan = compile_playlist(project.playlist)
            with (
                patch("app.renderer.native_project_video._find_ffprobe", return_value=Path("ffprobe")),
                patch("app.renderer.native_project_video._probe_video", return_value=1.0),
            ):
                validate_project_for_gpu_capture(
                    project, scale=1, source_policy="dynamic-audio", gpu_video=True,
                )
                video, = prepare_native_video_sources(project, plan, 1.0, None, Event()).values()
            start, mid = video.layer_at(0.0), video.layer_at(0.5)
            self.assertEqual((start.origin_x, start.origin_y, start.rotation, start.opacity), (40, 20, 0, 1))
            self.assertEqual((start.content_width, start.content_height), (80, 40))
            self.assertEqual((mid.origin_x, mid.origin_y), (80, 40))
            self.assertEqual(mid.rotation, 45)
            self.assertAlmostEqual(mid.opacity, 0.5)
            # One keyframe holds. Easing and bezier use the shared evaluator.
            source.keyframes = KeyframeAnimation(global_curves={
                "x": [Keyframe(0.0, 64, "linear")],
            })
            held = resolved_video_pose(source, 2.0)
            self.assertEqual(held.x, 64)
            ease = [Keyframe(0.0, 0, "ease_in_out"), Keyframe(1.0, 100, "ease_in_out")]
            bezier = [Keyframe(0.0, 0, "bezier", (0.9, 0.05, 0.1, 0.95)), Keyframe(1.0, 100, "bezier")]
            self.assertNotEqual(evaluate_curve(ease, 0.25, 0), evaluate_curve(bezier, 0.25, 0))
            source.keyframes = KeyframeAnimation(global_curves={"scale": [
                Keyframe(0.0, 1, "linear"), Keyframe(1.0, 2, "linear"),
            ], "opacity": [Keyframe(0.0, 1, "linear"), Keyframe(1.0, 0, "linear")]})
            scaled = resolved_video_pose(source, 0.5)
            self.assertEqual(scaled.scale, 1.5)
            self.assertAlmostEqual(scaled.opacity, 0.5)
            with (
                patch("app.renderer.native_project_video._find_ffprobe", return_value=Path("ffprobe")),
                patch("app.renderer.native_project_video._probe_video", return_value=1.0),
            ):
                zoom, = prepare_native_video_sources(project, plan, 1.0, None, Event()).values()
            # At 1.0375x the content width is odd, but the decode target stays even.
            odd = zoom.layer_at(0.0375)
            self.assertEqual(odd.content_width, 83)
            self.assertEqual((odd.decode_width, odd.decode_height), (160, 80))
            self.assertEqual((zoom.layer_at(0).decode_width, zoom.layer_at(1).decode_width), (160, 160))
            self.assertEqual(odd.clip[0] % 2, 0)
            self.assertGreaterEqual(odd.clip[2], odd.origin_x + odd.content_width)
            # Seeking back to the same instant repeats the pose at every FPS boundary.
            for fps in (24, 30, 60, 120):
                instant = 2 / fps
                forward = resolved_video_pose(source, instant)
                backward = resolved_video_pose(source, instant)
                self.assertEqual((forward.x, forward.scale, forward.opacity),
                                 (backward.x, backward.scale, backward.opacity))
            source.keyframes = KeyframeAnimation()
            source.x, source.rotation = -40, 0
            rect, clip = video_placement(source, 1, (320, 180))
            self.assertEqual(rect, (-40, 20, 80, 40))
            self.assertEqual(clip, (0, 20, 40, 60))
            validate_project_for_gpu_capture(project, scale=1, source_policy="dynamic-audio", gpu_video=True)
            source.x = -400
            self.assertIsNone(video_placement(source, 1, (320, 180))[1])
            validate_project_for_gpu_capture(project, scale=1, source_policy="dynamic-audio", gpu_video=True)
            with (
                patch("app.renderer.native_project_video._find_ffprobe", return_value=Path("ffprobe")),
                patch("app.renderer.native_project_video._probe_video", return_value=1.0),
            ):
                hidden, = prepare_native_video_sources(project, plan, 1.0, None, Event()).values()
            self.assertIsNone(hidden.layer_at(0.5).media_time)
            source.x, source.y, source.rotation = 0, 0, 45
            overflowing = video_placement(source, 1, (320, 180))
            self.assertIsNotNone(overflowing[1])
            self.assertEqual(overflowing[0][2:], (80, 40))
            self.assertTrue(all(0 <= overflowing[1][i] <= (320 if i % 2 == 0 else 180) for i in range(4)))

    def test_inside_frame_geometry_color_and_per_draw_opacity_are_checked(self):
        from app.models.source import MASK_SHAPES
        from app.renderer.native_project_video import _frame_parameters
        from app.preview.native_canvas_layer_packets import NATIVE_VIDEO_MASK_SHAPES
        self.assertEqual(set(MASK_SHAPES), NATIVE_VIDEO_MASK_SHAPES)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "clip.mp4"
            path.touch()
            project = project_for_video(path, "unused.wav")
            source = project.sources[1]
            source.frame_width = 8
            source.frame_inset = 6
            source.frame_color = "#8000FF00"
            plan = compile_playlist(project.playlist)
            with (
                patch("app.renderer.native_project_video._find_ffprobe", return_value=Path("ffprobe")),
                patch("app.renderer.native_project_video._probe_video", return_value=1.0),
            ):
                validate_project_for_gpu_capture(project, scale=1, source_policy="dynamic-audio", gpu_video=True)
                video, = prepare_native_video_sources(project, plan, 1.0, None, Event()).values()
            layer = replace(video.layer_at(0.5), stream_key="layer:0")
            self.assertEqual((layer.frame_width, layer.frame_inset), (8.0, 6.0))
            self.assertEqual(layer.frame_rgba[:3], (0.0, 1.0, 0.0))
            self.assertAlmostEqual(layer.frame_rgba[3], 128 / 255, places=4)
            base = NativeCanvasBgraLayer("base", 320, 180, bytes(320 * 180 * 4))
            manifest = json.loads(list(frame_chunks(NativeCanvasFrame(320, 180, (base, layer), 5),
                                                     0, reuse_state=FrameReuseState(), v3_wire=True))[1])
            self.assertEqual(manifest["layers"][1]["frame_width"], 8)
            self.assertEqual(manifest["layers"][1]["frame_inset"], 6)
            self.assertEqual(manifest["layers"][1]["frame_rgba"], list(layer.frame_rgba))
            source.frame_width, source.frame_inset = 80, 6
            self.assertEqual(_frame_parameters(source, 80, 40, 1)[:2], (14.0, 6.0))
            source.frame_width = 8
            source.fill_color = "#0000FF"
            source.opacity = .5
            def prepared():
                with (
                    patch("app.renderer.native_project_video._find_ffprobe", return_value=Path("ffprobe")),
                    patch("app.renderer.native_project_video._probe_video", return_value=1.0),
                ):
                    validate_project_for_gpu_capture(project, scale=1, source_policy="dynamic-audio", gpu_video=True)
                    return next(iter(prepare_native_video_sources(project, plan, 1.0, None, Event()).values()))
            translucent = prepared().layer_at(0.5)
            self.assertEqual(translucent.opacity, 1.0)
            self.assertEqual(translucent.frame_draw_opacity, .5)
            self.assertEqual(translucent.frame_fill_rgba, (0.0, 0.0, 1.0, 1.0))
            with self.assertRaises(ValueError):
                replace(translucent, opacity=.5)
            source.opacity = 1.0
            source.keyframes = KeyframeAnimation(global_curves={"opacity": [
                Keyframe(0.0, 1.0, "linear"), Keyframe(0.3, 0.5, "linear"),
            ]})
            animated = prepared()
            self.assertAlmostEqual(animated.layer_at(0.15).frame_draw_opacity, .75)
            self.assertEqual(animated.layer_at(0.15).opacity, 1.0)
            self.assertAlmostEqual(animated.layer_at(0.3).frame_draw_opacity, .5)
            source.gradient.enabled = True
            with self.assertRaises(TimelineValidationError):
                validate_project_for_gpu_capture(project, scale=1, source_policy="dynamic-audio", gpu_video=True)
            source.gradient.enabled = False
            source.outline_width = 2
            with self.assertRaises(TimelineValidationError):
                validate_project_for_gpu_capture(project, scale=1, source_policy="dynamic-audio", gpu_video=True)

    def test_native_blur_radius_and_bounded_filter_contract(self):
        from app.video.frame_filter import box_blur_radius, box_blur_work_layout, video_filter_extent
        from app.renderer.native_project_video import _probe_video
        self.assertEqual([box_blur_radius(v) for v in (0, .1, 4.1, 40)], [0, 1, 5, 40])
        for args, expected in (((160,80,12),(160,80,12)), ((1920,1080,40),(540,304,11)),
                               ((1920,1080,1),(540,304,1)), ((1080,720,5),(540,360,2)),
                               ((1080,720,7),(540,360,4)), ((720,1080,12),(360,540,6))):
            self.assertEqual(box_blur_work_layout(*args), expected)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "clip.mp4"
            path.touch()
            project = project_for_video(path, "unused.wav")
            source = project.sources[1]
            source.blur = 4.1
            plan = compile_playlist(project.playlist)
            with (
                patch("app.renderer.native_project_video._find_ffprobe", return_value=Path("ffprobe")),
                patch("app.renderer.native_project_video._probe_video", return_value=(1.0, (240, 120))) as probe,
            ):
                validate_project_for_gpu_capture(project, scale=1, source_policy="dynamic-audio", gpu_video=True)
                video, = prepare_native_video_sources(project, plan, 1.0, None, Event()).values()
            probe.assert_called_once_with(Path("ffprobe"), path.resolve(), unittest.mock.ANY, filter_box=(240, 120))
            layer = replace(video.layer_at(0.5), stream_key="layer:0")
            self.assertEqual(layer.blur_radius, 5)
            self.assertEqual(layer.payload_bytes, 0)
            base = NativeCanvasBgraLayer("base", 320, 180, bytes(320 * 180 * 4))
            manifest = json.loads(list(frame_chunks(NativeCanvasFrame(320, 180, (base, layer), 5),
                                                     0, reuse_state=FrameReuseState(), v3_wire=True))[1])
            self.assertEqual(manifest["layers"][1]["blur_radius"], 5)
            for changes in ({"blur_radius": 41}, {"blur_radius": 1.5}, {"brightness": 101},
                            {"decode_width": 1922}, {"decode_width": 241}):
                with self.subTest(changes=changes), self.assertRaises(ValueError):
                    replace(layer, **changes)
            validate_project_for_gpu_capture(project, scale=2, source_policy="dynamic-audio", gpu_video=True)
            source.width = 600
            validate_project_for_gpu_capture(project, scale=1, source_policy="dynamic-audio", gpu_video=True)
            project.canvas = CanvasSettings(1920, 1080)
            source.x = source.y = 0
            source.width, source.height = 1920, 1080
            validate_project_for_gpu_capture(project, scale=1, source_policy="dynamic-audio", gpu_video=True)
            with (
                patch("app.renderer.native_project_video._find_ffprobe", return_value=Path("ffprobe")),
                patch("app.renderer.native_project_video._probe_video", return_value=(1.0, (1920,1080))),
            ):
                hd, = prepare_native_video_sources(project, plan, 1.0, None, Event()).values()
                validate_project_for_gpu_capture(project, scale=2, source_policy="dynamic-audio", gpu_video=True)
                uhd, = prepare_native_video_sources(project, plan, 2.0, None, Event()).values()
            self.assertEqual((hd.layer_at(.5).decode_width, hd.layer_at(.5).decode_height), (1920,1080))
            layer4k = uhd.layer_at(.5)
            self.assertEqual((layer4k.content_width, layer4k.content_height), (3840,2160))
            self.assertEqual((layer4k.decode_width, layer4k.decode_height), (1920,1080))
            source.width = 3842
            with self.assertRaises(TimelineValidationError):
                validate_project_for_gpu_capture(project, scale=1, source_policy="dynamic-audio", gpu_video=True)
            metadata = {"streams":[{"codec_name":"h264", "pix_fmt":"yuv420p", "width":240,
                                    "height":120, "duration":"1"}]}
            with patch("app.renderer.native_project_video.run_probe",
                       return_value=SimpleNamespace(returncode=0, stdout=json.dumps(metadata))):
                self.assertEqual(_probe_video(Path("ffprobe"), path, Event()), 1.0)
                self.assertEqual(_probe_video(Path("ffprobe"), path, Event(), filter_box=(240, 120)), (1.0,(240,120)))
                self.assertEqual(_probe_video(Path("ffprobe"), path, Event(), filter_box=(320, 180)), (1.0,(320,160)))
                from app.renderer.ffmpeg_renderer import RenderError
                with self.assertRaisesRegex(RenderError, "even aspect-preserving filter dimensions"):
                    _probe_video(Path("ffprobe"), path, Event(), filter_box=(242, 180))
            for mw,mh,w,h in ((3840,2160,3840,2160), (1920,1080,640,360),
                              (240,120,320,180), (1080,1920,640,360)):
                image = QImage(mw,mh,QImage.Format.Format_RGB32)
                from app.video.frame_filter import filter_video_frame, VideoFrameFilterSettings
                filtered = filter_video_frame(image, VideoFrameFilterSettings(width=w,height=h,blur=1))
                self.assertEqual((filtered.width(),filtered.height()), video_filter_extent(mw,mh,w,h))

    def test_blur_color_commands_preserve_qt_grade_order_and_grayscale(self):
        from app.video.frame_filter import apply_color_filters
        image = QImage(16, 16, QImage.Format.Format_RGBA8888)
        image.fill(QColor(255, 0, 0))
        result = apply_color_filters(image, brightness=40, contrast=100, saturation=.5, blur=4)
        # Independent byte-space calculation: red=484, green=blue=-26;
        # Rec.709 luma=82.426, then saturation .5, THEN clamp and truncate.
        self.assertEqual(result.pixelColor(8,8).getRgb()[:3], (255,28,28))
        with TemporaryDirectory() as directory:
            path = Path(directory) / "clip.mp4"
            path.touch()
            project = project_for_video(path, "unused.wav")
            source = project.sources[1]
            source.blur, source.brightness, source.contrast, source.video_saturation = 4,40,100,.5
            plan = compile_playlist(project.playlist)
            for grayscale in (False,True):
                source.video_grayscale = grayscale
                with (
                    patch("app.renderer.native_project_video._find_ffprobe", return_value=Path("ffprobe")),
                    patch("app.renderer.native_project_video._probe_video", return_value=(1.0,(240,120))),
                ):
                    validate_project_for_gpu_capture(project, scale=1, source_policy="dynamic-audio", gpu_video=True)
                    video, = prepare_native_video_sources(project, plan, 1.0, None, Event()).values()
                layer = replace(video.layer_at(.5), stream_key="layer:0")
                self.assertEqual((layer.brightness,layer.contrast,layer.saturation,layer.blur_radius),
                                 (40,100,0.0 if grayscale else .5,4))
                base = NativeCanvasBgraLayer("base", 320, 180, bytes(320*180*4))
                command = json.loads(list(frame_chunks(NativeCanvasFrame(320,180,(base,layer),5),
                    0,reuse_state=FrameReuseState(),v3_wire=True))[1])["layers"][1]
                self.assertEqual((command["brightness"],command["contrast"],command["saturation"],command["blur_radius"]),
                                 (40,100,0.0 if grayscale else .5,4))
            source.image_fit_mode = "cover"
            with (
                patch("app.renderer.native_project_video._find_ffprobe", return_value=Path("ffprobe")),
                patch("app.renderer.native_project_video._probe_video", return_value=(1.0,(240,120))),
            ):
                validate_project_for_gpu_capture(project, scale=1, source_policy="dynamic-audio", gpu_video=True)
                covered, = prepare_native_video_sources(project, plan, 1.0, None, Event()).values()
            layer = replace(covered.layer_at(.5), stream_key="layer:0")
            self.assertTrue(layer.crop)
            self.assertEqual(layer.blur_radius,4)
            self.assertEqual((layer.decode_width,layer.decode_height),(240,120))
            command = json.loads(list(frame_chunks(NativeCanvasFrame(320,180,(base,layer),5),
                0,reuse_state=FrameReuseState(),v3_wire=True))[1])["layers"][1]
            self.assertTrue(command["crop"])
            self.assertEqual(command["blur_radius"],4)

    def test_shadow_geometry_expands_clip_and_preserves_video_decoder_extent(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "clip.mp4"
            path.touch()
            project = project_for_video(path, "unused.wav")
            source = project.sources[1]
            source.x,source.y,source.width,source.height = 80,40,80,40
            source.shadow.enabled = True
            source.shadow.offset_x,source.shadow.offset_y = 20,10
            source.shadow.blur_radius = 0
            source.shadow.color = "#8000FF00"
            source.shadow.opacity = .5
            source.mask_shape = "circle"
            plan = compile_playlist(project.playlist)
            def prepared():
                with (
                    patch("app.renderer.native_project_video._find_ffprobe",return_value=Path("ffprobe")),
                    patch("app.renderer.native_project_video._probe_video",return_value=1.0),
                ):
                    validate_project_for_gpu_capture(project,scale=1,source_policy="dynamic-audio",gpu_video=True)
                    return next(iter(prepare_native_video_sources(project,plan,1.0,None,Event()).values()))
            layer = replace(prepared().layer_at(.5),stream_key="layer:0")
            self.assertEqual(layer.clip,(80,40,180,90))
            self.assertEqual((layer.decode_width,layer.decode_height),(80,40))
            self.assertEqual(layer.shadow_geometry,(20,10,0))
            self.assertAlmostEqual(layer.shadow_rgba[3],128/255*.5,places=4)
            base = NativeCanvasBgraLayer("base",320,180,bytes(320*180*4))
            command = json.loads(list(frame_chunks(NativeCanvasFrame(320,180,(base,layer),5),
                0,reuse_state=FrameReuseState(),v3_wire=True))[1])["layers"][1]
            self.assertEqual(command["shadow_geometry"],[20,10,0])
            self.assertEqual(command["shadow_rgba"],list(layer.shadow_rgba))
            source.flip_horizontal = True
            self.assertEqual(prepared().layer_at(.5).clip,(60,40,160,90))
            source.rotation = 90
            self.assertEqual(prepared().layer_at(.5).clip,(90,0,140,100))
            source.rotation = 0
            source.flip_horizontal = False
            source.x = -90
            # Content is outside the canvas, but the shifted shadow is visible.
            visible = prepared().layer_at(.5)
            self.assertIsNotNone(visible.media_time)
            self.assertEqual(visible.clip,(0,40,10,90))
            for changes in ({"shadow_geometry": (0,0,-1)}, {"shadow_rgba": (0,0,0,2)}, {"opacity": .5}):
                with self.assertRaises(ValueError):
                    replace(layer,**changes)

    def test_builtin_video_edges_share_window_pose_and_keep_media_clock(self):
        from app.animation.custom_motion import source_motion
        from app.renderer.native_project_video import placement_for, video_edge_pose, video_scale_keyframe_reason
        from app.preview.frame_state import resolve_timeline_window_phase
        with TemporaryDirectory() as directory:
            path = Path(directory) / "clip.mp4"
            path.touch()
            project = project_for_video(path, "unused.wav")
            source = project.sources[1]
            source.video_speed = 1
            source.opacity = .8
            source.animation_in_duration = source.animation_out_duration = .5
            source.frame_width = 4
            source.shadow.enabled = True
            source.blur = 4
            plan = compile_playlist(project.playlist)
            original = source.to_dict()
            for style in ("fade","slide_left","slide_right","slide_up","slide_down","zoom",
                          "zoom_out","pop","rotate","rise","bounce","drop","spin","swing"):
                source.animation_in = source.animation_out = style
                saved = source.to_dict()
                with (
                    self.subTest(style=style),
                    patch("app.renderer.native_project_video._find_ffprobe",return_value=Path("ffprobe")),
                    patch("app.renderer.native_project_video._probe_video",return_value=(4.0,(240,120))),
                ):
                    validate_project_for_gpu_capture(project,scale=1,source_policy="dynamic-audio",gpu_video=True)
                    video, = prepare_native_video_sources(project,plan,1.0,None,Event()).values()
                    for seconds in (.25,.375,.5,.75,1.5,1.875,2.125,.375):
                        phase,progress = resolve_timeline_window_phase(source,seconds)
                        expected = source_motion(source,progress,phase=="in") if phase else video_edge_pose(source,seconds)
                        layer = video.layer_at(seconds)
                        rect,clip = placement_for(source.x+expected.dx,source.y+expected.dy,
                            source.width,source.height,source.scale*expected.scale,
                            source.rotation+expected.rotation,1,(320,180),source=source)
                        self.assertEqual((layer.content_width,layer.content_height),rect[2:])
                        if clip is not None:
                            self.assertEqual(layer.clip,clip)
                            self.assertEqual(layer.media_time,round((seconds-.25)*10_000_000))
                        self.assertEqual(layer.opacity,1)
                        self.assertAlmostEqual(layer.frame_draw_opacity,.8*expected.opacity)
                        self.assertEqual((layer.decode_width,layer.decode_height),(240,120))
                    self.assertIsNone(video.layer_at(.24).media_time)
                    self.assertIsNone(video.layer_at(2.25).media_time)
                    self.assertEqual(source.to_dict(),saved)
            source.animation_in,source.animation_out = "zoom_out","none"
            source.width = 3840
            self.assertIsNotNone(video_scale_keyframe_reason(source,1))
            self.assertEqual(original["scale"],source.scale)

    def test_video_idle_loops_share_qt_pose_and_keep_decoder_clock(self):
        from app.animation.curves import source_loop_pose
        from app.animation.custom_motion import source_motion
        from app.models.source import LOOP_MOTIONS
        from app.preview.frame_state import resolve_timeline_window_phase
        from app.renderer.native_project_video import (
            placement_for, video_motion_pose, video_scale_keyframe_reason,
        )

        with TemporaryDirectory() as directory:
            path = Path(directory) / "clip.mp4"
            path.touch()
            project = project_for_video(path, "unused.wav")
            source = project.sources[1]
            source.video_speed = 1
            source.opacity = .8
            source.loop_motion_period = 1.0
            source.loop_motion_amount = 1.5
            source.frame_width = 4
            source.shadow.enabled = True
            source.animation_in = "flip"
            source.animation_in_duration = .5
            source.animation_out = "fade"
            source.animation_out_duration = .5
            plan = compile_playlist(project.playlist)
            for style in LOOP_MOTIONS[1:]:
                source.loop_motion = style
                saved = source.to_dict()
                with (
                    self.subTest(style=style),
                    patch("app.renderer.native_project_video._find_ffprobe", return_value=Path("ffprobe")),
                    patch("app.renderer.native_project_video._probe_video", return_value=4.0),
                ):
                    validate_project_for_gpu_capture(
                        project, scale=1, source_policy="dynamic-audio", gpu_video=True,
                    )
                    video, = prepare_native_video_sources(project, plan, 1.0, None, Event()).values()
                    for seconds in (.25, .375, .5, .75, 1.0, 1.5, 2.125, .375):
                        phase, progress = resolve_timeline_window_phase(source, seconds)
                        expected = source_loop_pose(source, seconds, 0.0, None)
                        if phase:
                            expected = source_motion(source, progress, phase == "in").combined(expected)
                        self.assertEqual(video_motion_pose(source, seconds), expected)
                        layer = video.layer_at(seconds)
                        rotation = (source.rotation + expected.rotation + 180) % 360 - 180
                        if rotation == -180:
                            rotation = 180
                        rect, clip = placement_for(
                            source.x + expected.dx, source.y + expected.dy, source.width,
                            source.height, source.scale * expected.scale, rotation,
                            1, (320, 180), source=source, scale_x=expected.scale_x,
                        )
                        self.assertEqual((layer.content_width, layer.content_height), rect[2:])
                        self.assertAlmostEqual(layer.rotation, rotation)
                        self.assertAlmostEqual(layer.scale_x, expected.scale_x)
                        if clip is not None:
                            self.assertEqual(layer.clip, clip)
                            self.assertEqual(layer.media_time, round((seconds - .25) * 10_000_000))
                        self.assertEqual(layer.opacity, 1)
                        self.assertAlmostEqual(layer.frame_draw_opacity, .8 * expected.opacity)
                        self.assertEqual((layer.decode_width, layer.decode_height), (240, 120))
                    self.assertIsNone(video.layer_at(.24).media_time)
                    self.assertIsNone(video.layer_at(2.25).media_time)
                    self.assertEqual(source.to_dict(), saved)

            source.animation_in = source.animation_out = "none"
            source.loop_motion = "pulse"
            source.width = 3840
            self.assertIsNotNone(video_scale_keyframe_reason(source, 1))
            source.loop_motion_amount = 0
            self.assertIsNone(video_scale_keyframe_reason(source, 1))

    def test_keyframes_and_idle_motion_match_actual_canvas_capture_state(self):
        from copy import deepcopy
        from app.canvas.live_canvas import CanvasScene
        from app.canvas.source_item import SourceItem
        from app.preview.canvas_snapshot import CanvasSnapshot
        from app.renderer.native_project_support import resolve_project_frame
        from app.renderer.native_project_video import placement_for

        application = QApplication.instance() or QApplication([])
        with TemporaryDirectory() as directory:
            root = Path(directory)
            tracks = []
            for name in ("a", "b"):
                audio, video = root / f"{name}.wav", root / f"{name}.mp4"
                audio.touch()
                video.touch()
                tracks.append(PlaylistTrack(str(audio), name, duration_seconds=4,
                                            video_paths=[str(video)]))
            project = project_for_video(root / "a.mp4", root / "a.wav")
            project.playlist = tracks
            project.settings.transition_mode = "crossfade"
            project.settings.crossfade_seconds = 2
            source = project.sources[1]
            source.timeline_start = source.timeline_duration = 0
            source.video_timing_mode = "track"
            source.video_speed = 1
            source.video_repeat_mode = "loop_one"
            source.x, source.y, source.width, source.height = 70, 50, 100, 60
            source.scale, source.rotation, source.opacity = 1, 12, .8
            source.animation_in, source.animation_out = "flip", "fade"
            source.animation_in_duration = source.animation_out_duration = .5
            source.animation_fit_mix = True
            source.loop_motion_period, source.loop_motion_amount = 1.3, 1.5
            source.frame_width = 4
            source.shadow.enabled = True
            plan = compile_crossfade(tracks, 2)

            def curves(x, angle, alpha):
                return {
                    "x": [Keyframe(0, x, "linear"), Keyframe(6, x+18)],
                    "y": [Keyframe(0, 50, "linear"), Keyframe(6, 62)],
                    "scale": [Keyframe(0, .85, "linear"), Keyframe(6, 1.15)],
                    "rotation": [Keyframe(0, angle, "linear"), Keyframe(6, angle+30)],
                    "opacity": [Keyframe(0, alpha, "linear"), Keyframe(6, alpha+.2)],
                }

            for mode in ("global", "single_track", "per_track"):
                source.keyframes = KeyframeAnimation(
                    mode=mode, target_track_id=tracks[1].id,
                    global_curves=curves(66, 350, .4),
                    single_track_curves={tracks[1].id: curves(84, -370, .5)},
                    per_track_curves={tracks[0].id: curves(60, 15, .3),
                                      tracks[1].id: curves(84, -370, .5)},
                )
                for loop in ("wobble", "blink", "spin"):
                    with self.subTest(mode=mode, loop=loop):
                        source.loop_motion = loop
                        saved = deepcopy(source.to_dict())
                        with (
                            patch("app.renderer.native_project_video._find_ffprobe", return_value=Path("ffprobe")),
                            patch("app.renderer.native_project_video._probe_video", return_value=10.0),
                        ):
                            validate_project_for_gpu_capture(
                                project, scale=1, source_policy="dynamic-audio", gpu_video=True,
                            )
                            native, = prepare_native_video_sources(project, plan, 1.0, None, Event()).values()
                        scene = CanvasScene()
                        scene.set_artboard_size(320, 180)
                        # Capture the real Qt state preparation, not the decoder.
                        # No actual media decode or GPU access is required.
                        with patch.object(SourceItem, "_configure_video_preview"):
                            item = SourceItem(deepcopy(source))
                        scene.addItem(item)
                        qt_saved = deepcopy(item.source.to_dict())
                        initial = (item.x(), item.y(), item.scale(), item.rotation(), item.opacity(), item.transform())
                        try:
                            for fps in (24, 30, 60, 120):
                                indexes = [round(t*fps) for t in (.25, 2.5, 3, 3.5, 5.5)]
                                indexes.extend((3*fps-1, 3*fps+1, round(2.5*fps)))
                                indexes.extend(round(t*fps) for t in (5, .5, 4, 1.5, 3, .5))
                                for index in indexes:
                                    seconds = index / fps
                                    state = resolve_project_frame(project, seconds, plan=plan)
                                    track = state["track"]
                                    local = state["track_elapsed_seconds"]
                                    layer = native.layer_at(seconds, track.id, local, frame_state=state)
                                    observed = []

                                    def inspect_prepared_band():
                                        observed.append((item.x(), item.y(), item.scale(), item.rotation(),
                                                         item.opacity()*item.source.opacity,
                                                         item.transform().m11()))
                                        return QImage(1, 1, QImage.Format.Format_RGB32)

                                    CanvasSnapshot.capture_track(
                                        scene, track, state["track_number"], len(tracks),
                                        state["window_start_seconds"], elapsed_seconds=local,
                                        timeline_seconds=seconds, playlist_duration_seconds=plan.duration_seconds,
                                        playlist_tracks=tracks, compiled_plan=plan,
                                        animation_phase=state["animation_phase"],
                                        animation_progress=state["animation_progress"],
                                        animation_phase_duration=state["animation_phase_duration"],
                                        junction=state["junction"], render_prepared_band=inspect_prepared_band,
                                    )
                                    (x, y, scale, angle, alpha, squeeze), = observed
                                    rect, _clip = placement_for(x, y, source.width, source.height,
                                        scale, angle, 1, (320, 180), source=source, scale_x=squeeze)
                                    # Qt is subpixel; packets round to an integer content box.
                                    np.testing.assert_allclose(
                                        (layer.origin_x, layer.origin_y, layer.content_width, layer.content_height),
                                        rect, atol=1, rtol=0,
                                    )
                                    self.assertAlmostEqual((layer.rotation-angle+180)%360-180, 0, places=8)
                                    self.assertAlmostEqual(layer.frame_draw_opacity, alpha, places=8)
                                    self.assertAlmostEqual(layer.scale_x, squeeze, places=8)
                                    self.assertEqual(layer.opacity, 1)
                                    owner = int(seconds >= 3)
                                    self.assertEqual(layer.asset, native.assets[owner].index)
                                    self.assertEqual(layer.media_time, round((seconds-3*owner)*10_000_000))
                                    self.assertEqual(item.source.to_dict(), qt_saved)
                                    self.assertEqual((item.x(), item.y(), item.scale(), item.rotation(),
                                                      item.opacity(), item.transform()), initial)
                                    self.assertEqual(source.to_dict(), saved)
                        finally:
                            item.release_video_decoder()
                            scene.removeItem(item)

    def test_custom_video_motion_holds_intro_and_composes_preset_exit(self):
        from app.animation.custom_motion import CustomMotion, MotionPoint, source_motion
        from app.renderer.native_project_video import video_edge_pose, placement_for, video_scale_keyframe_reason
        from app.animation.custom_motion_render import CustomMotionRenderBinding
        from app.animation.curves import AnimationPose

        with TemporaryDirectory() as directory:
            path = Path(directory) / "clip.mp4"
            path.touch()
            project = project_for_video(path, "unused.wav")
            source = project.sources[1]
            source.video_speed = 1
            source.animation_in = "custom"
            source.animation_out = "slide_right"
            source.animation_in_duration = source.animation_out_duration = .5
            source.custom_intro_keyframes = CustomMotion((
                MotionPoint(0, dx=-20, scale=.5, opacity=0, interpolation="linear"),
                MotionPoint(1, dx=20, dy=8, scale=1.1, rotation=30, opacity=.8),
            )).set_field_enabled("dy", False)
            source.keyframes = KeyframeAnimation(global_curves={
                "opacity":[Keyframe(.25,.5,"linear"),Keyframe(2.25,.5,"linear")],
                "scale":[Keyframe(.25,10,"linear"),Keyframe(2.25,10,"linear")],
                "x":[Keyframe(.25,999,"linear")],
                "brightness":[Keyframe(.25,50,"linear")],
            })
            plan = compile_playlist(project.playlist)

            def prepare():
                with (
                    patch("app.renderer.native_project_video._find_ffprobe",return_value=Path("ffprobe")),
                    patch("app.renderer.native_project_video._probe_video",return_value=4.0),
                ):
                    validate_project_for_gpu_capture(project,scale=1,source_policy="dynamic-audio",gpu_video=True)
                    return next(iter(prepare_native_video_sources(project,plan,1.0,None,Event()).values()))

            saved = source.to_dict()
            native = prepare()
            self.assertIsNotNone(native.custom_binding)
            self.assertFalse(native.transform_animated)
            self.assertFalse(native.opacity_animated)
            self.assertEqual((native.layer_at(1).decode_width,native.layer_at(1).decode_height),(240,120))
            self.assertEqual(native.layer_at(1).brightness,source.brightness)
            self.assertEqual(resolved_video_pose(source,1).opacity,source.opacity)
            mid = video_edge_pose(source,.5,custom_binding=native.custom_binding)
            self.assertAlmostEqual(mid.dx,0)
            self.assertAlmostEqual(mid.scale,.8)
            self.assertAlmostEqual(mid.opacity,.4)
            held = video_edge_pose(source,1,custom_binding=native.custom_binding)
            self.assertEqual(held,AnimationPose(dx=20,dy=0,scale=1.1,rotation=30,opacity=.8))
            for t in (.25,.5,.75,1,1.875,2.125,.5):
                expected = native.custom_binding.pose(t)
                if t >= 1.75:
                    expected = source_motion(source,(t-1.75)/.5,False).combined(expected)
                layer = native.layer_at(t)
                self.assertEqual((layer.decode_width,layer.decode_height),(240,120))
                self.assertAlmostEqual(layer.frame_draw_opacity,source.opacity*expected.opacity)
                rect,clip = placement_for(source.x+expected.dx,source.y+expected.dy,
                    source.width,source.height,source.scale*expected.scale,
                    expected.rotation,1,(320,180),source=source)
                self.assertEqual((layer.origin_x,layer.origin_y,layer.content_width,layer.content_height),rect)
                self.assertEqual(layer.clip,clip)
                self.assertEqual(layer.media_time,round((t-.25)*10_000_000))
            self.assertEqual(source.to_dict(),saved)
            # A held Custom intro and a loop are independent; legacy opacity
            # remains inactive and the decoder is not resized.
            from app.animation.curves import source_loop_pose
            source.loop_motion = "blink"
            source.loop_motion_period = 2.0
            source.loop_motion_amount = 1.0
            native = prepare()
            for t in (.5, 1.0, 1.875, .5):
                edge_pose = video_edge_pose(source, t, custom_binding=native.custom_binding)
                idle_pose = source_loop_pose(source, t, 0.0, None)
                layer = native.layer_at(t)
                self.assertAlmostEqual(layer.frame_draw_opacity,
                                       source.opacity * edge_pose.opacity * idle_pose.opacity)
                self.assertEqual((layer.decode_width, layer.decode_height), (240, 120))
            source.loop_motion = "none"
            source.animation_out = "custom"
            source.custom_outro_keyframes = CustomMotion((
                MotionPoint(0,dx=20,scale=1.1,rotation=30,opacity=.8,interpolation="linear"),
                MotionPoint(1,dx=40,scale=.6,rotation=60,opacity=0),
            ))
            native = prepare()
            outro = video_edge_pose(source,2,custom_binding=native.custom_binding)
            self.assertAlmostEqual(outro.dx,30)
            self.assertAlmostEqual(outro.scale,.85)
            self.assertAlmostEqual(outro.opacity,.4)
            self.assertAlmostEqual(native.layer_at(2).frame_draw_opacity,.4)
            with self.assertRaisesRegex(Exception,"compiled binding"):
                video_edge_pose(source,1)
            # Turning off Custom restores the saved legacy keys, including
            # unsupported fields, instead of deleting or silently accepting them.
            source.animation_in = source.animation_out = "none"
            self.assertEqual(resolved_video_pose(source,1).opacity,.5)
            self.assertEqual(resolved_video_pose(source,1).scale,10)
            with self.assertRaises(TimelineValidationError):
                validate_project_for_gpu_capture(project,scale=1,source_policy="dynamic-audio",gpu_video=True)
            source.animation_in = "custom"
            source.custom_intro_keyframes = CustomMotion((
                MotionPoint(0,scale=1), MotionPoint(1,scale=10),
            ))
            source.width = 640
            self.assertIsNotNone(video_scale_keyframe_reason(source,1))
            with self.assertRaises(TimelineValidationError):
                validate_project_for_gpu_capture(project,scale=1,source_policy="dynamic-audio",gpu_video=True)

    def test_custom_track_video_restarts_binding_at_each_track(self):
        from app.animation.custom_motion import CustomMotion, MotionPoint
        from app.renderer.native_project_support import resolve_project_frame
        from app.renderer.native_project_video import video_edge_pose
        with TemporaryDirectory() as directory:
            path = Path(directory) / "clip.mp4"
            path.touch()
            project = project_for_video(path,"unused.wav")
            project.playlist.append(PlaylistTrack("second.wav","Second",duration_seconds=2.5))
            source = project.sources[1]
            source.timeline_start = source.timeline_duration = 0
            source.animation_in = "custom"
            source.animation_in_duration = .5
            source.custom_intro_keyframes = CustomMotion((
                MotionPoint(0,dx=-20,opacity=0,interpolation="linear"),
                MotionPoint(1,dx=10,opacity=1),
            ))
            plan = compile_playlist(project.playlist)
            with (
                patch("app.renderer.native_project_video._find_ffprobe",return_value=Path("ffprobe")),
                patch("app.renderer.native_project_video._probe_video",return_value=6.0),
            ):
                native, = prepare_native_video_sources(project,plan,1.0,None,Event()).values()
            for t,dx,alpha in ((0,-20,0),(.25,-5,.5),(1,10,1),(2.5,-20,0),(2.75,-5,.5),(3.5,10,1)):
                state = resolve_project_frame(project,t,plan=plan)
                pose = video_edge_pose(source,t,state,custom_binding=native.custom_binding)
                self.assertAlmostEqual(pose.dx,dx)
                self.assertAlmostEqual(pose.opacity,alpha)
                layer = native.layer_at(t,state["track"].id,state["track_elapsed_seconds"],frame_state=state)
                self.assertAlmostEqual(layer.frame_draw_opacity,alpha)

    def test_video_flip_preserves_local_geometry_and_matches_qt_transform(self):
        from app.animation.custom_motion import source_motion
        from PySide6.QtGui import QTransform
        from PySide6.QtWidgets import QGraphicsRectItem
        from app.renderer.native_project_video import placement_for
        with TemporaryDirectory() as directory:
            path = Path(directory) / "clip.mp4"
            path.touch()
            project = project_for_video(path, "unused.wav")
            source = project.sources[1]
            source.animation_in = source.animation_out = "flip"
            source.animation_in_duration = source.animation_out_duration = .5
            source.video_speed = 1
            source.frame_width = 6
            source.shadow.enabled = True
            source.shadow.offset_x = 16
            source.shadow.offset_y = -8
            source.shadow.blur_radius = 0
            source.mask_shape = "circle"
            source.blur = 4
            plan = compile_playlist(project.playlist)
            for rotation in (0,90,35):
                source.rotation = rotation
                with (
                    patch("app.renderer.native_project_video._find_ffprobe",return_value=Path("ffprobe")),
                    patch("app.renderer.native_project_video._probe_video",return_value=(4.0,(240,120))),
                ):
                    validate_project_for_gpu_capture(project,scale=1,source_policy="dynamic-audio",gpu_video=True)
                    video, = prepare_native_video_sources(project,plan,1.0,None,Event()).values()
                for t,progress,entering in ((.25,0,True),(.375,.25,True),(.5,.5,True),(2.125,.75,False)):
                    pose = source_motion(source,progress,entering)
                    layer = replace(video.layer_at(t),stream_key="layer:0")
                    self.assertAlmostEqual(layer.scale_x,pose.scale_x)
                    self.assertEqual((layer.content_width,layer.content_height),(240,120))
                    self.assertEqual((layer.decode_width,layer.decode_height),(240,120))
                    self.assertEqual(layer.media_time,round((t-.25)*10_000_000))
                    self.assertEqual(layer.frame_width,6)
                    item = QGraphicsRectItem(QRectF(0,0,240,120))
                    item.setPos(40,20)
                    item.setTransformOriginPoint(120,60)
                    item.setRotation(rotation)
                    item.setTransform(QTransform().translate(120,0).scale(pose.scale_x,1).translate(-120,0))
                    # Confirm the inverse mapping's order independently of
                    # native clipping and the shader's implementation.
                    from PySide6.QtCore import QPointF
                    from math import cos,sin,radians
                    for x,y in ((0,0),(240,0),(120,60),(240,120)):
                        point = item.mapToScene(QPointF(x,y))
                        angle = radians(rotation)
                        self.assertAlmostEqual(point.x(),160+pose.scale_x*((x-120)*cos(angle)-(y-60)*sin(angle)),places=5)
                        self.assertAlmostEqual(point.y(),80+(x-120)*sin(angle)+(y-60)*cos(angle),places=5)
                        if 0 <= point.x() <= 320 and 0 <= point.y() <= 180:
                            self.assertLessEqual(layer.clip[0],point.x()+1e-5)
                            self.assertGreaterEqual(layer.clip[2],point.x()-1e-5)
                    base = NativeCanvasBgraLayer("base",320,180,bytes(320*180*4))
                    command = json.loads(list(frame_chunks(NativeCanvasFrame(320,180,(base,layer),5),
                        0,reuse_state=FrameReuseState(),v3_wire=True))[1])["layers"][1]
                    self.assertEqual(command["scale_x"],layer.scale_x)
                    for invalid in (0,-1,1.01,float("nan")):
                        with self.assertRaises(ValueError):
                            replace(layer,scale_x=invalid)
            self.assertEqual(video.layer_at(1).scale_x,1)

    def test_video_track_edges_use_compiled_frame_state(self):
        from app.renderer.native_project_support import resolve_project_frame
        from app.renderer.native_project_video import video_edge_pose
        from app.animation.custom_motion import source_motion
        with TemporaryDirectory() as directory:
            path = Path(directory) / "clip.mp4"
            path.touch()
            project = project_for_video(path, "unused.wav")
            source = project.sources[1]
            source.timeline_start = source.timeline_duration = 0
            source.animation_in,source.animation_out = "fade","slide_right"
            source.animation_in_duration = source.animation_out_duration = .5
            source.video_speed = 1
            plan = compile_playlist(project.playlist)
            with (
                patch("app.renderer.native_project_video._find_ffprobe",return_value=Path("ffprobe")),
                patch("app.renderer.native_project_video._probe_video",return_value=4.0),
            ):
                validate_project_for_gpu_capture(project,scale=1,source_policy="dynamic-audio",gpu_video=True)
                video, = prepare_native_video_sources(project,plan,1.0,None,Event()).values()
            for seconds,phase,progress in ((0,"in",0),(.25,"in",.5),(2.25,"out",.5)):
                state = resolve_project_frame(project,seconds,plan=plan)
                expected = source_motion(source,progress,phase=="in")
                self.assertEqual(video_edge_pose(source,seconds,state),expected)
                layer = video.layer_at(seconds,state["track"].id,state["track_elapsed_seconds"],frame_state=state)
                self.assertAlmostEqual(layer.frame_draw_opacity,expected.opacity)
                self.assertEqual((layer.decode_width,layer.decode_height),(240,120))
            with self.assertRaisesRegex(Exception,"compiled frame state"):
                video.layer_at(.25)

    def test_mixed_video_edges_follow_visual_handover_and_keep_media_clock(self):
        from app.animation.curves import AnimationPose
        from app.animation.custom_motion import source_motion
        from app.renderer.native_project_support import resolve_project_frame, validate_mix_plan
        from app.renderer.native_project_video import video_edge_pose
        from app.timeline.models import TransitionType
        from app.timeline.render_plan import (
            AudioRenderClip, AudioRenderPlan, AudioRenderTransition, CompiledRenderPlan,
            TempoRamp, build_presentation_and_metadata, visual_segments,
        )
        with TemporaryDirectory() as directory:
            root = Path(directory)
            tracks = []
            for name in ("a", "b"):
                audio, video = root / f"{name}.wav", root / f"{name}.mp4"
                audio.touch()
                video.touch()
                tracks.append(PlaylistTrack(str(audio), name, duration_seconds=4,
                                            video_paths=[str(video)]))
            project = project_for_video(root / "a.mp4", root / "a.wav")
            project.playlist = tracks
            source = project.sources[1]
            source.timeline_start = source.timeline_duration = 0
            source.video_timing_mode = "track"
            source.video_speed = 1
            source.video_repeat_mode = "once"
            source.animation_in, source.animation_out = "flip", "fade"
            source.animation_in_duration = source.animation_out_duration = .25
            source.opacity = .8
            project.settings.crossfade_seconds = 2
            crossfade = compile_crossfade(tracks, 2)
            first, second = tracks
            outgoing = AudioRenderClip(f"automix:{first.id}", first.id, 0, .25, 4)
            incoming = AudioRenderClip(f"automix:{second.id}", second.id,
                                       outgoing.timeline_end - 2, .5, 4,
                                       tempo_ramp=TempoRamp(1, 2, 1.2, steps=2))
            clips = (outgoing, incoming)
            transition = AudioRenderTransition(outgoing.clip_id, incoming.clip_id,
                                               incoming.timeline_start, 2,
                                               TransitionType.EQUAL_POWER)
            presentation, metadata, duration = build_presentation_and_metadata(clips)
            automix = CompiledRenderPlan(AudioRenderPlan(clips, (transition,)),
                                         presentation, metadata, duration)
            for mode, plan in (("crossfade", crossfade), ("automix", automix)):
                project.settings.transition_mode = mode
                validate_mix_plan(project, plan)
                segments = visual_segments(plan)
                handover = segments[1].start
                self.assertEqual(segments[0].end, handover)
                for fit in (False, True):
                    source.animation_fit_mix = fit
                    saved = source.to_dict()
                    with (
                        self.subTest(mode=mode, fit=fit),
                        patch("app.renderer.native_project_video._find_ffprobe", return_value=Path("ffprobe")),
                        patch("app.renderer.native_project_video._probe_video", return_value=10.0),
                    ):
                        validate_project_for_gpu_capture(
                            project, scale=1, source_policy="dynamic-audio", gpu_video=True,
                        )
                        native, = prepare_native_video_sources(project, plan, 1.0, None, Event()).values()
                        span = 1.0 if fit else .25
                        samples = (
                            (handover - span - .125, None, 1),
                            (handover - span / 2, "out", .5),
                            (handover, "in", 0),
                            (handover + span / 2, "in", .5),
                            (handover + span + .125, None, 1),
                            (handover - span / 2, "out", .5),
                        )
                        for seconds, phase, progress in samples:
                            state = resolve_project_frame(project, seconds, plan=plan)
                            expected = (source_motion(source, progress, phase == "in")
                                        if phase else AnimationPose())
                            pose = video_edge_pose(source, seconds, state)
                            self.assertAlmostEqual(pose.opacity, expected.opacity)
                            self.assertAlmostEqual(pose.scale_x, expected.scale_x)
                            owner = int(seconds >= handover)
                            self.assertEqual(state["track"].id, tracks[owner].id)
                            self.assertAlmostEqual(state["track_elapsed_seconds"],
                                                   plan.presentation.windows[owner].source_at(seconds))
                            layer = native.layer_at(seconds, state["track"].id,
                                                    state["track_elapsed_seconds"], frame_state=state)
                            self.assertAlmostEqual(layer.frame_draw_opacity, .8 * expected.opacity)
                            self.assertAlmostEqual(layer.scale_x, expected.scale_x)
                            self.assertEqual(layer.asset, native.assets[owner].index)
                            self.assertEqual(layer.media_time, round((seconds - segments[owner].start) * 10_000_000))
                            self.assertEqual((layer.decode_width, layer.decode_height), (240, 120))
                        self.assertEqual(source.to_dict(), saved)

                # The shared Custom binding also uses visual-owner windows.
                # A held intro must compose with the outgoing preset, and
                # reset at the incoming track's exact handover.
                from app.animation.custom_motion import CustomMotion, MotionPoint
                source.animation_in = "custom"
                source.animation_fit_mix = True
                source.custom_intro_keyframes = CustomMotion((
                    MotionPoint(0, dx=-12, opacity=0, interpolation="linear"),
                    MotionPoint(1, dx=12, opacity=.8),
                ))
                with (
                    patch("app.renderer.native_project_video._find_ffprobe", return_value=Path("ffprobe")),
                    patch("app.renderer.native_project_video._probe_video", return_value=10.0),
                ):
                    native, = prepare_native_video_sources(project, plan, 1.0, None, Event()).values()
                for seconds, dx, opacity in (
                    (handover - .5, 12, .8 * source_motion(source, .5, False).opacity),
                    (handover, -12, 0),
                    (handover + .5, 0, .4),
                    (handover + 1.125, 12, .8),
                ):
                    state = resolve_project_frame(project, seconds, plan=plan)
                    pose = video_edge_pose(source, seconds, state, custom_binding=native.custom_binding)
                    self.assertAlmostEqual(pose.dx, dx)
                    self.assertAlmostEqual(pose.opacity, opacity)
                    layer = native.layer_at(seconds, state["track"].id,
                                            state["track_elapsed_seconds"], frame_state=state)
                    self.assertAlmostEqual(layer.frame_draw_opacity, source.opacity * opacity)
                source.animation_in = "flip"
                source.custom_intro_keyframes = None

    def test_video_project_package_roundtrip_preserves_cfr_commands(self):
        from app.animation.custom_motion import CustomMotion, MotionPoint
        from app.renderer.native_project_support import resolve_project_frame
        from app.services.project_service import ProjectService, ProjectError
        from app.services.autosave_service import AutosaveService
        from app.models.project import CURRENT_VERSION
        import zipfile

        with TemporaryDirectory() as directory:
            root = Path(directory)
            tracks = []
            for name in ("a", "b"):
                audio, video = root / f"{name}.wav", root / f"{name}.mp4"
                audio.write_bytes(("audio-" + name).encode())
                video.write_bytes(("video-" + name).encode())
                tracks.append(PlaylistTrack(str(audio), name, duration_seconds=4,
                                            video_paths=[str(video)]))
            project = project_for_video(root / "a.mp4", root / "a.wav")
            project.playlist = tracks
            project.settings.transition_mode = "crossfade"
            project.settings.crossfade_seconds = 2
            source = project.sources[1]
            source.timeline_start = source.timeline_duration = 0
            source.video_timing_mode = "track"
            source.video_repeat_mode = "once"
            source.video_speed = 1
            source.image_fit_mode = "cover"
            source.mask_shape = "heart"
            source.blur = 6
            source.brightness, source.contrast, source.video_saturation = 15, -20, .65
            source.flip_horizontal = True
            source.rotation = 15
            source.opacity = .75
            source.frame_color = "#80FFFFFF"
            source.frame_width, source.frame_inset = 5, 2
            source.shadow.enabled = True
            source.shadow.color = "#8000FF00"
            source.shadow.opacity = .6
            source.shadow.offset_x, source.shadow.offset_y, source.shadow.blur_radius = 12, 8, 10
            source.animation_in, source.animation_out = "custom", "flip"
            source.animation_in_duration = source.animation_out_duration = .5
            source.animation_fit_mix = True
            source.custom_intro_keyframes = CustomMotion((
                MotionPoint(0, dx=-12, scale=.8, opacity=0, interpolation="linear"),
                MotionPoint(1, dx=12, scale=1.1, rotation=10, opacity=.8),
            ))
            source.keyframes = KeyframeAnimation(global_curves={
                "scale": [Keyframe(0, 10, "linear")],
                "opacity": [Keyframe(0, .1, "linear")],
                "rotation": [Keyframe(0, 90, "linear"), Keyframe(2, -30, "ease_in_out")],
            })
            source.loop_motion = "wobble"
            source.loop_motion_period, source.loop_motion_amount = 1.3, 1.5
            base = NativeCanvasBgraLayer("base", 320, 180, bytes(320 * 180 * 4))

            def probe(_probe, path, _cancel, *, filter_box):
                # Embedded assets may receive a new filename. Identify the
                # original fixture by bytes, not by its extracted filename.
                self.assertEqual(filter_box, (240, 120))
                return 10.0, (240, 120) if path.read_bytes() == b"video-a" else (120, 120)

            def commands(document):
                plan = compile_crossfade(document.playlist, 2)
                validate_project_for_gpu_capture(
                    document, scale=1, source_policy="dynamic-audio", gpu_video=True,
                )
                with patch("app.renderer.native_project_video._find_ffprobe", return_value=Path("ffprobe")), patch(
                    "app.renderer.native_project_video._probe_video", side_effect=probe,
                ):
                    native, = prepare_native_video_sources(document, plan, 1.0, None, Event()).values()
                result = []
                for fps in (30, 60, 120):
                    reuse = FrameReuseState()
                    indexes = sorted({round(t * fps) for t in (2, 2.5, 3, 3.5, 4)}
                                     | {3 * fps - 1, 3 * fps + 1})
                    for index in indexes:
                        seconds = index / fps
                        state = resolve_project_frame(document, seconds, plan=plan)
                        layer = replace(native.layer_at(
                            seconds, state["track"].id, state["track_elapsed_seconds"],
                            frame_state=state,
                        ), stream_key="layer:0")
                        chunks = list(frame_chunks(NativeCanvasFrame(320, 180, (base, layer), 5),
                                                   index, reuse_state=reuse, v3_wire=True))
                        result.append(json.loads(chunks[1])["layers"][1])
                return result

            def source_fields(document):
                fields = document.sources[1].to_dict()
                # Paths are intentionally relocated by embedded project load.
                fields.pop("video_paths")
                return fields

            # The fixture must contain only properties supported by the saved
            # keyframe registry. Do not compare an unvalidated in-memory curve
            # against the intentionally normalized loader output.
            self.assertEqual(Source.from_dict(source.to_dict()).keyframes, source.keyframes)
            expected = commands(project)
            self.assertEqual(len(expected), 21)
            self.assertEqual({command["asset"] for command in expected}, {0, 1})
            for mode in ("reference", "embed"):
                with self.subTest(mode=mode):
                    project.settings.content_mode = mode
                    original = project.to_dict()
                    path = ProjectService.save(root / f"{mode}.pvsproj", project)
                    restored = ProjectService.load(path)
                    self.assertEqual(project.to_dict(), original)
                    self.assertEqual(restored.sources[1].keyframes, source.keyframes)
                    for field, value in source_fields(project).items():
                        with self.subTest(field=field):
                            self.assertEqual(source_fields(restored)[field], value)
                    self.assertEqual(restored.settings.transition_mode, "crossfade")
                    self.assertEqual(restored.settings.crossfade_seconds, 2)
                    self.assertEqual([track.id for track in restored.playlist], [track.id for track in tracks])
                    for restored_track, track in zip(restored.playlist, tracks):
                        self.assertEqual(Path(restored_track.file_path).read_bytes(), Path(track.file_path).read_bytes())
                        self.assertEqual([Path(p).read_bytes() for p in restored_track.video_paths],
                                         [Path(p).read_bytes() for p in track.video_paths])
                    self.assertEqual([Path(p).read_bytes() for p in restored.sources[1].video_paths],
                                     [Path(p).read_bytes() for p in source.video_paths])
                    self.assertEqual(commands(restored), expected)
                    again = ProjectService.load(ProjectService.save(root / f"{mode}-again.pvsproj", restored))
                    self.assertEqual(source_fields(again), source_fields(restored))
                    self.assertEqual(commands(again), expected)

            # Synthetic v1 manifest using the historical shared duration
            # instead of the two independent entrance/exit duration fields.
            # Read through the normal package loader, not just from_dict.
            old = root / "legacy-v1.pvsproj"
            with zipfile.ZipFile(root / "reference.pvsproj") as archive, zipfile.ZipFile(old, "w") as legacy:
                for entry in archive.infolist():
                    data = archive.read(entry)
                    if entry.filename == ProjectService.MANIFEST_NAME:
                        manifest = json.loads(data)
                        manifest["version"] = 1
                        video = manifest["sources"][1]
                        video["animation_duration"] = .5
                        video.pop("animation_in_duration")
                        video.pop("animation_out_duration")
                        video["mix_animation_in"] = "fade"
                        video["mix_animation_out"] = "fade"
                        video["mix_animation_duration"] = .2
                        data = json.dumps(manifest, ensure_ascii=False).encode("utf-8")
                    legacy.writestr(entry, data)
            legacy_bytes = old.read_bytes()
            migrated = ProjectService.load(old)
            self.assertEqual(migrated.version, CURRENT_VERSION)
            self.assertEqual(commands(migrated), expected)
            self.assertEqual(source_fields(migrated), source_fields(project))
            self.assertEqual(old.read_bytes(), legacy_bytes)
            migrated_again = ProjectService.load(ProjectService.save(root / "migrated.pvsproj", migrated))
            self.assertEqual(commands(migrated_again), expected)

            # Simulate a crash with unsaved edits and a missing extracted cache.
            # Use a private nonexistent cache tree; never delete a live cache.
            package = root / "embed.pvsproj"
            document, revision = ProjectService.load_with_revision(package)
            package_bytes = package.read_bytes()
            document.sources[1].blur = 9
            document.sources[1].loop_motion = "blink"
            document.playlist[0].title = "Unsaved video edit"
            edited = commands(document)
            self.assertNotEqual(edited, expected)
            edited_fields = source_fields(document)
            missing_root = root / "PlaylistCanvas" / "project-cache" / "missing" / "assets"

            def missing_path(raw):
                return str(missing_root / Path(raw).name)

            document.sources[1].video_paths = [missing_path(p) for p in document.sources[1].video_paths]
            for track in document.playlist:
                track.file_path = missing_path(track.file_path)
                track.video_paths = [missing_path(p) for p in track.video_paths]
            service = AutosaveService(root / "autosave")
            snapshot = service.save(document, package, base_revision=revision)
            saved_bytes = snapshot.path.read_bytes()
            recovered = AutosaveService(root / "autosave").latest_recovery()
            self.assertIsNotNone(recovered)
            self.assertTrue(recovered.dirty)
            self.assertEqual(recovered.base_revision, revision)
            self.assertEqual(recovered.project_path, package.resolve())
            self.assertFalse(Path(recovered.document.sources[1].video_paths[0]).exists())
            with patch.object(ProjectService, "load", wraps=ProjectService.load) as load:
                ProjectService.restore_recovery_media(recovered.document, recovered.project_path, load)
                load.assert_called_once_with(package.resolve())
            self.assertEqual(source_fields(recovered.document), edited_fields)
            self.assertEqual(recovered.document.playlist[0].title, "Unsaved video edit")
            self.assertEqual(commands(recovered.document), edited)
            self.assertEqual([Path(p).read_bytes() for p in recovered.document.sources[1].video_paths],
                             [b"video-a"])
            for index, track in enumerate(recovered.document.playlist):
                name = ("a", "b")[index]
                self.assertEqual(Path(track.file_path).read_bytes(), ("audio-" + name).encode())
                self.assertEqual([Path(p).read_bytes() for p in track.video_paths],
                                 [("video-" + name).encode()])
            # A failed subsequent autosave must not destroy the last usable edit.
            recovered.document.sources[1].blur = 12
            with patch("app.services.autosave_service.os.fsync", side_effect=OSError("disk sync failed")):
                with self.assertRaises(ProjectError):
                    service.save(recovered.document, package, base_revision=revision)
            self.assertEqual(snapshot.path.read_bytes(), saved_bytes)
            self.assertEqual(list(service.directory.glob("*.tmp")), [])
            retry = service.latest_recovery()
            ProjectService.restore_recovery_media(retry.document, retry.project_path, ProjectService.load)
            self.assertEqual(commands(retry.document), edited)
            self.assertEqual(package.read_bytes(), package_bytes)
            self.assertEqual(ProjectService.revision(package), revision)
            self.assertEqual(snapshot.path.read_bytes(), saved_bytes)
            self.assertEqual(commands(ProjectService.load(package)), expected)

    def test_combined_mixed_video_effects_keep_cfr_packet_and_asset_invariants(self):
        from app.animation.curves import source_loop_pose
        from app.animation.custom_motion import CustomMotion, MotionPoint, source_motion
        from app.renderer.native_project_support import resolve_project_frame
        from app.renderer.native_project_video import placement_for, video_scale_keyframe_reason

        with TemporaryDirectory() as directory:
            root = Path(directory)
            tracks = []
            for name in ("a", "b"):
                audio, video = root / f"{name}.wav", root / f"{name}.mp4"
                audio.touch()
                video.touch()
                tracks.append(PlaylistTrack(str(audio), name, duration_seconds=4,
                                            video_paths=[str(video)]))
            project = project_for_video(root / "a.mp4", root / "a.wav")
            project.playlist = tracks
            project.settings.transition_mode = "crossfade"
            project.settings.crossfade_seconds = 2
            source = project.sources[1]
            source.timeline_start = source.timeline_duration = 0
            source.video_timing_mode = "track"
            source.video_repeat_mode = "once"
            source.video_speed = 1
            source.image_fit_mode = "cover"
            source.mask_shape = "heart"
            source.blur = 6
            source.brightness, source.contrast, source.video_saturation = 15, -20, .65
            source.flip_horizontal = True
            source.rotation = 15
            source.opacity = .75
            source.fill_color, source.frame_color = "#204080", "#80FFFFFF"
            source.frame_width, source.frame_inset = 5, 2
            source.shadow.enabled = True
            source.shadow.color = "#8000FF00"
            source.shadow.opacity = .6
            source.shadow.offset_x, source.shadow.offset_y, source.shadow.blur_radius = 12, 8, 10
            source.animation_in, source.animation_out = "custom", "flip"
            source.animation_in_duration = source.animation_out_duration = .5
            source.animation_fit_mix = True
            custom = CustomMotion((
                MotionPoint(0, dx=-12, scale=.8, opacity=0, interpolation="linear"),
                MotionPoint(1, dx=12, scale=1.1, rotation=10, opacity=.8),
            ))
            source.custom_intro_keyframes = custom
            # Stored legacy fields must not alter the active Custom motion.
            source.keyframes = KeyframeAnimation(global_curves={
                "scale": [Keyframe(0, 10, "linear")],
                "opacity": [Keyframe(0, .1, "linear")],
                "brightness": [Keyframe(0, 90, "linear")],
            })
            source.loop_motion_period, source.loop_motion_amount = 1.3, 1.5
            plan = compile_crossfade(tracks, 2)
            base = NativeCanvasBgraLayer("base", 320, 180, bytes(320 * 180 * 4))

            for loop in ("wobble", "blink"):
                source.loop_motion = loop
                saved = source.to_dict()
                def probe(_probe, path, _cancel, *, filter_box):
                    self.assertEqual(filter_box, (240, 120))
                    return 10.0, (240, 120) if path.stem == "a" else (120, 120)
                with (
                    self.subTest(loop=loop),
                    patch("app.renderer.native_project_video._find_ffprobe", return_value=Path("ffprobe")),
                    patch("app.renderer.native_project_video._probe_video", side_effect=probe),
                ):
                    validate_project_for_gpu_capture(
                        project, scale=1, source_policy="dynamic-audio", gpu_video=True,
                    )
                    native, = prepare_native_video_sources(project, plan, 1.0, None, Event()).values()
                self.assertFalse(native.transform_animated)
                self.assertFalse(native.opacity_animated)
                common = {}
                for fps in (30, 60, 120):
                    reuse = FrameReuseState()
                    # Common CFR instants plus the immediately adjacent frames.
                    indexes = sorted({round(t * fps) for t in (2, 2.5, 3, 3.5, 4)}
                                     | {3 * fps - 1, 3 * fps + 1})
                    for index in indexes:
                        seconds = index / fps
                        with self.subTest(loop=loop, fps=fps, index=index):
                            state = resolve_project_frame(project, seconds, plan=plan)
                            idle = source_loop_pose(source, seconds, 0.0, None)
                            if seconds < 3:
                                edge = source_motion(source, seconds - 2, False)
                                expected = edge.combined(custom.at(1)).combined(idle)
                            else:
                                expected = custom.at(min(1, seconds - 3)).combined(idle)
                            layer = replace(native.layer_at(
                                seconds, state["track"].id, state["track_elapsed_seconds"],
                                frame_state=state,
                            ), stream_key="layer:0")
                            owner = int(seconds >= 3)
                            rotation = source.rotation + expected.rotation
                            rect, clip = placement_for(
                                source.x + expected.dx, source.y + expected.dy,
                                source.width, source.height, source.scale * expected.scale,
                                rotation, 1, (320, 180), source=source, scale_x=expected.scale_x,
                            )
                            self.assertEqual((layer.origin_x, layer.origin_y,
                                              layer.content_width, layer.content_height), rect)
                            self.assertEqual(layer.clip, clip)
                            self.assertEqual(layer.asset, native.assets[owner].index)
                            self.assertEqual(layer.media_time, round((seconds - 3 * owner) * 10_000_000))
                            self.assertEqual((layer.decode_width, layer.decode_height),
                                             (240, 120) if owner == 0 else (120, 120))
                            self.assertEqual(layer.opacity, 1)
                            self.assertAlmostEqual(layer.frame_draw_opacity, .75 * expected.opacity)
                            self.assertAlmostEqual(layer.scale_x, expected.scale_x)
                            self.assertAlmostEqual(layer.rotation, rotation)
                            self.assertAlmostEqual(layer.shadow_geometry[0], 12 * expected.scale)
                            self.assertAlmostEqual(layer.shadow_rgba[3], 128 / 255 * .6, places=4)
                            self.assertEqual((layer.blur_radius, layer.mask_shape, layer.crop,
                                              layer.flip_horizontal), (6, "heart", True, True))
                            self.assertEqual((layer.brightness, layer.contrast, layer.saturation),
                                             (15, -20, .65))
                            self.assertGreater(layer.frame_width, 0)
                            chunks = list(frame_chunks(NativeCanvasFrame(320, 180, (base, layer), 5),
                                                       index, reuse_state=reuse, v3_wire=True))
                            command = json.loads(chunks[1])["layers"][1]
                            self.assertEqual((command["kind"], command["bytes"], command["wire_bytes"]),
                                             ("video_source", 0, 0))
                            self.assertEqual(command["media_time"], layer.media_time)
                            self.assertEqual(command["asset"], layer.asset)
                            self.assertEqual(command["mask_shape"], "heart")
                            self.assertEqual(command["blur_radius"], 6)
                            self.assertAlmostEqual(command["frame_draw_opacity"], layer.frame_draw_opacity)
                            self.assertEqual(command["shadow_geometry"], list(layer.shadow_geometry))
                            self.assertEqual(layer, replace(native.layer_at(
                                seconds, state["track"].id, state["track_elapsed_seconds"],
                                frame_state=state,
                            ), stream_key="layer:0"))
                            if seconds in common:
                                self.assertEqual(layer, common[seconds])
                            common[seconds] = layer
                    # A backward seek must reproduce the exact earlier packet.
                    state = resolve_project_frame(project, 2.5, plan=plan)
                    self.assertEqual(replace(native.layer_at(
                        2.5, state["track"].id, state["track_elapsed_seconds"],
                        frame_state=state,
                    ), stream_key="layer:0"), common[2.5])
                self.assertEqual(source.to_dict(), saved)
            source.loop_motion = "pulse"
            source.width = 3840
            self.assertIsNotNone(video_scale_keyframe_reason(source, 1))

    def test_shadow_opacity_is_separate_from_outer_composition_with_or_without_frame(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "clip.mp4"
            path.touch()
            project = project_for_video(path, "unused.wav")
            source = project.sources[1]
            source.shadow.enabled = True
            source.shadow.color = "#8000FF00"
            source.shadow.opacity = .75
            source.fill_color = "#0000FF"
            source.frame_color = "#80FFFFFF"
            source.opacity = .5
            plan = compile_playlist(project.playlist)
            def prepared():
                with (
                    patch("app.renderer.native_project_video._find_ffprobe",return_value=Path("ffprobe")),
                    patch("app.renderer.native_project_video._probe_video",return_value=1.0),
                ):
                    validate_project_for_gpu_capture(project,scale=1,source_policy="dynamic-audio",gpu_video=True)
                    return next(iter(prepare_native_video_sources(project,plan,1.0,None,Event()).values()))
            for stroke in (0,8):
                source.frame_width = stroke
                source.keyframes = KeyframeAnimation()
                layer = replace(prepared().layer_at(.5),stream_key="layer:0")
                self.assertEqual(layer.opacity,1.0)
                self.assertEqual(layer.frame_draw_opacity,.5)
                self.assertEqual(layer.frame_fill_rgba,(0.0,0.0,1.0,1.0))
                self.assertAlmostEqual(layer.shadow_rgba[3],128/255*.75,places=4)
                self.assertEqual(layer.frame_width,stroke)
                base = NativeCanvasBgraLayer("base",320,180,bytes(320*180*4))
                command = json.loads(list(frame_chunks(NativeCanvasFrame(320,180,(base,layer),5),
                    0,reuse_state=FrameReuseState(),v3_wire=True))[1])["layers"][1]
                self.assertEqual(command["opacity"],1.0)
                self.assertEqual(command["frame_draw_opacity"],.5)
                self.assertEqual(command["shadow_rgba"],list(layer.shadow_rgba))
                with self.assertRaises(ValueError):
                    replace(layer,opacity=.5)
                source.keyframes = KeyframeAnimation(global_curves={"opacity":[
                    Keyframe(.25,1.0,"linear"),Keyframe(1.25,0.0,"linear")]})
                animated = prepared()
                for t,alpha in ((.25,1.0),(.75,.5),(1.25,0.0),(.75,.5)):
                    pose = animated.layer_at(t)
                    self.assertEqual(pose.opacity,1.0)
                    self.assertAlmostEqual(pose.frame_draw_opacity,alpha)
                    self.assertEqual(pose.shadow_rgba,layer.shadow_rgba)
                    self.assertEqual(pose.clip,layer.clip)
                    self.assertEqual((pose.decode_width,pose.decode_height),(240,120))
            source.gradient.enabled = True
            with self.assertRaises(TimelineValidationError):
                validate_project_for_gpu_capture(project,scale=1,source_policy="dynamic-audio",gpu_video=True)
            source.gradient.enabled = False
            source.shadow.personal_color_enabled = True
            with self.assertRaises(TimelineValidationError):
                validate_project_for_gpu_capture(project,scale=1,source_policy="dynamic-audio",gpu_video=True)

    def test_blurred_scale_keyframes_keep_base_filter_extent_and_media_clock(self):
        from app.animation.keyframes import evaluate, resolved_source
        from app.renderer.native_project_video import blur_filter_box

        with TemporaryDirectory() as directory:
            path = Path(directory) / "clip.mp4"
            path.touch()
            project = project_for_video(path, "unused.wav")
            source = project.sources[1]
            source.blur, source.brightness = 12, 20
            source.video_speed = 1.0
            source.scale = 1.0
            track_id = project.playlist[0].id
            curves = {"scale": [Keyframe(.25,.75,"linear"),Keyframe(1.25,1.25,"linear")]}
            plan = compile_playlist(project.playlist)
            for fit in ("stretch","cover"):
                source.image_fit_mode = fit
                for animation in (
                    KeyframeAnimation(global_curves=curves),
                    KeyframeAnimation(mode="single_track", target_track_id=track_id,
                                      single_track_curves={track_id:curves}),
                    KeyframeAnimation(mode="per_track", per_track_curves={track_id:curves}),
                ):
                    source.keyframes = animation
                    with (
                        self.subTest(fit=fit,mode=animation.mode),
                        patch("app.renderer.native_project_video._find_ffprobe", return_value=Path("ffprobe")),
                        patch("app.renderer.native_project_video._probe_video", return_value=(2.0,(240,120))) as probe,
                    ):
                        validate_project_for_gpu_capture(project,scale=1,source_policy="dynamic-audio",gpu_video=True)
                        video, = prepare_native_video_sources(project,plan,1.0,None,Event()).values()
                    probe.assert_called_once_with(Path("ffprobe"),path.resolve(),unittest.mock.ANY,filter_box=(240,120))
                    for seconds,width in ((.25,180),(.75,240),(1.25,300),(.75,240)):
                        values = evaluate(source,seconds,track_id,seconds)
                        preview_source = resolved_source(source,values)
                        self.assertEqual(preview_source.scale,1.0)
                        self.assertEqual(blur_filter_box(preview_source,1.0),(240,120))
                        layer = video.layer_at(seconds,track_id,seconds)
                        self.assertEqual((layer.decode_width,layer.decode_height),(240,120))
                        self.assertEqual(layer.content_width,width)
                        self.assertEqual(layer.content_height,width//2)
                        self.assertEqual(layer.crop,fit=="cover")
                        self.assertEqual(layer.blur_radius,12)
                        self.assertEqual(layer.media_time,round((seconds-.25)*10_000_000))
                    if animation.mode != "global":
                        inactive = video.layer_at(.75,"different-track",None)
                        self.assertEqual((inactive.content_width,inactive.content_height),(240,120))
                    # Non-integral animation poses may produce odd display
                    # widths; the fixed decoder dimensions stay even.
                    odd = video.layer_at(.825,track_id,.825)
                    self.assertEqual(odd.content_width,249)
                    self.assertEqual((odd.decode_width,odd.decode_height),(240,120))
                    for fps in (24,30,60,120):
                        time = 1.0 + 1/fps
                        forward = video.layer_at(time,track_id,time)
                        video.layer_at(.25,track_id,.25)
                        self.assertEqual(forward,video.layer_at(time,track_id,time))
                    self.assertEqual(source.scale,1.0)

    def test_blur_filter_extent_is_per_asset_even_when_display_is_shared(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            first, second = root / "wide.mp4", root / "portrait.mp4"
            first.touch()
            second.touch()
            project = project_for_video(first, "unused.wav")
            source = project.sources[1]
            source.video_paths = [str(first), str(second)]
            source.video_repeat_mode = "sequence"
            source.video_speed = 1.0
            source.blur = 12
            plan = compile_playlist(project.playlist)
            def probe(_ffprobe, path, _cancel, *, filter_box):
                self.assertEqual(filter_box, (240,120))
                return 1.0, ((240,120) if path == first.resolve() else (60,120))
            with (
                patch("app.renderer.native_project_video._find_ffprobe", return_value=Path("ffprobe")),
                patch("app.renderer.native_project_video._probe_video", side_effect=probe),
            ):
                video, = prepare_native_video_sources(project, plan, 1.0, None, Event()).values()
            a, b = video.layer_at(.5), video.layer_at(1.5)
            self.assertNotEqual(a.asset, b.asset)
            self.assertEqual((a.decode_width,a.decode_height), (240,120))
            self.assertEqual((b.decode_width,b.decode_height), (60,120))
            self.assertEqual((a.content_width,a.content_height), (b.content_width,b.content_height))
            self.assertEqual((b.content_width,b.content_height), (240,120))

    def test_all_video_masks_are_forwarded_without_pixel_payload(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "clip.mp4"
            path.touch()
            project = project_for_video(path, "unused.wav")
            source = project.sources[1]
            plan = compile_playlist(project.playlist)
            for shape in ("none", "circle", "pill", "diamond", "triangle", "arch", "hexagon", "star", "heart"):
                with self.subTest(shape=shape):
                    source.mask_shape = shape
                    with (
                        patch("app.renderer.native_project_video._find_ffprobe", return_value=Path("ffprobe")),
                        patch("app.renderer.native_project_video._probe_video", return_value=1.0),
                    ):
                        validate_project_for_gpu_capture(project, scale=1, source_policy="dynamic-audio", gpu_video=True)
                        video, = prepare_native_video_sources(project, plan, 1.0, None, Event()).values()
                    layer = replace(video.layer_at(0.5), stream_key="layer:0")
                    self.assertEqual(layer.mask_shape, shape)
                    self.assertEqual(layer.payload_bytes, 0)
                    base = NativeCanvasBgraLayer("base", 320, 180, bytes(320 * 180 * 4))
                    frame = NativeCanvasFrame(320, 180, (base, layer), 5)
                    manifest = json.loads(list(frame_chunks(frame, 0, reuse_state=FrameReuseState(), v3_wire=True))[1])
                    self.assertEqual(manifest["layers"][1]["mask_shape"], shape)
            for shape in ("ellipse", "unknown"):
                source.mask_shape = shape
                with self.assertRaises(TimelineValidationError):
                    validate_project_for_gpu_capture(project, scale=1, source_policy="dynamic-audio", gpu_video=True)

    def test_video_packets_keep_commands_and_send_no_video_pixels(self):
        base = NativeCanvasBgraLayer("base", 64, 64, bytes([0, 0, 0, 255]) * 64 * 64)
        video = NativeCanvasVideoLayer("layer:0", 1, 1, b"", clip=(2, 4, 62, 60),
                                       asset=1, media_time=0, crop=True, border_radius=3, saturation=.6)
        with self.assertRaises(ValueError):
            NativeCanvasFrame(64, 64, (base, video), 4)
        reuse = FrameReuseState()
        for i, timestamp in enumerate((0, 100, None)):
            frame = NativeCanvasFrame(64, 64, (base, replace(video, media_time=timestamp)), 5)
            chunks = list(frame_chunks(frame, i, reuse_state=reuse, v3_wire=True))
            self.assertEqual(HEADER.unpack(chunks[0])[-1], len(base.pixels) if i == 0 else 0)
            command = json.loads(chunks[1])["layers"][1]
            self.assertEqual((command["kind"], command["bytes"], command["wire_bytes"], command["media_time"]),
                             ("video_source", 0, 0, timestamp))
            self.assertEqual((command["brightness"], command["contrast"], command["rotation"]), (0, 0, 0))
            self.assertEqual((command["origin_x"], command["content_width"], command["content_height"]), (2, 60, 56))
            self.assertEqual((command["decode_width"], command["decode_height"]), (60, 56))

    @unittest.skipUnless(WORKER and shutil.which("ffmpeg"), "Set PLAYLIST_NATIVE_VIDEO_WORKER for actual DXVA/NVENC")
    def test_real_gpu_video_cancel_releases_staging_and_allows_retry(self):
        from app.renderer.ffmpeg_renderer import RenderCancelledError
        app = QApplication.instance() or QApplication([])
        if not QFontDatabase.families():
            self.skipTest("Run the GPU export test with the Windows Qt platform")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            video, audio, output = root / "video.mp4", root / "audio.wav", root / "retry.mp4"

            def ffmpeg(*args):
                return subprocess.run(["ffmpeg", "-v", "error", "-nostdin", *args],
                    check=True, capture_output=True, timeout=120).stdout

            ffmpeg("-f", "lavfi", "-i", "color=red:s=160x80:r=30:d=2",
                   "-c:v", "libx264", "-bf", "0", "-g", "1", "-pix_fmt", "yuv420p",
                   "-colorspace", "bt709", str(video))
            ffmpeg("-f", "lavfi", "-i", "sine=f=440:r=48000:d=2", str(audio))
            project = ProjectDocument(canvas=CanvasSettings(320, 180),
                playlist=[PlaylistTrack(str(audio), "Tone", duration_seconds=2)],
                sources=[
                    Source(SourceType.BACKGROUND, "Canvas", width=320, height=180,
                           fill_color="#14233f", z_index=0),
                    Source(SourceType.VIDEO, "Video", x=80, y=50, width=160, height=80,
                           video_paths=[str(video)], image_fit_mode="stretch", z_index=1,
                           blur=4, mask_shape="circle"),
                ])
            source = project.sources[1]
            saved = source.to_dict()
            cancel = Event()
            accepted, owned = [], []

            def progress(done, total):
                accepted.append(done)
                if done >= 5:
                    cancel.set()

            def storage(stage, directory):
                if stage in ("audio", "render"):
                    owned.append(Path(directory))

            options = replace(NativeGpuOptimizations.for_profile("automatic"), gpu_video=True)
            with self.assertRaises(RenderCancelledError):
                export_project_document(project, output, native_exe=Path(WORKER), encoder_selection="nvenc", fps=30, scale=1,
                    cancel_event=cancel, progress_callback=progress,
                    storage_path_callback=storage, optimizations=options)
            self.assertGreaterEqual(max(accepted, default=0), 5)
            self.assertFalse(output.exists())
            self.assertEqual(len(set(owned)), 2)
            self.assertTrue(all(not path.exists() for path in owned))
            self.assertTrue(video.is_file())
            self.assertTrue(audio.is_file())
            self.assertEqual(source.to_dict(), saved)

            # A new job must not inherit cancelled state or stale decoder/cache
            # resources from the preceding worker.
            result = export_project_document(project, output, native_exe=Path(WORKER), encoder_selection="nvenc",
                fps=30, scale=1, cancel_event=Event(), optimizations=options)
            self.assertEqual(result.native_report["d3d11_video_sources"]["composited_frames"], 60)
            scratch = result.native_report["d3d11_video_blur_scratch"]
            self.assertGreater(scratch["texture_allocations"], 0)
            self.assertEqual(scratch["texture_allocations"], scratch["texture_releases"])
            self.assertEqual(scratch["retained_bytes_at_finish_estimate"], 0)
            pixels = np.frombuffer(ffmpeg("-i", str(output), "-map", "0:v:0",
                "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1"),
                dtype=np.uint8).reshape(-1, 180, 320, 3)
            self.assertEqual(len(pixels), 60)
            self.assertTrue(np.all(pixels[:, 90, 160, 0].astype(int) >
                                   pixels[:, 90, 160, 2].astype(int) + 40))


    @unittest.skipUnless(WORKER and shutil.which("ffmpeg"), "Set PLAYLIST_NATIVE_VIDEO_WORKER for actual DXVA/NVENC")
    def test_real_gpu_export_preserves_repeat_z_order_mask_and_audio(self):
        self._check_real_gpu_export("loop_one")

    @unittest.skipUnless(WORKER and shutil.which("ffmpeg"), "Set PLAYLIST_NATIVE_VIDEO_WORKER for actual DXVA/NVENC")
    def test_real_gpu_export_ends_after_two_single_asset_cycles(self):
        self._check_real_gpu_export("sequence")

    @unittest.skipUnless(WORKER and shutil.which("ffmpeg"), "Set PLAYLIST_NATIVE_VIDEO_WORKER for actual DXVA/NVENC")
    def test_real_gpu_export_accepts_mov_and_m4v_sources(self):
        for extension in ("mov", "m4v"):
            with self.subTest(extension=extension):
                self._check_real_gpu_export("sequence", extension=extension)

    def _check_real_gpu_export(self, mode, *, extension="mp4"):
        app = QApplication.instance() or QApplication([])
        if not QFontDatabase.families():
            self.skipTest("Run the GPU export test with the Windows Qt platform")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            video, audio, output = (root / name for name in (f"video.{extension}", "audio.wav", "gpu.mp4"))

            def ffmpeg(*args):
                return subprocess.run(["ffmpeg", "-v", "error", "-nostdin", *args], check=True,
                                      capture_output=True, timeout=45).stdout

            ffmpeg("-f", "lavfi", "-i", "color=red:s=320x180:r=20:d=0.5",
                   "-f", "lavfi", "-i", "color=green:s=320x180:r=20:d=0.5",
                   "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0",
                   "-c:v", "libx264", "-g", "10", "-bf", "2", "-colorspace", "bt709",
                   "-f", "mov" if extension == "mov" else "mp4", str(video))
            ffmpeg("-f", "lavfi", "-i", "sine=f=550:r=48000:d=2.5", str(audio))
            project = project_for_video(video, audio)
            project.sources[1].video_repeat_mode = mode
            project.sources[1].video_cycle_count = 2
            project.sources[1].border_radius = 15
            project.sources[1].video_saturation = .85
            result = export_project_document(
                project, output, native_exe=Path(WORKER), encoder_selection="nvenc", fps=20, scale=1,
                optimizations=replace(NativeGpuOptimizations.for_profile("automatic"), gpu_video=True),
            )
            report = result.native_report["d3d11_video_sources"]
            self.assertEqual(report["composited_frames"], 32 if mode == "sequence" else 40)
            self.assertEqual((report["cpu_pixel_bytes"], report["cpu_readbacks"]), (0, 0))
            self.assertGreater(report["seeks"], 0)
            decoded = np.frombuffer(ffmpeg("-i", str(output), "-map", "0:v:0", "-pix_fmt", "rgb24",
                                           "-f", "rawvideo", "pipe:1"), dtype=np.uint8).reshape(-1, 180, 320, 3)
            self.assertEqual(len(decoded), 50)
            self.assertGreater(int(decoded[3, 80, 150, 2]), int(decoded[3, 80, 150, 0]))
            self.assertGreater(decoded[7, 80, 150, 0], 140)
            self.assertGreater(decoded[17, 80, 150, 1], 75)
            self.assertGreater(decoded[22, 80, 150, 0], 140)
            if mode == "sequence":
                self.assertGreater(decoded[36, 80, 150, 1], 75)
                self.assertGreater(decoded[37, 80, 150, 2], decoded[37, 80, 150, 0])
            self.assertGreater(decoded[7, 49, 85, 1], 110)
            self.assertGreater(decoded[7, 21, 41, 2], decoded[7, 21, 41, 0])
            self.assertGreater(decoded[46, 80, 150, 2], decoded[46, 80, 150, 0])
            prepared = FFmpegRenderer().prepare_playlist_audio(
                project.playlist, root, RenderSettings(fps=20), transition_mode="none", cancel_event=Event(),
            )
            pcm_args = ("-map", "0:a:0", "-t", "2.5", "-f", "s16le", "pipe:1")
            self.assertEqual(ffmpeg("-i", str(output), *pcm_args), ffmpeg("-i", str(prepared), *pcm_args))

    @unittest.skipUnless(
        WORKER and shutil.which("ffmpeg") and shutil.which("ffprobe")
        and os.getenv("PLAYLIST_NATIVE_VIDEO_STRESS") == "1",
        "Opt in to the 60-second DXVA/NVENC decoder residency stress test",
    )
    def test_real_gpu_long_video_sequence_reports_evictions_and_placement_reuse(self):
        app = QApplication.instance() or QApplication([])
        if not QFontDatabase.families():
            self.skipTest("Run the GPU export test with the Windows Qt platform")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            paths = []
            def ffmpeg(*args):
                return subprocess.run(["ffmpeg", "-v", "error", "-nostdin", *args],
                                      check=True, capture_output=True, timeout=120).stdout
            for index, color in enumerate(("red", "green", "blue", "white", "yellow", "cyan")):
                path = root / f"video-{index}.mp4"
                ffmpeg("-f", "lavfi", "-i", f"color={color}:s=160x80:r=10:d=1",
                       "-c:v", "libx264", "-bf", "0", "-g", "1", "-pix_fmt", "yuv420p",
                       "-colorspace", "bt709", str(path))
                paths.append(str(path))
            audio, output = root / "audio.wav", root / "stress.mp4"
            ffmpeg("-f", "lavfi", "-i", "sine=f=440:r=48000:d=60", str(audio))
            project = ProjectDocument(
                canvas=CanvasSettings(320, 180),
                playlist=[PlaylistTrack(str(audio), "Stress", duration_seconds=60)],
                sources=[
                    Source(SourceType.BACKGROUND, "Canvas", width=320, height=180, z_index=0),
                    Source(SourceType.VIDEO, "Sequence", x=80, y=50, width=160, height=80, z_index=1,
                           video_paths=paths, image_fit_mode="stretch", video_repeat_mode="sequence",
                           video_cycle_unlimited=True, blur=4, mask_shape="circle"),
                ],
            )
            result = export_project_document(
                project, output, native_exe=Path(WORKER), encoder_selection="nvenc", fps=30, scale=1,
                optimizations=replace(NativeGpuOptimizations.for_profile("automatic"), gpu_video=True),
            )
            report = result.native_report["d3d11_video_sources"]
            self.assertEqual(report["composited_frames"], 1800)
            # Each 10 Hz sample covers three 30 Hz frames. Check that the
            # final two frames of each clip still contain the video itself.
            centers = np.frombuffer(ffmpeg(
                "-i", str(output), "-vf", "crop=8:8:156:86,scale=1:1",
                "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1",
            ), dtype=np.uint8).reshape(60, 30, 3)
            palette = centers[:6, 15].astype(float)
            self.assertEqual(len(np.unique(palette, axis=0)), 6)
            for index, clip in enumerate(centers):
                distances = np.linalg.norm(clip[:, None, :] - palette, axis=2)
                np.testing.assert_array_equal(distances.argmin(axis=1), index % 6)
            self.assertEqual((report["cpu_pixel_bytes"], report["cpu_readbacks"]), (0, 0))
            self.assertGreater(report["decoder_opens"], len(paths))
            self.assertGreater(report["decoder_releases"], 0)
            self.assertEqual(report["decoder_configuration_resets"], 0)
            self.assertEqual(report["decoder_opens"],
                             report["decoder_releases"] + report["retained_decoders_at_finish"])
            self.assertLessEqual(report["peak_retained_decoders"], 4)
            self.assertLessEqual(report["peak_open_decoders"], 5)
            self.assertEqual(report["peak_video_output_bgra_bytes_estimate"],
                             report["peak_open_decoders"] * 320 * 180 * 4)
            self.assertGreater(report["retired_decoded_samples"], 0)
            self.assertGreaterEqual(report["decoded_samples"], report["retired_decoded_samples"])
            self.assertGreaterEqual(report["converted_samples"], report["retired_converted_samples"])
            self.assertGreater(report["placement_reuse_hits"], 0)
            self.assertGreater(report["placement_draws"], 0)
            self.assertEqual(report["placement_draws"] + report["placement_reuse_hits"],
                             report["composited_frames"])
            probe = json.loads(subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_frames",
                 "-show_entries", "stream=nb_read_frames", "-of", "json", str(output)],
                check=True, capture_output=True, timeout=120,
            ).stdout)
            self.assertEqual(int(probe["streams"][0]["nb_read_frames"]), 1800)

    @unittest.skipUnless(WORKER and shutil.which("ffmpeg"), "Set PLAYLIST_NATIVE_VIDEO_WORKER for actual DXVA/NVENC")
    def test_real_gpu_export_keeps_three_video_clocks_and_track_changes(self):
        app = QApplication.instance() or QApplication([])
        if not QFontDatabase.families():
            self.skipTest("Run the GPU export test with the Windows Qt platform")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            pace, green, audio = root / "pace.mp4", root / "green.mp4", root / "audio.wav"
            image, output = root / "mark.png", root / "gpu.mp4"

            def ffmpeg(*args):
                return subprocess.run(["ffmpeg", "-v", "error", "-nostdin", *args], check=True,
                                      capture_output=True, timeout=60).stdout

            ffmpeg("-f", "lavfi", "-i", "color=red:s=160x80:r=10:d=0.5",
                   "-f", "lavfi", "-i", "color=blue:s=160x80:r=10:d=0.5",
                   "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0",
                   "-c:v", "libx264", "-bf", "0", "-g", "1", "-colorspace", "bt709", str(pace))
            ffmpeg("-f", "lavfi", "-i", "color=green:s=160x80:r=20:d=1.5",
                   "-c:v", "libx264", "-bf", "0", "-g", "1", "-colorspace", "bt709", str(green))
            ffmpeg("-f", "lavfi", "-i", "color=yellow:s=16x16", "-frames:v", "1", str(image))
            ffmpeg("-f", "lavfi", "-i", "sine=f=440:r=48000:d=1.5", str(audio))
            project = ProjectDocument(
                canvas=CanvasSettings(320, 180),
                playlist=[PlaylistTrack(str(audio), "Song", duration_seconds=1.5)],
                sources=[
                    Source(SourceType.BACKGROUND, "Canvas", width=320, height=180, fill_color="#14233f", z_index=0),
                    Source(SourceType.VIDEO, "Slow", x=8, y=8, width=144, height=72, z_index=1,
                           video_paths=[str(pace)], image_fit_mode="stretch"),
                    Source(SourceType.IMAGE, "Mark", x=8, y=8, width=16, height=16, z_index=2,
                           content_path=str(image)),
                    Source(SourceType.TEXT, "Label", x=180, y=100, width=120, height=28, z_index=2, text="A"),
                    Source(SourceType.VIDEO, "Fast", x=168, y=8, width=144, height=72, z_index=3,
                           video_paths=[str(pace)], image_fit_mode="stretch", video_speed=2),
                    Source(SourceType.VIDEO, "Other file", x=8, y=96, width=144, height=72, z_index=4,
                           video_paths=[str(green)], image_fit_mode="stretch"),
                ],
            )
            result = export_project_document(
                project, output, native_exe=Path(WORKER), encoder_selection="nvenc", fps=20, scale=1,
                optimizations=replace(NativeGpuOptimizations.for_profile("automatic"), gpu_video=True),
            )
            report = result.native_report["d3d11_video_sources"]
            self.assertGreater(report["composited_frames"], 0)
            self.assertEqual((report["cpu_pixel_bytes"], report["cpu_readbacks"]), (0, 0))
            self.assertGreaterEqual(report["peak_open_decoders"], 3)
            decoded = np.frombuffer(ffmpeg("-i", str(output), "-map", "0:v:0", "-pix_fmt", "rgb24",
                                           "-f", "rawvideo", "pipe:1"), dtype=np.uint8).reshape(-1, 180, 320, 3)
            self.assertEqual(len(decoded), 30)
            slow, fast, other = decoded[6, 40, 40], decoded[6, 40, 240], decoded[6, 130, 40]
            self.assertGreater(int(slow[0]), int(slow[2]) + 40)
            self.assertGreater(int(fast[2]), int(fast[0]) + 40)
            self.assertGreater(int(other[1]), int(other[0]) + 40)
            self.assertGreater(int(decoded[0, 40, 240, 0]), int(decoded[0, 40, 240, 2]))
            self.assertGreater(int(decoded[6, 12, 12, 1]), 140)

            red, blue = root / "red.mp4", root / "blue.mp4"
            first, second = root / "first.wav", root / "second.wav"
            switched = root / "tracks.mp4"
            ffmpeg("-f", "lavfi", "-i", "color=red:s=320x180:r=20:d=1",
                   "-c:v", "libx264", "-bf", "0", "-g", "1", "-colorspace", "bt709", str(red))
            ffmpeg("-f", "lavfi", "-i", "color=blue:s=320x180:r=20:d=1",
                   "-c:v", "libx264", "-bf", "0", "-g", "1", "-colorspace", "bt709", str(blue))
            ffmpeg("-f", "lavfi", "-i", "sine=f=330:r=48000:d=1", str(first))
            ffmpeg("-f", "lavfi", "-i", "sine=f=660:r=48000:d=1", str(second))
            track_project = ProjectDocument(
                canvas=CanvasSettings(320, 180),
                playlist=[
                    PlaylistTrack(str(first), "First", duration_seconds=1, start_time_seconds=0,
                                  video_paths=[str(red)]),
                    PlaylistTrack(str(second), "Second", duration_seconds=1, start_time_seconds=1,
                                  video_paths=[str(blue)]),
                ],
                sources=[
                    Source(SourceType.BACKGROUND, "Canvas", width=320, height=180, fill_color="#14233f", z_index=0),
                    Source(SourceType.VIDEO, "Per track", x=40, y=20, width=240, height=120, z_index=1,
                           video_timing_mode="track", image_fit_mode="stretch"),
                ],
            )
            export_project_document(
                track_project, switched, native_exe=Path(WORKER), encoder_selection="nvenc", fps=20, scale=1,
                optimizations=replace(NativeGpuOptimizations.for_profile("automatic"), gpu_video=True),
            )
            frames = np.frombuffer(ffmpeg("-i", str(switched), "-map", "0:v:0", "-pix_fmt", "rgb24",
                                          "-f", "rawvideo", "pipe:1"), dtype=np.uint8).reshape(-1, 180, 320, 3)
            self.assertEqual(len(frames), 40)
            self.assertGreater(int(frames[0, 80, 150, 0]), int(frames[0, 80, 150, 2]) + 40)
            self.assertGreater(int(frames[19, 80, 150, 0]), int(frames[19, 80, 150, 2]) + 40)
            self.assertGreater(int(frames[20, 80, 150, 2]), int(frames[20, 80, 150, 0]) + 40)
            self.assertGreater(int(frames[39, 80, 150, 2]), int(frames[39, 80, 150, 0]) + 40)

    @unittest.skipUnless(WORKER and shutil.which("ffmpeg"), "Set PLAYLIST_NATIVE_VIDEO_WORKER for actual DXVA/NVENC")
    def test_real_gpu_export_changes_pixels_for_brightness_and_rotation(self):
        app = QApplication.instance() or QApplication([])
        if not QFontDatabase.families():
            self.skipTest("Run the GPU export test with the Windows Qt platform")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            gray, split, audio = root / "gray.mp4", root / "split.mp4", root / "audio.wav"

            def ffmpeg(*args):
                return subprocess.run(["ffmpeg", "-v", "error", "-nostdin", *args], check=True,
                                      capture_output=True, timeout=60).stdout

            ffmpeg("-f", "lavfi", "-i", "color=c=0x808080:s=160x80:r=20:d=0.3",
                   "-c:v", "libx264", "-bf", "0", "-g", "1", "-pix_fmt", "yuv420p",
                   "-colorspace", "bt709", "-color_range", "tv", str(gray))
            ffmpeg("-f", "lavfi", "-i", "color=c=red:s=80x80:r=20:d=0.3",
                   "-f", "lavfi", "-i", "color=c=blue:s=80x80:r=20:d=0.3",
                   "-filter_complex", "[0:v][1:v]hstack",
                   "-c:v", "libx264", "-bf", "0", "-g", "1", "-pix_fmt", "yuv420p",
                   "-colorspace", "bt709", "-color_range", "tv", str(split))
            ffmpeg("-f", "lavfi", "-i", "sine=f=440:r=48000:d=0.3", str(audio))

            def export(video, **changes):
                export.count += 1
                output = root / f"out-{export.count}.mp4"
                project = ProjectDocument(
                    canvas=CanvasSettings(320, 180),
                    playlist=[PlaylistTrack(str(audio), "Tone", duration_seconds=0.3)],
                    sources=[
                        Source(SourceType.BACKGROUND, "Canvas", width=320, height=180,
                               fill_color="#14233f", z_index=0),
                        Source(SourceType.VIDEO, "Clip", x=80, y=50, width=160, height=80, z_index=1,
                               video_paths=[str(video)], image_fit_mode="stretch", **changes),
                    ],
                )
                export_project_document(
                    project, output, native_exe=Path(WORKER), encoder_selection="nvenc", fps=20, scale=1,
                    optimizations=replace(NativeGpuOptimizations.for_profile("automatic"), gpu_video=True),
                )
                frames = np.frombuffer(ffmpeg("-i", str(output), "-map", "0:v:0", "-pix_fmt", "rgb24",
                                              "-f", "rawvideo", "pipe:1"), dtype=np.uint8)
                return frames.reshape(-1, 180, 320, 3)

            export.count = 0
            plain = export(gray)
            bright = export(gray, brightness=80)
            # Independent of the exporter: +80 brightness is +0.8 in 0..1 and clips gray to white.
            self.assertLess(int(plain[2, 90, 160].mean()), 180)
            self.assertGreater(int(bright[2, 90, 160].mean()), 220)
            self.assertGreater(int(bright[2, 90, 160].mean()), int(plain[2, 90, 160].mean()) + 40)
            # Contrast -100 pulls every channel toward 128. Red must lose its red channel.
            red = export(split, contrast=-100)
            neutral = export(split)
            self.assertGreater(int(neutral[2, 90, 110, 0]), int(neutral[2, 90, 110, 2]) + 40)
            self.assertLess(abs(int(red[2, 90, 110, 0]) - int(red[2, 90, 110, 1])), 35)
            self.assertLess(int(red[2, 90, 110, 0]), 180)
            turned = export(split, rotation=90)
            # Above the original box is background until a quarter-turn moves the red half there.
            self.assertGreater(int(neutral[2, 40, 160, 2]), int(neutral[2, 40, 160, 0]))
            self.assertGreater(int(turned[2, 40, 160, 0]), int(turned[2, 40, 160, 2]) + 40)
            self.assertGreater(int(neutral[2, 90, 100, 0]), int(neutral[2, 90, 100, 2]) + 40)
            self.assertGreater(int(turned[2, 90, 100, 2]), int(turned[2, 90, 100, 0]))

    @unittest.skipUnless(WORKER and shutil.which("ffmpeg"), "Set PLAYLIST_NATIVE_VIDEO_WORKER for actual DXVA/NVENC")
    def test_real_gpu_export_opacity_keyframes_change_the_frame(self):
        app = QApplication.instance() or QApplication([])
        if not QFontDatabase.families():
            self.skipTest("Run the GPU export test with the Windows Qt platform")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            video, audio, output = root / "red.mp4", root / "audio.wav", root / "fade.mp4"

            def ffmpeg(*args):
                return subprocess.run(["ffmpeg", "-v", "error", "-nostdin", *args], check=True,
                                      capture_output=True, timeout=60).stdout

            ffmpeg("-f", "lavfi", "-i", "color=c=red:s=160x80:r=20:d=0.3",
                   "-c:v", "libx264", "-bf", "0", "-g", "1", "-pix_fmt", "yuv420p",
                   "-colorspace", "bt709", str(video))
            ffmpeg("-f", "lavfi", "-i", "sine=f=440:r=48000:d=0.3", str(audio))
            project = ProjectDocument(
                canvas=CanvasSettings(320, 180),
                playlist=[PlaylistTrack(str(audio), "Tone", duration_seconds=0.3)],
                sources=[
                    Source(SourceType.BACKGROUND, "Canvas", width=320, height=180,
                           fill_color="#14233f", z_index=0),
                    Source(SourceType.VIDEO, "Clip", x=80, y=50, width=160, height=80, z_index=1,
                           video_paths=[str(video)], image_fit_mode="stretch",
                           keyframes=KeyframeAnimation(global_curves={"opacity": [
                               Keyframe(0.0, 1.0, "linear"), Keyframe(0.1, 0.0, "linear"),
                           ]})),
                ],
            )
            export_project_document(
                project, output, native_exe=Path(WORKER), encoder_selection="nvenc", fps=20, scale=1,
                optimizations=replace(NativeGpuOptimizations.for_profile("automatic"), gpu_video=True),
            )
            frames = np.frombuffer(ffmpeg("-i", str(output), "-map", "0:v:0", "-pix_fmt", "rgb24",
                                          "-f", "rawvideo", "pipe:1"), dtype=np.uint8).reshape(-1, 180, 320, 3)
            self.assertGreater(int(frames[0, 90, 160, 0]), int(frames[0, 90, 160, 2]) + 40)
            # After the keyframe reaches 0, the video pixel matches the background, not red.
            self.assertLess(abs(int(frames[4, 90, 160, 0]) - int(frames[4, 20, 20, 0])), 25)
            self.assertLess(int(frames[4, 90, 160, 0]), 80)

    @unittest.skipUnless(WORKER and shutil.which("ffmpeg"), "Set PLAYLIST_NATIVE_VIDEO_WORKER for actual DXVA/NVENC")
    def test_real_gpu_export_clips_and_moves_with_position_keyframes(self):
        app = QApplication.instance() or QApplication([])
        if not QFontDatabase.families():
            self.skipTest("Run the GPU export test with the Windows Qt platform")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            video, audio, output = root / "red.mp4", root / "audio.wav", root / "move.mp4"

            def ffmpeg(*args):
                return subprocess.run(["ffmpeg", "-v", "error", "-nostdin", *args], check=True,
                                      capture_output=True, timeout=60).stdout

            ffmpeg("-f", "lavfi", "-i", "color=c=red:s=160x80:r=20:d=0.3",
                   "-c:v", "libx264", "-bf", "0", "-g", "1", "-pix_fmt", "yuv420p",
                   "-colorspace", "bt709", str(video))
            ffmpeg("-f", "lavfi", "-i", "sine=f=440:r=48000:d=0.3", str(audio))
            project = ProjectDocument(
                canvas=CanvasSettings(320, 180),
                playlist=[PlaylistTrack(str(audio), "Tone", duration_seconds=0.3)],
                sources=[
                    Source(SourceType.BACKGROUND, "Canvas", width=320, height=180,
                           fill_color="#14233f", z_index=0),
                    Source(SourceType.VIDEO, "Clip", x=-80, y=50, width=160, height=80, z_index=1,
                           video_paths=[str(video)], image_fit_mode="stretch",
                           keyframes=KeyframeAnimation(global_curves={"x": [
                               Keyframe(0.0, -80, "linear"), Keyframe(0.2, 80, "linear"),
                           ]})),
                ],
            )
            export_project_document(
                project, output, native_exe=Path(WORKER), encoder_selection="nvenc", fps=20, scale=1,
                optimizations=replace(NativeGpuOptimizations.for_profile("automatic"), gpu_video=True),
            )
            frames = np.frombuffer(ffmpeg("-i", str(output), "-map", "0:v:0", "-pix_fmt", "rgb24",
                                          "-f", "rawvideo", "pipe:1"), dtype=np.uint8).reshape(-1, 180, 320, 3)
            # t=0 keeps the left part and leaves the old centre on the background.
            self.assertGreater(int(frames[0, 90, 40, 0]), int(frames[0, 90, 40, 2]) + 40)
            self.assertGreater(int(frames[0, 90, 200, 2]), int(frames[0, 90, 200, 0]))
            # t=0.2 has moved the same uncropped frame to x=80.
            self.assertGreater(int(frames[4, 90, 40, 2]), int(frames[4, 90, 40, 0]))
            self.assertGreater(int(frames[4, 90, 160, 0]), int(frames[4, 90, 160, 2]) + 40)


    @unittest.skipUnless(WORKER and shutil.which("ffmpeg"), "Set PLAYLIST_NATIVE_VIDEO_WORKER for actual DXVA/NVENC")
    def test_real_gpu_export_zoom_and_inactive_asset_zero_do_not_duplicate_video(self):
        app = QApplication.instance() or QApplication([])
        if not QFontDatabase.families():
            self.skipTest("Run the GPU export test with the Windows Qt platform")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            video, audio = root / "red.mp4", root / "audio.wav"

            def ffmpeg(*args):
                return subprocess.run(["ffmpeg", "-v", "error", "-nostdin", *args], check=True,
                                      capture_output=True, timeout=60).stdout

            ffmpeg("-f", "lavfi", "-i", "color=c=red:s=160x80:r=20:d=0.3",
                   "-c:v", "libx264", "-bf", "0", "-g", "1", "-pix_fmt", "yuv420p",
                   "-colorspace", "bt709", str(video))
            ffmpeg("-f", "lavfi", "-i", "sine=f=440:r=48000:d=0.3", str(audio))
            project = ProjectDocument(
                canvas=CanvasSettings(320, 180),
                playlist=[PlaylistTrack(str(audio), "Tone", duration_seconds=0.3)],
                sources=[
                    Source(SourceType.BACKGROUND, "Canvas", width=320, height=180,
                           fill_color="#14233f", z_index=0),
                    Source(SourceType.VIDEO, "Zoom", x=80, y=50, width=160, height=80, z_index=1,
                           opacity=0.5, video_paths=[str(video)], image_fit_mode="stretch",
                           keyframes=KeyframeAnimation(global_curves={"scale": [
                               Keyframe(0.0, 1.0, "linear"), Keyframe(0.2, 0.53, "linear"),
                           ]})),
                ],
            )
            def export(name):
                output = root / (name + ".mp4")
                export_project_document(
                    project, output, native_exe=Path(WORKER), encoder_selection="nvenc", fps=20, scale=1,
                    optimizations=replace(NativeGpuOptimizations.for_profile("automatic"), gpu_video=True),
                )
                return np.frombuffer(ffmpeg("-i", str(output), "-map", "0:v:0", "-pix_fmt", "rgb24",
                                             "-f", "rawvideo", "pipe:1"), dtype=np.uint8).reshape(-1, 180, 320, 3)

            baseline = export("zoom")
            # No track video: this source uses the inactive asset-zero placeholder.
            # It must not composite the active asset-zero texture a second time.
            project.sources.append(Source(SourceType.VIDEO, "Empty track video", x=20, y=20,
                                          width=80, height=40, z_index=2, video_timing_mode="track",
                                          image_fit_mode="stretch"))
            hidden = export("zoom-with-empty-track")
            self.assertEqual(baseline.shape, hidden.shape)
            self.assertEqual(len(hidden), 6)
            # Compare the interiors, avoiding codec differences at shape edges.
            for i in (0, 1, 4):
                np.testing.assert_allclose(hidden[i, 80:100, 150:170].astype(float),
                                           baseline[i, 80:100, 150:170].astype(float), atol=12)
            # At 0.05s the displayed width is 141 (odd); it still renders.
            self.assertGreater(int(hidden[1, 90, 160, 0]), int(hidden[1, 90, 160, 2]) + 40)
            # Zoom is centred: the left interior is visible initially, then background.
            self.assertGreater(int(hidden[0, 90, 95, 0]), int(hidden[0, 90, 95, 2]) + 40)
            self.assertLess(abs(int(hidden[4, 90, 95, 0]) - int(hidden[4, 20, 20, 0])), 25)


    @unittest.skipUnless(WORKER and shutil.which("ffmpeg"), "Set PLAYLIST_NATIVE_VIDEO_WORKER for actual DXVA/NVENC")
    def test_real_gpu_video_masks_and_frames_match_qt_renderer_away_from_edges(self):
        """Compare actual video output to the real Qt video painter on the same decoded first frame.

        This is a raster parity test, not a live preview decoder or timing test.
        Boundaries are excluded here because GPU and Qt coverage can differ.
        """
        from app.canvas.renderers.video_renderer import render as paint_video

        app = QApplication.instance() or QApplication([])
        if not QFontDatabase.families():
            self.skipTest("Run the GPU export test with the Windows Qt platform")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            video, audio = root / "red.mp4", root / "audio.wav"

            def ffmpeg(*args):
                return subprocess.run(["ffmpeg", "-v", "error", "-nostdin", *args], check=True,
                                      capture_output=True, timeout=60).stdout

            ffmpeg("-f", "lavfi", "-i", "color=c=red:s=160x80:r=20:d=0.3",
                   "-c:v", "libx264", "-bf", "0", "-g", "1", "-pix_fmt", "yuv420p",
                   "-colorspace", "bt709", str(video))
            ffmpeg("-f", "lavfi", "-i", "sine=f=440:r=48000:d=0.3", str(audio))
            raw = ffmpeg("-i", str(video), "-frames:v", "1", "-pix_fmt", "rgb24",
                         "-f", "rawvideo", "pipe:1")
            decoded = QImage(raw, 160, 80, 160 * 3, QImage.Format.Format_RGB888).copy()
            self.assertFalse(decoded.isNull())
            source = Source(SourceType.VIDEO, "Masked video", x=80, y=50, width=160, height=80,
                            z_index=1, video_paths=[str(video)], image_fit_mode="stretch")
            project = ProjectDocument(
                canvas=CanvasSettings(320, 180),
                playlist=[PlaylistTrack(str(audio), "Tone", duration_seconds=0.3)],
                sources=[
                    Source(SourceType.BACKGROUND, "Canvas", width=320, height=180,
                           fill_color="#14233f", z_index=0),
                    source,
                ],
            )
            source = project.sources[1]
            cases = [(shape, 0) for shape in ("circle", "pill", "diamond", "triangle", "arch", "hexagon", "star", "heart")]
            cases.extend([("none", 10), ("circle", 10)])
            for shape, stroke in cases:
                with self.subTest(shape=shape, stroke=stroke):
                    source.mask_shape = shape
                    source.flip_vertical = shape == "triangle"
                    source.frame_width = stroke
                    source.frame_inset = 6
                    source.frame_color = "#00FF00"
                    source.border_radius = 12 if stroke else 0
                    reference = QImage(320, 180, QImage.Format.Format_RGB32)
                    reference.fill(QColor("#14233f"))
                    item = SimpleNamespace(
                        source=source, content_rect=lambda: QRectF(0, 0, 160, 80),
                        _pixmap=QPixmap(), _video_presented_frame=decoded,
                        _video_timeline_preview_active=True, isSelected=lambda: False,
                    )
                    painter = QPainter(reference)
                    try:
                        painter.translate(80, 50)
                        paint_video(item, painter, None)
                    finally:
                        painter.end()

                    output = root / (f"{shape}-{stroke}.mp4")
                    export_project_document(
                        project, output, native_exe=Path(WORKER), encoder_selection="nvenc", fps=20, scale=1,
                        optimizations=replace(NativeGpuOptimizations.for_profile("automatic"), gpu_video=True),
                    )
                    pixels = np.frombuffer(ffmpeg("-i", str(output), "-frames:v", "1", "-pix_fmt", "rgb24",
                                                   "-f", "rawvideo", "pipe:1"), dtype=np.uint8).reshape(180, 320, 3)
                    def pixel_class(red, green, blue):
                        if green - max(red, blue) > 100:
                            return "frame"
                        if red - blue > 100:
                            return "video"
                        return "background"

                    def qt_visible(x, y):
                        color = reference.pixelColor(x, y)
                        return pixel_class(color.red(), color.green(), color.blue())
                    inside = outside = framed = 0
                    for y in range(55, 130, 5):
                        for x in range(85, 240, 5):
                            expected = qt_visible(x, y)
                            # Only compare samples whose 5x5 Qt neighborhood is uniform.
                            if not all(qt_visible(x + dx, y + dy) == expected
                                       for dx in (-2, 0, 2) for dy in (-2, 0, 2)):
                                continue
                            red, green, blue = map(int, pixels[y, x])
                            self.assertEqual(pixel_class(red, green, blue), expected, (shape, stroke, x, y))
                            inside += expected == "video"
                            outside += expected == "background"
                            framed += expected == "frame"
                    self.assertGreater(inside, 50)
                    if shape != "none":
                        self.assertGreater(outside, 5)
                    if stroke:
                        self.assertGreater(framed, 5)
                    else:
                        self.assertEqual(framed, 0)



    @unittest.skipUnless(WORKER and shutil.which("ffmpeg"), "Set PLAYLIST_NATIVE_VIDEO_WORKER for actual DXVA/NVENC")
    def test_real_gpu_framed_video_opacity_matches_separate_qt_draws(self):
        from app.canvas.renderers.video_renderer import render as paint_video

        app = QApplication.instance() or QApplication([])
        if not QFontDatabase.families():
            self.skipTest("Run the GPU export test with the Windows Qt platform")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            video, audio, output = root / "red.mp4", root / "audio.wav", root / "framed.mp4"

            def ffmpeg(*args):
                return subprocess.run(["ffmpeg", "-v", "error", "-nostdin", *args], check=True,
                                      capture_output=True, timeout=60).stdout

            ffmpeg("-f", "lavfi", "-i", "color=c=red:s=160x80:r=20:d=0.3",
                   "-c:v", "libx264", "-bf", "0", "-g", "1", "-pix_fmt", "yuv420p",
                   "-colorspace", "bt709", str(video))
            ffmpeg("-f", "lavfi", "-i", "sine=f=440:r=48000:d=0.3", str(audio))
            raw = ffmpeg("-i", str(video), "-frames:v", "1", "-pix_fmt", "rgb24",
                         "-f", "rawvideo", "pipe:1")
            decoded = QImage(raw, 160, 80, 160 * 3, QImage.Format.Format_RGB888).copy()
            project = ProjectDocument(
                canvas=CanvasSettings(320, 180),
                playlist=[PlaylistTrack(str(audio), "Tone", duration_seconds=0.3)],
                sources=[
                    Source(SourceType.BACKGROUND, "Canvas", width=320, height=180,
                           fill_color="#14233f", z_index=0),
                    Source(SourceType.VIDEO, "Framed video", x=80, y=50, width=160, height=80,
                           z_index=1, video_paths=[str(video)], image_fit_mode="stretch",
                           fill_color="#0000FF", frame_width=12, frame_inset=6, frame_color="#8000FF00",
                           keyframes=KeyframeAnimation(global_curves={"opacity": [
                               Keyframe(0.0, 1.0, "linear"), Keyframe(0.1, 0.5, "linear"),
                               Keyframe(0.2, 0.0, "linear"),
                           ]})),
                ],
            )
            source = project.sources[1]
            export_project_document(
                project, output, native_exe=Path(WORKER), encoder_selection="nvenc", fps=20, scale=1,
                optimizations=replace(NativeGpuOptimizations.for_profile("automatic"), gpu_video=True),
            )
            pixels = np.frombuffer(ffmpeg("-i", str(output), "-map", "0:v:0", "-pix_fmt", "rgb24",
                                           "-f", "rawvideo", "pipe:1"), dtype=np.uint8).reshape(-1, 180, 320, 3)
            self.assertEqual(len(pixels), 6)
            for index, opacity in ((0, 1.0), (2, .5), (4, 0.0)):
                reference = QImage(320, 180, QImage.Format.Format_RGB32)
                reference.fill(QColor("#14233f"))
                item = SimpleNamespace(
                    source=source, content_rect=lambda: QRectF(0, 0, 160, 80),
                    _pixmap=QPixmap(), _video_presented_frame=decoded,
                    _video_timeline_preview_active=True, isSelected=lambda: False,
                    _editor_keyframe_opacity=opacity,
                )
                painter = QPainter(reference)
                try:
                    painter.translate(80, 50)
                    paint_video(item, painter, None)
                finally:
                    painter.end()
                # Interior, stroke and background; avoid lossy edge samples.
                for x, y in ((160, 90), (92, 90), (160, 62), (20, 20)):
                    expected = reference.pixelColor(x, y)
                    np.testing.assert_allclose(pixels[index, y, x].astype(float),
                                               [expected.red(), expected.green(), expected.blue()], atol=22)
            # Independent check: at half opacity, the blue fill contributes
            # below the red video and the green stroke changes the interior.
            self.assertGreater(int(pixels[2, 90, 160, 2]), int(pixels[0, 90, 160, 2]) + 35)
            self.assertGreater(int(pixels[2, 90, 92, 1]), int(pixels[2, 90, 160, 1]) + 25)
            self.assertGreater(int(pixels[2, 90, 160, 0]), int(pixels[4, 90, 160, 0]) + 65)



    @unittest.skipUnless(WORKER and shutil.which("ffmpeg"), "Set PLAYLIST_NATIVE_VIDEO_WORKER for actual DXVA/NVENC")
    def test_real_gpu_box_blur_matches_qt_filter_on_same_size_video(self):
        from app.video.frame_filter import filter_video_frame, VideoFrameFilterSettings

        app = QApplication.instance() or QApplication([])
        if not QFontDatabase.families():
            self.skipTest("Run the GPU export test with the Windows Qt platform")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            video, audio = root / "edge.mp4", root / "audio.wav"

            def ffmpeg(*args):
                return subprocess.run(["ffmpeg", "-v", "error", "-nostdin", *args], check=True,
                                      capture_output=True, timeout=60).stdout

            ffmpeg("-f", "lavfi", "-i", "color=black:s=160x80:r=20:d=0.3",
                   "-vf", "drawbox=x=80:y=0:w=80:h=80:color=white:t=fill",
                   "-c:v", "libx264", "-bf", "0", "-g", "1", "-pix_fmt", "yuv420p",
                   "-colorspace", "bt709", str(video))
            ffmpeg("-f", "lavfi", "-i", "sine=f=440:r=48000:d=0.3", str(audio))
            raw = ffmpeg("-i", str(video), "-frames:v", "1", "-pix_fmt", "rgb24",
                         "-f", "rawvideo", "pipe:1")
            decoded = QImage(raw, 160, 80, 160 * 3, QImage.Format.Format_RGB888).copy()
            project = ProjectDocument(
                canvas=CanvasSettings(320, 180),
                playlist=[PlaylistTrack(str(audio), "Tone", duration_seconds=.3)],
                sources=[
                    Source(SourceType.BACKGROUND, "Canvas", width=320, height=180, z_index=0),
                    Source(SourceType.VIDEO, "Edge", x=80, y=50, width=160, height=80, z_index=1,
                           video_paths=[str(video)], image_fit_mode="stretch"),
                ],
            )
            results = {}
            for radius in (0, 4, 12):
                project.sources[1].blur = radius
                output = root / f"blur-{radius}.mp4"
                result = export_project_document(project, output, native_exe=Path(WORKER), encoder_selection="nvenc", fps=20, scale=1,
                    optimizations=replace(NativeGpuOptimizations.for_profile("automatic"), gpu_video=True))
                stats = result.native_report["d3d11_video_blur_scratch"]
                if radius:
                    self.assertEqual(stats["layout_allocations"], 1)
                    self.assertGreater(stats["layout_reuses"], 0)
                    self.assertEqual(stats["filter_calls"], stats["layout_reuses"] + 1)
                    self.assertEqual(stats["shader_passes"], stats["filter_calls"] * 2)
                    self.assertEqual(stats["texture_allocations"], 2)
                    self.assertEqual(stats["peak_retained_bytes_estimate"], 160 * 80 * 20)
                else:
                    self.assertEqual(stats["filter_calls"], 0)
                    self.assertEqual(stats["texture_allocations"], 0)
                self.assertEqual(stats["texture_releases"], stats["texture_allocations"])
                self.assertEqual(stats["retained_textures_at_finish"], 0)
                self.assertEqual(stats["retained_bytes_at_finish_estimate"], 0)
                pixels = np.frombuffer(ffmpeg("-i", str(output), "-frames:v", "1", "-pix_fmt", "rgb24",
                    "-f", "rawvideo", "pipe:1"), dtype=np.uint8).reshape(180,320,3)
                reference = filter_video_frame(decoded, VideoFrameFilterSettings(width=160,height=80,blur=radius))
                line = pixels[90, 144:176, 0].astype(float)
                expected = [reference.pixelColor(x,40).red() for x in range(64,96)]
                np.testing.assert_allclose(line, expected, atol=22)
                results[radius] = line
            self.assertGreater(results[4][14], results[0][14] + 35)
            self.assertGreater(results[12][9], results[4][9] + 30)
            self.assertLess(results[12][22], results[4][22] - 30)


    @unittest.skipUnless(WORKER and shutil.which("ffmpeg"), "Set PLAYLIST_NATIVE_VIDEO_WORKER for actual DXVA/NVENC")
    def test_real_gpu_hd_box_blur_work_resize_matches_qt(self):
        from app.video.frame_filter import filter_video_frame, VideoFrameFilterSettings

        app = QApplication.instance() or QApplication([])
        if not QFontDatabase.families():
            self.skipTest("Run the GPU export test with the Windows Qt platform")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            video, audio = root / "hd-edge.mp4", root / "audio.wav"
            w, h = 1920, 1080

            def ffmpeg(*args):
                return subprocess.run(["ffmpeg", "-v", "error", "-nostdin", *args],
                                      check=True, capture_output=True, timeout=120).stdout

            # Two independent edges test both passes; a small patch at the
            # image border exercises edge padding, not wraparound.
            ffmpeg("-f", "lavfi", "-i", "color=black:s=1920x1080:r=20:d=0.3",
                   "-vf", "drawbox=x=960:y=0:w=960:h=540:color=white:t=fill,"
                          "drawbox=x=0:y=0:w=24:h=24:color=white:t=fill",
                   "-c:v", "libx264", "-bf", "0", "-g", "1", "-pix_fmt", "yuv420p",
                   "-colorspace", "bt709", str(video))
            ffmpeg("-f", "lavfi", "-i", "sine=f=440:r=48000:d=0.3", str(audio))
            raw = ffmpeg("-i", str(video), "-frames:v", "1", "-pix_fmt", "rgb24",
                         "-f", "rawvideo", "pipe:1")
            decoded = QImage(raw,w,h,w*3,QImage.Format.Format_RGB888).copy()
            project = ProjectDocument(canvas=CanvasSettings(w,h),
                playlist=[PlaylistTrack(str(audio),"Tone",duration_seconds=.3)],
                sources=[Source(SourceType.BACKGROUND,"Canvas",width=w,height=h,z_index=0),
                         Source(SourceType.VIDEO,"Edge",x=0,y=0,width=w,height=h,z_index=1,
                                video_paths=[str(video)],image_fit_mode="stretch")])
            outputs = {}
            for radius in (0,12,40):
                project.sources[1].blur = radius
                output = root / f"hd-blur-{radius}.mp4"
                result = export_project_document(project,output,native_exe=Path(WORKER), encoder_selection="nvenc",fps=20,scale=1,
                    optimizations=replace(NativeGpuOptimizations.for_profile("automatic"),gpu_video=True))
                stats = result.native_report["d3d11_video_blur_scratch"]
                if radius:
                    self.assertEqual(stats["layout_allocations"], 1)
                    self.assertEqual(stats["texture_allocations"], 4)
                    self.assertEqual(stats["shader_passes"], stats["filter_calls"] * 4)
                    self.assertEqual(stats["peak_retained_bytes_estimate"], 540 * 304 * 24 + w * h * 4)
                else:
                    self.assertEqual(stats["texture_allocations"], 0)
                self.assertEqual(stats["texture_allocations"], stats["texture_releases"])
                self.assertEqual(stats["retained_bytes_at_finish_estimate"], 0)
                actual = np.frombuffer(ffmpeg("-i",str(output),"-frames:v","1","-pix_fmt","rgb24",
                    "-f","rawvideo","pipe:1"),dtype=np.uint8).reshape(h,w,3)
                qt = filter_video_frame(decoded,VideoFrameFilterSettings(width=w,height=h,blur=radius))
                for coords in ([(x,270) for x in range(900,1020,2)],
                               [(1440,y) for y in range(480,600,2)],
                               [(x,12) for x in range(0,60,2)]):
                    expected = [qt.pixelColor(x,y).red() for x,y in coords]
                    np.testing.assert_allclose([int(actual[y,x,0]) for x,y in coords],expected,atol=22)
                outputs[radius] = actual[270,900:1020,0].copy()
            self.assertGreater(int(outputs[40][40]),int(outputs[12][40])+25)
            self.assertLess(int(outputs[40][80]),int(outputs[12][80])-25)


    @unittest.skipUnless(WORKER and shutil.which("ffmpeg"), "Set PLAYLIST_NATIVE_VIDEO_WORKER for actual DXVA/NVENC")
    def test_real_gpu_blur_scratch_reports_alternating_layouts(self):
        app = QApplication.instance() or QApplication([])
        if not QFontDatabase.families():
            self.skipTest("Run the GPU export test with the Windows Qt platform")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            def ffmpeg(*args):
                return subprocess.run(["ffmpeg", "-v", "error", "-nostdin", *args],
                                      check=True, capture_output=True, timeout=60).stdout
            sources = [Source(SourceType.BACKGROUND, "Canvas", width=320, height=180)]
            for i, (w, h, color) in enumerate(((160, 80, "red"), (80, 160, "blue"))):
                video = root / f"layout-{i}.mp4"
                ffmpeg("-f", "lavfi", "-i", f"color={color}:s={w}x{h}:r=20:d=0.5",
                       "-c:v", "libx264", "-bf", "0", "-g", "1", "-pix_fmt", "yuv420p",
                       "-colorspace", "bt709", str(video))
                sources.append(Source(SourceType.VIDEO, f"Layer {i}", x=i * 180, y=0,
                                      width=w, height=h, z_index=i+1, blur=4,
                                      video_paths=[str(video)], image_fit_mode="stretch"))
            audio = root / "audio.wav"
            ffmpeg("-f", "lavfi", "-i", "sine=f=440:r=48000:d=0.5", str(audio))
            project = ProjectDocument(canvas=CanvasSettings(320, 180),
                playlist=[PlaylistTrack(str(audio), "Tone", duration_seconds=.5)], sources=sources)
            output = root / "mixed-layouts.mp4"
            result = export_project_document(project, output, native_exe=Path(WORKER), encoder_selection="nvenc", fps=20, scale=1,
                optimizations=replace(NativeGpuOptimizations.for_profile("automatic"), gpu_video=True))
            stats = result.native_report["d3d11_video_blur_scratch"]
            video_stats = result.native_report["d3d11_video_sources"]
            self.assertGreater(stats["layout_replacements"], 0)
            self.assertEqual(stats["layout_allocations"], stats["layout_replacements"] + 1)
            self.assertEqual(stats["filter_calls"], stats["layout_allocations"] + stats["layout_reuses"])
            self.assertEqual(stats["filter_calls"], video_stats["placement_draws"])
            self.assertEqual(stats["texture_allocations"], stats["layout_allocations"] * 2)
            self.assertEqual(stats["texture_releases"], stats["texture_allocations"])
            self.assertEqual(stats["peak_retained_bytes_estimate"], 160 * 80 * 20)
            self.assertEqual(stats["retained_bytes_at_finish_estimate"], 0)
            self.assertEqual(stats["cache_mode"], "single")

            optimized = root / "mixed-layouts-lru.mp4"
            candidate = export_project_document(
                project, optimized, native_exe=Path(WORKER), encoder_selection="nvenc",
                fps=20, scale=1,
                optimizations=replace(NativeGpuOptimizations.for_profile("automatic"),
                                      experimental_video_blur_cache=True),
            )
            cached = candidate.native_report["d3d11_video_blur_scratch"]
            self.assertEqual(cached["cache_mode"], "bounded_lru")
            self.assertEqual(cached["filter_calls"], stats["filter_calls"])
            self.assertEqual(cached["shader_passes"], stats["shader_passes"])
            self.assertEqual(cached["layout_allocations"], 2)
            self.assertEqual(cached["layout_replacements"], 0)
            self.assertEqual(cached["layout_reuses"], cached["filter_calls"]-2)
            self.assertEqual(cached["texture_allocations"], 4)
            self.assertEqual(cached["texture_releases"], 4)
            self.assertEqual(cached["peak_cached_layouts"], 2)
            self.assertEqual(cached["peak_reserved_bytes_estimate"], 2*160*80*24)
            self.assertEqual(cached["peak_retained_bytes_estimate"], 2*160*80*20)
            self.assertEqual(cached["retained_bytes_at_finish_estimate"], 0)
            self.assertEqual(cached["retained_textures_at_finish"], 0)
            self.assertEqual(candidate.native_report["d3d11_video_sources"]["composited_frames"],
                             video_stats["composited_frames"])

            def pixels(path):
                raw = ffmpeg("-i", str(path), "-map", "0:v:0", "-pix_fmt", "rgb24",
                             "-f", "rawvideo", "pipe:1")
                return np.frombuffer(raw, dtype=np.uint8).reshape(-1, 180, 320, 3)
            before, after = pixels(output), pixels(optimized)
            self.assertEqual(before.shape, (10,180,320,3))
            self.assertEqual(after.shape, before.shape)
            # Both modes execute the same shader passes; tolerate only minor
            # encoder reconstruction variation, not a different filter.
            np.testing.assert_allclose(after.astype(float), before, atol=3, rtol=0)



    @unittest.skipUnless(WORKER and shutil.which("ffmpeg"), "Set PLAYLIST_NATIVE_VIDEO_WORKER for actual DXVA/NVENC")
    def test_real_gpu_blur_cache_grade_and_hd_budget_match_single(self):
        app = QApplication.instance() or QApplication([])
        if not QFontDatabase.families():
            self.skipTest("Run the GPU export test with the Windows Qt platform")
        # Shared-size neutral and graded sources exercise lazy grade growth
        # and ensure retained grade pixels cannot contaminate a neutral pass.
        # Two HD layouts instead exceed the reserved-byte budget, despite
        # meeting the entry-count limit. All clips have distinct asset IDs.
        cases = (
            ("shared-grade", (480,180), ((160,80,0,0,1.0),
                (160,80,20,30,.65), (80,160,-15,10,1.3))),
            ("hd-budget", (3520,1080), ((1920,1080,15,20,.75),
                (1600,900,-15,30,1.2))),
        )
        for name, (cw,ch), specs in cases:
            with self.subTest(case=name), TemporaryDirectory() as directory:
                root = Path(directory)
                def ffmpeg(*args):
                    return subprocess.run(["ffmpeg", "-v", "error", "-nostdin", *args],
                        check=True, capture_output=True, timeout=180).stdout
                audio = root / "audio.wav"
                ffmpeg("-f", "lavfi", "-i", "sine=f=440:r=48000:d=0.4", str(audio))
                sources = [Source(SourceType.BACKGROUND, "Canvas", width=cw, height=ch)]
                x = 0
                for i, (w,h,brightness,contrast,saturation) in enumerate(specs):
                    video = root / f"asset-{i}.mp4"
                    # Nonconstant frames force a new filter invocation each
                    # time; different colors/grades expose stale scratch use.
                    ffmpeg("-f","lavfi","-i",f"testsrc2=s={w}x{h}:r=10:d=0.4",
                           "-c:v","libx264","-bf","0","-g","1","-pix_fmt","yuv420p",
                           "-colorspace","bt709",str(video))
                    source = Source(SourceType.VIDEO, f"Video {i}", x=x, y=0,
                        width=w, height=h, z_index=i+1, blur=12,
                        video_paths=[str(video)], image_fit_mode="stretch")
                    source.brightness, source.contrast = brightness, contrast
                    source.video_saturation = saturation
                    sources.append(source)
                    x += w
                project = ProjectDocument(canvas=CanvasSettings(cw,ch),
                    playlist=[PlaylistTrack(str(audio), "Tone", duration_seconds=.4)],
                    sources=sources)
                before_project = deepcopy(project.to_dict())
                reports, outputs = {}, {}
                for enabled in (False, True):
                    output = root / f"cache-{int(enabled)}.mp4"
                    result = export_project_document(project, output,
                        native_exe=Path(WORKER), encoder_selection="nvenc", fps=10, scale=1,
                        optimizations=replace(NativeGpuOptimizations.for_profile("automatic"),
                            experimental_video_blur_cache=enabled))
                    reports[enabled] = result.native_report["d3d11_video_blur_scratch"]
                    outputs[enabled] = output
                    stats = reports[enabled]
                    self.assertEqual(stats["cache_mode"], "bounded_lru" if enabled else "single")
                    self.assertEqual(result.native_report["frames_encoded"], 4)
                    self.assertEqual(result.native_report["d3d11_video_sources"]["composited_frames"],
                                     4*len(specs))
                    self.assertEqual(stats["filter_calls"], 4*len(specs))
                    self.assertEqual(stats["texture_allocations"], stats["texture_releases"])
                    self.assertEqual(stats["retained_bytes_at_finish_estimate"], 0)
                    self.assertEqual(stats["retained_textures_at_finish"], 0)
                    self.assertEqual(project.to_dict(), before_project)
                single, cached = reports[False], reports[True]
                self.assertEqual(cached["shader_passes"], single["shader_passes"])
                self.assertLessEqual(cached["peak_reserved_bytes_estimate"], 32*1024*1024)
                self.assertLessEqual(cached["peak_retained_bytes_estimate"],
                                     cached["peak_reserved_bytes_estimate"])
                if name == "shared-grade":
                    self.assertEqual(cached["layout_allocations"], 2)
                    self.assertEqual(cached["layout_reuses"], 10)
                    self.assertEqual(cached["layout_replacements"], 0)
                    self.assertEqual(cached["grade_allocations"], 2)
                    self.assertEqual(cached["texture_allocations"], 6)
                    self.assertEqual(cached["peak_cached_layouts"], 2)
                    self.assertEqual(cached["peak_reserved_bytes_estimate"], 2*160*80*24)
                else:
                    # Both layouts reserve >32 MiB together; retaining only
                    # one is deliberate even when max_layouts is two.
                    expected_peak = 540*304*24 + 1920*1080*8
                    self.assertEqual(cached["layout_allocations"], 8)
                    self.assertEqual(cached["layout_replacements"], 7)
                    self.assertEqual(cached["layout_reuses"], 0)
                    self.assertEqual(cached["grade_allocations"], 8)
                    self.assertEqual(cached["texture_allocations"], 40)
                    self.assertEqual(cached["peak_cached_layouts"], 1)
                    self.assertEqual(cached["peak_reserved_bytes_estimate"], expected_peak)
                    self.assertEqual(cached["peak_retained_bytes_estimate"], expected_peak)

                # Compare all output frames, in bounded frame-sized chunks.
                # No exact-bit claim is made for NVENC reconstruction.
                def pixels(path):
                    return np.frombuffer(ffmpeg("-i",str(path),"-map","0:v:0",
                        "-pix_fmt","rgb24","-f","rawvideo","pipe:1"),
                        dtype=np.uint8).reshape(-1,ch,cw,3)
                before, after = pixels(outputs[False]), pixels(outputs[True])
                self.assertEqual(before.shape, (4,ch,cw,3))
                self.assertEqual(after.shape, before.shape)
                for i in range(4):
                    difference = np.abs(after[i].astype(np.int16)-before[i])
                    self.assertLessEqual(int(difference.max()), 3, f"{name} frame {i}")


    @unittest.skipUnless(WORKER and shutil.which("ffmpeg"), "Set PLAYLIST_NATIVE_VIDEO_WORKER for actual DXVA/NVENC")
    def test_real_gpu_blur_resized_sources_and_uhd_display_match_qt(self):
        from app.video.frame_filter import filter_video_frame, VideoFrameFilterSettings
        from PySide6.QtCore import Qt

        app = QApplication.instance() or QApplication([])
        if not QFontDatabase.families():
            self.skipTest("Run the GPU export test with the Windows Qt platform")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            audio = root / "audio.wav"
            def ffmpeg(*args):
                return subprocess.run(["ffmpeg","-v","error","-nostdin",*args],check=True,
                    capture_output=True,timeout=120).stdout
            ffmpeg("-f","lavfi","-i","sine=f=440:r=48000:d=0.3",str(audio))
            for mw,mh,w,h in ((640,320,320,180),(160,80,320,180),(3840,2160,3840,2160)):
                with self.subTest(media=(mw,mh),display=(w,h)):
                    video = root / f"edge-{mw}.mp4"
                    ffmpeg("-f","lavfi","-i",f"color=black:s={mw}x{mh}:r=20:d=0.3",
                           "-vf",f"drawbox=x={mw//2}:y=0:w={mw//2}:h={mh}:color=white:t=fill",
                           "-c:v","libx264","-bf","0","-g","1","-pix_fmt","yuv420p",
                           "-colorspace","bt709",str(video))
                    raw = ffmpeg("-i",str(video),"-frames:v","1","-pix_fmt","rgb24","-f","rawvideo","pipe:1")
                    decoded = QImage(raw,mw,mh,mw*3,QImage.Format.Format_RGB888).copy()
                    project = ProjectDocument(canvas=CanvasSettings(w,h),
                        playlist=[PlaylistTrack(str(audio),"Tone",duration_seconds=.3)],
                        sources=[Source(SourceType.BACKGROUND,"Canvas",width=w,height=h,z_index=0),
                                 Source(SourceType.VIDEO,"Edge",x=0,y=0,width=w,height=h,z_index=1,
                                    video_paths=[str(video)],image_fit_mode="stretch",blur=40)])
                    output = root / f"resized-{mw}.mp4"
                    export_project_document(project,output,native_exe=Path(WORKER), encoder_selection="nvenc",fps=20,scale=1,
                        optimizations=replace(NativeGpuOptimizations.for_profile("automatic"),gpu_video=True))
                    actual = np.frombuffer(ffmpeg("-i",str(output),"-frames:v","1","-pix_fmt","rgb24",
                        "-f","rawvideo","pipe:1"),dtype=np.uint8).reshape(h,w,3)
                    qt = filter_video_frame(decoded,VideoFrameFilterSettings(width=w,height=h,blur=40))
                    qt = qt.scaled(w,h,Qt.AspectRatioMode.IgnoreAspectRatio,Qt.TransformationMode.SmoothTransformation)
                    coords = range(w//2-48,w//2+48,2)
                    expected = [qt.pixelColor(x,h//2).red() for x in coords]
                    np.testing.assert_allclose([int(actual[h//2,x,0]) for x in coords],expected,atol=22)
                    self.assertGreater(int(actual[h//2,w//2-4,0]),35)
                    self.assertLess(int(actual[h//2,w//2+4,0]),220)



    @unittest.skipUnless(WORKER and shutil.which("ffmpeg"), "Set PLAYLIST_NATIVE_VIDEO_WORKER for actual DXVA/NVENC")
    def test_real_gpu_grade_before_blur_matches_qt_color_order(self):
        from app.video.frame_filter import filter_video_frame, VideoFrameFilterSettings

        app = QApplication.instance() or QApplication([])
        if not QFontDatabase.families():
            self.skipTest("Run the GPU export test with the Windows Qt platform")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            audio = root / "audio.wav"
            def ffmpeg(*args):
                return subprocess.run(["ffmpeg","-v","error","-nostdin",*args],check=True,
                    capture_output=True,timeout=120).stdout
            ffmpeg("-f","lavfi","-i","sine=f=440:r=48000:d=0.3",str(audio))
            for w,h in ((160,80),(640,320)):
                video = root / f"color-{w}.mp4"
                ffmpeg("-f","lavfi","-i",f"color=red:s={w}x{h}:r=20:d=0.3",
                       "-vf",f"drawbox=x={w//2}:y=0:w={w//2}:h={h}:color=blue:t=fill",
                       "-c:v","libx264","-bf","0","-g","1","-pix_fmt","yuv420p",
                       "-colorspace","bt709",str(video))
                raw = ffmpeg("-i",str(video),"-frames:v","1","-pix_fmt","rgb24","-f","rawvideo","pipe:1")
                decoded = QImage(raw,w,h,w*3,QImage.Format.Format_RGB888).copy()
                cw,ch = max(320,w),max(180,h)
                project = ProjectDocument(canvas=CanvasSettings(cw,ch),
                    playlist=[PlaylistTrack(str(audio),"Tone",duration_seconds=.3)],
                    sources=[Source(SourceType.BACKGROUND,"Canvas",width=cw,height=ch,z_index=0),
                             Source(SourceType.VIDEO,"Color edge",x=0,y=0,width=w,height=h,z_index=1,
                                    video_paths=[str(video)],image_fit_mode="stretch",blur=12)])
                source = project.sources[1]
                for index,(brightness,contrast,saturation,grayscale) in enumerate(
                        ((0,0,1,False),(40,100,.5,False),(-35,60,2.5,False),(30,80,1.7,True))):
                    with self.subTest(size=(w,h),grade=(brightness,contrast,saturation,grayscale)):
                        source.brightness,source.contrast = brightness,contrast
                        source.video_saturation,source.video_grayscale = saturation,grayscale
                        output = root / f"grade-{w}-{index}.mp4"
                        export_project_document(project,output,native_exe=Path(WORKER), encoder_selection="nvenc",fps=20,scale=1,
                            optimizations=replace(NativeGpuOptimizations.for_profile("automatic"),gpu_video=True))
                        pixels = np.frombuffer(ffmpeg("-i",str(output),"-frames:v","1","-pix_fmt","rgb24",
                            "-f","rawvideo","pipe:1"),dtype=np.uint8).reshape(ch,cw,3)
                        reference = filter_video_frame(decoded,VideoFrameFilterSettings(width=w,height=h,
                            brightness=brightness,contrast=contrast,saturation=saturation,grayscale=grayscale,blur=12))
                        coords = [w//4,*range(w//2-16,w//2+16,2),w*3//4]
                        expected = [reference.pixelColor(x,h//2).getRgb()[:3] for x in coords]
                        np.testing.assert_allclose(pixels[h//2,coords,:].astype(float),expected,atol=22)
                        if grayscale:
                            self.assertLessEqual(int(np.ptp(pixels[h//2,w//4,:])),12)
                        if index == 1:
                            # Saturation must see the unclipped affine grade.
                            # Premature clipping makes the red interior much darker.
                            self.assertGreater(int(pixels[h//2,w//4,0]),220)


    @unittest.skipUnless(WORKER and shutil.which("ffmpeg"), "Set PLAYLIST_NATIVE_VIDEO_WORKER for actual DXVA/NVENC")
    def test_real_gpu_cover_crops_after_blur_and_grade_like_qt(self):
        from app.video.frame_filter import filter_video_frame, VideoFrameFilterSettings
        from app.canvas.renderers.video_renderer import render as paint_video

        app = QApplication.instance() or QApplication([])
        if not QFontDatabase.families():
            self.skipTest("Run the GPU export test with the Windows Qt platform")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            audio = root / "audio.wav"
            def ffmpeg(*args):
                return subprocess.run(["ffmpeg","-v","error","-nostdin",*args],check=True,
                    capture_output=True,timeout=120).stdout
            ffmpeg("-f","lavfi","-i","sine=f=440:r=48000:d=0.3",str(audio))
            # Wide and tall originals. White strips just OUTSIDE the covered
            # region must still influence the blurred pixels at its edges.
            for mw,mh in ((320,160),(160,320)):
                with self.subTest(media=(mw,mh)):
                    video = root / f"cover-{mw}.mp4"
                    pattern = ("drawbox=x=0:y=0:w=80:h=160:color=white:t=fill,"
                               "drawbox=x=240:y=0:w=80:h=160:color=red:t=fill" if mw>mh else
                               "drawbox=x=0:y=0:w=160:h=80:color=white:t=fill,"
                               "drawbox=x=0:y=240:w=160:h=80:color=red:t=fill")
                    ffmpeg("-f","lavfi","-i",f"color=black:s={mw}x{mh}:r=20:d=0.3",
                           "-vf",pattern,"-c:v","libx264","-bf","0","-g","1","-pix_fmt","yuv420p",
                           "-colorspace","bt709",str(video))
                    raw = ffmpeg("-i",str(video),"-frames:v","1","-pix_fmt","rgb24","-f","rawvideo","pipe:1")
                    decoded = QImage(raw,mw,mh,mw*3,QImage.Format.Format_RGB888).copy()
                    project = ProjectDocument(canvas=CanvasSettings(320,180),
                        playlist=[PlaylistTrack(str(audio),"Tone",duration_seconds=.3)],
                        sources=[Source(SourceType.BACKGROUND,"Canvas",width=320,height=180,
                                        fill_color="#14233f",z_index=0),
                                 Source(SourceType.VIDEO,"Cover",x=80,y=10,width=160,height=160,z_index=1,
                                    video_paths=[str(video)],image_fit_mode="cover",blur=12)])
                    source = project.sources[1]
                    for index,(brightness,contrast,saturation,flip) in enumerate(
                            ((0,0,1,False),(20,40,.5,False),(0,0,1,True))):
                        source.brightness,source.contrast,source.video_saturation = brightness,contrast,saturation
                        source.flip_horizontal = flip and mw>mh
                        source.flip_vertical = flip and mh>mw
                        filtered = filter_video_frame(decoded,VideoFrameFilterSettings(width=160,height=160,
                            brightness=brightness,contrast=contrast,saturation=saturation,blur=12))
                        reference = QImage(320,180,QImage.Format.Format_RGB32)
                        reference.fill(QColor("#14233f"))
                        item = SimpleNamespace(source=source,content_rect=lambda: QRectF(0,0,160,160),
                            _pixmap=QPixmap(),_video_presented_frame=filtered,_video_timeline_preview_active=True,
                            isSelected=lambda: False)
                        painter = QPainter(reference)
                        try:
                            painter.translate(80,10)
                            # paint_background already mirrors the whole source.
                            paint_video(item,painter,None)
                        finally:
                            painter.end()
                        output = root / f"cover-{mw}-{index}.mp4"
                        export_project_document(project,output,native_exe=Path(WORKER), encoder_selection="nvenc",fps=20,scale=1,
                            optimizations=replace(NativeGpuOptimizations.for_profile("automatic"),gpu_video=True))
                        pixels = np.frombuffer(ffmpeg("-i",str(output),"-frames:v","1","-pix_fmt","rgb24",
                            "-f","rawvideo","pipe:1"),dtype=np.uint8).reshape(180,320,3)
                        coords = ([(x,90) for x in range(84,237,4)] if mw>mh else
                                  [(160,y) for y in range(14,167,4)])
                        expected = [reference.pixelColor(x,y).getRgb()[:3] for x,y in coords]
                        np.testing.assert_allclose([pixels[y,x,:].astype(float) for x,y in coords],expected,atol=22)
                        if index == 0:
                            x,y = (84,90) if mw>mh else (160,14)
                            # A crop-before-blur would discard the white strip.
                            self.assertGreater(int(pixels[y,x,0]),65)
                            self.assertLess(int(pixels[90,160,0]),25)


    @unittest.skipUnless(WORKER and shutil.which("ffmpeg"), "Set PLAYLIST_NATIVE_VIDEO_WORKER for actual DXVA/NVENC")
    def test_real_gpu_blurred_scale_keyframes_match_qt_base_filter(self):
        from app.video.frame_filter import filter_video_frame, VideoFrameFilterSettings
        from app.canvas.renderers.video_renderer import render as paint_video

        app = QApplication.instance() or QApplication([])
        if not QFontDatabase.families():
            self.skipTest("Run the GPU export test with the Windows Qt platform")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            video,audio = root/"edge.mp4",root/"audio.wav"
            def ffmpeg(*args):
                return subprocess.run(["ffmpeg","-v","error","-nostdin",*args],check=True,
                    capture_output=True,timeout=120).stdout
            ffmpeg("-f","lavfi","-i","color=black:s=320x160:r=20:d=0.3",
                   "-vf","drawbox=x=160:y=0:w=160:h=160:color=white:t=fill",
                   "-c:v","libx264","-bf","0","-g","1","-pix_fmt","yuv420p","-colorspace","bt709",str(video))
            ffmpeg("-f","lavfi","-i","sine=f=440:r=48000:d=0.3",str(audio))
            raw = ffmpeg("-i",str(video),"-frames:v","1","-pix_fmt","rgb24","-f","rawvideo","pipe:1")
            decoded = QImage(raw,320,160,320*3,QImage.Format.Format_RGB888).copy()
            for fit in ("stretch","cover"):
                project = ProjectDocument(canvas=CanvasSettings(320,180),
                    playlist=[PlaylistTrack(str(audio),"Tone",duration_seconds=.3)],
                    sources=[Source(SourceType.BACKGROUND,"Canvas",width=320,height=180,
                                    fill_color="#14233f",z_index=0),
                             Source(SourceType.VIDEO,"Zoom",x=80,y=30,width=160,height=120,z_index=1,
                                    video_paths=[str(video)],image_fit_mode=fit,blur=12,
                                    keyframes=KeyframeAnimation(global_curves={"scale":[
                                        Keyframe(0.0,.75,"linear"),Keyframe(.2,1.25,"linear")]}))])
                source = project.sources[1]
                # Qt's filter dimensions remain at base scale even while
                # QGraphicsItem's transform is animated.
                filtered = filter_video_frame(decoded,VideoFrameFilterSettings(width=160,height=120,blur=12))
                self.assertEqual((filtered.width(),filtered.height()),(160,80))
                output = root/f"zoom-{fit}.mp4"
                export_project_document(project,output,native_exe=Path(WORKER), encoder_selection="nvenc",fps=20,scale=1,
                    optimizations=replace(NativeGpuOptimizations.for_profile("automatic"),gpu_video=True))
                pixels = np.frombuffer(ffmpeg("-i",str(output),"-map","0:v:0","-pix_fmt","rgb24",
                    "-f","rawvideo","pipe:1"),dtype=np.uint8).reshape(-1,180,320,3)
                self.assertEqual(len(pixels),6)
                for frame,scale in ((0,.75),(2,1.0),(4,1.25)):
                    reference = QImage(320,180,QImage.Format.Format_RGB32)
                    reference.fill(QColor("#14233f"))
                    item = SimpleNamespace(source=source,content_rect=lambda: QRectF(0,0,160,120),
                        _pixmap=QPixmap(),_video_presented_frame=filtered,_video_timeline_preview_active=True,
                        isSelected=lambda:False)
                    painter = QPainter(reference)
                    try:
                        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform,True)
                        painter.translate(160,90)
                        painter.scale(scale,scale)
                        painter.translate(-80,-60)
                        paint_video(item,painter,None)
                    finally:
                        painter.end()
                    coords = [(x,90) for x in range(130,191,2)] + [(20,20),(230,90)]
                    # At the selected frames the compared points are away
                    # from the transformed source's outer antialiased edge.
                    expected = [reference.pixelColor(x,y).getRgb()[:3] for x,y in coords]
                    np.testing.assert_allclose([pixels[frame,y,x,:].astype(float) for x,y in coords],expected,atol=22)
                # The blurred transition expands with the displayed item.
                self.assertGreater(int(pixels[4,90,150,0]),int(pixels[0,90,150,0])+10)


    @unittest.skipUnless(WORKER and shutil.which("ffmpeg"), "Set PLAYLIST_NATIVE_VIDEO_WORKER for actual DXVA/NVENC")
    def test_real_gpu_video_shape_shadow_matches_qt_painter(self):
        from app.canvas.renderers.video_renderer import render as paint_video
        app = QApplication.instance() or QApplication([])
        if not QFontDatabase.families():
            self.skipTest("Run the GPU export test with the Windows Qt platform")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            video,audio = root/"red.mp4",root/"audio.wav"
            def ffmpeg(*args):
                return subprocess.run(["ffmpeg","-v","error","-nostdin",*args],check=True,
                    capture_output=True,timeout=120).stdout
            ffmpeg("-f","lavfi","-i","color=red:s=120x80:r=20:d=0.3","-c:v","libx264",
                   "-bf","0","-g","1","-pix_fmt","yuv420p","-colorspace","bt709",str(video))
            ffmpeg("-f","lavfi","-i","sine=f=440:r=48000:d=0.3",str(audio))
            raw = ffmpeg("-i",str(video),"-frames:v","1","-pix_fmt","rgb24","-f","rawvideo","pipe:1")
            decoded = QImage(raw,120,80,120*3,QImage.Format.Format_RGB888).copy()
            project = ProjectDocument(canvas=CanvasSettings(320,180),
                playlist=[PlaylistTrack(str(audio),"Tone",duration_seconds=.3)],
                sources=[Source(SourceType.BACKGROUND,"Canvas",width=320,height=180,fill_color="#14233f",z_index=0),
                         Source(SourceType.VIDEO,"Shadow",x=100,y=40,width=120,height=80,z_index=1,
                                video_paths=[str(video)],image_fit_mode="stretch")])
            source = project.sources[1]
            source.shadow.enabled = True
            source.shadow.color = "#8000FF00"
            source.shadow.opacity = .75
            source.shadow.offset_x,source.shadow.offset_y,source.shadow.blur_radius = 20,12,20
            for shape,flip,rotation in (("none",False,0),("circle",False,0),("diamond",True,90)):
                source.mask_shape,source.flip_horizontal,source.rotation = shape,flip,rotation
                reference = QImage(320,180,QImage.Format.Format_RGB32)
                reference.fill(QColor("#14233f"))
                item = SimpleNamespace(source=source,content_rect=lambda: QRectF(0,0,120,80),
                    _pixmap=QPixmap(),_video_presented_frame=decoded,_video_timeline_preview_active=True,
                    isSelected=lambda:False)
                painter = QPainter(reference)
                try:
                    painter.translate(160,80)
                    painter.rotate(rotation)
                    painter.translate(-60,-40)
                    paint_video(item,painter,None)
                finally:
                    painter.end()
                output = root/f"shadow-{shape}.mp4"
                export_project_document(project,output,native_exe=Path(WORKER), encoder_selection="nvenc",fps=20,scale=1,
                    optimizations=replace(NativeGpuOptimizations.for_profile("automatic"),gpu_video=True))
                pixels = np.frombuffer(ffmpeg("-i",str(output),"-frames:v","1","-pix_fmt","rgb24",
                    "-f","rawvideo","pipe:1"),dtype=np.uint8).reshape(180,320,3)
                samples = 0
                for y in range(10,170,4):
                    for x in range(40,280,4):
                        expected = reference.pixelColor(x,y).getRgb()[:3]
                        if any(reference.pixelColor(x+dx,y+dy).getRgb()[:3] != expected
                               for dx in (-2,0,2) for dy in (-2,0,2)):
                            continue
                        np.testing.assert_allclose(pixels[y,x,:].astype(float),expected,atol=22)
                        if expected[1]>80 and expected[0]<80:
                            samples += 1
                self.assertGreater(samples,5)


    @unittest.skipUnless(WORKER and shutil.which("ffmpeg"), "Set PLAYLIST_NATIVE_VIDEO_WORKER for actual DXVA/NVENC")
    def test_real_gpu_shadow_opacity_matches_qt_individual_draws(self):
        from app.canvas.renderers.video_renderer import render as paint_video
        from app.video.frame_filter import filter_video_frame, VideoFrameFilterSettings
        app = QApplication.instance() or QApplication([])
        if not QFontDatabase.families():
            self.skipTest("Run the GPU export test with the Windows Qt platform")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            video,audio = root/"red.mp4",root/"audio.wav"
            def ffmpeg(*args):
                return subprocess.run(["ffmpeg","-v","error","-nostdin",*args],check=True,
                    capture_output=True,timeout=120).stdout
            ffmpeg("-f","lavfi","-i","color=red:s=120x80:r=20:d=0.3","-c:v","libx264",
                   "-bf","0","-g","1","-pix_fmt","yuv420p","-colorspace","bt709",str(video))
            ffmpeg("-f","lavfi","-i","sine=f=440:r=48000:d=0.3",str(audio))
            raw = ffmpeg("-i",str(video),"-frames:v","1","-pix_fmt","rgb24","-f","rawvideo","pipe:1")
            decoded = QImage(raw,120,80,120*3,QImage.Format.Format_RGB888).copy()
            project = ProjectDocument(canvas=CanvasSettings(320,180),
                playlist=[PlaylistTrack(str(audio),"Tone",duration_seconds=.3)],
                sources=[Source(SourceType.BACKGROUND,"Canvas",width=320,height=180,fill_color="#14233f",z_index=0),
                         Source(SourceType.VIDEO,"Shadow fade",x=100,y=40,width=120,height=80,z_index=1,
                            video_paths=[str(video)],image_fit_mode="stretch",fill_color="#0000FF",
                            keyframes=KeyframeAnimation(global_curves={"opacity":[
                                Keyframe(0.0,1.0,"linear"),Keyframe(.1,.5,"linear"),Keyframe(.2,0.0,"linear")]}))])
            source = project.sources[1]
            source.shadow.enabled = True
            source.shadow.color = "#C000FF00"
            source.shadow.opacity = .75
            source.shadow.offset_x,source.shadow.offset_y,source.shadow.blur_radius = 24,0,0
            source.frame_color = "#80FFFFFF"
            source.frame_inset = 6
            for shape,stroke,blur in (("none",0,0),("none",12,4),("circle",12,4)):
                source.mask_shape,source.frame_width,source.blur = shape,stroke,blur
                filtered = filter_video_frame(decoded,VideoFrameFilterSettings(width=120,height=80,blur=blur))
                output = root/f"shadow-{shape}-{stroke}.mp4"
                export_project_document(project,output,native_exe=Path(WORKER), encoder_selection="nvenc",fps=20,scale=1,
                    optimizations=replace(NativeGpuOptimizations.for_profile("automatic"),gpu_video=True))
                pixels = np.frombuffer(ffmpeg("-i",str(output),"-map","0:v:0","-pix_fmt","rgb24",
                    "-f","rawvideo","pipe:1"),dtype=np.uint8).reshape(-1,180,320,3)
                self.assertEqual(len(pixels),6)
                for frame,alpha in ((0,1.0),(2,.5),(4,0.0)):
                    reference = QImage(320,180,QImage.Format.Format_RGB32)
                    reference.fill(QColor("#14233f"))
                    item = SimpleNamespace(source=source,content_rect=lambda: QRectF(0,0,120,80),
                        _pixmap=QPixmap(),_video_presented_frame=filtered,_video_timeline_preview_active=True,
                        _editor_keyframe_opacity=alpha,isSelected=lambda:False)
                    painter = QPainter(reference)
                    try:
                        painter.translate(100,40)
                        paint_video(item,painter,None)
                    finally:
                        painter.end()
                    # Shadow-only, overlap, content without shadow, stroke,
                    # and background, away from the shape's boundaries.
                    coords = ((232,80),(160,80),(112,80),(208,80),(20,20))
                    expected = [reference.pixelColor(x,y).getRgb()[:3] for x,y in coords]
                    np.testing.assert_allclose([pixels[frame,y,x,:].astype(float) for x,y in coords],expected,atol=22)
                self.assertGreater(int(pixels[0,80,232,1]),int(pixels[2,80,232,1])+30)
                self.assertGreater(int(pixels[2,80,232,1]),int(pixels[4,80,232,1])+30)
                self.assertGreater(int(pixels[2,80,160,2]),int(pixels[0,80,160,2])+35)


    @unittest.skipUnless(WORKER and shutil.which("ffmpeg"), "Set PLAYLIST_NATIVE_VIDEO_WORKER for actual DXVA/NVENC")
    def test_real_gpu_video_window_edge_motion_matches_qt_draws(self):
        from app.animation.custom_motion import source_motion
        from app.canvas.renderers.video_renderer import render as paint_video
        from app.preview.frame_state import resolve_timeline_window_phase

        app = QApplication.instance() or QApplication([])
        if not QFontDatabase.families():
            self.skipTest("Run the GPU export test with the Windows Qt platform")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            video,audio = root/"red.mp4",root/"audio.wav"
            def ffmpeg(*args):
                return subprocess.run(["ffmpeg","-v","error","-nostdin",*args],check=True,
                    capture_output=True,timeout=120).stdout
            ffmpeg("-f","lavfi","-i","color=red:s=120x80:r=20:d=1",
                   "-c:v","libx264","-bf","0","-g","1","-pix_fmt","yuv420p","-colorspace","bt709",str(video))
            ffmpeg("-f","lavfi","-i","sine=f=440:r=48000:d=1",str(audio))
            raw = ffmpeg("-i",str(video),"-frames:v","1","-pix_fmt","rgb24","-f","rawvideo","pipe:1")
            decoded = QImage(raw,120,80,360,QImage.Format.Format_RGB888).copy()
            project = ProjectDocument(canvas=CanvasSettings(320,180),
                playlist=[PlaylistTrack(str(audio),"Tone",duration_seconds=1)],
                sources=[Source(SourceType.BACKGROUND,"Canvas",width=320,height=180,fill_color="#14233f",z_index=0),
                         Source(SourceType.VIDEO,"Animated",x=100,y=40,width=120,height=80,z_index=1,
                            video_paths=[str(video)],image_fit_mode="stretch",fill_color="#0000FF",
                            timeline_duration=1,animation_in="fade",animation_out="slide_right",
                            animation_in_duration=.4,animation_out_duration=.4)])
            source = project.sources[1]
            output = root/"edge.mp4"
            export_project_document(project,output,native_exe=Path(WORKER), encoder_selection="nvenc",fps=20,scale=1,
                optimizations=replace(NativeGpuOptimizations.for_profile("automatic"),gpu_video=True))
            pixels = np.frombuffer(ffmpeg("-i",str(output),"-map","0:v:0","-pix_fmt","rgb24",
                "-f","rawvideo","pipe:1"),dtype=np.uint8).reshape(-1,180,320,3)
            self.assertEqual(len(pixels),20)
            for frame in (0,4,8,12,16,19):
                phase,progress = resolve_timeline_window_phase(source,frame/20)
                from app.animation.curves import AnimationPose
                pose = source_motion(source,progress,phase=="in") if phase else AnimationPose()
                reference = QImage(320,180,QImage.Format.Format_RGB32)
                reference.fill(QColor("#14233f"))
                item = SimpleNamespace(source=source,content_rect=lambda: QRectF(0,0,120,80),
                    _pixmap=QPixmap(),_video_presented_frame=decoded,_video_timeline_preview_active=True,
                    isSelected=lambda:False)
                painter = QPainter(reference)
                try:
                    painter.translate(100+pose.dx,40+pose.dy)
                    painter.setOpacity(pose.opacity)
                    paint_video(item,painter,None)
                finally:
                    painter.end()
                for x in range(20,300,8):
                    y = 80
                    expected = reference.pixelColor(x,y).getRgb()[:3]
                    if any(reference.pixelColor(x+dx,y).getRgb()[:3] != expected for dx in (-3,3)):
                        continue
                    np.testing.assert_allclose(pixels[frame,y,x,:].astype(float),expected,atol=22)


    @unittest.skipUnless(WORKER and shutil.which("ffmpeg"), "Set PLAYLIST_NATIVE_VIDEO_WORKER for actual DXVA/NVENC")
    def test_real_gpu_video_flip_matches_qt_squeeze_and_shadow(self):
        from app.animation.custom_motion import source_motion
        from app.preview.frame_state import resolve_timeline_window_phase
        from app.canvas.renderers.video_renderer import render as paint_video
        from app.animation.curves import AnimationPose
        from PySide6.QtGui import QTransform
        from PySide6.QtWidgets import QGraphicsRectItem
        app = QApplication.instance() or QApplication([])
        if not QFontDatabase.families():
            self.skipTest("Run the GPU export test with the Windows Qt platform")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            video,audio = root/"red.mp4",root/"audio.wav"
            def ffmpeg(*args):
                return subprocess.run(["ffmpeg","-v","error","-nostdin",*args],check=True,
                    capture_output=True,timeout=120).stdout
            ffmpeg("-f","lavfi","-i","color=red:s=120x80:r=20:d=1",
                   "-c:v","libx264","-bf","0","-g","1","-pix_fmt","yuv420p","-colorspace","bt709",str(video))
            ffmpeg("-f","lavfi","-i","sine=f=440:r=48000:d=1",str(audio))
            raw = ffmpeg("-i",str(video),"-frames:v","1","-pix_fmt","rgb24","-f","rawvideo","pipe:1")
            decoded = QImage(raw,120,80,360,QImage.Format.Format_RGB888).copy()
            project = ProjectDocument(canvas=CanvasSettings(320,180),
                playlist=[PlaylistTrack(str(audio),"Tone",duration_seconds=1)],
                sources=[Source(SourceType.BACKGROUND,"Canvas",width=320,height=180,fill_color="#14233f",z_index=0),
                         Source(SourceType.VIDEO,"Flip",x=100,y=40,width=120,height=80,z_index=1,
                            video_paths=[str(video)],image_fit_mode="stretch",fill_color="#0000FF",
                            timeline_duration=1,animation_in="flip",animation_out="flip",
                            animation_in_duration=.4,animation_out_duration=.4)])
            source = project.sources[1]
            source.shadow.enabled = True
            source.shadow.color = "#00FF00"
            source.shadow.opacity = .6
            source.shadow.offset_x,source.shadow.offset_y,source.shadow.blur_radius = 20,12,0
            source.frame_width,source.frame_color = 8,"#FFFFFF"
            for rotation,shape in ((0,"none"),(35,"circle")):
                source.rotation,source.mask_shape = rotation,shape
                output = root/f"flip-{rotation}.mp4"
                export_project_document(project,output,native_exe=Path(WORKER), encoder_selection="nvenc",fps=20,scale=1,
                    optimizations=replace(NativeGpuOptimizations.for_profile("automatic"),gpu_video=True))
                pixels = np.frombuffer(ffmpeg("-i",str(output),"-map","0:v:0","-pix_fmt","rgb24",
                    "-f","rawvideo","pipe:1"),dtype=np.uint8).reshape(-1,180,320,3)
                self.assertEqual(len(pixels),20)
                for frame in (0,1,4,8,12,16,19):
                    phase,progress = resolve_timeline_window_phase(source,frame/20)
                    pose = source_motion(source,progress,phase=="in") if phase else AnimationPose()
                    reference = QImage(320,180,QImage.Format.Format_RGB32)
                    reference.fill(QColor("#14233f"))
                    transform_item = QGraphicsRectItem(QRectF(0,0,120,80))
                    transform_item.setPos(100,40)
                    transform_item.setTransformOriginPoint(60,40)
                    transform_item.setRotation(rotation)
                    transform_item.setTransform(QTransform().translate(60,0).scale(pose.scale_x,1).translate(-60,0))
                    item = SimpleNamespace(source=source,content_rect=lambda: QRectF(0,0,120,80),
                        _pixmap=QPixmap(),_video_presented_frame=decoded,_video_timeline_preview_active=True,
                        isSelected=lambda:False)
                    painter = QPainter(reference)
                    try:
                        painter.setWorldTransform(transform_item.sceneTransform())
                        painter.setOpacity(pose.opacity)
                        paint_video(item,painter,None)
                    finally:
                        painter.end()
                    for y in range(16,164,8):
                        for x in range(32,288,8):
                            expected = reference.pixelColor(x,y).getRgb()[:3]
                            if any(reference.pixelColor(x+dx,y+dy).getRgb()[:3]!=expected
                                   for dx in (-3,0,3) for dy in (-3,0,3)):
                                continue
                            np.testing.assert_allclose(pixels[frame,y,x,:].astype(float),expected,atol=22)


    @unittest.skipUnless(WORKER and shutil.which("ffmpeg"), "Set PLAYLIST_NATIVE_VIDEO_WORKER for actual DXVA/NVENC")
    def test_real_gpu_combined_video_motion_mask_blur_and_shadow_match_qt(self):
        from app.animation.curves import source_loop_pose
        from app.animation.custom_motion import CustomMotion, MotionPoint, source_motion
        from app.animation.custom_motion_render import CustomMotionRenderBinding
        from app.preview.frame_state import resolve_timeline_window_phase
        from app.canvas.renderers.video_renderer import render as paint_video
        from app.video.frame_filter import filter_video_frame, VideoFrameFilterSettings
        from PySide6.QtGui import QTransform
        from PySide6.QtWidgets import QGraphicsRectItem

        app = QApplication.instance() or QApplication([])
        if not QFontDatabase.families():
            self.skipTest("Run the GPU export test with the Windows Qt platform")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            video, audio = root / "pattern.mp4", root / "audio.wav"
            def ffmpeg(*args):
                return subprocess.run(["ffmpeg", "-v", "error", "-nostdin", *args],
                    check=True, capture_output=True, timeout=120).stdout
            ffmpeg("-f", "lavfi", "-i", "color=red:s=160x80:r=30:d=2",
                   "-vf", "drawbox=x=80:y=0:w=80:h=80:color=blue:t=fill",
                   "-c:v", "libx264", "-bf", "0", "-g", "1", "-pix_fmt", "yuv420p",
                   "-colorspace", "bt709", str(video))
            ffmpeg("-f", "lavfi", "-i", "sine=f=440:r=48000:d=2", str(audio))
            raw = ffmpeg("-i", str(video), "-frames:v", "1", "-pix_fmt", "rgb24",
                         "-f", "rawvideo", "pipe:1")
            decoded = QImage(raw, 160, 80, 480, QImage.Format.Format_RGB888).copy()
            project = ProjectDocument(canvas=CanvasSettings(320, 180),
                playlist=[PlaylistTrack(str(audio), "Tone", duration_seconds=2)],
                sources=[Source(SourceType.BACKGROUND, "Canvas", width=320, height=180,
                                fill_color="#14233f", z_index=0),
                         Source(SourceType.VIDEO, "Combined", x=100, y=40, width=120, height=80,
                                z_index=1, video_paths=[str(video)], image_fit_mode="cover",
                                fill_color="#204080", timeline_duration=2,
                                animation_in="custom", animation_out="flip",
                                animation_in_duration=.5, animation_out_duration=.5)])
            source = project.sources[1]
            source.custom_intro_keyframes = CustomMotion((
                MotionPoint(0, dx=-12, scale=.8, opacity=0, interpolation="linear"),
                MotionPoint(1, dx=12, scale=1.1, rotation=10, opacity=.8),
            ))
            source.mask_shape, source.blur = "circle", 6
            source.brightness, source.contrast, source.video_saturation = 15, -20, .65
            source.opacity = .75
            source.frame_width, source.frame_color = 5, "#80FFFFFF"
            source.shadow.enabled = True
            source.shadow.color, source.shadow.opacity = "#8000FF00", .6
            source.shadow.offset_x, source.shadow.offset_y, source.shadow.blur_radius = 16, 10, 10
            source.loop_motion, source.loop_motion_period, source.loop_motion_amount = "wobble", 1.3, 1.5
            source.flip_horizontal = True
            filtered = filter_video_frame(decoded, VideoFrameFilterSettings(
                width=120, height=80, brightness=15, contrast=-20, saturation=.65, blur=6,
            ))
            plan = compile_playlist(project.playlist)
            binding = CustomMotionRenderBinding.build(source, plan, sources=project.sources)
            output = root / "combined.mp4"
            export_project_document(project, output, native_exe=Path(WORKER), encoder_selection="nvenc", fps=30, scale=1,
                optimizations=replace(NativeGpuOptimizations.for_profile("automatic"), gpu_video=True))
            pixels = np.frombuffer(ffmpeg("-i", str(output), "-map", "0:v:0",
                "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1"),
                dtype=np.uint8).reshape(-1, 180, 320, 3)
            self.assertEqual(len(pixels), 60)
            for frame in (0, 7, 15, 23, 30, 44, 51, 57):
                seconds = frame / 30
                pose = binding.pose(seconds).combined(source_loop_pose(source, seconds, 0.0, None))
                phase, progress = resolve_timeline_window_phase(source, seconds)
                if phase == "out":
                    pose = source_motion(source, progress, False).combined(pose)
                reference = QImage(320, 180, QImage.Format.Format_RGB32)
                reference.fill(QColor("#14233f"))
                transform_item = QGraphicsRectItem(QRectF(0, 0, 120, 80))
                transform_item.setPos(100 + pose.dx, 40 + pose.dy)
                transform_item.setTransformOriginPoint(60, 40)
                transform_item.setScale(pose.scale)
                transform_item.setRotation(pose.rotation)
                transform_item.setTransform(QTransform().translate(60, 0)
                                            .scale(pose.scale_x, 1).translate(-60, 0))
                item = SimpleNamespace(source=source, content_rect=lambda: QRectF(0, 0, 120, 80),
                    _pixmap=QPixmap(), _video_presented_frame=filtered,
                    _video_timeline_preview_active=True, isSelected=lambda: False)
                painter = QPainter(reference)
                try:
                    painter.setWorldTransform(transform_item.sceneTransform())
                    # The scene supplies only the animated opacity. The
                    # renderer applies source.opacity and the mirror once.
                    painter.setOpacity(pose.opacity)
                    paint_video(item, painter, None)
                finally:
                    painter.end()
                samples = []
                for y in range(16, 164, 4):
                    for x in range(32, 288, 4):
                        expected = np.array(reference.pixelColor(x, y).getRgb()[:3], dtype=float)
                        # Interior samples only; AA, resampling and H.264
                        # edge behavior are not claimed to be bit-exact.
                        if any(np.max(np.abs(np.array(reference.pixelColor(x+dx, y+dy)
                                   .getRgb()[:3], dtype=float) - expected)) > 3
                               for dx in (-3, 0, 3) for dy in (-3, 0, 3)):
                            continue
                        samples.append((pixels[frame, y, x, :].astype(float), expected))
                self.assertGreater(len(samples), 100)
                np.testing.assert_allclose([actual for actual, _ in samples],
                                           [expected for _, expected in samples], atol=30)

    @unittest.skipUnless(WORKER and shutil.which("ffmpeg"), "Set PLAYLIST_NATIVE_VIDEO_WORKER for actual DXVA/NVENC")
    def test_real_gpu_custom_video_hold_and_exit_match_qt(self):
        from app.animation.custom_motion import CustomMotion, MotionPoint, source_motion
        from app.animation.custom_motion_render import CustomMotionRenderBinding
        from app.preview.frame_state import resolve_timeline_window_phase
        from app.canvas.renderers.video_renderer import render as paint_video
        app = QApplication.instance() or QApplication([])
        if not QFontDatabase.families():
            self.skipTest("Run the GPU export test with the Windows Qt platform")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            video,audio = root/"red.mp4",root/"audio.wav"
            def ffmpeg(*args):
                return subprocess.run(["ffmpeg","-v","error","-nostdin",*args],check=True,
                    capture_output=True,timeout=120).stdout
            ffmpeg("-f","lavfi","-i","color=red:s=120x80:r=20:d=2",
                   "-c:v","libx264","-bf","0","-g","1","-pix_fmt","yuv420p","-colorspace","bt709",str(video))
            ffmpeg("-f","lavfi","-i","sine=f=440:r=48000:d=2",str(audio))
            raw = ffmpeg("-i",str(video),"-frames:v","1","-pix_fmt","rgb24","-f","rawvideo","pipe:1")
            decoded = QImage(raw,120,80,360,QImage.Format.Format_RGB888).copy()
            project = ProjectDocument(canvas=CanvasSettings(320,180),
                playlist=[PlaylistTrack(str(audio),"Tone",duration_seconds=2)],
                sources=[Source(SourceType.BACKGROUND,"Canvas",width=320,height=180,fill_color="#14233f",z_index=0),
                         Source(SourceType.VIDEO,"Custom",x=100,y=40,width=120,height=80,z_index=1,
                            video_paths=[str(video)],image_fit_mode="stretch",fill_color="#0000FF",
                            timeline_duration=2,animation_in="custom",animation_out="fade",
                            animation_in_duration=.5,animation_out_duration=.5)])
            source = project.sources[1]
            source.custom_intro_keyframes = CustomMotion((
                MotionPoint(0,dx=-40,scale=.5,opacity=0,interpolation="linear"),
                MotionPoint(1,dx=20,dy=10,scale=1.1,rotation=20,opacity=.8)))
            source.frame_width,source.frame_color = 6,"#FFFFFF"
            source.shadow.enabled = True
            source.shadow.color = "#00FF00"
            source.shadow.opacity = .6
            source.shadow.offset_x,source.shadow.offset_y,source.shadow.blur_radius = 16,10,0
            plan = compile_playlist(project.playlist)
            binding = CustomMotionRenderBinding.build(source,plan,sources=project.sources)
            output = root/"custom.mp4"
            export_project_document(project,output,native_exe=Path(WORKER), encoder_selection="nvenc",fps=20,scale=1,
                optimizations=replace(NativeGpuOptimizations.for_profile("automatic"),gpu_video=True))
            pixels = np.frombuffer(ffmpeg("-i",str(output),"-map","0:v:0","-pix_fmt","rgb24",
                "-f","rawvideo","pipe:1"),dtype=np.uint8).reshape(-1,180,320,3)
            self.assertEqual(len(pixels),40)
            for frame in (0,5,10,20,29,35,39):
                seconds = frame/20
                pose = binding.pose(seconds)
                phase,progress = resolve_timeline_window_phase(source,seconds)
                if phase == "out":
                    pose = source_motion(source,progress,False).combined(pose)
                reference = QImage(320,180,QImage.Format.Format_RGB32)
                reference.fill(QColor("#14233f"))
                item = SimpleNamespace(source=source,content_rect=lambda: QRectF(0,0,120,80),
                    _pixmap=QPixmap(),_video_presented_frame=decoded,_video_timeline_preview_active=True,
                    isSelected=lambda:False)
                painter = QPainter(reference)
                try:
                    painter.translate(160+pose.dx,80+pose.dy)
                    painter.rotate(pose.rotation)
                    painter.scale(pose.scale,pose.scale)
                    painter.translate(-60,-40)
                    painter.setOpacity(pose.opacity)
                    paint_video(item,painter,None)
                finally:
                    painter.end()
                for y in range(16,164,8):
                    for x in range(32,288,8):
                        expected = reference.pixelColor(x,y).getRgb()[:3]
                        if any(reference.pixelColor(x+dx,y+dy).getRgb()[:3]!=expected
                               for dx in (-4,0,4) for dy in (-4,0,4)):
                            continue
                        np.testing.assert_allclose(pixels[frame,y,x,:].astype(float),expected,atol=22)
