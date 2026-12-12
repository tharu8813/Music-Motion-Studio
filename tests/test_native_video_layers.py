"""CFR video requests and optional end-to-end DXVA/NVENC verification."""
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

import numpy as np
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import QApplication

from app.animation.keyframes import Keyframe, KeyframeAnimation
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
    prepare_native_video_sources, resolved_video_opacity, video_placement,
)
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
                ("blur", 4), ("frame_width", 2), ("animation_in", "fade"),
                ("animation_out", "fade"), ("loop_motion", "pulse"), ("mask_shape", "ellipse"),
                ("music_reactive_enabled", True),
            )
            for name, value in blocked:
                with self.subTest(effect=name):
                    setattr(source, name, value)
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
            source.keyframes = KeyframeAnimation(global_curves={"x": [Keyframe(0.0, 40), Keyframe(1.0, 80)]})
            with self.assertRaises(TimelineValidationError):
                validate_project_for_gpu_capture(project, scale=1, source_policy="dynamic-audio", gpu_video=True)
            source.shadow.enabled = True
            source.keyframes = KeyframeAnimation()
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

    @unittest.skipUnless(WORKER and shutil.which("ffmpeg"), "Set PLAYLIST_NATIVE_VIDEO_WORKER for actual DXVA/NVENC")
    def test_real_gpu_export_preserves_repeat_z_order_mask_and_audio(self):
        self._check_real_gpu_export("loop_one")

    @unittest.skipUnless(WORKER and shutil.which("ffmpeg"), "Set PLAYLIST_NATIVE_VIDEO_WORKER for actual DXVA/NVENC")
    def test_real_gpu_export_ends_after_two_single_asset_cycles(self):
        self._check_real_gpu_export("sequence")

    def _check_real_gpu_export(self, mode):
        app = QApplication.instance() or QApplication([])
        if not QFontDatabase.families():
            self.skipTest("Run the GPU export test with the Windows Qt platform")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            video, audio, output = (root / name for name in ("video.mp4", "audio.wav", "gpu.mp4"))

            def ffmpeg(*args):
                return subprocess.run(["ffmpeg", "-v", "error", "-nostdin", *args], check=True,
                                      capture_output=True, timeout=45).stdout

            ffmpeg("-f", "lavfi", "-i", "color=red:s=320x180:r=20:d=0.5",
                   "-f", "lavfi", "-i", "color=green:s=320x180:r=20:d=0.5",
                   "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0",
                   "-c:v", "libx264", "-g", "10", "-bf", "2", "-colorspace", "bt709", str(video))
            ffmpeg("-f", "lavfi", "-i", "sine=f=550:r=48000:d=2.5", str(audio))
            project = project_for_video(video, audio)
            project.sources[1].video_repeat_mode = mode
            project.sources[1].video_cycle_count = 2
            project.sources[1].border_radius = 15
            project.sources[1].video_saturation = .85
            result = export_project_document(
                project, output, native_exe=Path(WORKER), fps=20, scale=1,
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
                project, output, native_exe=Path(WORKER), fps=20, scale=1,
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
                track_project, switched, native_exe=Path(WORKER), fps=20, scale=1,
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
                    project, output, native_exe=Path(WORKER), fps=20, scale=1,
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
                project, output, native_exe=Path(WORKER), fps=20, scale=1,
                optimizations=replace(NativeGpuOptimizations.for_profile("automatic"), gpu_video=True),
            )
            frames = np.frombuffer(ffmpeg("-i", str(output), "-map", "0:v:0", "-pix_fmt", "rgb24",
                                          "-f", "rawvideo", "pipe:1"), dtype=np.uint8).reshape(-1, 180, 320, 3)
            self.assertGreater(int(frames[0, 90, 160, 0]), int(frames[0, 90, 160, 2]) + 40)
            # After the keyframe reaches 0, the video pixel matches the background, not red.
            self.assertLess(abs(int(frames[4, 90, 160, 0]) - int(frames[4, 20, 20, 0])), 25)
            self.assertLess(int(frames[4, 90, 160, 0]), 80)
