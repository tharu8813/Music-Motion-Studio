"""Crossfade plan ownership, including real encoded frame and audio checks."""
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
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication

from app.models.playlist import PlaylistTrack
from app.models.project import CanvasSettings, ProjectDocument, ProjectSettings
from app.models.source import Source, SourceType
from app.renderer.ffmpeg_renderer import FFmpegRenderer, RenderError, RenderSettings
from app.renderer.native_gpu_optimizations import NativeGpuOptimizations
from app.renderer.native_project_export import export_project_document
from app.renderer.native_project_frames import GuiProjectFrameSource, produce_complete_project_frames
from app.renderer.native_project_support import resolve_project_frame, validate_project_for_gpu_capture
from app.timeline.compiler import compile_playlist
from app.timeline.crossfade import compile_crossfade
from app.timeline.render_plan import (
    AudioRenderClip, AudioRenderPlan, CompiledRenderPlan, TempoRamp,
    build_presentation_and_metadata, visual_segments,
)


WORKER = os.getenv("PLAYLIST_NATIVE_VIDEO_WORKER")


class NativeCrossfadeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.project = ProjectDocument(
            canvas=CanvasSettings(320, 180),
            settings=ProjectSettings(transition_mode="crossfade", crossfade_seconds=.5),
            sources=[Source(SourceType.ALBUM_COVER, "Cover", width=160, height=160)],
        )
        for color in ("red", "blue"):
            audio = self.root / f"{color}.wav"
            audio.touch()
            art = QImage(64, 64, QImage.Format.Format_RGB32)
            art.fill(QColor(color))
            cover = self.root / f"{color}.png"
            self.assertTrue(art.save(str(cover)))
            self.project.playlist.append(PlaylistTrack(str(audio), color, duration_seconds=3, cover_path=str(cover)))

    def test_midpoint_owns_next_track_at_source_offset(self):
        validate_project_for_gpu_capture(self.project, scale=1, source_policy="dynamic-audio")
        plan = compile_crossfade(self.project.playlist, .5)
        for fps in (24, 30, 60, 120):
            for index in (int(2.75 * fps) - 1, int(2.75 * fps), int(2.75 * fps) + 1):
                seconds = index / fps
                state = resolve_project_frame(self.project, seconds, plan=plan)
                self.assertEqual(state["track_number"], 1 if seconds < 2.75 else 2)
                self.assertAlmostEqual(state["track_elapsed_seconds"], seconds if seconds < 2.75 else seconds - 2.5)

    def test_gui_bridge_requires_the_mixed_plan(self):
        bridge = GuiProjectFrameSource(self.project, fps=24, scale=1)
        self.addCleanup(bridge.close)
        with self.assertRaisesRegex(RenderError, "matching plan"):
            bridge.prepare(self.root / "mix.m4a", "unused")

    def test_sequential_plan_is_rejected_and_presentation_gap_is_resolved(self):
        with self.assertRaisesRegex(ValueError, "matching plan"):
            next(produce_complete_project_frames(
                self.project, fps=24, scale=1, prepared_audio=self.root / "mix.m4a", ffmpeg="unused",
                compiled_plan=compile_playlist(self.project.playlist),
            ))
        self.project.playlist[1].start_time_seconds = 4
        validate_project_for_gpu_capture(self.project, scale=1, source_policy="dynamic-audio")
        from app.renderer.native_project_support import resolve_project_frame
        gap_frame = resolve_project_frame(self.project, 3.5)
        self.assertEqual(gap_frame["track"].id, self.project.playlist[0].id)
        self.assertIsNone(gap_frame["junction"])

    def test_automix_ramp_and_trim_preserve_source_time(self):
        self.project.settings.transition_mode = "automix"
        first, second = self.project.playlist
        outgoing = AudioRenderClip(
            f"automix:{first.id}", first.id, 0, .25, 3, tempo_ramp=TempoRamp(1, 2, 1.2, steps=2),
        )
        incoming = AudioRenderClip(f"automix:{second.id}", second.id, outgoing.timeline_end, .5, 3, 1.25)
        clips = (outgoing, incoming)
        presentation, metadata, duration = build_presentation_and_metadata(clips)
        plan = CompiledRenderPlan(AudioRenderPlan(clips, ()), presentation, metadata, duration)
        bridge = GuiProjectFrameSource(self.project, fps=24, scale=1)
        self.addCleanup(bridge.close)
        with self.assertRaisesRegex(RenderError, "matching plan"):
            bridge.prepare(self.root / "mix.m4a", "unused", resolved_project=self.project,
                           compiled_plan=compile_playlist(self.project.playlist))
        for seconds, expected in ((0, .25), (.75, 1), (1, 1.2625), (outgoing.timeline_end + .4, 1)):
            state = resolve_project_frame(self.project, seconds, plan=plan)
            self.assertAlmostEqual(state["track_elapsed_seconds"], expected)

    def test_automix_does_not_substitute_a_different_mix(self):
        self.project.settings.transition_mode = "automix"
        with self.assertRaisesRegex(ValueError, "resolved soundtrack"):
            resolve_project_frame(self.project, 0)
        with (
            patch.object(FFmpegRenderer, "find_executable", return_value=Path("ffmpeg")),
            patch.object(FFmpegRenderer, "_render_automix_audio_segments", return_value=None),
            patch.object(FFmpegRenderer, "_render_fixed_crossfade_audio_segments") as substitute,
            self.assertRaisesRegex(RenderError, "AutoMix audio preparation failed"),
        ):
            FFmpegRenderer("ffmpeg").prepare_playlist_audio(
                self.project.playlist, self.root, RenderSettings(), transition_mode="automix", require_automix=True,
            )
        substitute.assert_not_called()

    @unittest.skipUnless(WORKER and shutil.which("ffmpeg") and shutil.which("ffprobe"), "Native worker required")
    def test_real_automix_uses_rendered_audio_and_handover(self):
        def run(*args):
            return subprocess.run(args, check=True, capture_output=True, timeout=60).stdout

        self.project.settings.transition_mode = "automix"
        for track, tone in zip(self.project.playlist, (440, 880)):
            track.duration_seconds = 10
            run("ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"sine=f={tone}:r=48000:d=10", track.file_path)
        output = self.root / "automix.mp4"
        plans = []
        prepared = FFmpegRenderer().prepare_playlist_audio(
            self.project.playlist, self.root, RenderSettings(fps=24), transition_mode="automix",
            plan_callback=plans.append, require_automix=True,
        )
        plan, = plans
        self.assertLess(plan.duration_seconds, 20)
        handover = visual_segments(plan)[1].start
        export_project_document(
            self.project, output, native_exe=Path(WORKER), fps=24, scale=1,
            optimizations=replace(NativeGpuOptimizations.for_profile("automatic"), canvas_workers=2),
        )
        raw = run("ffmpeg", "-v", "error", "-i", str(output), "-pix_fmt", "rgb24", "-f", "rawvideo", "-")
        frames = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 180, 320, 3)
        self.assertEqual(len(frames), int(np.ceil(plan.duration_seconds * 24 - 1e-9)))
        boundary = int(np.ceil(handover * 24 - 1e-9))
        self.assertGreater(frames[boundary - 1, 80, 80, 0], frames[boundary - 1, 80, 80, 2])
        self.assertGreater(frames[boundary, 80, 80, 2], frames[boundary, 80, 80, 0])
        pcm = ("-map", "0:a:0", "-f", "s16le", "-")
        self.assertEqual(run("ffmpeg", "-v", "error", "-i", str(output), *pcm),
                         run("ffmpeg", "-v", "error", "-i", str(prepared), *pcm))

    @unittest.skipUnless(WORKER and shutil.which("ffmpeg") and shutil.which("ffprobe"), "Native worker required")
    def test_real_crossfade_video_pts_cover_and_audio(self):
        def run(*args):
            return subprocess.run(args, check=True, capture_output=True, timeout=60).stdout

        tracks = self.project.playlist
        for track, tone in zip(tracks, (440, 880)):
            run("ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"sine=f={tone}:r=48000:d=3", track.file_path)
        output = self.root / "output.mp4"
        automatic = NativeGpuOptimizations.for_profile("automatic")
        with patch.object(FFmpegRenderer, "_render_fixed_crossfade_audio_segments", return_value=None):
            with self.assertRaisesRegex(RenderError, "did not match"):
                export_project_document(self.project, output, native_exe=Path(WORKER), fps=24, scale=1)
        self.assertFalse(output.exists())
        audio = FFmpegRenderer().prepare_playlist_audio(
            tracks, self.root, RenderSettings(fps=24), transition_mode="crossfade", crossfade_seconds=.5,
            cancel_event=Event(),
        )
        for workers in (0, 2):
            output = self.root / f"output-{workers}.mp4"
            result = export_project_document(
                self.project, output, native_exe=Path(WORKER), fps=24, scale=1,
                optimizations=replace(automatic, canvas_workers=workers),
            )
            self.assertEqual(result.native_report["raster_cache"].get("parallel_canvas_workers", 0), workers)
            probe = json.loads(run("ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                   "frame=best_effort_timestamp_time", "-of", "json", str(output)))
            pts = [float(frame["best_effort_timestamp_time"]) for frame in probe["frames"]]
            self.assertEqual(len(pts), 132)
            for index, seconds in enumerate(pts):
                self.assertAlmostEqual(seconds, index / 24, places=6)
            raw = run("ffmpeg", "-v", "error", "-i", str(output), "-pix_fmt", "rgb24", "-f", "rawvideo", "-")
            frames = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 180, 320, 3)
            self.assertTrue(np.all(frames[:66, 80, 80, 0] > frames[:66, 80, 80, 2]))
            self.assertTrue(np.all(frames[66:, 80, 80, 2] > frames[66:, 80, 80, 0]))
            pcm = ("-map", "0:a:0", "-f", "s16le", "-")
            self.assertEqual(run("ffmpeg", "-v", "error", "-i", str(output), *pcm),
                             run("ffmpeg", "-v", "error", "-i", str(audio), *pcm))
